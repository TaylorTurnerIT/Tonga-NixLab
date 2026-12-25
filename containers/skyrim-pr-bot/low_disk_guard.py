#!/usr/bin/env python3
"""Disk-space guard and safe stale-artifact pruner for skyrim-pr-bot."""

from __future__ import annotations

import argparse
import errno
import fcntl
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Iterable, Optional

DEFAULT_STATE_ROOT = "/var/lib/skyrim-pr-bot"
DEFAULT_RESERVE_GIB = 150.0
DEFAULT_WORKTREE_MAX_AGE_HOURS = 24.0
DEFAULT_MERGE_SCRATCH_MAX_AGE_HOURS = 1.0
DEFAULT_GH_READS_MAX_AGE_DAYS = 7.0
DEFAULT_LOG_MAX_MB = 50.0
GIT_TIMEOUT_SECONDS = 60

MERGE_SCRATCH_RE = re.compile(r"^(?:pr|fix)(\d+)$")
HEX_WORKTREE_RE = re.compile(r"^pr(\d+)-([0-9a-f]{12})$", re.IGNORECASE)
GIB = 1024 ** 3
MIB = 1024 ** 2


def _warn(message: str) -> None:
    print(f"low_disk_guard: warning: {message}", file=sys.stderr)


def _error(message: str) -> None:
    print(f"low_disk_guard: error: {message}", file=sys.stderr)


def _try_flock(path: Path, create: bool) -> Optional[int]:
    """Attempt a non-blocking exclusive flock; return fd or None if busy."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_RDONLY | nofollow
    if create:
        flags = os.O_RDWR | os.O_CREAT | nofollow
    try:
        fd = os.open(str(path), flags, 0o600)
    except FileNotFoundError:
        return None if create else -1
    except OSError as exc:
        _warn(f"cannot open lock file {path}: {exc}")
        return None

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EAGAIN, errno.EACCES):
            return None
        _warn(f"cannot lock {path}: {exc}")
        return None
    return fd


def _close_fd(fd: Optional[int]) -> None:
    if fd is not None and fd >= 0:
        try:
            os.close(fd)
        except OSError:
            pass


def prune_gh_reads(gh_reads_dir: Path, max_age_days: float, now: float, dry_run: bool) -> int:
    """Remove regular files older than max_age_days under gh-reads/."""
    if not gh_reads_dir.is_dir() or gh_reads_dir.is_symlink():
        return 0

    cutoff = now - max_age_days * 86400.0
    removed = 0
    for root, dirs, files in os.walk(gh_reads_dir, followlinks=False):
        root_path = Path(root)
        # Never recurse into symlinked directories.
        dirs[:] = [d for d in dirs if not (root_path / d).is_symlink()]
        for name in files:
            path = root_path / name
            try:
                st = os.lstat(path)
            except OSError as exc:
                _warn(f"cannot stat {path}: {exc}")
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_mtime < cutoff:
                if dry_run:
                    print(f"low_disk_guard: would remove stale gh-reads file {path}", file=sys.stderr)
                else:
                    try:
                        path.unlink()
                    except OSError as exc:
                        _warn(f"cannot remove {path}: {exc}")
                        continue
                removed += 1
    return removed


def rotate_service_log(log_path: Path, max_mb: float, dry_run: bool) -> bool:
    """Copy-and-truncate service.log to service.log.1 when over max_mb MiB.

    pr_bot_service.py opens service.log in append mode (O_APPEND) and dup2s it
    onto stdout/stderr before invoking low_disk_hook. Copying to a sibling temp
    file, atomically replacing service.log.1, and truncating service.log in
    place keeps the active inode attached to service.log.
    """
    try:
        st = os.lstat(log_path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _warn(f"cannot stat {log_path}: {exc}")
        return False

    if not stat.S_ISREG(st.st_mode):
        return False

    max_bytes = int(max_mb * MIB)
    if st.st_size <= max_bytes:
        return False

    rotated = log_path.with_name(f"{log_path.name}.1")
    if dry_run:
        print(
            f"low_disk_guard: would rotate {log_path} ({st.st_size} bytes) to {rotated}",
            file=sys.stderr,
        )
        return True

    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{log_path.name}.",
            suffix=".tmp",
            dir=log_path.parent,
            delete=False,
        ) as dst:
            tmp_path = Path(dst.name)
            os.chmod(tmp_path, 0o600)
            with log_path.open("rb") as src:
                shutil.copyfileobj(src, dst)
        os.replace(tmp_path, rotated)
        tmp_path = None
        os.truncate(log_path, 0)
    except OSError as exc:
        _warn(f"cannot rotate {log_path} to {rotated}: {exc}")
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False
    return True


def _has_unanswered_prompt(session_dir: Path, candidate_name: str) -> bool:
    """Return True if candidate has a .prompt.txt without a matching .answer.json."""
    try:
        with os.scandir(session_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.startswith(candidate_name) or not name.endswith(".prompt.txt"):
                    continue
                if len(name) > len(candidate_name) and name[len(candidate_name)] not in (".", "-", "_"):
                    continue
                answer_name = name[: -len(".prompt.txt")] + ".answer.json"
                if not (session_dir / answer_name).is_file():
                    return True
    except OSError as exc:
        _warn(f"cannot scan {session_dir} for unanswered prompts: {exc}")
        # Fail safe: assume prompt could be active.
        return True
    return False


def _inspect_local_dir(candidate: Path) -> Optional[list[Path]]:
    """Inspect <candidate>/.local before deletion.

    Returns symlinks to unlink first, or None if unexpected non-symlink entries
    (other than 'tasks') are present and the worktree must be kept.
    """
    local_path = candidate / ".local"
    try:
        st = os.lstat(local_path)
    except FileNotFoundError:
        return []
    except OSError as exc:
        _warn(f"cannot stat {local_path}: {exc}")
        return None

    if stat.S_ISLNK(st.st_mode):
        return [local_path]

    if not stat.S_ISDIR(st.st_mode):
        _warn(f"refusing to remove {candidate}: .local is neither directory nor symlink")
        return None

    symlinks_to_unlink: list[Path] = []
    try:
        with os.scandir(local_path) as entries:
            for entry in entries:
                entry_path = local_path / entry.name
                if entry.is_symlink():
                    symlinks_to_unlink.append(entry_path)
                elif entry.name == "tasks":
                    continue
                else:
                    _warn(
                        f"refusing to remove {candidate}: unexpected entry in .local: {entry.name}"
                    )
                    return None
    except OSError as exc:
        _warn(f"cannot inspect {local_path}: {exc}")
        return None

    return symlinks_to_unlink


def _latest_mtime(candidate: Path, fallback: float) -> float:
    """Return the newest mtime across non-symlink entries in candidate."""
    newest = fallback
    for root, dirs, files in os.walk(candidate, followlinks=False):
        root_path = Path(root)
        # Never recurse into symlinked directories or .local shared links.
        dirs[:] = [
            d
            for d in dirs
            if d != ".local" and not (root_path / d).is_symlink()
        ]
        for name in (*dirs, *files):
            entry_path = root_path / name
            try:
                st = os.lstat(entry_path)
            except OSError:
                continue
            if not stat.S_ISLNK(st.st_mode) and st.st_mtime > newest:
                newest = st.st_mtime
    return newest


def _has_uncommitted_changes(candidate: Path) -> bool:
    """Return True if candidate has uncommitted git edits (fails safe on error)."""
    try:
        result = subprocess.run(
            ["git", "-C", str(candidate), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _warn(f"cannot check git status for {candidate}: {exc}")
        return True
    if result.returncode != 0:
        _warn(f"git status failed for {candidate}: {result.stderr.strip()}")
        return True
    return bool(result.stdout.strip())


def _remove_worktree(checkout: Path, candidate: Path, dry_run: bool) -> bool:
    """Safely remove a single stale worktree candidate."""
    symlinks = _inspect_local_dir(candidate)
    if symlinks is None:
        return False

    if dry_run:
        print(f"low_disk_guard: would remove stale worktree {candidate}", file=sys.stderr)
        return True

    for link_path in symlinks:
        try:
            link_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            _warn(f"cannot unlink {link_path}: {exc}")
            return False

    if (checkout / ".git").exists():
        try:
            result = subprocess.run(
                ["git", "-C", str(checkout), "worktree", "remove", "--force", str(candidate)],
                capture_output=True,
                text=True,
                check=False,
                timeout=GIT_TIMEOUT_SECONDS,
            )
            if result.returncode != 0 and candidate.exists():
                stderr = result.stderr.strip()
                if stderr:
                    _warn(f"git worktree remove failed for {candidate}: {stderr}")
        except (OSError, subprocess.SubprocessError) as exc:
            _warn(f"git worktree remove failed for {candidate}: {exc}")

    if candidate.is_symlink():
        try:
            candidate.unlink()
        except OSError as exc:
            _warn(f"cannot unlink {candidate}: {exc}")
            return False
    elif candidate.exists():
        shutil.rmtree(candidate, ignore_errors=True)
        if candidate.exists():
            _warn(f"failed to fully remove {candidate}")
            return False

    return True


def _prune_category(
    checkout: Path,
    locks_dir: Path,
    category_dir: Path,
    pattern: re.Pattern[str],
    max_age_seconds: float,
    now: float,
    check_prompts: bool,
    skip_dirty: bool,
    dry_run: bool,
) -> int:
    if not category_dir.is_dir() or category_dir.is_symlink():
        return 0

    cutoff = now - max_age_seconds
    removed = 0
    try:
        entries = list(os.scandir(category_dir))
    except OSError as exc:
        _warn(f"cannot scan {category_dir}: {exc}")
        return 0

    for entry in entries:
        match = pattern.match(entry.name)
        if not match:
            continue
        candidate = category_dir / entry.name
        try:
            st = os.lstat(candidate)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if _latest_mtime(candidate, st.st_mtime) >= cutoff:
            continue

        pr_num = match.group(1)
        pr_lock_path = locks_dir / f"pr{pr_num}.lock"
        pr_fd: Optional[int] = None
        if pr_lock_path.is_symlink():
            _warn(f"refusing to remove {candidate}: {pr_lock_path} is a symlink")
            continue
        if pr_lock_path.exists():
            pr_fd = _try_flock(pr_lock_path, create=False)
            if pr_fd is None:
                continue

        try:
            if check_prompts and _has_unanswered_prompt(category_dir, entry.name):
                continue
            if skip_dirty and _has_uncommitted_changes(candidate):
                continue
            if _remove_worktree(checkout, candidate, dry_run=dry_run):
                removed += 1
        finally:
            _close_fd(pr_fd)

    return removed


def prune_stale_worktrees(
    state_root: Path,
    worktree_max_age_hours: float,
    merge_scratch_max_age_hours: float,
    now: float,
    dry_run: bool,
) -> int:
    """Prune stale merge-scratch, session, and fix worktrees when locks allow."""
    checkout = state_root / "checkout"
    bot_dir = checkout / ".local" / "pr-bot"
    if not bot_dir.is_dir() or bot_dir.is_symlink():
        return 0

    poll_lock_path = bot_dir / "poll.lock"
    poll_fd: Optional[int] = None
    if poll_lock_path.is_symlink():
        _warn(f"refusing to prune worktrees: {poll_lock_path} is a symlink")
        return 0
    if poll_lock_path.exists():
        poll_fd = _try_flock(poll_lock_path, create=False)
        if poll_fd is None:
            return 0
    elif not dry_run:
        poll_fd = _try_flock(poll_lock_path, create=True)
        if poll_fd is None:
            return 0

    locks_dir = bot_dir / "locks"
    removed = 0
    try:
        removed += _prune_category(
            checkout=checkout,
            locks_dir=locks_dir,
            category_dir=bot_dir / "merge-scratch",
            pattern=MERGE_SCRATCH_RE,
            max_age_seconds=merge_scratch_max_age_hours * 3600.0,
            now=now,
            check_prompts=False,
            skip_dirty=False,
            dry_run=dry_run,
        )
        removed += _prune_category(
            checkout=checkout,
            locks_dir=locks_dir,
            category_dir=bot_dir / "session",
            pattern=HEX_WORKTREE_RE,
            max_age_seconds=worktree_max_age_hours * 3600.0,
            now=now,
            check_prompts=True,
            skip_dirty=False,
            dry_run=dry_run,
        )
        removed += _prune_category(
            checkout=checkout,
            locks_dir=locks_dir,
            category_dir=bot_dir / "fix",
            pattern=HEX_WORKTREE_RE,
            max_age_seconds=worktree_max_age_hours * 3600.0,
            now=now,
            check_prompts=False,
            skip_dirty=True,
            dry_run=dry_run,
        )

        if not dry_run and (checkout / ".git").exists():
            try:
                result = subprocess.run(
                    ["git", "-C", str(checkout), "worktree", "prune"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=GIT_TIMEOUT_SECONDS,
                )
                if result.returncode != 0 and result.stderr.strip():
                    _warn(f"git worktree prune failed: {result.stderr.strip()}")
            except (OSError, subprocess.SubprocessError) as exc:
                _warn(f"git worktree prune failed: {exc}")
    finally:
        _close_fd(poll_fd)

    return removed


def check_disk_space(check_paths: Iterable[Path], reserve_gib: float) -> bool:
    """Return True only when every unique filesystem meets reserve_gib."""
    seen_devs: set[int] = set()
    ok = True
    for path in check_paths:
        try:
            st = os.stat(path)
        except OSError as exc:
            _error(f"cannot stat check path {path}: {exc}")
            ok = False
            continue
        if st.st_dev in seen_devs:
            continue
        seen_devs.add(st.st_dev)
        try:
            usage = shutil.disk_usage(path)
        except OSError as exc:
            _error(f"cannot read disk usage for {path}: {exc}")
            ok = False
            continue
        free_gib = usage.free / GIB
        if free_gib < reserve_gib:
            _error(
                f"insufficient free space on {path}: "
                f"{free_gib:.2f} GiB free < {reserve_gib:.2f} GiB reserve"
            )
            ok = False
    return ok


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Prune stale PR bot artifacts and verify free disk space."
    )
    parser.add_argument(
        "state_root",
        nargs="?",
        default=DEFAULT_STATE_ROOT,
        help=f"PR bot state root directory (default: {DEFAULT_STATE_ROOT})",
    )
    parser.add_argument(
        "reserve_gib",
        nargs="?",
        type=float,
        default=DEFAULT_RESERVE_GIB,
        help=f"Minimum required free space in GiB (default: {DEFAULT_RESERVE_GIB:g})",
    )
    parser.add_argument(
        "--check-path",
        action="append",
        dest="check_paths",
        default=None,
        help="Path to check for free space (repeatable; default: state_root and /)",
    )
    parser.add_argument(
        "--worktree-max-age-hours",
        type=float,
        default=DEFAULT_WORKTREE_MAX_AGE_HOURS,
        help=f"Age threshold for stale session/fix worktrees (default: {DEFAULT_WORKTREE_MAX_AGE_HOURS:g})",
    )
    parser.add_argument(
        "--merge-scratch-max-age-hours",
        type=float,
        default=DEFAULT_MERGE_SCRATCH_MAX_AGE_HOURS,
        help=(
            "Age threshold for stale merge-scratch worktrees "
            f"(default: {DEFAULT_MERGE_SCRATCH_MAX_AGE_HOURS:g})"
        ),
    )
    parser.add_argument(
        "--gh-reads-max-age-days",
        type=float,
        default=DEFAULT_GH_READS_MAX_AGE_DAYS,
        help=f"Age threshold for gh-reads files (default: {DEFAULT_GH_READS_MAX_AGE_DAYS:g})",
    )
    parser.add_argument(
        "--log-max-mb",
        type=float,
        default=DEFAULT_LOG_MAX_MB,
        help=f"Rotate service.log above this size in MiB (default: {DEFAULT_LOG_MAX_MB:g})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report planned removals and rotations without modifying files",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not math.isfinite(args.reserve_gib) or args.reserve_gib < 0:
        _error("reserve_gib must be a finite non-negative number")
        return 1
    if not math.isfinite(args.log_max_mb) or args.log_max_mb <= 0:
        _error("--log-max-mb must be a finite positive number")
        return 1
    for flag_name, value in (
        ("--worktree-max-age-hours", args.worktree_max_age_hours),
        ("--merge-scratch-max-age-hours", args.merge_scratch_max_age_hours),
        ("--gh-reads-max-age-days", args.gh_reads_max_age_days),
    ):
        if not math.isfinite(value) or value < 0:
            _error(f"{flag_name} must be a finite non-negative number")
            return 1

    state_root = Path(args.state_root)
    bot_dir = state_root / "checkout" / ".local" / "pr-bot"
    now = time.time()

    prune_gh_reads(bot_dir / "gh-reads", args.gh_reads_max_age_days, now, args.dry_run)
    rotate_service_log(bot_dir / "service.log", args.log_max_mb, args.dry_run)
    prune_stale_worktrees(
        state_root=state_root,
        worktree_max_age_hours=args.worktree_max_age_hours,
        merge_scratch_max_age_hours=args.merge_scratch_max_age_hours,
        now=now,
        dry_run=args.dry_run,
    )

    check_paths = (
        [Path(p) for p in args.check_paths]
        if args.check_paths
        else [state_root, Path("/")]
    )
    return 0 if check_disk_space(check_paths, args.reserve_gib) else 1


if __name__ == "__main__":
    raise SystemExit(main())
