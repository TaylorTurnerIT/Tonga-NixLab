"""Offline unit and static contract tests for skyrim-pr-bot container staging."""

from __future__ import annotations

from collections import namedtuple
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTAINER_DIR = REPO_ROOT / "containers" / "skyrim-pr-bot"
CONTAINERFILE = CONTAINER_DIR / "Containerfile"
ENTRYPOINT = CONTAINER_DIR / "entrypoint.sh"
LOW_DISK_GUARD = CONTAINER_DIR / "low_disk_guard.py"
QUADLET = CONTAINER_DIR / "skyrim-pr-bot.container"
NIX_MODULE = REPO_ROOT / "containers" / "skyrim-pr-bot.nix"
CONTAINERS_DEFAULT = REPO_ROOT / "containers" / "default.nix"
RUNBOOK = REPO_ROOT / "docs" / "SKYRIM_PR_BOT.md"

FakeUsage = namedtuple("FakeUsage", ["total", "used", "free"])
GIB = 1024 ** 3
MIB = 1024 ** 2


def _load_low_disk_guard():
    spec = importlib.util.spec_from_file_location("low_disk_guard", LOW_DISK_GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["low_disk_guard"] = module
    spec.loader.exec_module(module)
    return module


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _hold_flock(lock_path: Path) -> subprocess.Popen[str]:
    """Spawn a child process holding LOCK_EX on lock_path until stdin closes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    code = (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "sys.stdout.write('LOCKED\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n"
        "os.close(fd)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    if line != "LOCKED":
        proc.kill()
        stderr = proc.stderr.read() if proc.stderr else ""
        raise RuntimeError(f"failed to acquire flock in child: {line!r} {stderr}")
    return proc


def _release_flock(proc: subprocess.Popen[str]) -> None:
    if proc.stdin and not proc.stdin.closed:
        proc.stdin.close()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    for pipe in (proc.stdout, proc.stderr):
        if pipe and not pipe.closed:
            pipe.close()


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    (repo_dir / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "initial"], check=True, capture_output=True)


def _add_worktree(repo_dir: Path, wt_path: Path, branch: str) -> None:
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "worktree", "add", "-b", branch, str(wt_path), "HEAD"],
        check=True,
        capture_output=True,
    )


def _set_mtime(path: Path, mtime: float) -> None:
    os.utime(path, (mtime, mtime), follow_symlinks=False)


class EntrypointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_root = self.root / "state"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(parents=True)
        self.gh_log = self.root / "gh.json"
        self.py_log = self.root / "py.json"
        self.secret = "ghp_TEST_SECRET_VALUE_987654321"

        _write_executable(
            self.bin_dir / "gh",
            f"""#!{sys.executable}
import json, os, pathlib, sys
stdin_data = sys.stdin.read()
cfg_dir = pathlib.Path(os.environ["GH_CONFIG_DIR"])
hosts = cfg_dir / "hosts.yml"
if os.environ.get("STUB_GH_FAIL") == "1":
    sys.exit(2)
hosts.write_text("github.com:\\n  oauth_token: stub\\n", encoding="utf-8")
hosts.chmod(0o644)
pathlib.Path(os.environ["GH_LOG"]).write_text(json.dumps({{
    "args": sys.argv[1:],
    "stdin_len": len(stdin_data),
    "stdin_matches": stdin_data.strip() == os.environ.get("EXPECTED_SECRET", ""),
    "gh_token": os.environ.get("GH_TOKEN"),
    "github_token": os.environ.get("GITHUB_TOKEN"),
    "home": os.environ.get("HOME"),
    "gh_config_dir": os.environ.get("GH_CONFIG_DIR"),
}}), encoding="utf-8")
sys.stdout.write("logged in ok\\n")
""",
        )

        _write_executable(
            self.bin_dir / "python3.13",
            f"""#!{sys.executable}
import json, os, pathlib, sys
pathlib.Path(os.environ["PY_LOG"]).write_text(json.dumps({{
    "args": sys.argv[1:],
    "gh_token": os.environ.get("GH_TOKEN"),
    "github_token": os.environ.get("GITHUB_TOKEN"),
    "home": os.environ.get("HOME"),
    "gh_config_dir": os.environ.get("GH_CONFIG_DIR"),
}}), encoding="utf-8")
""",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_env(self, token_file: Path | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["SKYRIM_PR_BOT_STATE_ROOT"] = str(self.state_root)
        env["SKYRIM_PR_BOT_CONFIG"] = str(self.state_root / "config" / "service.toml")
        env["SKYRIM_PR_BOT_GH_TOKEN_FILE"] = str(token_file or (self.root / "missing-token"))
        env["GH_LOG"] = str(self.gh_log)
        env["PY_LOG"] = str(self.py_log)
        env["EXPECTED_SECRET"] = self.secret
        env["GH_TOKEN"] = "ambient-gh-token"
        env["GITHUB_TOKEN"] = "ambient-github-token"
        env.pop("HOME", None)
        env.pop("GH_CONFIG_DIR", None)
        return env

    def _stage_config_and_scripts(self, include_bot_source: bool, include_checkout: bool) -> None:
        cfg = self.state_root / "config" / "service.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("# test config\n", encoding="utf-8")
        if include_bot_source:
            s = self.state_root / "bot-source" / "tools" / "pr_bot_service.py"
            s.parent.mkdir(parents=True, exist_ok=True)
            s.write_text("# bot-source\n", encoding="utf-8")
        if include_checkout:
            s = self.state_root / "checkout" / "tools" / "pr_bot_service.py"
            s.parent.mkdir(parents=True, exist_ok=True)
            s.write_text("# checkout\n", encoding="utf-8")

    def test_seeds_gh_auth_sets_0700_and_unsets_tokens(self) -> None:
        token_file = self.root / "gh-token"
        token_file.write_text(self.secret + "\n", encoding="utf-8")
        token_file.chmod(0o600)
        self._stage_config_and_scripts(include_bot_source=True, include_checkout=True)

        proc = subprocess.run(
            ["bash", str(ENTRYPOINT)],
            env=self._base_env(token_file),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(self.secret, proc.stdout)
        self.assertNotIn(self.secret, proc.stderr)
        self.assertEqual(proc.stdout, "")

        home_dir = self.state_root / "home"
        gh_cfg_dir = self.state_root / "gh-config"
        self.assertEqual(stat.S_IMODE(home_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(gh_cfg_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((gh_cfg_dir / "hosts.yml").stat().st_mode), 0o600)

        gh_data = json.loads(self.gh_log.read_text(encoding="utf-8"))
        self.assertEqual(gh_data["args"], ["auth", "login", "--hostname", "github.com", "--with-token"])
        self.assertTrue(gh_data["stdin_matches"])
        self.assertIsNone(gh_data["gh_token"])
        self.assertIsNone(gh_data["github_token"])
        self.assertEqual(gh_data["home"], str(home_dir))
        self.assertEqual(gh_data["gh_config_dir"], str(gh_cfg_dir))

        py_data = json.loads(self.py_log.read_text(encoding="utf-8"))
        self.assertEqual(
            py_data["args"],
            [
                "-u",
                str(self.state_root / "bot-source" / "tools" / "pr_bot_service.py"),
                "--config",
                str(self.state_root / "config" / "service.toml"),
                "run",
            ],
        )
        self.assertIsNone(py_data["gh_token"])
        self.assertIsNone(py_data["github_token"])

    def test_falls_back_to_checkout_service_script(self) -> None:
        self._stage_config_and_scripts(include_bot_source=False, include_checkout=True)
        proc = subprocess.run(
            ["bash", str(ENTRYPOINT)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        py_data = json.loads(self.py_log.read_text(encoding="utf-8"))
        self.assertEqual(
            py_data["args"][1],
            str(self.state_root / "checkout" / "tools" / "pr_bot_service.py"),
        )

    def test_service_script_override_env(self) -> None:
        self._stage_config_and_scripts(include_bot_source=True, include_checkout=True)
        custom = self.root / "custom_service.py"
        custom.write_text("# custom\n", encoding="utf-8")
        env = self._base_env()
        env["SKYRIM_PR_BOT_SERVICE_SCRIPT"] = str(custom)

        proc = subprocess.run(["bash", str(ENTRYPOINT)], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        py_data = json.loads(self.py_log.read_text(encoding="utf-8"))
        self.assertEqual(py_data["args"][1], str(custom))

    def test_fails_closed_on_empty_or_directory_token_file(self) -> None:
        token_file = self.root / "empty-token"
        token_file.write_text("", encoding="utf-8")
        token_file.chmod(0o600)
        proc = subprocess.run(
            ["bash", str(ENTRYPOINT)],
            env=self._base_env(token_file),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unreadable, or empty", proc.stderr)
        self.assertFalse(self.gh_log.exists())

        token_dir = self.root / "token-dir"
        token_dir.mkdir()
        proc_dir = subprocess.run(
            ["bash", str(ENTRYPOINT)],
            env=self._base_env(token_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_dir.returncode, 0)
        self.assertIn("non-regular", proc_dir.stderr)
        self.assertFalse(self.gh_log.exists())

    def test_fails_closed_when_gh_login_fails(self) -> None:
        token_file = self.root / "gh-token"
        token_file.write_text(self.secret + "\n", encoding="utf-8")
        token_file.chmod(0o600)
        env = self._base_env(token_file)
        env["STUB_GH_FAIL"] = "1"

        proc = subprocess.run(["bash", str(ENTRYPOINT)], env=env, capture_output=True, text=True, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("gh auth login failed", proc.stderr)
        self.assertNotIn(self.secret, proc.stdout)
        self.assertNotIn(self.secret, proc.stderr)
        self.assertFalse(self.py_log.exists())

    def test_fails_closed_when_config_or_script_missing(self) -> None:
        proc = subprocess.run(
            ["bash", str(ENTRYPOINT)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("pr_bot_service.py not found", proc.stderr)

        # Script present, config missing.
        s = self.state_root / "checkout" / "tools" / "pr_bot_service.py"
        s.parent.mkdir(parents=True, exist_ok=True)
        s.write_text("# checkout\n", encoding="utf-8")
        proc2 = subprocess.run(
            ["bash", str(ENTRYPOINT)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc2.returncode, 0)
        self.assertIn("config file is missing", proc2.stderr)

    def test_command_override_passthrough_without_token_file(self) -> None:
        env = self._base_env()
        proc = subprocess.run(
            [
                "bash",
                str(ENTRYPOINT),
                sys.executable,
                "-c",
                "import json, os; print(json.dumps({'gh': os.environ.get('GH_TOKEN'), 'github': os.environ.get('GITHUB_TOKEN'), 'home': os.environ.get('HOME')}))",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout.strip())
        self.assertIsNone(payload["gh"])
        self.assertIsNone(payload["github"])
        self.assertEqual(payload["home"], str(self.state_root / "home"))
        self.assertFalse(self.gh_log.exists())


class LowDiskGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ldg = _load_low_disk_guard()
        self.tmp = tempfile.TemporaryDirectory()
        self.state_root = Path(self.tmp.name)
        self.checkout = self.state_root / "checkout"
        self.bot_dir = self.checkout / ".local" / "pr-bot"
        self.bot_dir.mkdir(parents=True)
        _init_git_repo(self.checkout)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_gh_reads_pruning_keeps_recent_and_symlinks(self) -> None:
        gh_reads = self.bot_dir / "gh-reads"
        gh_reads.mkdir()
        now = time.time()
        old_file = gh_reads / "old.json"
        new_file = gh_reads / "new.json"
        target = self.root_file("outside.json")
        link = gh_reads / "old-link.json"
        old_file.write_text("old", encoding="utf-8")
        new_file.write_text("new", encoding="utf-8")
        link.symlink_to(target)
        _set_mtime(old_file, now - 8 * 86400)
        _set_mtime(new_file, now - 6 * 86400)
        _set_mtime(link, now - 10 * 86400)

        removed = self.ldg.prune_gh_reads(gh_reads, 7.0, now, dry_run=False)
        self.assertEqual(removed, 1)
        self.assertFalse(old_file.exists())
        self.assertTrue(new_file.exists())
        self.assertTrue(link.is_symlink())
        self.assertTrue(target.exists())

    def root_file(self, name: str) -> Path:
        p = self.state_root / name
        p.write_text("keep", encoding="utf-8")
        return p

    def test_service_log_rotation(self) -> None:
        log = self.bot_dir / "service.log"
        prev = self.bot_dir / "service.log.1"
        prev.write_text("previous", encoding="utf-8")

        # Under threshold: kept.
        log.write_bytes(b"a" * 1024)
        self.assertFalse(self.ldg.rotate_service_log(log, max_mb=1.0, dry_run=False))
        self.assertTrue(log.exists())
        self.assertEqual(prev.read_text(encoding="utf-8"), "previous")

        # Over threshold: copy-and-truncate keeps open O_APPEND descriptor on service.log.
        with log.open("wb") as fh:
            fh.write(b"HEADER")
            fh.truncate(51 * MIB)
        original_ino = log.stat().st_ino
        with log.open("ab", buffering=0) as open_writer:
            self.assertTrue(self.ldg.rotate_service_log(log, max_mb=50.0, dry_run=False))
            self.assertTrue(log.exists())
            self.assertEqual(log.stat().st_ino, original_ino)
            self.assertEqual(log.stat().st_size, 0)
            self.assertEqual(prev.stat().st_size, 51 * MIB)
            self.assertEqual(prev.read_bytes()[:6], b"HEADER")
            open_writer.write(b"after-rotation\n")
        self.assertEqual(log.read_bytes(), b"after-rotation\n")

    def test_rejects_nan_or_infinite_numeric_arguments(self) -> None:
        self.assertEqual(self.ldg.main([str(self.state_root), "nan"]), 1)
        self.assertEqual(self.ldg.main([str(self.state_root), "inf"]), 1)
        self.assertEqual(self.ldg.main([str(self.state_root), "150", "--log-max-mb", "nan"]), 1)
        self.assertEqual(
            self.ldg.main([str(self.state_root), "150", "--worktree-max-age-hours", "inf"]), 1
        )

    def test_disk_space_check_pass_fail_and_secondary_root(self) -> None:
        sec = self.state_root / "secondary"
        sec.mkdir()
        real_stat = os.stat

        def fake_stat(path):
            p = Path(path)
            if p == sec:
                return mock.Mock(st_dev=2222)
            if p == self.state_root:
                return mock.Mock(st_dev=1111)
            return real_stat(path)

        # Both pass.
        with (
            mock.patch.object(os, "stat", side_effect=fake_stat),
            mock.patch.object(
                self.ldg.shutil,
                "disk_usage",
                side_effect=lambda p: FakeUsage(500 * GIB, 300 * GIB, 200 * GIB),
            ),
        ):
            self.assertTrue(self.ldg.check_disk_space([self.state_root, sec], 150.0))

        # Secondary fails even when state_root passes.
        with (
            mock.patch.object(os, "stat", side_effect=fake_stat),
            mock.patch.object(
                self.ldg.shutil,
                "disk_usage",
                side_effect=lambda p: FakeUsage(500 * GIB, 400 * GIB, 100 * GIB)
                if Path(p) == sec
                else FakeUsage(500 * GIB, 200 * GIB, 300 * GIB),
            ),
        ):
            self.assertFalse(self.ldg.check_disk_space([self.state_root, sec], 150.0))

        # Missing path fails closed.
        missing = self.state_root / "does-not-exist"
        with mock.patch.object(
            self.ldg.shutil,
            "disk_usage",
            return_value=FakeUsage(500 * GIB, 100 * GIB, 400 * GIB),
        ):
            self.assertFalse(self.ldg.check_disk_space([missing], 150.0))

    def test_worktree_pruning_and_safety_invariants(self) -> None:
        now = time.time()
        old_ms = now - 2 * 3600
        fresh_ms = now - 10 * 60
        old_wt = now - 30 * 3600
        fresh_wt = now - 2 * 3600

        # Shared checkout .local target that must NEVER be deleted.
        shared_sources = self.checkout / ".local" / "sources"
        shared_sources.mkdir(parents=True, exist_ok=True)
        shared_file = shared_sources / "keep.txt"
        shared_file.write_text("precious", encoding="utf-8")

        # Protected directories/files that must NEVER be touched.
        for protected in ("tree", "tree-1", "tree-maint", "state", "locks", "verifier-work"):
            d = self.bot_dir / protected
            d.mkdir(parents=True, exist_ok=True)
            (d / "sentinel").write_text("keep", encoding="utf-8")
        (self.bot_dir / "bot-status.json").write_text("{}", encoding="utf-8")
        (self.bot_dir / "approved-revision").write_text("abc", encoding="utf-8")

        # Stale candidates that SHOULD be pruned.
        ms_stale = self.bot_dir / "merge-scratch" / "pr10"
        _add_worktree(self.checkout, ms_stale, "ms-pr10")
        (ms_stale / ".local" / "tasks").mkdir(parents=True)
        (ms_stale / ".local" / "sources").symlink_to(shared_sources)
        _set_mtime(ms_stale / "README.md", old_ms)
        _set_mtime(ms_stale / ".git", old_ms)
        _set_mtime(ms_stale, old_ms)

        ms_fix_stale = self.bot_dir / "merge-scratch" / "fix13"
        _add_worktree(self.checkout, ms_fix_stale, "ms-fix13")
        _set_mtime(ms_fix_stale / "README.md", old_ms)
        _set_mtime(ms_fix_stale / ".git", old_ms)
        _set_mtime(ms_fix_stale, old_ms)

        sess_answered = self.bot_dir / "session" / "pr11-0123456789ab"
        _add_worktree(self.checkout, sess_answered, "sess-pr11")
        _set_mtime(sess_answered / "README.md", old_wt)
        _set_mtime(sess_answered / ".git", old_wt)
        _set_mtime(sess_answered, old_wt)
        (self.bot_dir / "session" / "pr11-0123456789ab-r1.prompt.txt").write_text("q", encoding="utf-8")
        (self.bot_dir / "session" / "pr11-0123456789ab-r1.answer.json").write_text("{}", encoding="utf-8")

        fix_stale = self.bot_dir / "fix" / "pr12-abcdef012345"
        _add_worktree(self.checkout, fix_stale, "fix-pr12")
        _set_mtime(fix_stale / "README.md", old_wt)
        _set_mtime(fix_stale / ".git", old_wt)
        _set_mtime(fix_stale, old_wt)

        # Candidates that MUST be kept.
        ms_fresh = self.bot_dir / "merge-scratch" / "pr20"
        _add_worktree(self.checkout, ms_fresh, "ms-pr20")
        _set_mtime(ms_fresh, fresh_ms)

        sess_fresh = self.bot_dir / "session" / "pr21-111111111111"
        _add_worktree(self.checkout, sess_fresh, "sess-pr21")
        _set_mtime(sess_fresh, fresh_wt)

        sess_unanswered = self.bot_dir / "session" / "pr22-222222222222"
        _add_worktree(self.checkout, sess_unanswered, "sess-pr22")
        _set_mtime(sess_unanswered / "README.md", old_wt)
        _set_mtime(sess_unanswered / ".git", old_wt)
        _set_mtime(sess_unanswered, old_wt)
        (self.bot_dir / "session" / "pr22-222222222222-r1.prompt.txt").write_text("q", encoding="utf-8")

        fix_locked = self.bot_dir / "fix" / "pr23-333333333333"
        _add_worktree(self.checkout, fix_locked, "fix-pr23")
        _set_mtime(fix_locked / "README.md", old_wt)
        _set_mtime(fix_locked / ".git", old_wt)
        _set_mtime(fix_locked, old_wt)

        fix_unexpected_local = self.bot_dir / "fix" / "pr24-444444444444"
        _add_worktree(self.checkout, fix_unexpected_local, "fix-pr24")
        (fix_unexpected_local / ".local").mkdir(parents=True)
        (fix_unexpected_local / ".local" / "sources").symlink_to(shared_sources)
        (fix_unexpected_local / ".local" / "unexpected-dir").mkdir(parents=True)
        _set_mtime(fix_unexpected_local / "README.md", old_wt)
        _set_mtime(fix_unexpected_local / ".git", old_wt)
        _set_mtime(fix_unexpected_local, old_wt)

        fix_symlink_lock = self.bot_dir / "fix" / "pr25-555555555555"
        _add_worktree(self.checkout, fix_symlink_lock, "fix-pr25")
        _set_mtime(fix_symlink_lock / "README.md", old_wt)
        _set_mtime(fix_symlink_lock / ".git", old_wt)
        _set_mtime(fix_symlink_lock, old_wt)
        (self.bot_dir / "locks" / "pr25.lock").symlink_to(shared_file)

        # Old root mtime, but uncommitted edit inside a nested file: MUST be kept.
        fix_dirty = self.bot_dir / "fix" / "pr26-666666666666"
        _add_worktree(self.checkout, fix_dirty, "fix-pr26")
        (fix_dirty / "README.md").write_text("operator edit\n", encoding="utf-8")
        _set_mtime(fix_dirty / "README.md", old_wt)
        _set_mtime(fix_dirty / ".git", old_wt)
        _set_mtime(fix_dirty, old_wt)

        # Old root mtime, but recent nested file mtime: MUST be kept.
        fix_recent_nested = self.bot_dir / "fix" / "pr27-777777777777"
        _add_worktree(self.checkout, fix_recent_nested, "fix-pr27")
        _set_mtime(fix_recent_nested / "README.md", fresh_wt)
        _set_mtime(fix_recent_nested / ".git", old_wt)
        _set_mtime(fix_recent_nested, old_wt)

        # Hold PR 23 lock in a child process.
        pr23_proc = _hold_flock(self.bot_dir / "locks" / "pr23.lock")
        try:
            removed = self.ldg.prune_stale_worktrees(
                state_root=self.state_root,
                worktree_max_age_hours=24.0,
                merge_scratch_max_age_hours=1.0,
                now=now,
                dry_run=False,
            )
        finally:
            _release_flock(pr23_proc)

        self.assertEqual(removed, 4)
        self.assertFalse(ms_stale.exists())
        self.assertFalse(ms_fix_stale.exists())
        self.assertFalse(sess_answered.exists())
        self.assertFalse(fix_stale.exists())

        self.assertTrue(ms_fresh.exists())
        self.assertTrue(sess_fresh.exists())
        self.assertTrue(sess_unanswered.exists())
        self.assertTrue(fix_locked.exists())
        self.assertTrue(fix_unexpected_local.exists())
        self.assertTrue(fix_symlink_lock.exists())
        self.assertTrue(fix_dirty.exists())
        self.assertTrue(fix_recent_nested.exists())
        # Symlink inside refused worktree remains intact.
        self.assertTrue((fix_unexpected_local / ".local" / "sources").is_symlink())
        # Shared checkout target was never touched.
        self.assertTrue(shared_file.exists())
        self.assertEqual(shared_file.read_text(encoding="utf-8"), "precious")

        # Protected directories/files remain intact.
        for protected in ("tree", "tree-1", "tree-maint", "state", "locks", "verifier-work"):
            self.assertTrue((self.bot_dir / protected / "sentinel").exists())
        self.assertTrue((self.bot_dir / "bot-status.json").exists())
        self.assertTrue((self.bot_dir / "approved-revision").exists())

        # Verify git worktree list no longer contains pruned entries.
        wt_list = subprocess.run(
            ["git", "-C", str(self.checkout), "worktree", "list"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertNotIn("pr10", wt_list)
        self.assertNotIn("fix13", wt_list)
        self.assertNotIn("pr11", wt_list)
        self.assertNotIn("pr12", wt_list)
        self.assertIn("pr23", wt_list)
        self.assertIn("pr26", wt_list)
        self.assertIn("pr27", wt_list)

    def test_poll_lock_skips_all_worktree_pruning(self) -> None:
        now = time.time()
        old_ms = now - 5 * 3600
        ms_stale = self.bot_dir / "merge-scratch" / "pr99"
        _add_worktree(self.checkout, ms_stale, "ms-pr99")
        _set_mtime(ms_stale / "README.md", old_ms)
        _set_mtime(ms_stale / ".git", old_ms)
        _set_mtime(ms_stale, old_ms)

        poll_proc = _hold_flock(self.bot_dir / "poll.lock")
        try:
            removed = self.ldg.prune_stale_worktrees(
                state_root=self.state_root,
                worktree_max_age_hours=24.0,
                merge_scratch_max_age_hours=1.0,
                now=now,
                dry_run=False,
            )
        finally:
            _release_flock(poll_proc)

        self.assertEqual(removed, 0)
        self.assertTrue(ms_stale.exists())

    def test_dry_run_makes_no_changes(self) -> None:
        now = time.time()
        old_ms = now - 5 * 3600
        ms_stale = self.bot_dir / "merge-scratch" / "pr55"
        _add_worktree(self.checkout, ms_stale, "ms-pr55")
        _set_mtime(ms_stale / "README.md", old_ms)
        _set_mtime(ms_stale / ".git", old_ms)
        _set_mtime(ms_stale, old_ms)
        log = self.bot_dir / "service.log"
        with log.open("wb") as fh:
            fh.truncate(51 * MIB)
        gh_reads = self.bot_dir / "gh-reads"
        gh_reads.mkdir()
        old_file = gh_reads / "old.json"
        old_file.write_text("old", encoding="utf-8")
        _set_mtime(old_file, now - 10 * 86400)

        import io
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(sys, "stderr", stderr_buf),
            mock.patch.object(
                self.ldg.shutil,
                "disk_usage",
                return_value=FakeUsage(500 * GIB, 100 * GIB, 400 * GIB),
            ),
        ):
            rc = self.ldg.main([str(self.state_root), "150", "--dry-run"])
        self.assertEqual(rc, 0)
        stderr_text = stderr_buf.getvalue()
        self.assertIn("would remove stale gh-reads file", stderr_text)
        self.assertIn("would rotate", stderr_text)
        self.assertIn("would remove stale worktree", stderr_text)
        self.assertTrue(ms_stale.exists())
        self.assertTrue(log.exists())
        self.assertTrue(old_file.exists())


class StaticContractTests(unittest.TestCase):
    def test_containerfile_pins_and_verifies_all_downloads(self) -> None:
        text = CONTAINERFILE.read_text(encoding="utf-8")
        self.assertNotIn(":latest", text)
        self.assertNotRegex(text, re.compile(r"^\s*EXPOSE\b", re.MULTILINE))
        self.assertNotIn("podman.sock", text)
        self.assertNotIn("docker.sock", text)

        # Standard FROM syntax with pinned digest.
        self.assertRegex(
            text,
            re.compile(
                r"^FROM\s+--platform=linux/amd64\s+docker\.io/library/ubuntu:24\.04@sha256:[0-9a-f]{64}$",
                re.MULTILINE,
            ),
        )
        # Archive binary rename for agy.
        self.assertIn('install -m 0755 "${tmp_dir}/antigravity" /usr/local/bin/agy', text)

        # Every RUN block invoking curl to download must verify checksum with sha256sum -c or sha512sum -c.
        curl_blocks = [
            block for block in text.split("\nRUN ")
            if re.search(r"\bcurl\s+-", block)
        ]
        self.assertEqual(len(curl_blocks), 5)
        for block in curl_blocks:
            self.assertRegex(block, r"sha(256|512)sum -c -")

    def test_nixos_module_and_quadlet_contracts(self) -> None:
        nix_text = NIX_MODULE.read_text(encoding="utf-8")
        quadlet_text = QUADLET.read_text(encoding="utf-8")
        default_nix_text = CONTAINERS_DEFAULT.read_text(encoding="utf-8")

        self.assertIn("./skyrim-pr-bot.nix", default_nix_text)
        self.assertIn("lib.mkEnableOption", nix_text)
        self.assertIn("lib.mkIf cfg.enable", nix_text)
        self.assertIn('!(lib.hasSuffix ":latest" cfg.image)', nix_text)

        # No :latest image tags in either file (outside the Nix assertion guard).
        nix_without_assert = re.sub(
            r'assertions\s*=\s*\[.*?\];', "", nix_text, flags=re.DOTALL
        )
        self.assertNotIn(":latest", nix_without_assert)
        self.assertNotIn(":latest", quadlet_text)

        # Zero inbound ports and zero socket mounts.
        for content in (nix_text, quadlet_text):
            self.assertNotIn("podman.sock", content)
            self.assertNotIn("docker.sock", content)
            self.assertNotRegex(content, re.compile(r"^\s*PublishPort\s*=", re.MULTILINE))
            self.assertNotRegex(content, re.compile(r"^\s*ports\s*=", re.MULTILINE))

        # Matching pinned image, resource limits, and restart policy.
        expected_image = "localhost/skyrim-pr-bot:2026.12.25"
        self.assertIn(f'default = "{expected_image}";', nix_text)
        self.assertIn(f"Image={expected_image}", quadlet_text)

        self.assertIn('"--memory=16g"', nix_text)
        self.assertIn('"--cpus=6"', nix_text)
        self.assertIn('"--stop-timeout=30"', nix_text)
        self.assertIn('"--init"', nix_text)
        self.assertIn('"--security-opt=no-new-privileges:true"', nix_text)
        self.assertIn('"--cap-drop=ALL"', nix_text)
        self.assertIn(
            "PodmanArgs=--memory=16g --cpus=6 --stop-timeout=30 --init --security-opt=no-new-privileges:true --cap-drop=ALL",
            quadlet_text,
        )

        # Read-only sub-mounts for inputs and toolchains; Quadlet secret outside state dir.
        self.assertIn('"${cfg.stateDir}/inputs:/var/lib/skyrim-pr-bot/inputs:ro"', nix_text)
        self.assertIn('"${cfg.stateDir}/toolchains:/var/lib/skyrim-pr-bot/toolchains:ro"', nix_text)
        self.assertNotIn("${cfg.stateDir}/secrets", nix_text)
        self.assertIn("Volume=/var/lib/skyrim-pr-bot/inputs:/var/lib/skyrim-pr-bot/inputs:ro", quadlet_text)
        self.assertIn("Volume=/var/lib/skyrim-pr-bot/toolchains:/var/lib/skyrim-pr-bot/toolchains:ro", quadlet_text)
        self.assertIn("Volume=/etc/skyrim-pr-bot/gh-token:/run/secrets/skyrim-pr-bot-gh-token:ro", quadlet_text)
        self.assertNotIn("/var/lib/skyrim-pr-bot/secrets", quadlet_text)

        self.assertIn('SR_REVIEW_BACKEND = "agy";', nix_text)
        self.assertIn("Environment=SR_REVIEW_BACKEND=agy", quadlet_text)

        self.assertIn('Restart = lib.mkForce "always";', nix_text)
        self.assertIn('RestartSec = lib.mkForce "30s";', nix_text)
        self.assertIn("Restart=always", quadlet_text)
        self.assertIn("RestartSec=30", quadlet_text)

    def test_runbook_constraints(self) -> None:
        text = RUNBOOK.read_text(encoding="utf-8")
        self.assertNotIn(":latest", text)
        self.assertNotIn("/Users/", text)
        self.assertIn("bot-status.json", text)
        self.assertIn("unverified", text.lower())
        self.assertIn("localhost/skyrim-pr-bot:2026.12.25", text)
        self.assertIn("/var/lib/skyrim-pr-bot/ghidra-project", text)
        self.assertIn("--init", text)
        self.assertIn("project.prp", text)
        self.assertIn("OWNER", text)
        self.assertIn("-readOnly", text)
        self.assertIn("analyzeHeadless", text)
        self.assertIn("Windows Kits/10/include", text)
        self.assertIn("unit_build.prepare_host", text)
        self.assertIn('SR_REVIEW_BACKEND = "agy"', text)
        self.assertIn("/etc/skyrim-pr-bot/gh-token", text)
        self.assertNotIn("/var/lib/skyrim-pr-bot/secrets", text)


if __name__ == "__main__":
    unittest.main()
