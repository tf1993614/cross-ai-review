#!/usr/bin/env python3
"""Offline seam tests for programmatic run_review and shared split preflight validation."""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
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


def _create_mock_bin(directory: Path, name: str, script_body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/usr/bin/env python3\n{script_body}\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _clean_env(bin_dir: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(bin_dir.parent),
    }
    env.update(extra)
    return env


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

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-tid-fresh"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "cat a.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            env = _clean_env(bin_dir)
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
            self.assertTrue(outcome.resumable)
            self.assertEqual(outcome.session_id, "codex-tid-fresh")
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

    def test_partial_and_total_failure_exit_codes_and_conditional_latest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
_ = sys.stdin.read()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-partial-1"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            _create_mock_bin(
                bin_dir,
                "claude",
                """
import json, sys
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
_ = sys.stdin.read()
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": True,
    "session_id": "cl-fail", "result": "Failed to authenticate: OAuth session expired"
}))
sys.exit(1)
""",
            )
            env = _clean_env(bin_dir)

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

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
_ = sys.stdin.read()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-code-1"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            env = _clean_env(bin_dir)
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
            started_flag = root / "started.txt"

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
open({str(spawned)!r}, "w").write("SPAWNED")
open({str(started_flag)!r}, "w").write("READY")
time.sleep(30)
""",
            )
            env = _clean_env(bin_dir)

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

            # 2. Mid-flight cancel_event terminates running process cleanly
            mid_ev = threading.Event()

            def _trigger_cancel() -> None:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if started_flag.exists():
                        mid_ev.set()
                        return
                    time.sleep(0.02)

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

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
_ = sys.stdin.read()
with open({str(cmd_log)!r}, "a") as f:
    f.write(json.dumps({{"backend": "codex", "argv": sys.argv}}) + "\\n")
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-sid-1"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            _create_mock_bin(
                bin_dir,
                "claude",
                f"""
import json, sys
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
_ = sys.stdin.read()
with open({str(cmd_log)!r}, "a") as f:
    f.write(json.dumps({{"backend": "claude", "argv": sys.argv}}) + "\\n")
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "claude-sid-1", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
            )
            env = _clean_env(bin_dir)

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
                if json.loads(line)["backend"] == "claude"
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
                if json.loads(line)["backend"] == "codex"
            ][-1]
            self.assertLess(cx_argv.index("-p"), cx_argv.index("resume"))
            self.assertEqual(cx_argv[cx_argv.index("-p") + 1], "deepseek")
            self.assertIn("codex-sid-1", cx_argv)

            # 3. Multi-reviewer partial failure then resume with reviewer="all" skips failed reviewer
            _create_mock_bin(
                bin_dir,
                "claude",
                f"""
import json, sys
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
_ = sys.stdin.read()
with open({str(cmd_log)!r}, "a") as f:
    f.write(json.dumps({{"backend": "claude", "argv": sys.argv}}) + "\\n")
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": True,
    "session_id": "cl-err", "result": "Failed to authenticate: expired"
}}))
sys.exit(1)
""",
            )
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
            self.assertEqual([entry["backend"] for entry in new_invocations], ["codex"])


class SharedPreflightPolicyTests(unittest.TestCase):
    def _setup_fake_clis(self, bin_dir: Path, *, spawn_log: Path | None = None) -> None:
        log_stmt = (
            f'open({str(spawn_log)!r}, "a").write(sys.argv[0] + "\\n")'
            if spawn_log is not None
            else ""
        )
        _create_mock_bin(
            bin_dir,
            "codex",
            f"""
import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
{log_stmt}
_ = sys.stdin.read()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "cx-1"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
        )
        _create_mock_bin(
            bin_dir,
            "claude",
            f"""
import json, sys
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
{log_stmt}
_ = sys.stdin.read()
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "cl-1", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
        )
        _create_mock_bin(
            bin_dir,
            "agy",
            f"""
import json, sys
if "--version" in sys.argv:
    print("1.6.3"); sys.exit(0)
{log_stmt}
print(json.dumps({{
    "status": "SUCCESS", "conversation_id": "agy-1",
    "response": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
        )

    def test_host_conflict_self_review_and_routing_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            self._setup_fake_clis(bin_dir)

            conflict_env = _clean_env(bin_dir, ANTIGRAVITY_AGENT="1", CODEX_THREAD_ID="t1")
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

            clean_env = _clean_env(bin_dir)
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
            self._setup_fake_clis(bin_dir)
            env = _clean_env(bin_dir)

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
            self._setup_fake_clis(bin_dir)
            env = _clean_env(bin_dir)

            # Seed parent run with codex (resumable, profile="deepseek") + claude (failed)
            _create_mock_bin(
                bin_dir,
                "claude",
                """
import json, sys
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
_ = sys.stdin.read()
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": True,
    "session_id": "cl-bad", "result": "Failed to authenticate: expired"
}))
sys.exit(1)
""",
            )
            parent_res = review.run_review(
                review.ReviewRequest(
                    proposal="Seed parent",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex,claude",
                    host="agy",
                    profile=None,
                ),
                env=env,
            )
            parent_id = parent_res.run_id

            resume_errors: list[tuple[Any, str]] = [
                (
                    review.ReviewRequest(proposal="f", cwd=cwd, cache_dir=cache, host="agy", resume="codex:cx-1"),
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
            self._setup_fake_clis(bin_dir, spawn_log=spawn_log)
            env = _clean_env(bin_dir)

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
            # Create a tracked modification whose diff pushes assembled prompt over AGY_MAX_PROMPT_BYTES
            big_lines = "\n".join(f"line-{i:05d}-" + ("x" * 60) for i in range(900)) + "\n"
            (repo / "big.txt").write_text("base\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "big.txt").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "add big").returncode, 0)
            (repo / "big.txt").write_text(big_lines, encoding="utf-8")

            # Use a proposal slightly under AGY_MAX_PROMPT_BYTES so Git diff pushes it over the cap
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
    def _create_versioned_clis(self, bin_dir: Path, *, version_log: Path) -> None:
        _create_mock_bin(
            bin_dir,
            "codex",
            f"""
import json, sys
if "--version" in sys.argv:
    open({str(version_log)!r}, "a").write("codex\\n")
    print("codex-cli 0.179.0"); sys.exit(0)
_ = sys.stdin.read()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "cli-codex-1"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
        )
        _create_mock_bin(
            bin_dir,
            "claude",
            f"""
import json, sys
if "--version" in sys.argv:
    open({str(version_log)!r}, "a").write("claude\\n")
    print("2.1.335"); sys.exit(0)
_ = sys.stdin.read()
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "cli-claude-1", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
        )
        _create_mock_bin(
            bin_dir,
            "agy",
            f"""
import json, sys
if "--version" in sys.argv:
    open({str(version_log)!r}, "a").write("agy\\n")
    print("1.6.3"); sys.exit(0)
print(json.dumps({{
    "status": "SUCCESS", "conversation_id": "cli-agy-1",
    "response": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
        )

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
            version_log = root / "versions.log"
            self._create_versioned_clis(bin_dir, version_log=version_log)

            # Seed one parent run with codex (resumable, profile="deepseek") + claude (failed)
            _create_mock_bin(
                bin_dir,
                "claude",
                """
import json, sys
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
_ = sys.stdin.read()
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": True,
    "session_id": "cl-fail", "result": "Failed to authenticate: expired"
}))
sys.exit(1)
""",
            )
            seed_res = review.run_review(
                review.ReviewRequest(
                    proposal="Seed parent",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex,claude",
                    host="agy",
                ),
                env=_clean_env(bin_dir),
            )
            parent_id = seed_res.run_id

            base_env = {
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "HOME": str(fake_home),
                "ANTIGRAVITY_AGENT": "",
                "ANTIGRAVITY_CONVERSATION_ID": "",
                "CODEX_THREAD_ID": "",
                "CODEX_SESSION_ID": "",
                "CODEX_SANDBOX": "",
                "CLAUDECODE": "",
                "CLAUDE_CODE_ENTRYPOINT": "",
                "CROSS_AI_REVIEW_HOST": "",
            }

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
                # --effort choices & Agy effort-requires-model (critical: checked BEFORE reading input!)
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
            _create_mock_bin(
                bin_dir,
                "agy",
                f"""
import sys
if "--version" in sys.argv:
    print("1.6.3"); sys.exit(0)
open({str(spawned)!r}, "w").write("SPAWNED")
""",
            )
            oversized_file = root / "oversized.md"
            oversized_file.write_text("a" * review.AGY_MAX_PROMPT_BYTES, encoding="utf-8")

            with mock.patch.dict(
                os.environ,
                {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(root)},
                clear=False,
            ):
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
            self._create_versioned_clis(bin_dir, version_log=version_log)

            test_env = {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "HOME": str(root),
                "ANTIGRAVITY_AGENT": "1",
                "CODEX_THREAD_ID": "",
                "CODEX_SESSION_ID": "",
                "CODEX_SANDBOX": "",
                "CLAUDECODE": "",
                "CLAUDE_CODE_ENTRYPOINT": "",
                "CROSS_AI_REVIEW_HOST": "",
            }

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
                _create_mock_bin(
                    bin_dir,
                    "claude",
                    """
import json, sys
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
_ = sys.stdin.read()
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": True,
    "session_id": "cl-err", "result": "Failed to authenticate: expired"
}))
sys.exit(1)
""",
                )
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
