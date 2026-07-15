"""Tests for scripts/merge_worktree_back.py.

Every test builds a real, throwaway git repository under pytest's `tmp_path`
fixture -- no network access, no fixtures shared across tests. `master` plays
the role of the "target branch" throughout, matching this project's default
(--branch-prefix "claude/", target branch auto-detected).
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import merge_worktree_back as mwb  # noqa: E402


def run_git(args, cwd, check=True):
    r = subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}:\n{r.stderr}")
    return r


def init_repo(path: Path) -> Path:
    """Create a git repo at `path` with a local user config and one commit
    on 'master'."""
    path.mkdir(parents=True, exist_ok=True)
    run_git(["init", "-b", "master"], path)
    run_git(["config", "user.email", "test@example.com"], path)
    run_git(["config", "user.name", "Test User"], path)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    run_git(["add", "-A"], path)
    run_git(["commit", "-m", "initial commit"], path)
    return path


def add_session_worktree(repo: Path, worktree_path: Path, branch: str) -> Path:
    run_git(["worktree", "add", "-b", branch, str(worktree_path), "master"], repo)
    return worktree_path


@pytest.fixture
def repo(tmp_path):
    return init_repo(tmp_path / "repo")


# --- (a) clean merge lands the commit on the target branch ----------------


def test_clean_merge_lands_commit_on_target(repo, tmp_path):
    wt = add_session_worktree(repo, tmp_path / "wt-clean", "claude/test-clean")

    (wt / "feature.txt").write_text("feature work\n", encoding="utf-8")
    run_git(["add", "-A"], wt)
    run_git(["commit", "-m", "add feature"], wt)

    result = mwb.merge_worktree_back(str(wt), branch_prefix="claude/")

    assert result.status == "merged", result.message
    log = run_git(["log", "--oneline", "master"], repo).stdout
    assert "add feature" in log
    assert (repo / "feature.txt").exists()


def test_uncommitted_changes_are_committed_before_merge(repo, tmp_path):
    wt = add_session_worktree(repo, tmp_path / "wt-dirty", "claude/test-dirty")

    (wt / "loose.txt").write_text("uncommitted work\n", encoding="utf-8")
    # Deliberately left uncommitted -- merge_worktree_back must commit it
    # itself before attempting the merge.

    result = mwb.merge_worktree_back(str(wt), branch_prefix="claude/")

    assert result.status == "merged", result.message
    assert (repo / "loose.txt").exists()


def test_merge_when_main_repo_checked_out_elsewhere(repo, tmp_path):
    # Simulates another session running directly in the main working tree,
    # checked out on its own branch, while a *different* session's worktree
    # gets merged back. This exercises the temporary sparse-checkout
    # worktree path (the direct-merge path only fires when HEAD == target).
    run_git(["checkout", "-b", "claude/someone-elses-session"], repo)

    wt = add_session_worktree(repo, tmp_path / "wt-elsewhere", "claude/test-elsewhere")
    (wt / "feature.txt").write_text("feature work\n", encoding="utf-8")
    run_git(["add", "-A"], wt)
    run_git(["commit", "-m", "add feature via sparse worktree path"], wt)

    result = mwb.merge_worktree_back(str(wt), branch_prefix="claude/")

    assert result.status == "merged", result.message
    # The main repo's own checkout must be left completely undisturbed.
    assert run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip() == "claude/someone-elses-session"
    log = run_git(["log", "--oneline", "master"], repo).stdout
    assert "add feature via sparse worktree path" in log


# --- (b) conflict aborts and leaves the target branch intact ---------------


def test_conflict_aborts_and_leaves_target_intact(repo, tmp_path):
    wt = add_session_worktree(repo, tmp_path / "wt-conflict", "claude/test-conflict")

    # Conflicting change on the session branch...
    (wt / "shared.txt").write_text("from session branch\n", encoding="utf-8")
    run_git(["add", "-A"], wt)
    run_git(["commit", "-m", "session branch change"], wt)

    # ...and a conflicting change on the target branch.
    (repo / "shared.txt").write_text("from target branch\n", encoding="utf-8")
    run_git(["add", "-A"], repo)
    run_git(["commit", "-m", "target branch change"], repo)

    target_head_before = run_git(["rev-parse", "master"], repo).stdout.strip()

    result = mwb.merge_worktree_back(str(wt), branch_prefix="claude/")

    assert result.status == "conflict", result.message
    target_head_after = run_git(["rev-parse", "master"], repo).stdout.strip()
    assert target_head_after == target_head_before, "target branch must not move on conflict"
    assert not (repo / ".git" / "MERGE_HEAD").exists(), "merge must be aborted, not left half-done"
    assert run_git(["status", "--porcelain"], repo).stdout.strip() == "", "target working tree must be clean"
    # the target branch's own file content is untouched
    assert (repo / "shared.txt").read_text(encoding="utf-8") == "from target branch\n"


# --- (c) an orphaned lock is removed and the run proceeds -------------------


def test_orphaned_lock_is_removed_and_merge_proceeds(repo, tmp_path):
    wt = add_session_worktree(repo, tmp_path / "wt-lock", "claude/test-lock")

    (wt / "feature.txt").write_text("feature work\n", encoding="utf-8")
    run_git(["add", "-A"], wt)
    run_git(["commit", "-m", "add feature"], wt)

    lock_path = repo / ".git" / "merge_back.lock"
    lock_path.write_text("pid=999999 stale lock from a dead process", encoding="utf-8")
    stale_time = time.time() - 3600  # 1h old, past the 30-minute staleness threshold
    os.utime(lock_path, (stale_time, stale_time))

    result = mwb.merge_worktree_back(str(wt), branch_prefix="claude/")

    assert result.status == "merged", result.message
    assert not lock_path.exists(), "lock must be released after a successful run"
    log = run_git(["log", "--oneline", "master"], repo).stdout
    assert "add feature" in log


def test_acquire_lock_removes_stale_lock_directly(tmp_path):
    """Unit-level check of the lock helper itself, independent of git."""
    lock = tmp_path / "merge_back.lock"
    lock.write_text("pid=999999 stale", encoding="utf-8")
    stale_time = time.time() - 3600
    os.utime(lock, (stale_time, stale_time))

    got = mwb.acquire_lock(str(lock), stale_after=1800, attempts=5, wait=0.01)

    assert got is True
    assert lock.read_text(encoding="utf-8").startswith(f"pid={os.getpid()}")


def test_acquire_lock_times_out_on_a_live_lock(tmp_path):
    lock = tmp_path / "merge_back.lock"
    lock.write_text("held by a live process", encoding="utf-8")
    # Fresh lock (not stale) + few short attempts -> must time out, not remove it.
    got = mwb.acquire_lock(str(lock), stale_after=1800, attempts=2, wait=0.01)
    assert got is False
    assert lock.exists()


# --- extra coverage: no-op paths --------------------------------------------


def test_already_merged_branch_is_a_no_op(repo, tmp_path):
    wt = add_session_worktree(repo, tmp_path / "wt-noop", "claude/test-noop")
    # No new commits on the session branch: it's identical to master already.
    result = mwb.merge_worktree_back(str(wt), branch_prefix="claude/")
    assert result.status == "already-merged"


def test_non_session_branch_is_ignored(repo, tmp_path):
    other = tmp_path / "wt-other"
    run_git(["worktree", "add", "-b", "not-a-session-branch", str(other), "master"], repo)
    result = mwb.merge_worktree_back(str(other), branch_prefix="claude/")
    assert result.status == "not-a-session-branch"


def test_detect_target_branch_falls_back_to_local_master(repo):
    assert mwb.detect_target_branch(str(repo)) == "master"
