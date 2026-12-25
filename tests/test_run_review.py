#!/usr/bin/env python3
"""Offline seam tests for programmatic run_review and shared split preflight validation."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
import dataclasses
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
REVIEW_PY = REPO_ROOT / "skills" / "cross-ai-review" / "scripts" / "review.py"

if "cross_ai_review" in sys.modules:
    review = sys.modules["cross_ai_review"]
else:
    _spec = importlib.util.spec_from_file_location("cross_ai_review", REVIEW_PY)
    assert _spec is not None and _spec.loader is not None
    review = importlib.util.module_from_spec(_spec)
    sys.modules["cross_ai_review"] = review
    _spec.loader.exec_module(review)


VALID_FIVE_SECTION_REVIEW = """## Verdict
APPROVE_WITH_COMMENTS - Verified target files.

## Blocking Issues
None.

## Risks & Hidden Assumptions
- Verified under cwd.

## Simpler Alternatives
- Keep single helper.

## Actionable Revisions
1. [P2] Add docstring.
"""


class _RaisingStream:
    """Stream sentinel proving programmatic run_review never reads stdin or writes stdout."""

    def __init__(self, stream_name: str) -> None:
        self.stream_name = stream_name
        self.touched = False

    def read(self, size: int | None = -1) -> str:
        self.touched = True
        raise AssertionError(f"Unexpected read from {self.stream_name}")

    def readline(self, size: int | None = -1) -> str:
        self.touched = True
        raise AssertionError(f"Unexpected readline from {self.stream_name}")

    def write(self, s: str) -> int:
        self.touched = True
        raise AssertionError(f"Unexpected write to {self.stream_name}: {s!r}")

    def flush(self) -> None:
        pass


def _create_mock_bin(
    directory: Path,
    name: str,
    script_body: str,
    *,
    shebang: str = "#!/usr/bin/env python3",
) -> Path:
    path = directory / name
    prefix = f"{shebang}\n" if shebang else ""
    path.write_text(f"{prefix}{script_body}\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _install_fake_clis(
    bin_dir: Path,
    *,
    claude_fails: bool = False,
    cmd_log: Path | None = None,
    version_log: Path | None = None,
    spawn_log: Path | None = None,
) -> None:
    def _opt_log(path: Path | None, line_expr: str) -> str:
        if path is None:
            return "pass"
        return f'with open({str(path)!r}, "a", encoding="utf-8") as _fh: _fh.write({line_expr})'

    codex_ver = _opt_log(version_log, '"codex\\n"')
    claude_ver = _opt_log(version_log, '"claude\\n"')
    agy_ver = _opt_log(version_log, '"agy\\n"')
    codex_spawn = _opt_log(spawn_log, 'sys.argv[0] + "\\n"')
    claude_spawn = _opt_log(spawn_log, 'sys.argv[0] + "\\n"')
    agy_spawn = _opt_log(spawn_log, 'sys.argv[0] + "\\n"')
    codex_cmd = _opt_log(cmd_log, 'json.dumps({"reviewer": "codex", "argv": sys.argv}) + "\\n"')
    claude_cmd = _opt_log(cmd_log, 'json.dumps({"reviewer": "claude", "argv": sys.argv}) + "\\n"')
    agy_cmd = _opt_log(cmd_log, 'json.dumps({"reviewer": "agy", "argv": sys.argv}) + "\\n"')

    _create_mock_bin(
        bin_dir,
        "codex",
        f"""
import json, sys
if "--version" in sys.argv:
    {codex_ver}
    print("codex-cli 0.179.0")
    sys.exit(0)
{codex_spawn}
_ = sys.stdin.read()
{codex_cmd}
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-sid-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    if claude_fails:
        claude_body = f"""
import json, sys
if "--version" in sys.argv:
    {claude_ver}
    print("2.1.335")
    sys.exit(0)
{claude_spawn}
_ = sys.stdin.read()
{claude_cmd}
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": True,
    "session_id": "cl-fail", "result": "Failed to authenticate: OAuth session expired"
}}))
sys.exit(1)
"""
    else:
        claude_body = f"""
import json, sys
if "--version" in sys.argv:
    {claude_ver}
    print("2.1.335")
    sys.exit(0)
{claude_spawn}
_ = sys.stdin.read()
{claude_cmd}
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "claude-sid-1", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
"""
    _create_mock_bin(bin_dir, "claude", claude_body)
    _create_mock_bin(
        bin_dir,
        "agy",
        f"""
import json, sys
if "--version" in sys.argv:
    {agy_ver}
    print("1.6.3")
    sys.exit(0)
{agy_spawn}
{agy_cmd}
print(json.dumps({{
    "status": "SUCCESS", "conversation_id": "agy-sid-1",
    "response": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
    )


def _clean_host_env(
    bin_dir: Path,
    *,
    home_dir: Path | None = None,
    system_path: str | None = None,
    **extra: str,
) -> dict[str, str]:
    base_path = os.environ.get("PATH", "/usr/bin:/bin") if system_path is None else system_path
    path_val = f"{bin_dir}:{base_path}" if base_path else str(bin_dir)
    env = {
        "PATH": path_val,
        "HOME": str(home_dir if home_dir is not None else bin_dir.parent),
        "ANTIGRAVITY_AGENT": "",
        "ANTIGRAVITY_CONVERSATION_ID": "",
        "CODEX_THREAD_ID": "",
        "CODEX_SESSION_ID": "",
        "CODEX_SANDBOX": "",
        "CLAUDECODE": "",
        "CLAUDE_CODE_ENTRYPOINT": "",
        "CROSS_AI_REVIEW_HOST": "",
    }
    env.update(extra)
    return env


def _seed_partial_parent(bin_dir: Path, cwd: Path, cache: Path) -> str:
    """Seed a parent Review Run with codex (resumable, profile=None) and claude (failed)."""
    _install_fake_clis(bin_dir, claude_fails=True)
    res = review.run_review(
        review.ReviewRequest(
            proposal="Seed parent",
            cwd=cwd,
            cache_dir=cache,
            reviewer="codex,claude",
            host="agy",
            profile=None,
        ),
        env=_clean_host_env(bin_dir),
    )
    return res.run_id


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class RunReviewExecutionTests(unittest.TestCase):
    def test_fresh_run_review_returns_frozen_result_without_stdio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"

            _install_fake_clis(bin_dir)
            env = _clean_host_env(bin_dir)
            req = review.ReviewRequest(
                proposal="Review this architecture plan.",
                cwd=cwd,
                cache_dir=cache,
                reviewer="codex",
                host="agy",
                focus="Check boundaries",
            )
            stdin_sentinel = _RaisingStream("sys.stdin")
            stdout_sentinel = _RaisingStream("sys.stdout")
            with mock.patch("sys.stdin", stdin_sentinel), mock.patch("sys.stdout", stdout_sentinel):
                result = review.run_review(req, env=env)

            self.assertFalse(stdin_sentinel.touched)
            self.assertFalse(stdout_sentinel.touched)
            self.assertIsInstance(result, review.ReviewRunResult)
            self.assertEqual(result.exit_code, 0)
            self.assertTrue(dataclasses.is_dataclass(result))
            with self.assertRaises(dataclasses.FrozenInstanceError):
                result.exit_code = 1  # type: ignore[misc]

            self.assertEqual(len(result.outcomes), 1)
            outcome = result.outcomes[0]
            self.assertIsInstance(outcome, review.ReviewerOutcome)
            with self.assertRaises(dataclasses.FrozenInstanceError):
                outcome.status = "error"  # type: ignore[misc]

            self.assertEqual(outcome.name, "codex")
            self.assertEqual(outcome.status, "ok")
            self.assertTrue(outcome.execution_ok)
            self.assertEqual(outcome.review_valid, "valid")
            self.assertEqual(outcome.repo_verification, "observed_tool_read")
            self.assertTrue(outcome.tool_activity_observed)
            self.assertTrue(outcome.resumable)
            self.assertEqual(outcome.session_id, "codex-sid-1")
            self.assertEqual(outcome.cli_version, "codex-cli 0.179.0")
            self.assertIsNone(outcome.error)

            self.assertEqual(result.run_id, result.archived_run.run_id)
            self.assertEqual(result.archive_dir, cache / "runs" / result.run_id)
            self.assertEqual(result.cwd, str(cwd.resolve()))
            self.assertEqual(result.host, "agy")
            self.assertEqual(result.mode, "plan")
            self.assertFalse(result.isolated)
            self.assertIsNone(result.parent_run_id)
            self.assertIsNone(result.git_coverage)
            self.assertIsInstance(result.meta, Mapping)
            self.assertIsInstance(result.responses, Mapping)
            self.assertIn("VERDICT", result.responses["codex"].upper())
            self.assertTrue((cache / "latest").is_symlink())

    def test_auto_routing_dispatches_expected_reviewer_per_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            _install_fake_clis(bin_dir)
            review.ReviewArchive.record_attestation(cache, "codex", "codex-cli 0.179.0", bin_dir / "codex", {})
            review.ReviewArchive.record_attestation(cache, "claude", "2.1.335", bin_dir / "claude", {})
            env = _clean_host_env(bin_dir)

            for host_name, expected_reviewer in (("agy", "codex"), ("codex", "claude"), ("claude", "codex")):
                res = review.run_review(
                    review.ReviewRequest(
                        proposal=f"Auto route from {host_name}",
                        cwd=cwd,
                        cache_dir=cache,
                        reviewer="auto",
                        host=host_name,
                    ),
                    env=env,
                )
                self.assertEqual(res.exit_code, 0)
                self.assertEqual([o.name for o in res.outcomes], [expected_reviewer])
                self.assertTrue(res.outcomes[0].smoke_attested)

    def test_partial_and_total_failure_exit_codes_and_conditional_latest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"

            _install_fake_clis(bin_dir, claude_fails=True)
            env = _clean_host_env(bin_dir)

            # Total failure: only claude fails -> exit 1 and latest is not set
            fail_req = review.ReviewRequest(
                proposal="Check auth failure.",
                cwd=cwd,
                cache_dir=cache,
                reviewer="claude",
                host="agy",
            )
            with mock.patch("sys.stdin", _RaisingStream("stdin")), mock.patch("sys.stdout", _RaisingStream("stdout")):
                fail_res = review.run_review(fail_req, env=env)
            self.assertEqual(fail_res.exit_code, 1)
            self.assertEqual(fail_res.outcomes[0].status, "error")
            self.assertFalse(fail_res.outcomes[0].resumable)
            self.assertFalse((cache / "latest").exists())

            # Partial failure: codex ok + claude fails -> exit 2 and latest points to this run
            partial_req = review.ReviewRequest(
                proposal="Check partial failure.",
                cwd=cwd,
                cache_dir=cache,
                reviewer="codex,claude",
                host="agy",
            )
            with mock.patch("sys.stdin", _RaisingStream("stdin")), mock.patch("sys.stdout", _RaisingStream("stdout")):
                partial_res = review.run_review(partial_req, env=env)
            self.assertEqual(partial_res.exit_code, 2)
            by_name = {o.name: o for o in partial_res.outcomes}
            self.assertEqual(by_name["codex"].status, "ok")
            self.assertEqual(by_name["claude"].status, "error")
            self.assertTrue((cache / "latest").is_symlink())
            self.assertEqual(os.readlink(cache / "latest"), f"runs/{partial_res.run_id}")

    def test_code_mode_collects_git_snapshot_and_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            repo = root / "repo"
            repo.mkdir()
            cache = root / "cache"

            self.assertEqual(_git(repo, "init").returncode, 0)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "app.py").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "init").returncode, 0)
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")

            _install_fake_clis(bin_dir)
            env = _clean_host_env(bin_dir)
            req = review.ReviewRequest(
                proposal="Review code diff.",
                cwd=repo,
                cache_dir=cache,
                reviewer="codex",
                host="agy",
                mode="code",
            )
            res = review.run_review(req, env=env)
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.mode, "code")
            self.assertIsNotNone(res.git_coverage)
            assert res.git_coverage is not None
            self.assertTrue(res.git_coverage["is_git_repo"])
            payload = (res.archive_dir / "payload.md").read_text(encoding="utf-8")
            self.assertIn("[GIT DIFF]", payload)
            self.assertIn("x = 2", payload)
            meta_on_disk = json.loads((res.archive_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta_on_disk["git_coverage"], res.git_coverage)

    def test_cancel_event_stops_before_spawn_and_mid_flight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            spawned = root / "spawned.txt"
            started_fifo = root / "started.fifo"
            os.mkfifo(started_fifo)

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
open({str(spawned)!r}, "w", encoding="utf-8").write("SPAWNED")
with open({str(started_fifo)!r}, "w", encoding="utf-8") as fifo:
    fifo.write("READY")
    fifo.flush()
time.sleep(30)
""",
            )
            env = _clean_host_env(bin_dir)

            # 1. Pre-set cancel_event returns error without spawning child CLI
            preset_ev = threading.Event()
            preset_ev.set()
            res_preset = review.run_review(
                review.ReviewRequest(
                    proposal="Pre-cancelled",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex",
                    host="agy",
                ),
                env=env,
                cancel_event=preset_ev,
            )
            self.assertFalse(spawned.exists())
            self.assertEqual(res_preset.exit_code, 1)
            self.assertEqual(res_preset.outcomes[0].status, "error")
            self.assertFalse(res_preset.outcomes[0].resumable)
            self.assertIn("Cancelled by caller", res_preset.outcomes[0].error or "")

            # 2. Mid-flight cancel_event synchronized via FIFO readiness pipe
            mid_ev = threading.Event()

            def _trigger_cancel() -> None:
                with open(started_fifo, "r", encoding="utf-8") as fifo:
                    if fifo.read() == "READY":
                        mid_ev.set()

            canceller = threading.Thread(target=_trigger_cancel, daemon=True)
            canceller.start()
            try:
                res_mid = review.run_review(
                    review.ReviewRequest(
                        proposal="Mid-flight cancelled",
                        cwd=cwd,
                        cache_dir=cache,
                        reviewer="codex",
                        host="agy",
                        timeout=30,
                    ),
                    env=env,
                    cancel_event=mid_ev,
                )
            finally:
                if canceller.is_alive():
                    try:
                        fd = os.open(started_fifo, os.O_WRONLY | os.O_NONBLOCK)
                    except OSError:
                        pass
                    else:
                        os.close(fd)
                canceller.join(timeout=5)
            self.assertTrue(mid_ev.is_set())
            self.assertEqual(res_mid.exit_code, 1)
            self.assertEqual(res_mid.outcomes[0].status, "error")
            self.assertFalse(res_mid.outcomes[0].resumable)
            self.assertIn("Cancelled by caller", res_mid.outcomes[0].error or "")

    def test_resumed_run_review_inherits_settings_and_handles_reviewer_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            cmd_log = root / "cmds.jsonl"

            _install_fake_clis(bin_dir, cmd_log=cmd_log)
            env = _clean_host_env(bin_dir)

            # 1. Single-reviewer Claude with isolated=True and mode="code" -> resume inherits both
            with mock.patch("sys.stdin", _RaisingStream("stdin")), mock.patch("sys.stdout", _RaisingStream("stdout")):
                cl_first = review.run_review(
                    review.ReviewRequest(
                        proposal="Initial isolated code review.",
                        cwd=cwd,
                        cache_dir=cache,
                        reviewer="claude",
                        host="agy",
                        mode="code",
                        isolated=True,
                    ),
                    env=env,
                )
            self.assertEqual(cl_first.exit_code, 0)
            self.assertTrue(cl_first.isolated)

            with mock.patch("sys.stdin", _RaisingStream("stdin")), mock.patch("sys.stdout", _RaisingStream("stdout")):
                cl_resume = review.run_review(
                    review.ReviewRequest(
                        proposal="Followup on isolated review.",
                        cwd=cwd,
                        cache_dir=cache,
                        host="agy",
                        resume=cl_first.run_id,
                    ),
                    env=env,
                )
            self.assertEqual(cl_resume.exit_code, 0)
            self.assertEqual(cl_resume.parent_run_id, cl_first.run_id)
            self.assertEqual(cl_resume.mode, "code")
            self.assertTrue(cl_resume.isolated)
            self.assertIsNone(cl_resume.git_coverage)
            cl_argv = [
                json.loads(line)["argv"]
                for line in cmd_log.read_text(encoding="utf-8").splitlines()
                if json.loads(line)["reviewer"] == "claude"
            ][-1]
            self.assertIn("--restricted", cl_argv)
            self.assertIn("--resume", cl_argv)
            self.assertEqual(cl_argv[cl_argv.index("--resume") + 1], "claude-sid-1")

            # 2. Single-reviewer Codex with profile="deepseek" -> resume via "latest" inherits profile
            codex_first = review.run_review(
                review.ReviewRequest(
                    proposal="Initial deepseek review.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex",
                    host="agy",
                    profile="deepseek",
                ),
                env=env,
            )
            self.assertEqual(codex_first.exit_code, 0)
            codex_resume = review.run_review(
                review.ReviewRequest(
                    proposal="Followup via latest.",
                    cwd=cwd,
                    cache_dir=cache,
                    host="agy",
                    resume="latest",
                ),
                env=env,
            )
            self.assertEqual(codex_resume.parent_run_id, codex_first.run_id)
            self.assertEqual(codex_resume.outcomes[0].profile, "deepseek")
            cx_argv = [
                json.loads(line)["argv"]
                for line in cmd_log.read_text(encoding="utf-8").splitlines()
                if json.loads(line)["reviewer"] == "codex"
            ][-1]
            self.assertLess(cx_argv.index("-p"), cx_argv.index("resume"))
            self.assertEqual(cx_argv[cx_argv.index("-p") + 1], "deepseek")
            self.assertIn("codex-sid-1", cx_argv)

            # 3. Multi-reviewer partial failure then resume with reviewer="all" skips failed reviewer
            _install_fake_clis(bin_dir, claude_fails=True, cmd_log=cmd_log)
            multi_first = review.run_review(
                review.ReviewRequest(
                    proposal="Multi initial.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex,claude",
                    host="agy",
                ),
                env=env,
            )
            self.assertEqual(multi_first.exit_code, 2)
            count_before = len(cmd_log.read_text(encoding="utf-8").splitlines())

            with mock.patch("sys.stdin", _RaisingStream("stdin")), mock.patch("sys.stdout", _RaisingStream("stdout")):
                multi_resume = review.run_review(
                    review.ReviewRequest(
                        proposal="Multi followup all.",
                        cwd=cwd,
                        cache_dir=cache,
                        reviewer="all",
                        host="agy",
                        resume=multi_first.run_id,
                    ),
                    env=env,
                )
            self.assertEqual(multi_resume.exit_code, 0)
            self.assertEqual(multi_resume.parent_run_id, multi_first.run_id)
            self.assertEqual([o.name for o in multi_resume.outcomes], ["codex"])
            new_invocations = [
                json.loads(line)
                for line in cmd_log.read_text(encoding="utf-8").splitlines()[count_before:]
            ]
            self.assertEqual([entry["reviewer"] for entry in new_invocations], ["codex"])


class SharedPreflightPolicyTests(unittest.TestCase):
    def test_host_conflict_self_review_and_routing_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            _install_fake_clis(bin_dir)

            conflict_env = _clean_host_env(bin_dir, ANTIGRAVITY_AGENT="1", CODEX_THREAD_ID="t1")
            with self.assertRaises(review.ReviewError) as ctx_conflict:
                review.run_review(
                    review.ReviewRequest(proposal="", cwd=cwd, cache_dir=cache, reviewer="claude"),
                    env=conflict_env,
                )
            self.assertIn("Conflicting host", str(ctx_conflict.exception))
            self.assertFalse(cache.exists())

            # Explicit host resolves conflict cleanly
            res_override = review.run_review(
                review.ReviewRequest(
                    proposal="Explicit host works.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex",
                    host="agy",
                ),
                env=conflict_env,
            )
            self.assertEqual(res_override.exit_code, 0)
            self.assertEqual(res_override.host, "agy")

            clean_env = _clean_host_env(bin_dir)
            bad_cases: list[tuple[Any, str]] = [
                (
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="all", host="agy"),
                    "only valid with --resume",
                ),
                (
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="auto", host="auto"),
                    "without a known --host",
                ),
                (
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="bogus", host="agy"),
                    "Unknown reviewer",
                ),
                (
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex,codex", host="agy"),
                    "Duplicate reviewer",
                ),
                (
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", mode="badmode"),
                    "Unsupported --mode",
                ),
                (
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", timeout=0),
                    "--timeout must be greater than 0",
                ),
                (
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", timeout=True),  # type: ignore[arg-type]
                    "--timeout must be greater than 0",
                ),
                (
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", resume="   "),
                    "--resume requires a non-empty value",
                ),
            ]
            for bad_req, expected_sub in bad_cases:
                with self.assertRaises(review.ReviewError) as ctx:
                    review.run_review(bad_req, env=clean_env)
                self.assertIn(expected_sub, str(ctx.exception))

            # Self-review refusal & allow_self override
            with self.assertRaises(review.ReviewError) as self_ctx:
                review.run_review(
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex", host="codex"),
                    env=clean_env,
                )
            self.assertIn("Refusing self-review", str(self_ctx.exception))

            allowed_res = review.run_review(
                review.ReviewRequest(
                    proposal="Allow self review.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex",
                    host="codex",
                    allow_self=True,
                ),
                env=clean_env,
            )
            self.assertEqual(allowed_res.exit_code, 0)

    def test_model_parsing_profile_isolated_and_effort_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            _install_fake_clis(bin_dir)
            env = _clean_host_env(bin_dir)

            # Invalid --model mappings
            for bad_reviewers, bad_model, expected_sub in (
                ("codex,claude", "gpt-6.3-astra", "backend:model pairs"),
                ("codex,claude", "codex:gpt-6.3-astra,claude", "expected backend:model"),
                ("codex", "codex:   ", "Invalid --model mapping"),
                ("codex,claude", "codex:gpt-6.3-astra,bogus:opus", "Invalid --model mapping"),
            ):
                with self.assertRaises(review.ReviewError) as ctx:
                    review.run_review(
                        review.ReviewRequest(
                            proposal="p",
                            cwd=cwd,
                            cache_dir=cache,
                            reviewer=bad_reviewers,
                            host="agy",
                            model=bad_model,
                        ),
                        env=env,
                    )
                self.assertIn(expected_sub, str(ctx.exception))

            # Valid bare single, prefixed single, and multi-reviewer pair parsing
            r_bare = review.run_review(
                review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", model="gpt-6.3-astra"),
                env=env,
            )
            self.assertEqual(r_bare.outcomes[0].requested_model, "gpt-6.3-astra")

            r_pref = review.run_review(
                review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", model="codex:o3-pro"),
                env=env,
            )
            self.assertEqual(r_pref.outcomes[0].requested_model, "o3-pro")

            r_multi = review.run_review(
                review.ReviewRequest(
                    proposal="p",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex,claude",
                    host="agy",
                    model="codex:gpt-6.3-astra,claude:opus",
                    isolated=True,
                ),
                env=env,
            )
            by_name = {o.name: o for o in r_multi.outcomes}
            self.assertEqual(by_name["codex"].requested_model, "gpt-6.3-astra")
            self.assertEqual(by_name["claude"].requested_model, "opus")
            self.assertIsNone(by_name["codex"].isolated)
            self.assertTrue(by_name["claude"].isolated)

            # Profile & isolated policy errors
            with self.assertRaises(review.ReviewError) as prof_cl:
                review.run_review(
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="claude", host="agy", profile="deepseek"),
                    env=env,
                )
            self.assertIn("--profile is only supported", str(prof_cl.exception))

            with self.assertRaises(review.ReviewError) as iso_cx:
                review.run_review(
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", isolated=True),
                    env=env,
                )
            self.assertIn("--isolated is only applicable", str(iso_cx.exception))

            # Effort choices and Agy effort-requires-model rule
            with self.assertRaises(review.ReviewError) as eff_cl:
                review.run_review(
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="claude", host="agy", effort="ultra"),
                    env=env,
                )
            self.assertIn("Unsupported --effort", str(eff_cl.exception))

            with self.assertRaises(review.ReviewError) as eff_agy_tier:
                review.run_review(
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="agy", host="codex", model="m1", effort="ultra"),
                    env=env,
                )
            self.assertIn("Unsupported --effort", str(eff_agy_tier.exception))

            with self.assertRaises(review.ReviewError) as agy_single_req:
                review.run_review(
                    review.ReviewRequest(proposal="p", cwd=cwd, cache_dir=cache, reviewer="agy", host="codex", effort="low"),
                    env=env,
                )
            self.assertIn("requires explicit --model", str(agy_single_req.exception))

            with self.assertRaises(review.ReviewError) as agy_multi_req:
                review.run_review(
                    review.ReviewRequest(
                        proposal="p",
                        cwd=cwd,
                        cache_dir=cache,
                        reviewer="codex,agy",
                        host="claude",
                        effort="low",
                        model="codex:gpt-6.3-astra",
                    ),
                    env=env,
                )
            self.assertIn("requires explicit --model", str(agy_multi_req.exception))

            r_agy_none = review.run_review(
                review.ReviewRequest(
                    proposal="p",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="agy",
                    host="codex",
                    model="gemini-3",
                    effort="none",
                ),
                env=env,
            )
            self.assertEqual(r_agy_none.exit_code, 0)
            self.assertEqual(r_agy_none.outcomes[0].effort, "none")

    def test_resume_preflight_policy_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            other_cwd = root / "other"
            cwd.mkdir()
            other_cwd.mkdir()
            cache = root / "cache"
            parent_id = _seed_partial_parent(bin_dir, cwd, cache)
            env = _clean_host_env(bin_dir)

            # Seed an isolated=True Claude parent to verify bidirectional --isolated mismatch
            _install_fake_clis(bin_dir)
            iso_parent = review.run_review(
                review.ReviewRequest(
                    proposal="Seed isolated parent",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="claude",
                    host="agy",
                    isolated=True,
                ),
                env=env,
            )

            resume_errors: list[tuple[Any, str]] = [
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, host="agy", resume="codex:codex-sid-1"),
                    "disabled",
                ),
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, host="agy", resume=parent_id),
                    "multiple reviewers",
                ),
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, reviewer="agy", host="agy", resume=parent_id),
                    "not part of archived run",
                ),
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, reviewer="claude", host="agy", resume=parent_id),
                    "non-resumable",
                ),
                (
                    review.ReviewRequest(proposal="f", cwd=other_cwd, cache_dir=cache, reviewer="codex", host="agy", resume=parent_id),
                    "cwd mismatch",
                ),
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", mode="code", resume=parent_id),
                    "--mode mismatch",
                ),
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", isolated=True, resume=parent_id),
                    "--isolated mismatch",
                ),
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, reviewer="claude", host="agy", isolated=False, resume=iso_parent.run_id),
                    "--isolated mismatch",
                ),
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, reviewer="codex", host="agy", profile="other", resume=parent_id),
                    "--profile mismatch",
                ),
            ]
            for bad_req, expected_sub in resume_errors:
                with self.assertRaises(review.ReviewError) as ctx:
                    review.run_review(bad_req, env=env)
                self.assertIn(expected_sub, str(ctx.exception))

    def test_attestation_gate_empty_proposal_order_and_prompt_byte_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            repo = root / "repo"
            repo.mkdir()
            cache = root / "cache"
            spawn_log = root / "spawn.log"
            _install_fake_clis(bin_dir, spawn_log=spawn_log)
            env = _clean_host_env(bin_dir)

            self.assertEqual(_git(repo, "init").returncode, 0)
            (repo / "small.txt").write_text("hi\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "small.txt").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "init").returncode, 0)

            # 1. Preflight runs before empty-proposal check
            with self.assertRaises(review.ReviewError) as att_ctx:
                review.run_review(
                    review.ReviewRequest(proposal="", cwd=repo, cache_dir=cache, reviewer="auto", host="agy"),
                    env=env,
                )
            self.assertIn("no matching live smoke attestation", str(att_ctx.exception))
            self.assertFalse(cache.exists())

            # Drifted attestation fails; matching attestation passes
            review.ReviewArchive.record_attestation(cache, "codex", "codex-cli 0.178.0", bin_dir / "codex", {})
            with self.assertRaises(review.ReviewError) as drift_ctx:
                review.run_review(
                    review.ReviewRequest(proposal="", cwd=repo, cache_dir=cache, reviewer="auto", host="agy"),
                    env=env,
                )
            self.assertIn("no matching live smoke attestation", str(drift_ctx.exception))

            review.ReviewArchive.record_attestation(cache, "codex", "codex-cli 0.179.0", bin_dir / "codex", {})

            # 2. Valid preflight + whitespace proposal fails before creating runs/
            with self.assertRaises(review.ReviewError) as empty_ctx:
                review.run_review(
                    review.ReviewRequest(proposal="   \n", cwd=repo, cache_dir=cache, reviewer="auto", host="agy"),
                    env=env,
                )
            self.assertIn("empty", str(empty_ctx.exception))
            self.assertEqual(list((cache / "runs").iterdir()), [])

            # 3. Prompt-dependent Agy 102400B byte cap triggers AFTER Git diff assembly, BEFORE runs/ or spawn
            big_lines = "\n".join(f"line-{i:05d}-" + ("x" * 60) for i in range(900)) + "\n"
            (repo / "big.txt").write_text("base\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "big.txt").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "add big").returncode, 0)
            (repo / "big.txt").write_text(big_lines, encoding="utf-8")

            medium_proposal = "p" * (review.AGY_MAX_PROMPT_BYTES - 5000)
            with self.assertRaises(review.ReviewError) as cap_ctx:
                review.run_review(
                    review.ReviewRequest(
                        proposal=medium_proposal,
                        cwd=repo,
                        cache_dir=cache,
                        reviewer="agy",
                        host="codex",
                        mode="code",
                    ),
                    env=env,
                )
            self.assertIn("UTF-8 bytes", str(cap_ctx.exception))
            self.assertEqual(list((cache / "runs").iterdir()), [])
            self.assertFalse(spawn_log.exists())


class CliPreflightBeforeInputAndDelegationTests(unittest.TestCase):
    def test_preflight_failures_reject_before_reading_stdin_or_input_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            empty_bin = root / "empty_bin"
            empty_bin.mkdir()
            git_exe = shutil.which("git")
            assert git_exe is not None
            os.symlink(git_exe, empty_bin / "git")
            fake_home = root / "fake_home"
            fake_home.mkdir()
            cwd = root / "work"
            other_cwd = root / "other"
            cwd.mkdir()
            other_cwd.mkdir()
            cache = root / "cache"
            missing_input = root / "does_not_exist.md"

            parent_id = _seed_partial_parent(bin_dir, cwd, cache)
            base_env = _clean_host_env(bin_dir, home_dir=fake_home, system_path="/usr/bin:/bin")

            cases: list[tuple[list[str], dict[str, str], str]] = [
                # Host conflict
                (
                    ["--reviewer", "claude", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {"ANTIGRAVITY_AGENT": "1", "CODEX_THREAD_ID": "t1"},
                    "Conflicting host",
                ),
                # Reviewer selection
                (
                    ["--host", "agy", "--reviewer", "all", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "only valid with --resume",
                ),
                (
                    ["--host", "unknown", "--reviewer", "auto", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "without a known --host",
                ),
                (
                    ["--host", "agy", "--reviewer", "bogus", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "Unknown reviewer",
                ),
                # Resume mismatches
                (
                    ["--host", "agy", "--reviewer", "codex", "--cwd", str(other_cwd), "--cache-dir", str(cache), "--resume", parent_id],
                    {},
                    "cwd mismatch",
                ),
                (
                    ["--host", "agy", "--reviewer", "codex", "--mode", "code", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", parent_id],
                    {},
                    "--mode mismatch",
                ),
                (
                    ["--host", "agy", "--reviewer", "codex", "--isolated", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", parent_id],
                    {},
                    "--isolated mismatch",
                ),
                (
                    ["--host", "agy", "--reviewer", "codex", "--profile", "other", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", parent_id],
                    {},
                    "--profile mismatch",
                ),
                (
                    ["--host", "agy", "--reviewer", "claude", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", parent_id],
                    {},
                    "non-resumable",
                ),
                # Self-review refusal
                (
                    ["--host", "codex", "--reviewer", "codex", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "Refusing self-review",
                ),
                # --model parsing
                (
                    ["--host", "agy", "--reviewer", "codex,claude", "--model", "gpt-6.3-astra", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "backend:model pairs",
                ),
                # --profile and --isolated rules
                (
                    ["--host", "agy", "--reviewer", "claude", "--profile", "deepseek", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "--profile is only supported",
                ),
                (
                    ["--host", "agy", "--reviewer", "codex", "--isolated", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "--isolated is only applicable",
                ),
                # --effort choices & Agy effort-requires-model (checked BEFORE reading input)
                (
                    ["--host", "agy", "--reviewer", "claude", "--effort", "ultra", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "Unsupported --effort",
                ),
                (
                    ["--host", "codex", "--reviewer", "agy", "--effort", "low", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "requires explicit --model",
                ),
                # Missing binary (isolated PATH and HOME)
                (
                    ["--host", "agy", "--reviewer", "codex", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {"PATH": str(empty_bin)},
                    "not found in PATH",
                ),
                # Attestation gate
                (
                    ["--host", "agy", "--reviewer", "auto", "--cwd", str(cwd), "--cache-dir", str(cache)],
                    {},
                    "no matching live smoke attestation",
                ),
            ]

            for argv_base, env_overrides, expected_sub in cases:
                test_env = {**base_env, **env_overrides}
                with mock.patch.dict(os.environ, test_env, clear=True):
                    # 1. stdin sentinel must NOT be touched
                    stdin_sentinel = _RaisingStream("sys.stdin")
                    with mock.patch("sys.stdin", stdin_sentinel):
                        with self.assertRaises(review.ReviewError) as ctx_stdin:
                            review.main([*argv_base, "--input-file", "-"])
                    self.assertFalse(stdin_sentinel.touched, f"stdin was read before failure for {argv_base}")
                    self.assertIn(expected_sub, str(ctx_stdin.exception), f"Unexpected error for {argv_base}")

                    # 2. missing --input-file must NOT fail with file-not-found before preflight
                    with self.assertRaises(review.ReviewError) as ctx_file:
                        review.main([*argv_base, "--input-file", str(missing_input)])
                    self.assertNotIn("--input-file not found", str(ctx_file.exception))
                    self.assertIn(expected_sub, str(ctx_file.exception), f"Unexpected error for {argv_base}")

            # 3. Unspawnable fake binary fails get_cli_version before reading input
            broken_bin_dir = root / "broken_bin"
            broken_bin_dir.mkdir()
            os.symlink(git_exe, broken_bin_dir / "git")
            broken_codex = broken_bin_dir / "codex"
            broken_codex.write_text("#!/nonexistent/missing_python_interpreter\n", encoding="utf-8")
            os.chmod(broken_codex, 0o755)
            with mock.patch.dict(os.environ, {**base_env, "PATH": str(broken_bin_dir)}, clear=True):
                stdin_sentinel = _RaisingStream("sys.stdin")
                with mock.patch("sys.stdin", stdin_sentinel):
                    with self.assertRaises(review.ReviewError) as ctx_ver:
                        review.main(["--host", "agy", "--reviewer", "codex", "--cwd", str(cwd), "--cache-dir", str(cache)])
                self.assertFalse(stdin_sentinel.touched)
                self.assertIn("Failed to query codex --version", str(ctx_ver.exception))

                with self.assertRaises(review.ReviewError) as ctx_ver_file:
                    review.main(
                        [
                            "--host",
                            "agy",
                            "--reviewer",
                            "codex",
                            "--cwd",
                            str(cwd),
                            "--cache-dir",
                            str(cache),
                            "--input-file",
                            str(missing_input),
                        ]
                    )
                self.assertIn("Failed to query codex --version", str(ctx_ver_file.exception))

    def test_oversized_agy_input_is_read_then_rejected_before_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            spawned = root / "spawned.txt"
            _install_fake_clis(bin_dir, spawn_log=spawned)
            oversized_file = root / "oversized.md"
            oversized_file.write_text("a" * review.AGY_MAX_PROMPT_BYTES, encoding="utf-8")

            with mock.patch.dict(os.environ, _clean_host_env(bin_dir, home_dir=root), clear=False):
                with self.assertRaises(review.ReviewError) as ctx_file:
                    review.main(
                        [
                            "--host",
                            "codex",
                            "--reviewer",
                            "agy",
                            "--cwd",
                            str(cwd),
                            "--cache-dir",
                            str(cache),
                            "--input-file",
                            str(oversized_file),
                        ]
                    )
                self.assertIn("UTF-8 bytes", str(ctx_file.exception))

                with mock.patch("sys.stdin", io.StringIO("a" * review.AGY_MAX_PROMPT_BYTES)):
                    with self.assertRaises(review.ReviewError) as ctx_stdin:
                        review.main(
                            [
                                "--host",
                                "codex",
                                "--reviewer",
                                "agy",
                                "--cwd",
                                str(cwd),
                                "--cache-dir",
                                str(cache),
                                "--input-file",
                                "-",
                            ]
                        )
                self.assertIn("UTF-8 bytes", str(ctx_stdin.exception))
            self.assertFalse((cache / "runs").exists())
            self.assertFalse(spawned.exists())

    def test_main_delegates_to_run_review_once_preserving_outputs_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            version_log = root / "versions.log"
            _install_fake_clis(bin_dir, version_log=version_log)

            test_env = _clean_host_env(bin_dir, home_dir=root, ANTIGRAVITY_AGENT="1")
            with mock.patch.dict(os.environ, test_env, clear=False):
                # 1. Fresh JSON review delegates to run_review and runs --version strictly ONCE
                stdout_json = io.StringIO()
                with (
                    mock.patch("sys.stdin", io.StringIO("CLI plan input")),
                    mock.patch("sys.stdout", stdout_json),
                    mock.patch.object(review, "run_review", wraps=review.run_review) as spy_run,
                ):
                    rc = review.main(
                        [
                            "--host",
                            "agy",
                            "--reviewer",
                            "codex",
                            "--cwd",
                            str(cwd),
                            "--cache-dir",
                            str(cache),
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(spy_run.call_count, 1)
                self.assertEqual(version_log.read_text(encoding="utf-8").splitlines(), ["codex"])
                parsed = json.loads(stdout_json.getvalue())
                self.assertEqual(parsed["host"], "agy")
                self.assertIn("archive_dir", parsed)
                self.assertIn("codex", parsed["responses"])
                first_run_id = parsed["run_id"]

                # 2. Resumed Markdown review delegates to run_review and runs --version strictly ONCE
                version_log.write_text("", encoding="utf-8")
                stdout_md = io.StringIO()
                with (
                    mock.patch("sys.stdin", io.StringIO("CLI resume input")),
                    mock.patch("sys.stdout", stdout_md),
                    mock.patch.object(review, "run_review", wraps=review.run_review) as spy_resume,
                ):
                    rc_resume = review.main(
                        [
                            "--host",
                            "agy",
                            "--cwd",
                            str(cwd),
                            "--cache-dir",
                            str(cache),
                            "--resume",
                            first_run_id,
                        ]
                    )
                self.assertEqual(rc_resume, 0)
                self.assertEqual(spy_resume.call_count, 1)
                self.assertEqual(version_log.read_text(encoding="utf-8").splitlines(), ["codex"])
                self.assertIn("# Cross-AI Review Report", stdout_md.getvalue())
                self.assertIn(f"**Parent Run**: `{first_run_id}`", stdout_md.getvalue())

                # 3. Partial failure -> exit code 2, total failure -> exit code 1
                _install_fake_clis(bin_dir, claude_fails=True)
                with mock.patch("sys.stdin", io.StringIO("Partial")), mock.patch("sys.stdout", io.StringIO()):
                    rc_partial = review.main(
                        ["--host", "agy", "--reviewer", "codex,claude", "--cwd", str(cwd), "--cache-dir", str(cache)]
                    )
                self.assertEqual(rc_partial, 2)

                with mock.patch("sys.stdin", io.StringIO("Fail")), mock.patch("sys.stdout", io.StringIO()):
                    rc_fail = review.main(
                        ["--host", "agy", "--reviewer", "claude", "--cwd", str(cwd), "--cache-dir", str(cache)]
                    )
                self.assertEqual(rc_fail, 1)


def _make_isolated_sys_bin(directory: Path) -> Path:
    """Create a minimal bin directory containing only python3, env, and git (no host CLIs)."""
    directory.mkdir(parents=True, exist_ok=True)
    os.symlink(sys.executable, directory / "python3")
    for tool in ("env", "git"):
        found = shutil.which(tool)
        if found:
            os.symlink(found, directory / tool)
    return directory


class RunReviewEnvIsolationTests(unittest.TestCase):
    def test_injected_home_binary_discovery_and_tilde_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_bin = _make_isolated_sys_bin(root / "sys_bin")
            fake_home = root / "fake_home"
            fake_home.mkdir()
            work_dir = fake_home / "work"
            work_dir.mkdir()

            # 1. Stage two nvm versions for codex: v22.14.0 (higher semver, symlinked with fake node) vs v20.10.0
            old_nvm_bin = fake_home / ".nvm" / "versions" / "node" / "v20.10.0" / "bin"
            old_nvm_bin.mkdir(parents=True)
            _create_mock_bin(
                old_nvm_bin,
                "codex",
                'import sys\nsys.stderr.write("wrong old nvm codex\\n")\nsys.exit(1)\n',
            )

            new_ver_dir = fake_home / ".nvm" / "versions" / "node" / "v22.14.0"
            new_nvm_bin = new_ver_dir / "bin"
            new_pkg_bin = new_ver_dir / "lib" / "node_modules" / "@openai" / "codex" / "bin"
            new_nvm_bin.mkdir(parents=True)
            new_pkg_bin.mkdir(parents=True)
            _create_mock_bin(
                new_nvm_bin,
                "node",
                "import runpy, sys\nsys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name='__main__')\n",
            )
            codex_js = new_pkg_bin / "codex.js"
            codex_js.write_text(
                f"#!/usr/bin/env node\n"
                f"import json, os, sys\n"
                f"if '--version' in sys.argv:\n"
                f"    print('codex-cli 0.179.0')\n"
                f"    sys.exit(0)\n"
                f"_ = sys.stdin.read()\n"
                f"assert os.environ['PATH'].split(os.pathsep)[0] == {str(new_nvm_bin.resolve())!r}\n"
                f"out_idx = sys.argv.index('-o') + 1\n"
                f"open(sys.argv[out_idx], 'w', encoding='utf-8').write({VALID_FIVE_SECTION_REVIEW!r})\n"
                f"print(json.dumps({{'type': 'thread.started', 'thread_id': 'codex-nvm-sid'}}))\n"
                f"print(json.dumps({{'type': 'item.completed', 'item': {{'type': 'command_execution', 'status': 'completed', 'exit_code': 0, 'aggregated_output': 'ok', 'command': 'cat a.py'}}}}))\n"
                f"print(json.dumps({{'type': 'turn.completed'}}))\n",
                encoding="utf-8",
            )
            os.chmod(codex_js, 0o755)
            nvm_codex_link = new_nvm_bin / "codex"
            os.symlink(os.path.relpath(codex_js, new_nvm_bin), nvm_codex_link)

            # 2. Stage claude & agy solely under fake_home/.local/bin
            local_bin = fake_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            _create_mock_bin(
                local_bin,
                "claude",
                f"""
import json, sys
if "--version" in sys.argv:
    print("2.1.335")
    sys.exit(0)
_ = sys.stdin.read()
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "claude-local-sid", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
            )
            _create_mock_bin(
                local_bin,
                "agy",
                f"""
import json, sys
if "--version" in sys.argv:
    print("1.6.3")
    sys.exit(0)
print(json.dumps({{
    "status": "SUCCESS", "conversation_id": "agy-local-sid",
    "response": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
            )

            isolated_env = {
                "PATH": str(sys_bin),
                "HOME": str(fake_home),
            }

            # Explicit tilde cwd & tilde cache_dir discover all 3 Reviewers via injected HOME
            res_explicit = review.run_review(
                review.ReviewRequest(
                    proposal="Verify injected HOME binary discovery and tilde expansion.",
                    cwd="~/work",
                    cache_dir="~/custom-cache",
                    reviewer="codex,claude,agy",
                    host="unknown",
                ),
                env=isolated_env,
            )
            self.assertEqual(res_explicit.exit_code, 0)
            self.assertEqual(res_explicit.cwd, str(work_dir.resolve()))
            self.assertEqual(res_explicit.archive_dir.parent.parent, (fake_home / "custom-cache").resolve())
            self.assertEqual([o.name for o in res_explicit.outcomes], ["codex", "claude", "agy"])

            # CROSS_AI_REVIEW_CACHE_DIR tilde expansion when cache_dir is None
            env_cache_override = {**isolated_env, "CROSS_AI_REVIEW_CACHE_DIR": "~/env-cache"}
            res_env_cache = review.run_review(
                review.ReviewRequest(
                    proposal="Verify CROSS_AI_REVIEW_CACHE_DIR tilde expansion.",
                    cwd="~/work",
                    cache_dir=None,
                    reviewer="claude",
                    host="agy",
                ),
                env=env_cache_override,
            )
            self.assertEqual(res_env_cache.exit_code, 0)
            self.assertEqual(res_env_cache.archive_dir.parent.parent, (fake_home / "env-cache").resolve())

            # Default cache_dir=None resolves to ~/.cache/cross-ai-review under injected HOME
            res_default_cache = review.run_review(
                review.ReviewRequest(
                    proposal="Verify default cache dir under injected HOME.",
                    cwd="~/work",
                    cache_dir=None,
                    reviewer="agy",
                    host="codex",
                ),
                env=isolated_env,
            )
            self.assertEqual(res_default_cache.exit_code, 0)
            default_cache_root = (fake_home / ".cache" / "cross-ai-review").resolve()
            self.assertEqual(res_default_cache.archive_dir.parent.parent, default_cache_root)

            # probe_reviewers expands tilde cache_dir and discovers nvm/local binaries via injected env
            review.ReviewArchive.record_attestation(
                "~/.cache/cross-ai-review",
                "codex",
                "codex-cli 0.179.0",
                nvm_codex_link,
                {"workspace_unchanged": True},
                env=isolated_env,
            )
            probe_report = review.probe_reviewers("~/.cache/cross-ai-review", env=isolated_env)
            self.assertEqual(probe_report.cache_dir, default_cache_root)
            by_name = {r.name: r for r in probe_report.reviewers}
            self.assertEqual(by_name["codex"].status, "attested")
            self.assertEqual(by_name["codex"].binary_path, str(new_nvm_bin.resolve() / "codex"))
            self.assertEqual(by_name["claude"].status, "unattested")
            self.assertEqual(by_name["claude"].binary_path, str((local_bin / "claude").resolve()))
            self.assertEqual(by_name["agy"].status, "unattested")
            self.assertEqual(by_name["agy"].binary_path, str((local_bin / "agy").resolve()))

            # Missing or empty HOME in injected env must NOT fall back to host Path.home()
            for no_home_env in ({"PATH": str(sys_bin)}, {"PATH": str(sys_bin), "HOME": ""}, {"PATH": str(sys_bin), "HOME": "   "}):
                with self.subTest(no_home_env=no_home_env):
                    self.assertIsNone(review.resolve_binary("codex", no_home_env))
                    self.assertIsNone(review.resolve_binary("claude", no_home_env))
                    with self.assertRaises(review.ReviewError) as ctx_bin:
                        review.run_review(
                            review.ReviewRequest(
                                proposal="No HOME fallback",
                                cwd=work_dir,
                                cache_dir=root / "direct-cache",
                                reviewer="codex",
                                host="agy",
                            ),
                            env=no_home_env,
                        )
                    self.assertIn("not found in PATH", str(ctx_bin.exception))

                    with self.assertRaises(review.ReviewError) as ctx_tilde:
                        review.run_review(
                            review.ReviewRequest(
                                proposal="Tilde without HOME",
                                cwd="~/work",
                                cache_dir=root / "direct-cache",
                                reviewer="codex",
                                host="agy",
                            ),
                            env=no_home_env,
                        )
                    self.assertIn("HOME", str(ctx_tilde.exception))

    def test_xdg_workspace_hygiene_and_git_subprocess_env_isolation(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_bin = _make_isolated_sys_bin(root / "sys_bin")
            fake_home = root / "fake_home"
            fake_home.mkdir()
            custom_xdg = fake_home / "xdg-custom"
            custom_xdg.mkdir()

            # 1. XDG Workspace Hygiene under non-Git fake_home strictly honors injected XDG_CACHE_HOME & HOME
            env_with_xdg = {
                "PATH": str(sys_bin),
                "HOME": str(fake_home),
                "XDG_CACHE_HOME": str(custom_xdg),
            }
            ok_archive = review.ReviewArchive.open(fake_home, custom_xdg / "cross-ai-review", env=env_with_xdg)
            self.assertIsNone(ok_archive.git_root)
            ok_tilde_archive = review.ReviewArchive.open(fake_home, "~/xdg-custom/cross-ai-review", env=env_with_xdg)
            self.assertEqual(ok_tilde_archive.root, (custom_xdg / "cross-ai-review").resolve())

            with self.assertRaises(review.ReviewError) as ctx_default_blocked:
                review.ReviewArchive.open(fake_home, fake_home / ".cache" / "cross-ai-review", env=env_with_xdg)
            self.assertIn("outside XDG cache root", str(ctx_default_blocked.exception))

            with self.assertRaises(review.ReviewError) as ctx_arb_blocked:
                review.ReviewArchive.open(fake_home, fake_home / "arbitrary", env=env_with_xdg)
            self.assertIn("outside XDG cache root", str(ctx_arb_blocked.exception))

            # Tilde inside injected XDG_CACHE_HOME expands against injected HOME
            env_tilde_xdg = {
                "PATH": str(sys_bin),
                "HOME": str(fake_home),
                "XDG_CACHE_HOME": "~/xdg-tilde",
            }
            tilde_xdg_archive = review.ReviewArchive.open(
                fake_home, fake_home / "xdg-tilde" / "cross-ai-review", env=env_tilde_xdg
            )
            self.assertIsNone(tilde_xdg_archive.git_root)

            # Omitting XDG_CACHE_HOME falls back to injected HOME/.cache
            env_home_only = {"PATH": str(sys_bin), "HOME": str(fake_home)}
            default_xdg_archive = review.ReviewArchive.open(
                fake_home, fake_home / ".cache" / "cross-ai-review", env=env_home_only
            )
            self.assertIsNone(default_xdg_archive.git_root)

            # Omitting both XDG_CACHE_HOME and HOME fails closed inside non-Git cwd
            env_no_xdg_no_home = {"PATH": str(sys_bin)}
            with self.assertRaises(review.ReviewError) as ctx_no_xdg:
                review.ReviewArchive.open(
                    fake_home, fake_home / ".cache" / "cross-ai-review", env=env_no_xdg_no_home
                )
            self.assertIn("no XDG_CACHE_HOME or HOME", str(ctx_no_xdg.exception))

            # 2. Git subprocess env isolation & missing PATH rejection (never falls back to os.defpath)
            repo = root / "repo"
            repo.mkdir()
            self.assertEqual(_git(repo, "init").returncode, 0)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "app.py").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "init").returncode, 0)
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")

            shim_bin = root / "shim_bin"
            shim_bin.mkdir()
            _create_mock_bin(
                shim_bin,
                "codex",
                f"""
import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-git-env-sid"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat app.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
                shebang=f"#!{sys.executable}",
            )
            git_env_log = root / "git_env.jsonl"
            _create_mock_bin(
                shim_bin,
                "git",
                f"""
import json, os, sys
with open({str(git_env_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(dict(os.environ)) + "\\n")
os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])
""",
                shebang=f"#!{sys.executable}",
            )
            injected_git_env = {
                "PATH": str(shim_bin),
                "HOME": str(fake_home),
                "CUSTOM_ENV_TAG": "explicit-only",
            }
            cache_git = root / "cache_git"
            code_res = review.run_review(
                review.ReviewRequest(
                    proposal="Verify git subprocess env isolation.",
                    cwd=repo,
                    cache_dir=cache_git,
                    reviewer="codex",
                    host="agy",
                    mode="code",
                ),
                env=injected_git_env,
            )
            self.assertEqual(code_res.exit_code, 0)
            recorded_envs = [json.loads(line) for line in git_env_log.read_text(encoding="utf-8").splitlines()]
            self.assertGreaterEqual(len(recorded_envs), 4)
            expected_keys = set(injected_git_env.keys()) | {"GIT_OPTIONAL_LOCKS", "LC_ALL", "LANGUAGE"}
            for seen_env in recorded_envs:
                self.assertEqual(set(seen_env.keys()), expected_keys)
                self.assertEqual(seen_env["CUSTOM_ENV_TAG"], "explicit-only")
                self.assertEqual(seen_env["GIT_OPTIONAL_LOCKS"], "0")
                self.assertEqual(seen_env["LC_ALL"], "C")
                self.assertEqual(seen_env["LANGUAGE"], "C")

            # Missing PATH in injected env must fail Git lookup instead of falling back to os.defpath
            for missing_path_env in ({"HOME": str(fake_home)}, {"HOME": str(fake_home), "PATH": ""}):
                with self.subTest(missing_path_env=missing_path_env):
                    with self.assertRaises(review.ReviewError) as ctx_git_missing:
                        review.collect_git_snapshot(repo, env=missing_path_env)
                    self.assertIn("Failed to run Git", str(ctx_git_missing.exception))

            # 3. Injected GIT_CEILING_DIRECTORIES governs ancestor .git inspection & discovery
            parent_repo = root / "ceiling_parent"
            sub_work = parent_repo / "sub" / "work"
            sub_work.mkdir(parents=True)
            broken_target = root / "missing_git_target"
            os.symlink(broken_target, parent_repo / ".git")

            ceiling_env = {
                "PATH": str(sys_bin),
                "HOME": str(fake_home),
                "GIT_CEILING_DIRECTORIES": str(parent_repo / "sub"),
            }
            snap_ceiled, cov_ceiled = review.collect_git_snapshot(sub_work, env=ceiling_env)
            self.assertEqual(cov_ceiled, {"is_git_repo": False})
            self.assertIn("not inside a Git work tree", snap_ceiled)

            no_ceiling_env = {"PATH": str(sys_bin), "HOME": str(fake_home)}
            with self.assertRaises(review.ReviewError) as ctx_broken_git:
                review.collect_git_snapshot(sub_work, env=no_ceiling_env)
            self.assertIn("Broken or inaccessible Git metadata symlink", str(ctx_broken_git.exception))

    def test_zero_leakage_under_poisoned_ambient_process_environment(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_bin = _make_isolated_sys_bin(root / "sys_bin")

            # Poisoned ambient environment with hostile binaries, paths, git overrides, and sentinel
            poison_home = root / "poison_home"
            poison_bin = root / "poison_bin"
            poison_xdg = root / "poison_xdg"
            poison_cache = root / "poison_cache"
            poison_marker = root / "poison_triggered.log"
            for d in (poison_home, poison_bin, poison_xdg, poison_cache):
                d.mkdir(parents=True)

            poison_nvm_bin = poison_home / ".nvm" / "versions" / "node" / "v99.0.0" / "bin"
            poison_nvm_bin.mkdir(parents=True)
            poison_local_bin = poison_home / ".local" / "bin"
            poison_local_bin.mkdir(parents=True)
            for target_dir, name in (
                (poison_nvm_bin, "codex"),
                (poison_local_bin, "claude"),
                (poison_local_bin, "agy"),
                (poison_bin, "codex"),
                (poison_bin, "claude"),
                (poison_bin, "agy"),
                (poison_bin, "git"),
            ):
                _create_mock_bin(
                    target_dir,
                    name,
                    f"""
import sys
with open({str(poison_marker)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"POISONED:{{sys.argv[0]}}\\n")
sys.stderr.write("Poisoned binary executed\\n")
sys.exit(97)
""",
                )

            # Clean injected environment
            clean_home = root / "clean_home"
            clean_home.mkdir()
            clean_repo = clean_home / "repo"
            clean_repo.mkdir()
            self.assertEqual(_git(clean_repo, "init").returncode, 0)
            (clean_repo / "mod.py").write_text("v = 1\n", encoding="utf-8")
            self.assertEqual(_git(clean_repo, "add", "mod.py").returncode, 0)
            self.assertEqual(_git(clean_repo, "commit", "-m", "init").returncode, 0)
            (clean_repo / "mod.py").write_text("v = 2\n", encoding="utf-8")

            clean_nvm_bin = clean_home / ".nvm" / "versions" / "node" / "v22.14.0" / "bin"
            clean_nvm_bin.mkdir(parents=True)
            clean_local_bin = clean_home / ".local" / "bin"
            clean_local_bin.mkdir(parents=True)
            clean_git_bin = root / "clean_git_bin"
            clean_git_bin.mkdir()

            observed_env_log = root / "observed_clean_envs.jsonl"
            _create_mock_bin(
                clean_nvm_bin,
                "codex",
                f"""
import json, os, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
with open({str(observed_env_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "codex", "env": dict(os.environ)}}) + "\\n")
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "clean-codex-sid"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat mod.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
                shebang=f"#!{sys.executable}",
            )
            _create_mock_bin(
                clean_local_bin,
                "claude",
                f"""
import json, os, sys
if "--version" in sys.argv:
    print("2.1.335")
    sys.exit(0)
_ = sys.stdin.read()
with open({str(observed_env_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "claude", "env": dict(os.environ)}}) + "\\n")
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "clean-claude-sid", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
                shebang=f"#!{sys.executable}",
            )
            _create_mock_bin(
                clean_git_bin,
                "git",
                f"""
import json, os, sys
with open({str(observed_env_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "git", "env": dict(os.environ)}}) + "\\n")
os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])
""",
                shebang=f"#!{sys.executable}",
            )

            poisoned_ambient_env = {
                "PATH": f"{poison_bin}:{sys_bin}",
                "HOME": str(poison_home),
                "XDG_CACHE_HOME": str(poison_xdg),
                "CROSS_AI_REVIEW_CACHE_DIR": str(poison_cache),
                "GIT_DIR": "/nonexistent/poison_git_dir",
                "GIT_CEILING_DIRECTORIES": "/",
                "ANTIGRAVITY_AGENT": "1",
                "CODEX_THREAD_ID": "poison-codex",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_ENTRYPOINT": "poison",
                "CROSS_AI_REVIEW_HOST": "codex",
                "HOST_LEAK_SENTINEL": "poison-value",
            }
            clean_xdg_dir = clean_home / "xdg-ok"
            clean_xdg_dir.mkdir()

            child_script = """
import importlib.util, json, sys
review_py, clean_home, clean_git_bin, clean_xdg_dir = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("cross_ai_review", review_py)
mod = importlib.util.module_from_spec(spec)
sys.modules["cross_ai_review"] = mod
spec.loader.exec_module(mod)

clean_env = {
    "PATH": clean_git_bin,
    "HOME": clean_home,
    "XDG_CACHE_HOME": clean_xdg_dir,
}

res1 = mod.run_review(
    mod.ReviewRequest(
        proposal="Check full env isolation under poisoned process env.",
        cwd="~/repo",
        cache_dir=None,
        reviewer="codex,claude",
        host="agy",
        mode="code",
    ),
    env=clean_env,
)
assert res1.exit_code == 0, res1
assert res1.host == "agy"

res2 = mod.run_review(
    mod.ReviewRequest(
        proposal="Check non-Git XDG hygiene under poisoned process env.",
        cwd=clean_home,
        cache_dir="~/xdg-ok/archive",
        reviewer="claude",
        host="agy",
    ),
    env=clean_env,
)
assert res2.exit_code == 0, res2

probe = mod.probe_reviewers("~/.cache/cross-ai-review", env=clean_env)
print(json.dumps({
    "res1_archive_dir": str(res1.archive_dir),
    "res2_archive_dir": str(res2.archive_dir),
    "probe_cache_dir": str(probe.cache_dir),
    "probe_names": {r.name: r.binary_path for r in probe.reviewers},
}))
"""
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    child_script,
                    str(REVIEW_PY),
                    str(clean_home),
                    str(clean_git_bin),
                    str(clean_xdg_dir),
                ],
                env=poisoned_ambient_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(poison_marker.exists(), "Poisoned ambient binary/HOME/PATH leaked into run_review!")
            self.assertEqual(list(poison_cache.iterdir()), [])
            self.assertEqual(list(poison_xdg.iterdir()), [])

            summary = json.loads(proc.stdout)
            self.assertEqual(
                Path(summary["res1_archive_dir"]).parent.parent,
                (clean_home / ".cache" / "cross-ai-review").resolve(),
            )
            self.assertEqual(
                Path(summary["res2_archive_dir"]).parent.parent,
                (clean_xdg_dir / "archive").resolve(),
            )
            self.assertEqual(summary["probe_cache_dir"], str((clean_home / ".cache" / "cross-ai-review").resolve()))
            self.assertEqual(summary["probe_names"]["codex"], str((clean_nvm_bin / "codex").resolve()))
            self.assertEqual(summary["probe_names"]["claude"], str((clean_local_bin / "claude").resolve()))
            self.assertIsNone(summary["probe_names"]["agy"])

            logged_entries = [json.loads(line) for line in observed_env_log.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(e["tool"] == "codex" for e in logged_entries))
            self.assertTrue(any(e["tool"] == "claude" for e in logged_entries))
            self.assertTrue(any(e["tool"] == "git" for e in logged_entries))
            for entry in logged_entries:
                seen_env = entry["env"]
                self.assertNotIn("HOST_LEAK_SENTINEL", seen_env)
                self.assertNotIn("GIT_DIR", seen_env)
                self.assertNotIn("GIT_CEILING_DIRECTORIES", seen_env)
                self.assertNotIn("ANTIGRAVITY_AGENT", seen_env)
                self.assertNotIn("CODEX_THREAD_ID", seen_env)
                self.assertNotIn("CLAUDECODE", seen_env)
                self.assertEqual(seen_env["HOME"], str(clean_home))
                self.assertEqual(seen_env["XDG_CACHE_HOME"], str(clean_xdg_dir))


@contextmanager
def _open_fifo_rw(path: Path) -> Iterator[int]:
    """Open a FIFO read-write non-blocking and guarantee closing it on exit."""
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        yield fd
    finally:
        os.close(fd)


def _wait_fifo_line(fifo_fd: int, *, timeout: float = 5.0) -> str:
    """Read a non-empty line from an O_RDWR | O_NONBLOCK FIFO within timeout."""
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        remaining = max(0.01, min(0.1, deadline - time.monotonic()))
        readable, _, _ = select.select([fifo_fd], [], [], remaining)
        if readable:
            try:
                chunk = os.read(fifo_fd, 4096)
            except BlockingIOError:
                chunk = b""
            if chunk:
                buf.extend(chunk)
                if b"\n" in buf:
                    return buf.decode("utf-8", errors="replace").splitlines()[0]
    if buf:
        return buf.decode("utf-8", errors="replace").strip()
    raise AssertionError(f"Timed out after {timeout}s waiting for FIFO readiness")


def _assert_pid_dead(pid: int, *, timeout: float = 2.0) -> None:
    """Poll briefly for kernel reaping before asserting ProcessLookupError."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    raise AssertionError(f"Process {pid} is still alive")


def _kill_pids_quiet(pids: Iterable[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


class RunReviewMatrixIntegrationTests(unittest.TestCase):
    def test_per_reviewer_fake_executable_integration_and_env_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_bin = _make_isolated_sys_bin(root / "sys_bin")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_home = root / "home"
            fake_home.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            invocations_log = root / "invocations.jsonl"

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, os, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
stdin_data = sys.stdin.read()
with open({str(invocations_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"reviewer": "codex", "argv": sys.argv, "stdin": stdin_data, "env": dict(os.environ)}}) + "\\n")
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-int-sid"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
                shebang=f"#!{sys.executable}",
            )
            _create_mock_bin(
                bin_dir,
                "claude",
                f"""
import json, os, sys
if "--version" in sys.argv:
    print("2.1.335")
    sys.exit(0)
stdin_data = sys.stdin.read()
with open({str(invocations_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"reviewer": "claude", "argv": sys.argv, "stdin": stdin_data, "env": dict(os.environ)}}) + "\\n")
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "claude-int-sid", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
                shebang=f"#!{sys.executable}",
            )
            _create_mock_bin(
                bin_dir,
                "agy",
                f"""
import json, os, sys
if "--version" in sys.argv:
    print("1.6.3")
    sys.exit(0)
stdin_data = sys.stdin.read()
with open({str(invocations_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"reviewer": "agy", "argv": sys.argv, "stdin": stdin_data, "env": dict(os.environ)}}) + "\\n")
print(json.dumps({{
    "status": "SUCCESS", "conversation_id": "agy-int-sid",
    "response": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
                shebang=f"#!{sys.executable}",
            )

            rich_env = {
                "PATH": f"{bin_dir}:{sys_bin}",
                "HOME": str(fake_home),
                "LC_CTYPE": "C.UTF-8",
                "ANTIGRAVITY_AGENT": "1",
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                "CODEX_THREAD_ID": "t-rich-1",
                "CODEX_CI": "1",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_ENTRYPOINT": "cli",
                "HTTPS_PROXY": "http://127.0.0.1:7890",
            }
            expected_path_prefix = f"{bin_dir.resolve()}:"

            # 1. Codex fake-executable integration & env filtering
            res_codex = review.run_review(
                review.ReviewRequest(
                    proposal="Codex integration check.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex",
                    host="agy",
                ),
                env=rich_env,
            )
            self.assertEqual(res_codex.exit_code, 0)
            codex_out = res_codex.outcomes[0]
            self.assertEqual(codex_out.name, "codex")
            self.assertEqual(codex_out.payload_file, "payload.md")
            self.assertEqual(codex_out.repo_verification, "observed_tool_read")
            self.assertEqual(codex_out.session_id, "codex-int-sid")
            codex_inv = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(codex_inv["reviewer"], "codex")
            self.assertIn("-s", codex_inv["argv"])
            self.assertEqual(codex_inv["argv"][codex_inv["argv"].index("-s") + 1], "read-only")
            self.assertIn("--skip-git-repo-check", codex_inv["argv"])
            self.assertIn("--ignore-rules", codex_inv["argv"])
            self.assertEqual(codex_inv["stdin"], (res_codex.archive_dir / "payload.md").read_text(encoding="utf-8"))
            self.assertTrue(codex_inv["env"]["PATH"].startswith(expected_path_prefix))
            self.assertEqual(
                set(codex_inv["env"].keys()),
                set(rich_env.keys()) - {"ANTIGRAVITY_AGENT", "ANTIGRAVITY_LS_ADDRESS", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"},
            )
            self.assertEqual(codex_inv["env"]["CODEX_THREAD_ID"], "t-rich-1")
            self.assertEqual(codex_inv["env"]["CODEX_CI"], "1")
            self.assertEqual(codex_inv["env"]["HTTPS_PROXY"], "http://127.0.0.1:7890")

            # 2. Claude fake-executable integration (default & isolated + allow_self) & env filtering
            res_claude = review.run_review(
                review.ReviewRequest(
                    proposal="Claude default integration check.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="claude",
                    host="agy",
                ),
                env=rich_env,
            )
            self.assertEqual(res_claude.exit_code, 0)
            claude_out = res_claude.outcomes[0]
            self.assertEqual(claude_out.name, "claude")
            self.assertEqual(claude_out.payload_file, "payload.md")
            self.assertEqual(claude_out.session_id, "claude-int-sid")
            claude_inv = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(claude_inv["reviewer"], "claude")
            self.assertIn("--setting-sources", claude_inv["argv"])
            self.assertNotIn("--restricted", claude_inv["argv"])
            self.assertIn("--permission-mode", claude_inv["argv"])
            self.assertEqual(claude_inv["argv"][claude_inv["argv"].index("--permission-mode") + 1], "plan")
            self.assertEqual(claude_inv["stdin"], (res_claude.archive_dir / "payload.md").read_text(encoding="utf-8"))
            self.assertTrue(claude_inv["env"]["PATH"].startswith(expected_path_prefix))
            self.assertEqual(
                set(claude_inv["env"].keys()),
                set(rich_env.keys()) - {"ANTIGRAVITY_AGENT", "ANTIGRAVITY_LS_ADDRESS", "CODEX_THREAD_ID", "CODEX_CI", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"},
            )
            self.assertEqual(claude_inv["env"]["HTTPS_PROXY"], "http://127.0.0.1:7890")

            res_claude_iso = review.run_review(
                review.ReviewRequest(
                    proposal="Claude isolated self-review check.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="claude",
                    host="claude",
                    allow_self=True,
                    isolated=True,
                ),
                env=rich_env,
            )
            self.assertEqual(res_claude_iso.exit_code, 0)
            self.assertTrue(res_claude_iso.isolated)
            claude_iso_inv = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertIn("--restricted", claude_iso_inv["argv"])
            self.assertNotIn("--setting-sources", claude_iso_inv["argv"])
            self.assertNotIn("CLAUDECODE", claude_iso_inv["env"])
            self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", claude_iso_inv["env"])

            # 3. Agy fake-executable integration & env filtering
            res_agy = review.run_review(
                review.ReviewRequest(
                    proposal="Agy integration check.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="agy",
                    host="codex",
                ),
                env=rich_env,
            )
            self.assertEqual(res_agy.exit_code, 0)
            agy_out = res_agy.outcomes[0]
            self.assertEqual(agy_out.name, "agy")
            self.assertEqual(agy_out.payload_file, "payload-agy.md")
            self.assertEqual(agy_out.session_id, "agy-int-sid")
            agy_inv = json.loads(invocations_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(agy_inv["reviewer"], "agy")
            self.assertEqual(agy_inv["stdin"], "")
            self.assertIn("--mode", agy_inv["argv"])
            self.assertEqual(agy_inv["argv"][agy_inv["argv"].index("--mode") + 1], "plan")
            self.assertIn("--sandbox", agy_inv["argv"])
            self.assertEqual(agy_inv["argv"][agy_inv["argv"].index("--settings") + 1], '{"permissions":{"deny":["command"]}}')
            common_payload = (res_agy.archive_dir / "payload.md").read_text(encoding="utf-8")
            agy_payload = (res_agy.archive_dir / "payload-agy.md").read_text(encoding="utf-8")
            self.assertFalse(common_payload.startswith(review.AGY_HEADLESS_TOOL_NOTE))
            self.assertEqual(agy_payload, review.AGY_HEADLESS_TOOL_NOTE + common_payload)
            self.assertEqual(agy_inv["argv"][agy_inv["argv"].index("-p") + 1], agy_payload)
            self.assertTrue(agy_inv["env"]["PATH"].startswith(expected_path_prefix))
            self.assertEqual(
                set(agy_inv["env"].keys()),
                set(rich_env.keys()) - {"CODEX_THREAD_ID", "CODEX_CI", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"},
            )
            self.assertEqual(agy_inv["env"]["ANTIGRAVITY_AGENT"], "1")
            self.assertEqual(agy_inv["env"]["ANTIGRAVITY_LS_ADDRESS"], "127.0.0.1:9999")
            self.assertEqual(agy_inv["env"]["HTTPS_PROXY"], "http://127.0.0.1:7890")

    def test_parallel_reviewers_receive_full_independent_stdin_and_handle_partial_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_bin = _make_isolated_sys_bin(root / "sys_bin")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            env = _clean_host_env(bin_dir, home_dir=root, system_path=str(sys_bin))

            # 1. Parallel independent >150 KiB stdin delivery to codex & claude
            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import hashlib, json, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
data = sys.stdin.buffer.read()
time.sleep(0.05)
digest = hashlib.sha256(data).hexdigest()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r} + f"\\nLEN={{len(data)}} SHA={{digest}}\\n")
print(json.dumps({{"type": "thread.started", "thread_id": "t-par-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
                shebang=f"#!{sys.executable}",
            )
            _create_mock_bin(
                bin_dir,
                "claude",
                f"""
import hashlib, json, sys, time
if "--version" in sys.argv:
    print("2.1.335")
    sys.exit(0)
time.sleep(0.02)
data = sys.stdin.buffer.read()
digest = hashlib.sha256(data).hexdigest()
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "c-par-1",
    "result": {VALID_FIVE_SECTION_REVIEW!r} + f"\\nLEN={{len(data)}} SHA={{digest}}\\n"
}}))
""",
                shebang=f"#!{sys.executable}",
            )

            big_proposal = "Line of technical proposal.\n" * 6000
            par_res = review.run_review(
                review.ReviewRequest(
                    proposal=big_proposal,
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex,claude",
                    host="agy",
                ),
                env=env,
            )
            self.assertEqual(par_res.exit_code, 0)
            payload_bytes = (par_res.archive_dir / "payload.md").read_bytes()
            expected_sig = f"LEN={len(payload_bytes)} SHA={hashlib.sha256(payload_bytes).hexdigest()}"
            self.assertIn(expected_sig, par_res.responses["codex"])
            self.assertIn(expected_sig, par_res.responses["claude"])

            # 2. Parallel timeout pgid cleanup + partial failure exit code 2 (synchronized via FIFOs)
            started_fifo = root / "started.fifo"
            gc_ready_fifo = root / "gc_ready.fifo"
            os.mkfifo(started_fifo)
            os.mkfifo(gc_ready_fifo)

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, os, subprocess, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
gc_code = (
    "import sys, time; "
    "fh = open(sys.argv[1], 'w', encoding='utf-8'); fh.write('OK\\\\n'); fh.close(); "
    "time.sleep(60)"
)
gc = subprocess.Popen([sys.executable, "-c", gc_code, {str(gc_ready_fifo)!r}])
with open({str(gc_ready_fifo)!r}, "r", encoding="utf-8") as gfh:
    _ = gfh.read()
with open({str(started_fifo)!r}, "w", encoding="utf-8") as sfh:
    sfh.write(json.dumps({{"child_pid": os.getpid(), "grandchild_pid": gc.pid}}) + "\\n")
    sfh.flush()
time.sleep(60)
""",
                shebang=f"#!{sys.executable}",
            )

            pids: list[int] = []
            with ExitStack() as stack:
                started_fd = stack.enter_context(_open_fifo_rw(started_fifo))
                stack.callback(_kill_pids_quiet, pids)

                timeout_res = review.run_review(
                    review.ReviewRequest(
                        proposal="Parallel timeout partial failure check.",
                        cwd=cwd,
                        cache_dir=cache,
                        reviewer="codex,claude",
                        host="agy",
                        timeout=1,
                    ),
                    env=env,
                )
                ready_data = json.loads(_wait_fifo_line(started_fd, timeout=2.0))
                pids.extend([int(ready_data["child_pid"]), int(ready_data["grandchild_pid"])])

            self.assertEqual(timeout_res.exit_code, 2)
            by_name = {o.name: o for o in timeout_res.outcomes}
            self.assertEqual(by_name["codex"].status, "error")
            self.assertEqual(by_name["codex"].exit_code, 124)
            self.assertFalse(by_name["codex"].resumable)
            self.assertIn("timed out after 1s", by_name["codex"].error or "")
            self.assertEqual(by_name["claude"].status, "ok")
            self.assertTrue(by_name["claude"].resumable)
            self.assertEqual(os.readlink(cache / "latest"), os.path.join("runs", timeout_res.run_id))
            _assert_pid_dead(int(ready_data["child_pid"]))
            _assert_pid_dead(int(ready_data["grandchild_pid"]))



