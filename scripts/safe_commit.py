#!/usr/bin/env python3
"""scripts/safe_commit.py - pre-flight lock check + commit + honest push-state report.

The structural fix for a recurring interruption across the THF repo fleet:
stale `.git/index.lock` / `.git/HEAD.lock` files have blocked commits
repeatedly (11 stale locks were cleared in one 2026-07-29 sweep across THF
repos; thehumanfrequency.net alone hit it 5 times across 3 sessions), and
separately, a green local commit has been mistaken for "done" more than
once - commits have sat unpushed while a session reported the work
finished, on repos where "committed" and "pushed" are two very different
states.

Two jobs, always both:

  1. Before touching git: detect a STALE lock (no git process anywhere on
     the system currently holding it) and clear it. Refuse to touch a lock
     if any git-family process is running - that's the one case a wrong
     "stale" read could actually corrupt an in-flight operation. Fail safe:
     if process enumeration itself fails, treat it as unsafe and stop.

  2. After a commit: report the TRUE `git status -sb` ahead/behind state
     against the tracked upstream. A successful `git commit` is never
     printed as the end of the story - if the branch is ahead of its
     upstream, that is stated loudly, every time. (Whether "ahead of
     origin" also means "not live" depends on this repo's own deploy
     trigger - the fact this script can actually verify is "not pushed.")

Usage:
    python scripts/safe_commit.py --check
        Lock check + push-state report only. No add, no commit.

    python scripts/safe_commit.py -m "commit message" [file ...]
        Pre-flight, `git add` the given files (explicit paths only - this
        script will not run `git add -A` or `git add .`), commit, then
        report the true ahead/pushed state. Pass -m more than once for a
        subject, a body and trailers: each is its own paragraph, as with
        `git commit -m ... -m ...`.

    python scripts/safe_commit.py -m "commit message" --staged
        Same, but commits whatever is already staged instead of adding
        new files.

    --commit-timeout SECONDS (default 600)
        How long the commit itself, pre-commit hooks included, may run
        before it is stopped, along with every process it started. Other
        git calls get 30 s. Some repos' pre-commit runs for most of a
        minute (the site's takes ~46 s).

    --require-worktree (any mode)
        Refuse, before touching a lock or the index, unless the working
        directory is a linked git worktree (scripts/worktree_guard.py, ^t457).
        Unattended (AFK) runs pass it, so a call that starts in the live
        checkout instead of the worktree commits nothing there.

Never pushes. Deploying (and pushing) stays a deliberate, separate step.
"""
import argparse
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import time

LOCK_NAMES = ("index.lock", "HEAD.lock")
MIN_LOCK_AGE_SECONDS = 5  # light guard against a same-instant TOCTOU race
RUN_TIMEOUT_S = 30
COMMIT_TIMEOUT_S = 600  # the commit runs the pre-commit hooks: the site's takes ~46 s (^t607)
COMMIT_TIMEOUT_EXIT = 124  # what coreutils `timeout` exits with
TERM_GRACE_S = 2  # outside Windows: how long a stopped command has to leave on SIGTERM before SIGKILL
CREATE_SUSPENDED = 0x00000004

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    _ntdll.NtResumeProcess.restype = wintypes.LONG


def _exit_on_signal(signum, frame):
    sys.exit(128 + signum)  # raises through run(), which stops the command's tree on the way out


def _signal_group(pgid, signum):
    try:
        os.killpg(pgid, signum)
    except OSError:  # nothing left in the group
        pass


class ProcessTree:
    """Everything one command starts, held together so that stopping the command stops all of it (^t3297: vitest,
    started by a pre-commit hook, outlived the commit's timeout).

    Walking parent ids (`taskkill /T`) is not enough: Git Bash's `exec` leaves the new program with a parent that has
    already exited, and the pnpm and npx shell shims exec. On Windows the command starts suspended, joins a job object
    and only then runs, so everything it starts is in the job from birth. The job does not end its processes when it
    is closed: what a finished command leaves running stays running.

    Elsewhere the command starts in its own session and its process group is signalled. A signal sent to this
    script's group no longer reaches it, so SIGTERM and SIGHUP are turned into an exit that stops the tree."""

    def __init__(self):
        self.job = None
        self.popen_kwargs = {}
        self._handlers = {}

    def __enter__(self):
        if os.name == "nt":
            self.job = _kernel32.CreateJobObjectW(None, None)
            if self.job:
                self.popen_kwargs = {"creationflags": CREATE_SUSPENDED}
        else:
            self.popen_kwargs = {"start_new_session": True}
            for signum in (signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(signum) == signal.SIG_DFL:  # leave nohup's and a caller's own handling alone
                    try:
                        self._handlers[signum] = signal.signal(signum, _exit_on_signal)
                    except ValueError:  # not the main thread
                        pass
        return self

    def __exit__(self, *exc):
        self._close_job()
        for signum, previous in self._handlers.items():
            signal.signal(signum, previous)
        return False

    def _close_job(self):
        if self.job:
            _kernel32.CloseHandle(self.job)
            self.job = None

    def spawn(self, cmd, **kw):
        """Start cmd under this tree. Whatever stops the start - an interrupt included - ends the process, which on
        Windows begins suspended and would otherwise wait for a resume that never comes (^t3305)."""
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, **self.popen_kwargs, **kw)
        try:
            self.start(proc)
        except BaseException:
            self.stop(proc)
            try:
                proc.wait(timeout=TERM_GRACE_S + 3)
            except (subprocess.SubprocessError, OSError):
                pass
            raise
        return proc

    def start(self, proc):
        """On Windows, put the suspended process in the job and let it run."""
        if "creationflags" not in self.popen_kwargs:
            return
        handle = int(proc._handle)
        if not _kernel32.AssignProcessToJobObject(self.job, handle):
            self._close_job()  # stop() falls back to taskkill /T
        if _ntdll.NtResumeProcess(handle) < 0:
            raise OSError(f"could not resume the started process (pid {proc.pid})")

    def stop(self, proc):
        """End proc and everything it started."""
        if os.name != "nt":
            _signal_group(proc.pid, signal.SIGTERM)  # git removes its own lock files on SIGTERM
            try:
                proc.wait(timeout=TERM_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
            _signal_group(proc.pid, signal.SIGKILL)
        elif not (self.job and _kernel32.TerminateJobObject(self.job, 1)):
            print("  ! no job object for the stopped command: a process it started may still be running.",
                  file=sys.stderr)
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            proc.kill()
        except OSError:
            pass


def run(cmd, timeout=RUN_TIMEOUT_S, **kw):
    """subprocess.run(capture_output=True, timeout=...) reads its output through pipes, and on Windows a timeout that
    kills only the git launcher leaves the real git holding them, so the call waited past its timeout for the child's
    whole run (^t431; the stranded pass's _run had the same bug, fixed in #20). Output goes to temp files instead, so
    the timeout is a real deadline. A timeout, Ctrl+C or any other exception out of the wait also ends the whole
    process tree (ProcessTree)."""
    with (tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as out,
          tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err,
          ProcessTree() as tree):
        proc = tree.spawn(cmd, stdout=out, stderr=err, **kw)
        try:
            proc.wait(timeout=timeout)
        except BaseException:
            tree.stop(proc)
            try:
                proc.wait(timeout=TERM_GRACE_S + 3)  # reap it; Popen's own exit would wait without end
            except (subprocess.SubprocessError, OSError):
                pass
            raise
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(cmd, proc.returncode, out.read(), err.read())


def repo_root():
    r = run(["git", "rev-parse", "--show-toplevel"])
    if r.returncode != 0:
        sys.exit("Not inside a git repository (git rev-parse --show-toplevel failed).")
    return r.stdout.strip()


def git_dir(root):
    """The checkout's own git dir, where its index.lock and HEAD.lock live: <root>/.git in a main checkout, and
    <common dir>/worktrees/<name> in a linked worktree, whose .git is a file (review of ^t607: --check never saw a
    worktree's lock). Falls back to <root>/.git when git cannot say."""
    try:
        r = run(["git", "rev-parse", "--absolute-git-dir"], cwd=root)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return os.path.join(root, ".git")


def find_locks(root):
    gd = git_dir(root)
    found = []
    for name in LOCK_NAMES:
        p = os.path.join(gd, name)
        if os.path.exists(p):
            found.append(p)
    return found


def list_git_processes():
    """Return matching process-list lines system-wide, or None if enumeration failed."""
    system = platform.system()
    try:
        if system == "Windows":
            out = run(["tasklist"]).stdout
        else:
            out = run(["ps", "aux"]).stdout
    except Exception:
        return None
    if not out:
        return None
    # \bgit\b matches git.exe / git-lfs.exe / git-remote-https.exe / "git commit ..."
    # but not gitleaks.exe (no word boundary between "git" and "leaks").
    return [line for line in out.splitlines() if re.search(r"\bgit\b", line, re.IGNORECASE)]


def clear_stale_locks(root):
    """Returns True if it's safe to proceed with git operations."""
    locks = find_locks(root)
    if not locks:
        return True

    print(f"Found {len(locks)} lock file(s): {', '.join(os.path.basename(l) for l in locks)}")

    procs = list_git_processes()
    if procs is None:
        print("  ! could not enumerate running processes - treating as UNSAFE, not touching any lock.")
        print("  Diagnose manually: check for a live git process, then delete the lock by hand if it's clear.")
        return False
    if procs:
        print("  A git-family process is running - NOT touching the lock(s). This may be a real in-flight operation.")
        for line in procs[:5]:
            print(f"    {line.strip()}")
        return False

    now = time.time()
    for lock in locks:
        age = now - os.path.getmtime(lock)
        if age < MIN_LOCK_AGE_SECONDS:
            print(f"  {os.path.basename(lock)} is only {age:.1f}s old and no git process is currently visible - "
                  f"could be a same-instant race. Not touching it; re-run in a few seconds.")
            return False

    for lock in locks:
        age = now - os.path.getmtime(lock)
        os.remove(lock)
        print(f"  Removed stale {os.path.basename(lock)} (age {age:.0f}s, no git process running).")
    return True


def ahead_behind_status(root):
    """Returns (ahead, behind, has_upstream, branch, raw_first_line).

    Reads `ahead N` and `behind N` each on its own, so all three of git's forms parse: `[ahead N]`, `[behind N]` and
    `[ahead N, behind M]`. A pattern that needed "ahead" read a branch that was only behind as in sync (^t3305; the
    fix thehumanfrequency.net's copy carried since 2026-10-15)."""
    r = run(["git", "status", "-sb"], cwd=root)
    first_line = r.stdout.splitlines()[0] if r.stdout else ""
    bracket = re.search(r"\[([^\]]*)\]\s*$", first_line)
    counts = bracket.group(1) if bracket else ""
    ahead_m = re.search(r"\bahead (\d+)", counts)
    behind_m = re.search(r"\bbehind (\d+)", counts)
    ahead = int(ahead_m.group(1)) if ahead_m else 0
    behind = int(behind_m.group(1)) if behind_m else 0
    has_upstream = "..." in first_line
    # "## branch...origin/branch [ahead N]" -> "branch"
    branch_match = re.match(r"##\s+([^.\s]+)", first_line)
    branch = branch_match.group(1) if branch_match else "HEAD"
    return ahead, behind, has_upstream, branch, first_line


def report_push_state(root):
    ahead, behind, has_upstream, branch, raw = ahead_behind_status(root)
    print(f"\n{raw}")
    if not has_upstream:
        print("  ! No upstream tracking branch configured - cannot determine push state.")
        return
    if ahead == 0 and behind:
        print(f"  Nothing unpushed, but {branch} is {behind} behind origin/{branch} - pull before building on it.")
        return
    if ahead == 0:
        print(f"  In sync with origin/{branch}. If this includes a commit you just made, it has reached"
              " the remote (whether that's 'live' depends on this repo's own deploy trigger).")
    else:
        plural = "commit" if ahead == 1 else "commits"
        print(f"  *** NOT PUSHED *** - {branch} is {ahead} {plural} ahead of origin/{branch}.")
        print(f"  Nothing has reached the remote yet. Run `git push origin {branch}` when ready.")
    if behind:
        print(f"  Also {behind} behind origin/{branch} - consider `git pull` / `git fetch` before pushing.")


def do_commit(root, messages, files, use_staged, commit_timeout=COMMIT_TIMEOUT_S):
    if use_staged:
        staged = run(["git", "diff", "--cached", "--name-only"], cwd=root).stdout.strip()
        if not staged:
            sys.exit("--staged was given but nothing is staged. Stage files first, or pass explicit file paths.")
    elif files:
        r = run(["git", "add", "--", *files], cwd=root)  # a path that starts with "-" is a path, not an option
        if r.returncode != 0:
            sys.exit(f"git add failed:\n{r.stderr}")
    else:
        sys.exit("No files given and --staged not set. Pass explicit file paths "
                 "(this script won't run git add -A / git add .).")

    cmd = ["git", "commit"]
    for message in messages:
        cmd += ["-m", message]  # each -m is a paragraph, as git commit itself takes them
    try:
        r = run(cmd, timeout=commit_timeout, cwd=root)
    except subprocess.TimeoutExpired:
        print(f"git commit did not finish within {commit_timeout} s (pre-commit hooks included), so it and every process "
              f"it started were stopped. "
              f"Nothing was committed unless `git log -1` shows it. If the stopped commit left a lock, wait a few seconds "
              f"and run `safe_commit.py --check` to clear it, then commit again with a longer --commit-timeout.", file=sys.stderr)
        sys.exit(COMMIT_TIMEOUT_EXIT)
    print(r.stdout.strip())
    if r.returncode != 0:
        print(r.stderr.strip(), file=sys.stderr)
        sys.exit(r.returncode)


def main():
    for stream in (sys.stdout, sys.stderr):  # git's output is read as UTF-8; a piped cp1252 stdout cannot print it
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-m", "--message", action="append",
                    help="Commit message; repeat it for a body and trailers, one paragraph each. Omit for --check.")
    ap.add_argument("--staged", action="store_true", help="Commit what's already staged instead of adding files.")
    ap.add_argument("--check", action="store_true", help="Lock check + push-state report only. No commit.")
    ap.add_argument("--require-worktree", action="store_true",
                    help="Refuse unless the working directory is a linked git worktree (AFK runs pass this).")
    ap.add_argument("--commit-timeout", type=int, default=COMMIT_TIMEOUT_S, metavar="SECONDS",
                    help=f"How long the commit, hooks included, may run (default {COMMIT_TIMEOUT_S}).")
    ap.add_argument("files", nargs="*", help="Explicit file paths to add before committing.")
    args = ap.parse_args()
    if args.commit_timeout < 1:
        ap.error("--commit-timeout must be at least 1 second.")
    if args.message and any(not m.strip() for m in args.message):
        ap.error("-m must not be empty.")  # before anything is staged

    if not args.check and not args.message:
        ap.error("pass -m \"message\" to commit, or --check to only run the lock/push-state check.")

    if args.require_worktree:
        # Imported here so a copy of this file in another repo, without worktree_guard.py beside it, still runs.
        from worktree_guard import require_worktree
        require_worktree(who="safe_commit")  # before any lock, add or commit: a refused call changes nothing

    root = repo_root()

    if not clear_stale_locks(root):
        sys.exit(1)

    if args.check:
        report_push_state(root)
        return

    do_commit(root, args.message, args.files, args.staged, args.commit_timeout)
    report_push_state(root)


if __name__ == "__main__":
    main()
