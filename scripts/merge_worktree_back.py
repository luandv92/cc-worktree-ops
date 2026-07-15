#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""merge_worktree_back.py -- bring a Claude Code session worktree back to your
main branch, automatically.

Context
-------
Claude Code can run each session in an isolated git worktree, checked out on
its own branch (by default ``claude/<session-name>``). That protects your
main branch from half-finished changes, but it also means the work is stuck
on the branch until someone runs a manual "commit + merge". This script
performs that commit + merge automatically -- wire it up as a ``SessionEnd``
hook (see ``examples/settings.json.example``) and the work lands back on your
main branch with zero clicks, the same way it would without worktrees.

Design rules
------------
- This tool is LOCAL-first: it never runs ``git push``. It only commits and
  merges locally. Push your target branch yourself, on your own schedule.
- It only acts on branches matching ``--branch-prefix`` (default
  ``claude/``) -- it will never commit or merge directly against your target
  branch by mistake.
- A merge CONFLICT always aborts (leaving the target branch 100% intact),
  fires a best-effort notification, and exits 0. The session's work stays
  committed on its branch so you can resolve it later -- this never breaks a
  session end.
- A lockfile serializes concurrent merges (e.g. several worktrees finishing
  at once). A lock older than 30 minutes is treated as orphaned (its owner
  process died) and is removed automatically.
- Idempotent: if the branch is already merged (or has nothing new), it exits
  cleanly without doing anything.

Usage
-----
    python scripts/merge_worktree_back.py [worktree-path]
        (no arg = current directory; a SessionEnd hook typically passes
        ``$CLAUDE_PROJECT_DIR``)

    python scripts/merge_worktree_back.py --branch-prefix "work/" \\
        --target-branch main --notify-cmd "python notify.py"

Configuration (CLI flag wins, then environment variable, then default):
    --branch-prefix   CC_OPS_BRANCH_PREFIX   default: "claude/"
    --target-branch   CC_OPS_TARGET_BRANCH   default: auto-detected (see
                                              detect_target_branch())
    --notify-cmd      CC_OPS_NOTIFY_CMD      default: none (notifications
                                              disabled)
"""
from __future__ import annotations

import argparse
import datetime
import os
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import List, Optional

DEFAULT_BRANCH_PREFIX = "claude/"
LOCK_STALE_SECONDS = 1800  # 30 minutes
LOCK_WAIT_ATTEMPTS = 120
LOCK_WAIT_SECONDS = 0.5
NOTIFY_TIMEOUT_SECONDS = 25


@dataclass
class MergeResult:
    """Outcome of a merge-back attempt, meant to be easy to assert on in tests."""

    status: str
    message: str = ""

    def __bool__(self) -> bool:
        # Truthy for any outcome that isn't an outright failure/conflict.
        return self.status not in ("conflict",)


def git(args: List[str], cwd: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run a git command and return the CompletedProcess (text mode)."""
    r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} (in {cwd}) failed: {r.stderr.strip()}")
    return r


def _ts() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def _split_command(cmd: str) -> List[str]:
    """Split a shell-style command string into argv, Windows-path-safe."""
    return shlex.split(cmd, posix=(os.name != "nt"))


def notify(message: str, notify_cmd: Optional[str] = None, log_dir: Optional[str] = None) -> None:
    """Best-effort notification: run an external command and/or append to a log.

    Never raises. ``notify_cmd`` is invoked as ``<notify_cmd> <message>`` --
    plug in whatever you use for alerts (Slack webhook script, email, a
    desktop notifier, ...). See examples/notify_hook.example.py for a stub.
    """
    if notify_cmd:
        try:
            subprocess.run(
                _split_command(notify_cmd) + [message],
                timeout=NOTIFY_TIMEOUT_SECONDS,
                capture_output=True,
            )
        except Exception:
            pass
    if log_dir:
        try:
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, "merge_back.log"), "a", encoding="utf-8") as f:
                f.write(f"[{_ts()}] {message}\n")
        except Exception:
            pass


def current_branch(repo: str) -> str:
    return git(["rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip()


def detect_target_branch(repo: str) -> str:
    """Auto-detect the target ("main line") branch when none is configured.

    Preference order:
    1. The remote's symbolic HEAD (``git symbolic-ref refs/remotes/origin/HEAD``),
       e.g. ``refs/remotes/origin/main`` -> ``main``. Correct for any clone
       of a remote, regardless of naming convention.
    2. A local ``master`` branch, if one exists (historical default).
    3. A local ``main`` branch, if one exists (current default).

    Raises RuntimeError if none of the above resolve, so callers can ask the
    user to pass --target-branch / CC_OPS_TARGET_BRANCH explicitly.
    """
    r = git(["symbolic-ref", "refs/remotes/origin/HEAD"], repo, check=False)
    if r.returncode == 0 and r.stdout.strip():
        ref = r.stdout.strip()  # e.g. refs/remotes/origin/main
        return ref.rsplit("/", 1)[-1]
    for candidate in ("master", "main"):
        b = git(["rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}"], repo, check=False)
        if b.returncode == 0:
            return candidate
    raise RuntimeError(
        "Could not auto-detect the target branch (no origin/HEAD, no local "
        "master/main). Pass --target-branch explicitly or set CC_OPS_TARGET_BRANCH."
    )


def _try_merge(repo: str, source_branch: str, target_branch: str):
    """Try to merge ``source_branch`` into ``target_branch``. Returns (status, cp).

    ``status`` is ``"ok"`` or ``"conflict"``; ``cp`` is the CompletedProcess of
    the (final) ``git merge`` invocation, for logging.

    Two paths, depending on where the main working tree's HEAD currently is:

    - HEAD is already on the target branch: merge directly there. If the
      merge fails only because of loose local changes sitting on the target
      branch (not a real conflict), commit them once and retry the merge.
    - HEAD is on some other branch (e.g. a different session running
      straight in the main working tree): never touch that checkout. Instead
      merge inside a throwaway worktree pinned to the target branch.

      That worktree uses ``--no-checkout`` + an empty sparse-checkout cone,
      so only the repo root is materialized on disk (KBs, near-instant)
      instead of the full working tree (which can be GBs and take minutes
      for media-heavy repos). The merge itself uses git's ORT strategy
      (git >= 2.34), which resolves everything in the index and only
      materializes files on disk if they actually conflict.
    """
    if current_branch(repo) == target_branch:
        m = git(["merge", "--no-edit", source_branch], repo, check=False)
        if m.returncode == 0:
            return "ok", m
        blob = (m.stdout + m.stderr).lower()
        # Failed because the checked-out target branch had loose local
        # changes in the way? Commit them once and retry.
        needs_commit = any(s in blob for s in ("local changes", "overwritten by merge", "cannot merge"))
        if needs_commit and git(["status", "--porcelain"], repo).stdout.strip():
            git(["add", "-A"], repo)
            git(["commit", "-m", f"chore: snapshot target branch before merge ({_ts()})"], repo, check=False)
            m = git(["merge", "--no-edit", source_branch], repo, check=False)
            if m.returncode == 0:
                return "ok", m
        git(["merge", "--abort"], repo, check=False)
        return "conflict", m

    # HEAD is elsewhere: merge inside a temporary sparse worktree pinned to
    # the target branch, so we never disturb whatever the main tree has
    # checked out.
    tmp = os.path.join(tempfile.gettempdir(), f"merge-back-{target_branch}-{os.getpid()}")
    w = git(["worktree", "add", "--no-checkout", tmp, target_branch], repo, check=False)
    if w.returncode != 0 and "already used by worktree" in (w.stdout + w.stderr):
        # A leftover temp worktree from a dead process is holding the path.
        # Only clean up paths matching OUR naming scheme (never a real
        # session worktree), then retry once.
        for line in (w.stdout + w.stderr).splitlines():
            if f"merge-back-{target_branch}-" in line:
                stale = line.split("worktree at", 1)[-1].strip().strip("'\"")
                git(["worktree", "remove", "--force", "--force", stale], repo, check=False)
                git(["worktree", "prune"], repo, check=False)
                w = git(["worktree", "add", "--no-checkout", tmp, target_branch], repo, check=False)
                break
    if w.returncode != 0:
        return "conflict", w
    try:
        git(["sparse-checkout", "init", "--cone"], tmp, check=False)  # empty cone = root only
        r = git(["reset", "--hard", "HEAD"], tmp, check=False)  # populate index + on-disk cone
        if r.returncode != 0:
            return "conflict", r
        m = git(["merge", "--no-edit", source_branch], tmp, check=False)
        if m.returncode != 0:
            git(["merge", "--abort"], tmp, check=False)
            return "conflict", m
        return "ok", m
    finally:
        git(["worktree", "remove", "--force", "--force", tmp], repo, check=False)
        git(["worktree", "prune"], repo, check=False)


def acquire_lock(
    lock_path: str,
    stale_after: float = LOCK_STALE_SECONDS,
    attempts: int = LOCK_WAIT_ATTEMPTS,
    wait: float = LOCK_WAIT_SECONDS,
) -> bool:
    """Acquire an exclusive lockfile, serializing concurrent merge-backs.

    A lock older than ``stale_after`` seconds is treated as orphaned (its
    owning process died mid-merge, e.g. killed during a large ``worktree
    add``) and is removed so work can continue. Without this, a single
    crashed run would silently defer every merge-back forever.

    Returns True once the lock is held; False if it timed out waiting on a
    lock still held by a live process.
    """
    for _ in range(attempts):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"pid={os.getpid()} {_ts()}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > stale_after:
                    os.remove(lock_path)
                    continue
            except OSError:
                pass
            time.sleep(wait)
    return False


def release_lock(lock_path: str) -> None:
    try:
        os.remove(lock_path)
    except OSError:
        pass


def merge_worktree_back(
    worktree_dir: str,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    target_branch: Optional[str] = None,
    notify_cmd: Optional[str] = None,
    notify_log_dir: Optional[str] = None,
) -> MergeResult:
    """Commit any loose changes in ``worktree_dir`` and merge its branch back
    into ``target_branch`` on the main working tree/repo.

    This is the testable core: it never calls ``sys.exit`` and never raises
    for expected conditions (not a git repo, not a session branch, merge
    conflict, lock contention, ...) -- those all come back as a
    ``MergeResult`` so callers (and tests) can inspect the outcome.
    """
    worktree_dir = os.path.abspath(worktree_dir)

    try:
        worktree_dir = git(["rev-parse", "--show-toplevel"], worktree_dir).stdout.strip() or worktree_dir
    except Exception as e:
        return MergeResult("not-a-git-repo", f"'{worktree_dir}' is not a git repo: {e}")

    branch = git(["rev-parse", "--abbrev-ref", "HEAD"], worktree_dir).stdout.strip()
    if not branch.startswith(branch_prefix):
        return MergeResult(
            "not-a-session-branch",
            f"branch '{branch}' does not match prefix '{branch_prefix}' -- nothing to do.",
        )

    common = git(["rev-parse", "--git-common-dir"], worktree_dir).stdout.strip()
    if not os.path.isabs(common):
        common = os.path.abspath(os.path.join(worktree_dir, common))
    main_repo = os.path.dirname(common)  # .../.git -> main repo working tree

    resolved_target = target_branch or detect_target_branch(main_repo)

    # 1) Commit anything loose sitting in the session worktree.
    dirty = git(["status", "--porcelain"], worktree_dir).stdout.strip()
    if dirty:
        n = len(dirty.splitlines())
        git(["add", "-A"], worktree_dir)
        git(["commit", "-m", f"chore: {branch} -- {n} file(s) ({_ts()})"], worktree_dir, check=False)

    # 2) Already fully merged / nothing ahead?
    la = git(["rev-list", "--left-right", "--count", f"{resolved_target}...{branch}"], main_repo).stdout.split()
    ahead = la[1] if len(la) == 2 else "0"
    if ahead == "0":
        return MergeResult("already-merged", f"'{branch}' is already in '{resolved_target}' -- nothing to merge.")

    # Don't touch a target branch that's already mid-merge/rebase.
    if os.path.exists(os.path.join(common, "MERGE_HEAD")):
        notify(
            f"merge-back deferred: '{resolved_target}' is mid-merge. '{branch}' is safe on its branch.",
            notify_cmd, notify_log_dir,
        )
        return MergeResult("merge-in-progress", f"'{resolved_target}' has a merge in progress -- deferred.")

    # 3) Lock to serialize concurrent merges from parallel sessions.
    lock = os.path.join(common, "merge_back.lock")
    if not acquire_lock(lock):
        return MergeResult(
            "lock-timeout",
            f"another merge-back is in progress; '{branch}' is committed and will be merged later.",
        )

    try:
        status, m = _try_merge(main_repo, branch, resolved_target)
        if status == "ok":
            cur = current_branch(main_repo)
            if cur != resolved_target:
                # If the main working tree is what your deploy/automation
                # reads from, a merge landing on a branch nobody has
                # checked out won't reach production by itself.
                notify(
                    f"'{branch}' was merged into '{resolved_target}', but the main working tree is "
                    f"on '{cur}' -- run `git checkout {resolved_target}` there to pick it up.",
                    notify_cmd, notify_log_dir,
                )
            return MergeResult("merged", f"'{branch}' merged into '{resolved_target}'.")
        else:
            notify(
                f"automatic merge of '{branch}' hit a CONFLICT -- '{resolved_target}' left intact "
                f"(aborted), work is safe on the branch. Resolve manually.\n"
                f"{(m.stdout + m.stderr).strip()[:600]}",
                notify_cmd, notify_log_dir,
            )
            return MergeResult("conflict", f"conflict merging '{branch}' into '{resolved_target}'; aborted.")
    finally:
        release_lock(lock)


def _env_default(name: str, fallback: Optional[str] = None) -> Optional[str]:
    val = os.environ.get(name)
    return val if val else fallback


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Commit + merge a Claude Code session worktree back into your target branch.",
    )
    p.add_argument(
        "worktree_dir", nargs="?", default=os.getcwd(),
        help="Path inside the session worktree (default: current directory).",
    )
    p.add_argument(
        "--branch-prefix", default=None,
        help=f"Only act on branches with this prefix (env CC_OPS_BRANCH_PREFIX, default '{DEFAULT_BRANCH_PREFIX}').",
    )
    p.add_argument(
        "--target-branch", default=None,
        help="Branch to merge into (env CC_OPS_TARGET_BRANCH, default: auto-detected).",
    )
    p.add_argument(
        "--notify-cmd", default=None,
        help="External command invoked best-effort as `<cmd> <message>` on notable events (env CC_OPS_NOTIFY_CMD).",
    )
    p.add_argument(
        "--log-dir", default=None,
        help="Directory to append a merge_back.log to, in addition to --notify-cmd.",
    )
    return p


def main(argv: Optional[List[str]] = None) -> int:
    # Windows consoles using a legacy code page (e.g. cp1252) raise
    # UnicodeEncodeError on non-ASCII output, which can kill a script before
    # its final notify/log step runs. Guard against that unconditionally.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    args = build_arg_parser().parse_args(argv)
    branch_prefix = args.branch_prefix or _env_default("CC_OPS_BRANCH_PREFIX", DEFAULT_BRANCH_PREFIX)
    target_branch = args.target_branch or _env_default("CC_OPS_TARGET_BRANCH")
    notify_cmd = args.notify_cmd or _env_default("CC_OPS_NOTIFY_CMD")

    result = merge_worktree_back(
        worktree_dir=args.worktree_dir,
        branch_prefix=branch_prefix,
        target_branch=target_branch,
        notify_cmd=notify_cmd,
        notify_log_dir=args.log_dir,
    )
    print(f"[merge_back] {result.status}: {result.message}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        # Never fail a session end because of this tool.
        print(f"[merge_back] non-fatal error: {e}")
        sys.exit(0)
