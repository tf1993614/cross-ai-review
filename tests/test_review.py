#!/usr/bin/env python3
"""Offline unit & local integration test suite for cross-ai-review."""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
REVIEW_PY = REPO_ROOT / "skills" / "cross-ai-review" / "scripts" / "review.py"
INSTALL_SH = REPO_ROOT / "install.sh"

_spec = importlib.util.spec_from_file_location("cross_ai_review", REVIEW_PY)
assert _spec is not None and _spec.loader is not None
review = importlib.util.module_from_spec(_spec)
sys.modules["cross_ai_review"] = review
_spec.loader.exec_module(review)


VALID_FIVE_SECTION_REVIEW = """## Verdict
APPROVE_WITH_COMMENTS - Looks solid after verifying target files.

## Blocking Issues
None.

## Risks & Hidden Assumptions
- Verified paths exist under cwd.

## Simpler Alternatives
- Keep single helper function.

## Actionable Revisions
1. [P2] Add inline docstring.
"""


def _git(cwd: Path, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _create_mock_bin(directory: Path, name: str, script_body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/usr/bin/env python3\n{script_body}\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


class HostEnvAndGateTests(unittest.TestCase):
    def test_conflicting_host_env_fails_unless_explicit(self) -> None:
        env = {"ANTIGRAVITY_AGENT": "1", "CODEX_THREAD_ID": "abc"}
        with self.assertRaises(review.ReviewError) as ctx:
            review.detect_host("auto", env)
        self.assertIn("Conflicting host", str(ctx.exception))
        self.assertEqual(review.detect_host("agy", env), "agy")

    def test_per_backend_env_isolation(self) -> None:
        base = {
            "PATH": "/usr/bin:/bin",
            "ANTIGRAVITY_AGENT": "1",
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
            "CODEX_THREAD_ID": "t1",
            "CODEX_CI": "1",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
        }
        fake_bin = Path("/opt/custom/bin/tool")

        codex_env = review.build_child_env("codex", fake_bin, base)
        self.assertTrue(codex_env["PATH"].startswith("/opt/custom/bin:"))
        self.assertNotIn("ANTIGRAVITY_AGENT", codex_env)
        self.assertNotIn("ANTIGRAVITY_LS_ADDRESS", codex_env)
        self.assertIn("CODEX_THREAD_ID", codex_env)
        self.assertNotIn("CLAUDECODE", codex_env)
        self.assertEqual(codex_env["HTTPS_PROXY"], "http://127.0.0.1:7890")

        agy_env = review.build_child_env("agy", fake_bin, base)
        self.assertEqual(agy_env["ANTIGRAVITY_AGENT"], "1")
        self.assertEqual(agy_env["ANTIGRAVITY_LS_ADDRESS"], "127.0.0.1:9999")
        self.assertNotIn("CODEX_THREAD_ID", agy_env)
        self.assertNotIn("CODEX_CI", agy_env)
        self.assertNotIn("CLAUDECODE", agy_env)

        claude_env = review.build_child_env("claude", fake_bin, base)
        self.assertNotIn("ANTIGRAVITY_AGENT", claude_env)
        self.assertNotIn("CODEX_THREAD_ID", claude_env)
        self.assertNotIn("CLAUDECODE", claude_env)

    def test_auto_routing_and_version_attestation_gate(self) -> None:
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
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-tid-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "cat foo"}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{}}}}))
""",
            )
            env_patch = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "ANTIGRAVITY_AGENT": "1"}
            for k in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_SANDBOX", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
                env_patch[k] = ""

            with mock.patch.dict(os.environ, env_patch, clear=False):
                # Missing attestation rejects --reviewer auto before creating any archive dirs
                with mock.patch("sys.stdin", io.StringIO("Test plan")):
                    with self.assertRaises(review.ReviewError) as ctx:
                        review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache)])
                    self.assertIn("no matching live smoke attestation", str(ctx.exception))
                self.assertFalse(cache.exists())

                # Explicit --reviewer codex succeeds even without attestation (warns & marks smoke_attested=False)
                with mock.patch("sys.stdin", io.StringIO("Test plan")):
                    rc = review.main(["--host", "agy", "--reviewer", "codex", "--cwd", str(cwd), "--cache-dir", str(cache)])
                    self.assertEqual(rc, 0)

                # Write drifted attestation version -> auto still rejects
                review.ReviewArchive.record_attestation(cache, "codex", "codex-cli 0.178.0", bin_dir / "codex", {})
                with mock.patch("sys.stdin", io.StringIO("Test plan")):
                    with self.assertRaises(review.ReviewError):
                        review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache)])

                # Matching version -> auto passes!
                review.ReviewArchive.record_attestation(cache, "codex", "codex-cli 0.179.0", bin_dir / "codex", {})
                with mock.patch("sys.stdin", io.StringIO("Test plan")):
                    rc = review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache)])
                    self.assertEqual(rc, 0)


class ResultValidityAndAdapterTests(unittest.TestCase):
    def test_orthogonal_states_and_refusal_detection(self) -> None:
        # 1. Refusal without headings -> invalid, non-resumable
        res = review.evaluate_review_result(
            review.ParsedBackendOutput(
                text="Permission denied: I cannot review files.",
                session_id="sid-1",
                execution_ok=True,
                repo_verification="unverified",
                actual_model=None,
            ),
            is_resume=False,
            mode="plan",
        )
        self.assertEqual(res["review_valid"], "invalid")
        self.assertFalse(res["resumable"])
        self.assertEqual(res["status"], "error")

        # 2. All 5 headings present yet explicitly claims inability to read repo + unverified -> invalid
        inability_text = VALID_FIVE_SECTION_REVIEW.replace("Looks solid", "Unable to read the repository files")
        res2 = review.evaluate_review_result(
            review.ParsedBackendOutput(
                text=inability_text,
                session_id="sid-2",
                execution_ok=True,
                repo_verification="unverified",
                actual_model=None,
            ),
            is_resume=False,
            mode="plan",
        )
        self.assertEqual(res2["review_valid"], "invalid")
        self.assertFalse(res2["resumable"])

        # 3. Missing rubric heading -> suspect, resumable if session_id present
        res3 = review.evaluate_review_result(
            review.ParsedBackendOutput(
                text="## Verdict\nREVISE - missing other sections.",
                session_id="sid-3",
                execution_ok=True,
                repo_verification="observed_tool_read",
                actual_model=None,
            ),
            is_resume=False,
            mode="plan",
        )
        self.assertEqual(res3["review_valid"], "suspect")
        self.assertEqual(res3["status"], "ok_with_warnings")
        self.assertTrue(res3["resumable"])

        # 4. Missing session_id -> non-resumable even if valid
        res4 = review.evaluate_review_result(
            review.ParsedBackendOutput(
                text=VALID_FIVE_SECTION_REVIEW,
                session_id=None,
                execution_ok=True,
                repo_verification="observed_tool_read",
                actual_model=None,
            ),
            is_resume=False,
            mode="plan",
        )
        self.assertEqual(res4["review_valid"], "valid")
        self.assertFalse(res4["resumable"])

    def test_backend_parsers_catch_silent_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # Codex missing turn.completed -> execution_ok=False
            raw_c = d / "raw-codex.jsonl"
            err_c = d / "err-codex.log"
            last_c = d / "last-codex.md"
            raw_c.write_text(json.dumps({"type": "thread.started", "thread_id": "t1"}) + "\n", encoding="utf-8")
            err_c.write_text("", encoding="utf-8")
            last_c.write_text(VALID_FIVE_SECTION_REVIEW, encoding="utf-8")
            p_codex = review.ADAPTERS["codex"].parse_output(rc=0, raw_path=raw_c, stderr_path=err_c, out_msg_path=last_c)
            self.assertFalse(p_codex.execution_ok)
            self.assertIn("turn.completed", p_codex.error_detail or "")

            # Claude subtype=success yet is_error=True -> execution_ok=False
            raw_cl = d / "raw-claude.json"
            err_cl = d / "err-claude.log"
            raw_cl.write_text(
                json.dumps({"type": "result", "subtype": "success", "is_error": True, "session_id": "s1", "result": "OAuth expired"}),
                encoding="utf-8",
            )
            err_cl.write_text("", encoding="utf-8")
            p_cl = review.ADAPTERS["claude"].parse_output(rc=1, raw_path=raw_cl, stderr_path=err_cl, out_msg_path=d / "x")
            self.assertFalse(p_cl.execution_ok)

            # Agy status=SUCCESS with empty response + denied_actions -> execution_ok=False & denials recorded
            raw_a = d / "raw-agy.json"
            err_a = d / "err-agy.log"
            raw_a.write_text(
                json.dumps({
                    "conversation_id": "c1",
                    "status": "SUCCESS",
                    "response": "   ",
                    "denied_actions": [{"action": "command", "display_name": "Bash"}],
                }),
                encoding="utf-8",
            )
            err_a.write_text("tool auto-denied", encoding="utf-8")
            p_agy = review.ADAPTERS["agy"].parse_output(rc=0, raw_path=raw_a, stderr_path=err_a, out_msg_path=d / "y")
            self.assertFalse(p_agy.execution_ok)
            self.assertEqual(p_agy.permission_denials, [{"action": "command", "display_name": "Bash"}])
            self.assertIn("denied_actions", p_agy.error_detail or "")

    def test_agy_exact_byte_boundary_and_flags(self) -> None:
        adapter = review.ADAPTERS["agy"]
        prefix_bytes = len(review.AGY_HEADLESS_TOOL_NOTE.encode("utf-8"))
        ok_prompt = "a" * (review.AGY_MAX_PROMPT_BYTES - prefix_bytes)
        too_big = "a" * (review.AGY_MAX_PROMPT_BYTES - prefix_bytes + 1)
        self.assertEqual(len(adapter.format_prompt(ok_prompt).encode("utf-8")), review.AGY_MAX_PROMPT_BYTES)
        self.assertEqual(len(adapter.format_prompt(too_big).encode("utf-8")), review.AGY_MAX_PROMPT_BYTES + 1)

        adapter.validate_inputs(assembled_prompt=ok_prompt, model=None, effort=None, profile=None, isolated=False)
        with self.assertRaises(review.ReviewError):
            adapter.validate_inputs(assembled_prompt=too_big, model=None, effort=None, profile=None, isolated=False)
        with self.assertRaises(review.ReviewError):
            adapter.validate_inputs(assembled_prompt="hello", model=None, effort="low", profile=None, isolated=False)

        cmd = adapter.build_command(
            bin_path=Path("/usr/bin/agy"),
            resolved_cwd=Path("/tmp"),
            out_msg_path=Path("/tmp/x"),
            assembled_prompt="hi",
            model="gemini-4-neon-high",
            effort="low",
            profile=None,
            isolated=False,
            timeout=120,
            session_id="conv-1",
        )
        self.assertNotIn("--disable-slash-commands", cmd)
        self.assertIn("--mode", cmd)
        self.assertIn("--sandbox", cmd)
        self.assertIn("--settings", cmd)
        self.assertEqual(cmd[cmd.index("--settings") + 1], '{"permissions":{"deny":["command"]}}')
        self.assertEqual(cmd[-2], "-p")
        self.assertEqual(cmd[-1], f"{review.AGY_HEADLESS_TOOL_NOTE}hi")

        # Verify end-to-end main() rejects oversized payload BEFORE spawning agy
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
            oversized_raw = "a" * review.AGY_MAX_PROMPT_BYTES
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", io.StringIO(oversized_raw)):
                    with self.assertRaises(review.ReviewError):
                        review.main(["--host", "codex", "--reviewer", "agy", "--cwd", str(cwd), "--cache-dir", str(cache)])
            self.assertFalse(spawned.exists(), "agy process must not be spawned when assembled prompt exceeds 102400 bytes")


class ParallelStdinAndLifecycleTests(unittest.TestCase):
    def test_parallel_reviewers_receive_full_independent_stdin(self) -> None:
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
import hashlib, json, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
data = sys.stdin.buffer.read()
time.sleep(0.05)
digest = hashlib.sha256(data).hexdigest()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r} + f"\\nLEN={{len(data)}} SHA={{digest}}\\n")
print(json.dumps({{"type": "thread.started", "thread_id": "t-par-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            _create_mock_bin(
                bin_dir,
                "claude",
                f"""
import hashlib, json, sys, time
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
time.sleep(0.02)
data = sys.stdin.buffer.read()
digest = hashlib.sha256(data).hexdigest()
print(json.dumps({{
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": "c-par-1",
    "result": {VALID_FIVE_SECTION_REVIEW!r} + f"\\nLEN={{len(data)}} SHA={{digest}}\\n"
}}))
""",
            )

            big_proposal = "Line of technical proposal.\n" * 6000  # >150 KiB
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", io.StringIO(big_proposal)):
                    buf = io.StringIO()
                    with mock.patch("sys.stdout", buf):
                        rc = review.main(
                            [
                                "--host",
                                "agy",
                                "--reviewer",
                                "codex,claude",
                                "--cwd",
                                str(cwd),
                                "--cache-dir",
                                str(cache),
                                "--json",
                            ]
                        )
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            c_resp = out["responses"]["codex"]
            cl_resp = out["responses"]["claude"]
            self.assertEqual(
                [l for l in c_resp.splitlines() if l.startswith("LEN=")][0],
                [l for l in cl_resp.splitlines() if l.startswith("LEN=")][0],
            )
            self.assertIn(f"LEN={len((cache / 'runs' / out['run_id'] / 'payload.md').read_bytes())}", c_resp)

    def test_timeout_killpg_and_partial_failure_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            grandchild_pid_file = root / "gc.pid"

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, subprocess, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
p = subprocess.Popen(["sleep", "60"])
open({str(grandchild_pid_file)!r}, "w").write(str(p.pid))
time.sleep(60)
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
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "c-ok-1", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
            )

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", io.StringIO("Plan")):
                    rc = review.main(
                        [
                            "--host",
                            "agy",
                            "--reviewer",
                            "codex,claude",
                            "--cwd",
                            str(cwd),
                            "--cache-dir",
                            str(cache),
                            "--timeout",
                            "1",
                        ]
                    )
            self.assertEqual(rc, 2)
            time.sleep(0.2)
            if grandchild_pid_file.is_file():
                gc_pid = int(grandchild_pid_file.read_text().strip())
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)

    def test_parent_sigint_cleans_up_child_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            started_file = root / "started.pid"

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import os, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
open({str(started_file)!r}, "w").write(str(os.getpid()))
time.sleep(60)
""",
            )
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--host",
                    "agy",
                    "--reviewer",
                    "codex",
                    "--cwd",
                    str(cwd),
                    "--cache-dir",
                    str(cache),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            assert proc.stdin is not None
            proc.stdin.write(b"Plan text")
            proc.stdin.close()

            try:
                deadline = time.monotonic() + 5.0
                while not started_file.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(started_file.is_file())
                child_pid = int(started_file.read_text().strip())

                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=10)
                time.sleep(0.2)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()


class GitHardeningTests(unittest.TestCase):
    def test_git_neutralizes_fsmonitor_extdiff_textconv_filters_and_truncates_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            self.assertEqual(_git(repo, "init").returncode, 0)

            poison_marker = root / "poison_executed.txt"
            poison_script = root / "poison.sh"
            poison_script.write_text(f"#!/usr/bin/env bash\necho HIT >> {poison_marker}\ncat\n", encoding="utf-8")
            os.chmod(poison_script, 0o755)

            (repo / ".gitattributes").write_text("*.txt diff=poison filter=poison\n", encoding="utf-8")
            (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", ".gitattributes", "tracked.txt").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "init").returncode, 0)

            # Configure ALL poison drivers AFTER clean commit
            for key, val in (
                ("core.fsmonitor", str(poison_script)),
                ("diff.external", str(poison_script)),
                ("diff.poison.textconv", str(poison_script)),
                ("filter.poison.clean", str(poison_script)),
                ("filter.poison.process", str(poison_script)),
                ("filter.poison.smudge", str(poison_script)),
                ("filter.poison.required", "true"),
            ):
                self.assertEqual(_git(repo, "config", key, val).returncode, 0)

            # Add multi-byte Chinese changes exceeding 64 KiB + untracked file
            big_utf8 = ("中文测试行内容验证UTF8截断边界。\n") * 2500
            (repo / "tracked.txt").write_text(big_utf8, encoding="utf-8")
            (repo / "untracked_note.md").write_text("untracked\n", encoding="utf-8")

            snap, cov = review.collect_git_snapshot(repo)
            self.assertFalse(poison_marker.exists(), "Poisoned Git external driver executed!")
            self.assertTrue(cov["is_git_repo"])
            self.assertTrue(cov["diff_truncated"])
            self.assertIn("untracked_note.md", cov["untracked_files"])
            self.assertIn("filter.poison.clean", cov["filters_neutralized"])
            self.assertIn("filter.poison.process", cov["filters_neutralized"])
            self.assertIn("filter.poison.smudge", cov["filters_neutralized"])
            self.assertIn("filter.poison.required", cov["filters_neutralized"])
            # Ensure snap is strictly valid UTF-8
            snap.encode("utf-8").decode("utf-8")

            # Verify GIT_TRACE shows zero external fsmonitor command
            trace_proc = _git(repo, "-c", "core.fsmonitor=", "status", "--porcelain=v1", env_extra={"GIT_TRACE": "1"})
            self.assertEqual(trace_proc.returncode, 0)
            self.assertNotIn("poison.sh", trace_proc.stderr)

    def test_git_empty_filter_and_submodule_and_nongit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            non_git = root / "plain"
            non_git.mkdir()
            snap_ng, cov_ng = review.collect_git_snapshot(non_git)
            self.assertFalse(cov_ng["is_git_repo"])
            self.assertIn("not inside a Git work tree", snap_ng)

            # Clean repo + submodule via file://
            sub_src = root / "subsrc"
            sub_src.mkdir()
            _git(sub_src, "init")
            (sub_src / "a.txt").write_text("sub\n", encoding="utf-8")
            _git(sub_src, "add", "a.txt")
            _git(sub_src, "commit", "-m", "sub")

            main_repo = root / "main"
            main_repo.mkdir()
            _git(main_repo, "init")
            (main_repo / "m.txt").write_text("main\n", encoding="utf-8")
            _git(main_repo, "add", "m.txt")
            _git(main_repo, "commit", "-m", "main")
            add_sub = _git(
                main_repo,
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "add",
                str(sub_src),
                "deps/sub",
            )
            self.assertEqual(add_sub.returncode, 0, add_sub.stderr)
            _git(main_repo, "commit", "-m", "add sub")

            snap, cov = review.collect_git_snapshot(main_repo)
            self.assertEqual(cov["filters_neutralized"], [])
            self.assertIn("deps/sub", cov["submodule_paths"])
            self.assertIn("submodules=1", snap)


class ResumeLockAndPruneTests(unittest.TestCase):
    def test_resume_inheritance_partial_failure_raw_id_rejection_and_locking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            other_cwd = root / "other"
            cwd.mkdir()
            other_cwd.mkdir()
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
print(json.dumps({{"type": "thread.started", "thread_id": "codex-s-1"}}))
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
    "type": "result", "subtype": "success", "is_error": True,
    "session_id": "cl-fail-1", "result": "Failed to authenticate: OAuth expired"
}}))
sys.exit(1)
""",
            )

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                # Raw <reviewer>:<session_id> rejected
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    with self.assertRaises(review.ReviewError):
                        review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", "codex:codex-s-1"])

                # Partial failure: codex ok, claude fails -> exit 2
                with mock.patch("sys.stdin", io.StringIO("Initial plan")):
                    rc = review.main(
                        ["--host", "agy", "--reviewer", "codex,claude", "--cwd", str(cwd), "--cache-dir", str(cache)]
                    )
                self.assertEqual(rc, 2)

                # Multi-reviewer latest without --reviewer rejects
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    with self.assertRaises(review.ReviewError):
                        review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", "latest"])

                # Explicit failed reviewer rejects (never converts to new session)
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    with self.assertRaises(review.ReviewError):
                        review.main(
                            ["--host", "agy", "--reviewer", "claude", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", "latest"]
                        )

                # cwd mismatch rejects
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    with self.assertRaises(review.ReviewError):
                        review.main(
                            ["--host", "agy", "--reviewer", "codex", "--cwd", str(other_cwd), "--cache-dir", str(cache), "--resume", "latest"]
                        )

                # mode mismatch rejects
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    with self.assertRaises(review.ReviewError):
                        review.main(
                            ["--host", "agy", "--reviewer", "codex", "--mode", "code", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", "latest"]
                        )

                # --reviewer all skips failed claude and resumes codex only
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    rc2 = review.main(
                        ["--host", "agy", "--reviewer", "all", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", "latest"]
                    )
                self.assertEqual(rc2, 0)

                # Verify single-reviewer isolated & profile inheritance + mismatch rejection
                # First make a successful claude --isolated + codex --profile deepseek run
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
    "session_id": "cl-iso-1", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
                )
                with mock.patch("sys.stdin", io.StringIO("Isolated claude")):
                    buf_cl = io.StringIO()
                    with mock.patch("sys.stdout", buf_cl):
                        self.assertEqual(
                            review.main(
                                [
                                    "--host",
                                    "agy",
                                    "--reviewer",
                                    "claude",
                                    "--isolated",
                                    "--cwd",
                                    str(cwd),
                                    "--cache-dir",
                                    str(cache),
                                    "--json",
                                ]
                            ),
                            0,
                        )
                cl_run_id = json.loads(buf_cl.getvalue())["run_id"]

                # Flipping --no-isolated on resume must fail
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    with self.assertRaises(review.ReviewError):
                        review.main(
                            [
                                "--host",
                                "agy",
                                "--no-isolated",
                                "--cwd",
                                str(cwd),
                                "--cache-dir",
                                str(cache),
                                "--resume",
                                cl_run_id,
                            ]
                        )

                # Omitting --isolated inherits --restricted
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    self.assertEqual(
                        review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", cl_run_id]),
                        0,
                    )
                last_claude_argv = [
                    json.loads(line)["argv"]
                    for line in cmd_log.read_text().splitlines()
                    if json.loads(line)["backend"] == "claude"
                ][-1]
                self.assertIn("--restricted", last_claude_argv)

                # Codex --profile deepseek inheritance & mismatch rejection
                with mock.patch("sys.stdin", io.StringIO("DeepSeek run")):
                    buf_ds = io.StringIO()
                    with mock.patch("sys.stdout", buf_ds):
                        self.assertEqual(
                            review.main(
                                [
                                    "--host",
                                    "agy",
                                    "--reviewer",
                                    "codex",
                                    "--profile",
                                    "deepseek",
                                    "--cwd",
                                    str(cwd),
                                    "--cache-dir",
                                    str(cache),
                                    "--json",
                                ]
                            ),
                            0,
                        )
                ds_run_id = json.loads(buf_ds.getvalue())["run_id"]
                with mock.patch("sys.stdin", io.StringIO("Mismatch profile")):
                    with self.assertRaises(review.ReviewError):
                        review.main(
                            [
                                "--host",
                                "agy",
                                "--profile",
                                "other",
                                "--cwd",
                                str(cwd),
                                "--cache-dir",
                                str(cache),
                                "--resume",
                                ds_run_id,
                            ]
                        )
                with mock.patch("sys.stdin", io.StringIO("Inherit profile")):
                    self.assertEqual(
                        review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache), "--resume", ds_run_id]),
                        0,
                    )
                last_codex_argv = [
                    json.loads(line)["argv"]
                    for line in cmd_log.read_text().splitlines()
                    if json.loads(line)["backend"] == "codex"
                ][-1]
                # Ensure -p deepseek appears before `resume`
                self.assertLess(last_codex_argv.index("-p"), last_codex_argv.index("resume"))
                self.assertEqual(last_codex_argv[last_codex_argv.index("-p") + 1], "deepseek")

                # Concurrent session lock contention test using separate subprocess
                holder = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        f"""
import fcntl, os, time
fd = os.open({str(cache / 'locks')!r} + '/codex-' + __import__('hashlib').sha256(b'codex-s-1').hexdigest()[:16] + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print('LOCKED', flush=True)
time.sleep(5)
""",
                    ],
                    stdout=subprocess.PIPE,
                    text=True,
                )
                try:
                    assert holder.stdout is not None
                    self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
                    with mock.patch("sys.stdin", io.StringIO("Concurrent resume")):
                        with self.assertRaises(review.ReviewError) as lctx:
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
                                    "--resume",
                                    ds_run_id,
                                ]
                            )
                        self.assertIn("locked", str(lctx.exception).lower())

                    # Prune with keep-days=0 skips latest AND skips cl_run_id? Let's hold cl-iso-1 lock specifically and prune!
                finally:
                    holder.terminate()
                    holder.wait(timeout=5)
                    if holder.stdout is not None:
                        holder.stdout.close()

    def test_index_malformed_recovery_and_prune_respects_latest_and_active_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            runs_dir = cache / "runs"
            locks_dir = cache / "locks"
            runs_dir.mkdir(parents=True)
            locks_dir.mkdir(parents=True)

            old1 = runs_dir / "20260101-000001-aaaaaa"
            old2 = runs_dir / "20260101-000002-bbbbbb"
            latest_run = runs_dir / "20261223-120000-cccccc"
            for d, sid in ((old1, "s1"), (old2, "s2"), (latest_run, "s3")):
                d.mkdir()
                (d / "meta.json").write_text(
                    json.dumps(
                        {
                            "run_id": d.name,
                            "created_at": "2026-01-01T00:00:00+00:00",
                            "cwd": str(root),
                            "host": "agy",
                            "mode": "plan",
                            "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": sid}],
                        }
                    ),
                    encoding="utf-8",
                )
                os.utime(d, (1700000000, 1700000000))

            os.symlink(os.path.join("runs", latest_run.name), cache / "latest")
            (cache / "index.jsonl").write_text(
                json.dumps({"run_id": old1.name})
                + "\n{broken json\n"
                + json.dumps({"run_id": old2.name})
                + "\n"
                + json.dumps({"run_id": latest_run.name})
                + "\n",
                encoding="utf-8",
            )
            entries = review.read_index_entries(cache)
            self.assertEqual([e["run_id"] for e in entries], [old1.name, old2.name, latest_run.name])

            # Lock old2 in another process during prune
            holder = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    f"""
import fcntl, hashlib, os, time
p = {str(locks_dir)!r} + '/codex-' + hashlib.sha256(b's2').hexdigest()[:16] + '.lock'
fd = os.open(p, os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print('LOCKED', flush=True)
time.sleep(5)
""",
                ],
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                assert holder.stdout is not None
                self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
                res = review.prune_archive(cache, keep_days=0)
                self.assertEqual(res["deleted"], [old1.name])
                self.assertEqual(res["skipped_latest"], [latest_run.name])
                self.assertEqual(res["skipped_locked"], [old2.name])
                self.assertFalse(old1.exists())
                self.assertTrue(old2.exists())
                self.assertTrue(latest_run.exists())
            finally:
                holder.terminate()
                holder.wait(timeout=5)
                if holder.stdout is not None:
                    holder.stdout.close()
    def test_installer_idempotency_refusals_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            env = {**os.environ, "HOME": str(fake_home)}

            # Initial install
            p1 = subprocess.run([str(INSTALL_SH)], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(p1.returncode, 0, p1.stderr)

            # Idempotent re-run
            p2 = subprocess.run([str(INSTALL_SH)], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(p2.returncode, 0, p2.stderr)

            # Uninstall cleans own symlinks
            p3 = subprocess.run([str(INSTALL_SH), "--uninstall"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(p3.returncode, 0, p3.stderr)
            self.assertFalse((fake_home / ".gemini/config/skills/cross-ai-review").exists())

            # Real directory blocks install
            real_dir = fake_home / ".claude/skills/cross-ai-review"
            real_dir.mkdir(parents=True, exist_ok=True)
            p4 = subprocess.run([str(INSTALL_SH)], env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(p4.returncode, 0)
            self.assertTrue(real_dir.is_dir())
            shutil.rmtree(real_dir)

            # Foreign symlink blocks install and is not removed by --uninstall
            foreign_target = fake_home / "other_skill"
            foreign_target.mkdir()
            foreign_link = fake_home / ".codex/skills/cross-ai-review"
            foreign_link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(foreign_target, foreign_link)
            p5 = subprocess.run([str(INSTALL_SH)], env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(p5.returncode, 0)
            p6 = subprocess.run([str(INSTALL_SH), "--uninstall"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(p6.returncode, 0)
            self.assertTrue(foreign_link.is_symlink())


class CliModeExclusivityTests(unittest.TestCase):
    def _assert_main_fails_without_fs(
        self, root: Path, prefix: str, argv_cases: list[list[str]], expected_err: str
    ) -> None:
        for idx, argv in enumerate(argv_cases):
            cwd = root / f"{prefix}_cwd_{idx}"
            cache = root / f"{prefix}_cache_{idx}"
            self.assertFalse(cwd.exists())
            self.assertFalse(cache.exists())
            with self.subTest(argv=argv):
                with self.assertRaises(review.ReviewError) as ctx:
                    review.main([*argv, "--cwd", str(cwd), "--cache-dir", str(cache)])
                self.assertIn(expected_err, str(ctx.exception))
                self.assertFalse(cwd.exists(), f"{argv} created cwd")
                self.assertFalse(cache.exists(), f"{argv} created cache_dir")

    def test_conflicting_cli_modes_fail_before_filesystem_access(self) -> None:
        mode_args: tuple[list[str], ...] = (
            ["--list"],
            ["--show", "latest"],
            ["--prune"],
            ["--resume", "latest"],
        )
        combos: list[list[str]] = [a + b for a, b in itertools.combinations(mode_args, 2)]
        combos.append([arg for group in mode_args for arg in group])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._assert_main_fails_without_fs(root, "missing", combos, "Conflicting")

            sub_cwd = root / "sub_missing_cwd"
            sub_cache = root / "sub_missing_cache"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--list",
                    "--prune",
                    "--cwd",
                    str(sub_cwd),
                    "--cache-dir",
                    str(sub_cache),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("Conflicting", proc.stderr)
            self.assertFalse(sub_cwd.exists())
            self.assertFalse(sub_cache.exists())

    def test_empty_show_and_resume_values_conflict_or_fail_before_filesystem_access(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._assert_main_fails_without_fs(
                root,
                "conflict_empty",
                [["--list", "--show", ""], ["--prune", "--resume", ""]],
                "Conflicting",
            )
            self._assert_main_fails_without_fs(
                root,
                "standalone_empty",
                [["--show", ""], ["--show", "   "], ["--resume", ""], ["--resume", "   "]],
                "requires a non-empty value",
            )


class InstallerModeAndPermissionTests(unittest.TestCase):
    def _stage_isolated_installer(
        self, root: Path, *, include_skill_src: bool = True
    ) -> tuple[Path, Path | None, Path | None, dict[str, str]]:
        repo = root / "repo"
        repo.mkdir()
        tmp_install = repo / "install.sh"
        shutil.copy2(INSTALL_SH, tmp_install)
        os.chmod(tmp_install, 0o755)

        fake_home = root / "home"
        fake_home.mkdir()
        cache_dir = root / "cache"
        bin_dir = root / "bin"
        bin_dir.mkdir()
        os.symlink(sys.executable, bin_dir / "python3")

        env = {
            **os.environ,
            "HOME": str(fake_home),
            "CROSS_AI_REVIEW_CACHE_DIR": str(cache_dir),
            "PATH": f"{bin_dir}:/usr/bin:/bin",
        }

        if not include_skill_src:
            return tmp_install, None, None, env

        skill_src = repo / "skills" / "cross-ai-review"
        scripts_dir = skill_src / "scripts"
        scripts_dir.mkdir(parents=True)
        (skill_src / "SKILL.md").write_text("---\nname: cross-ai-review\n---\n", encoding="utf-8")
        tmp_review_py = scripts_dir / "review.py"
        tmp_review_py.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        os.chmod(tmp_review_py, 0o755)
        return tmp_install, skill_src, tmp_review_py, env

    def _run_installer_with_umask(
        self, install_sh: Path, env: dict[str, str], *args: str, umask_val: str = "0022"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", f'umask {umask_val} && exec "$1" "${{@:2}}"', "_", str(install_sh), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_installer_rejects_conflicting_modes_before_touching_symlinks_or_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tmp_install, skill_src, tmp_review_py, env = self._stage_isolated_installer(root)
            assert skill_src is not None and tmp_review_py is not None
            fake_home = Path(env["HOME"])

            init = self._run_installer_with_umask(tmp_install, env)
            self.assertEqual(init.returncode, 0, init.stderr)

            targets = (
                fake_home / ".gemini/config/skills/cross-ai-review",
                fake_home / ".claude/skills/cross-ai-review",
                fake_home / ".codex/skills/cross-ai-review",
            )
            os.chmod(tmp_review_py, 0o644)

            for args in (
                ("--check", "--uninstall"),
                ("--uninstall", "--check"),
                ("--check", "--uninstall", "--help"),
            ):
                with self.subTest(args=args):
                    proc = self._run_installer_with_umask(tmp_install, env, *args)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("Conflicting", proc.stderr)
                    for target in targets:
                        self.assertTrue(target.is_symlink(), f"Symlink removed/altered by {args}: {target}")
                        self.assertEqual(os.path.realpath(target), os.path.realpath(skill_src))
                    self.assertEqual(stat.S_IMODE(tmp_review_py.stat().st_mode), 0o644)

    def test_installer_validates_arguments_before_source_directory_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            standalone_install, _, _, env = self._stage_isolated_installer(
                root, include_skill_src=False
            )
            env_no_home = dict(env)
            env_no_home.pop("HOME", None)
            env_no_home.pop("CROSS_AI_REVIEW_CACHE_DIR", None)

            for run_env in (env, env_no_home):
                conflict = self._run_installer_with_umask(
                    standalone_install, run_env, "--check", "--uninstall"
                )
                self.assertNotEqual(conflict.returncode, 0)
                self.assertIn("Conflicting", conflict.stderr)
                self.assertNotIn("Skill source missing", conflict.stderr)

                unknown = self._run_installer_with_umask(
                    standalone_install, run_env, "--unknown-flag"
                )
                self.assertNotEqual(unknown.returncode, 0)
                self.assertIn("Unknown option", unknown.stderr)
                self.assertNotIn("Skill source missing", unknown.stderr)

                help_proc = self._run_installer_with_umask(
                    standalone_install, run_env, "--help"
                )
                self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
                self.assertIn("Usage:", help_proc.stdout)

            missing_src = self._run_installer_with_umask(standalone_install, env)
            self.assertNotEqual(missing_src.returncode, 0)
            self.assertIn("Skill source missing", missing_src.stderr)

    def test_installer_check_never_modifies_permissions_and_install_only_chmods_when_non_executable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tmp_install, _, tmp_review_py, env = self._stage_isolated_installer(root)
            assert tmp_review_py is not None

            init = self._run_installer_with_umask(tmp_install, env)
            self.assertEqual(init.returncode, 0, init.stderr)

            # Case A: --check on 0o644 fails and never modifies mode
            os.chmod(tmp_review_py, 0o644)
            chk_nonexec = self._run_installer_with_umask(tmp_install, env, "--check")
            self.assertNotEqual(chk_nonexec.returncode, 0)
            self.assertIn("not executable", chk_nonexec.stderr)
            self.assertEqual(stat.S_IMODE(tmp_review_py.stat().st_mode), 0o644)

            # Case B: --check on 0o700 succeeds and preserves exact mode
            os.chmod(tmp_review_py, 0o700)
            chk_exec = self._run_installer_with_umask(tmp_install, env, "--check")
            self.assertEqual(chk_exec.returncode, 0, chk_exec.stderr)
            self.assertEqual(stat.S_IMODE(tmp_review_py.stat().st_mode), 0o700)

            # Case C: default install on already-executable 0o700 skips chmod +x
            inst_exec = self._run_installer_with_umask(tmp_install, env, umask_val="0022")
            self.assertEqual(inst_exec.returncode, 0, inst_exec.stderr)
            self.assertEqual(stat.S_IMODE(tmp_review_py.stat().st_mode), 0o700)

            # Case D: default install on non-executable 0o644 makes review.py executable
            os.chmod(tmp_review_py, 0o644)
            inst_nonexec = self._run_installer_with_umask(tmp_install, env, umask_val="0022")
            self.assertEqual(inst_nonexec.returncode, 0, inst_nonexec.stderr)
            self.assertTrue(os.access(tmp_review_py, os.X_OK))


def _create_sentinel_archive(
    cache_dir: Path,
    cwd: Path,
    *,
    with_lock: bool = False,
) -> tuple[str, str]:
    """Create a pre-populated archive with loose 0o755/0o644 permissions and sentinel content."""
    run_old = "20260101-100000-111111"
    run_new = "20260102-120000-222222"
    runs_dir = cache_dir / "runs"
    runs_dir.mkdir(parents=True)

    for run_id, created_at, resp_text in (
        (run_old, "2026-01-01T10:00:00+00:00", "Old review body\n"),
        (run_new, "2026-01-02T12:00:00+00:00", VALID_FIVE_SECTION_REVIEW),
    ):
        run_dir = runs_dir / run_id
        run_dir.mkdir()
        resp_file = run_dir / "response-codex.md"
        resp_file.write_text(resp_text, encoding="utf-8")
        meta = {
            "run_id": run_id,
            "created_at": created_at,
            "cwd": str(cwd),
            "host": "agy",
            "mode": "plan",
            "focus": "",
            "isolated": False,
            "parent_run_id": None,
            "git_coverage": None,
            "reviewers": [
                {
                    "name": "codex",
                    "status": "ok",
                    "execution_ok": True,
                    "review_valid": "valid",
                    "repo_verification": "observed_tool_read",
                    "resumable": True,
                    "validity_warnings": [],
                    "requested_model": None,
                    "actual_model": "gpt-test",
                    "profile": None,
                    "effort": "medium",
                    "isolated": None,
                    "cli_version": "codex-cli 0.179.0",
                    "smoke_attested": True,
                    "session_id": f"sid-{run_id}",
                    "duration_sec": 1.2,
                    "exit_code": 0,
                    "response_file": "response-codex.md",
                    "raw_file": "raw-codex.jsonl",
                    "stderr_file": "stderr-codex.log",
                    "error": None,
                }
            ],
        }
        (run_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        os.chmod(resp_file, 0o644)
        os.chmod(run_dir / "meta.json", 0o644)
        os.chmod(run_dir, 0o755)

    os.symlink(os.path.join("runs", run_new), cache_dir / "latest")
    index_lines = [
        json.dumps(
            {
                "run_id": run_old,
                "created_at": "2026-01-01T10:00:00+00:00",
                "cwd": str(cwd),
                "host": "agy",
                "mode": "plan",
                "parent_run_id": None,
                "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": f"sid-{run_old}"}],
            }
        ),
        json.dumps(
            {
                "run_id": run_new,
                "created_at": "2026-01-02T12:00:00+00:00",
                "cwd": str(cwd),
                "host": "agy",
                "mode": "plan",
                "parent_run_id": None,
                "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": f"sid-{run_new}"}],
            }
        ),
    ]
    index_path = cache_dir / "index.jsonl"
    index_path.write_text("\n".join(index_lines) + "\n", encoding="utf-8")
    os.chmod(index_path, 0o644)

    attest_path = cache_dir / "verified_backends.json"
    attest_path.write_text(
        json.dumps(
            {
                "codex": {
                    "cli_version": "codex-cli 0.179.0",
                    "binary_path": "/usr/local/bin/codex",
                    "smoke_passed": True,
                    "verified_at": "2026-01-02T12:00:00+00:00",
                    "checks": {"readonly_enforced": True},
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(attest_path, 0o644)

    if with_lock:
        lock_path = cache_dir / ".lock"
        lock_path.write_text("", encoding="utf-8")
        os.chmod(lock_path, 0o400)

    os.chmod(runs_dir, 0o755)
    os.chmod(cache_dir, 0o755)
    return run_old, run_new


def _snapshot_archive_state(cache_dir: Path) -> dict[str, tuple[str, int, bytes | str]]:
    """Capture exact entries, mode bits, and symlink/file contents without modifying permissions."""
    state: dict[str, tuple[str, int, bytes | str]] = {}
    for root_str, dirnames, filenames in os.walk(cache_dir, followlinks=False):
        root_path = Path(root_str)
        rel_root = "." if root_path == cache_dir else str(root_path.relative_to(cache_dir))
        st_dir = os.lstat(root_path)
        state[rel_root] = ("dir", stat.S_IMODE(st_dir.st_mode), "")
        for name in sorted(dirnames + filenames):
            p = root_path / name
            rel = str(p.relative_to(cache_dir))
            st = os.lstat(p)
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                state[rel] = ("symlink", mode, os.readlink(p))
            elif stat.S_ISREG(st.st_mode):
                state[rel] = ("file", mode, p.read_bytes())
    return state


def _cleanup_child_process(proc: subprocess.Popen[str]) -> None:
    """Terminate and reap a test helper subprocess and close its pipes."""
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None and not stream.closed:
            stream.close()


def _spawn_lock_holder(
    test_case: unittest.TestCase,
    lock_path: Path,
    mode: str,
    *,
    allow_create: bool = False,
) -> subprocess.Popen[str]:
    """Spawn a helper process holding an fcntl flock until stdin closes."""
    flock_flag = "LOCK_EX" if mode == "EX" else "LOCK_SH"
    open_flags = "os.O_CREAT | os.O_RDWR" if allow_create else "os.O_RDONLY"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"""
import fcntl, os, sys
fd = os.open({str(lock_path)!r}, {open_flags}, 0o600)
fcntl.flock(fd, fcntl.{flock_flag} | fcntl.LOCK_NB)
print("LOCKED", flush=True)
sys.stdin.readline()
fcntl.flock(fd, fcntl.LOCK_UN)
os.close(fd)
""",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    ready = proc.stdout.readline().strip()
    if ready != "LOCKED":
        if proc.poll() is None:
            proc.kill()
        _, stderr_out = proc.communicate(timeout=5)
        test_case.fail(f"Lock holder failed (ready={ready!r}): {stderr_out}")
    return proc


class ReadOnlyArchiveTests(unittest.TestCase):
    def test_absent_and_non_dir_archive_returns_empty_or_raises_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            absent_cache = root / "absent" / "cache"
            archive = review.ReviewArchive.open_readonly(absent_cache)

            self.assertEqual(archive.list_runs(), [])
            self.assertEqual(archive.load_attestations(), {})
            with self.assertRaises(review.ReviewError):
                archive.load_run("latest")
            with self.assertRaises(review.ReviewError):
                archive.load_run("20260101-000001-aaaaaa")
            self.assertFalse(absent_cache.exists())
            self.assertFalse(absent_cache.parent.exists())

            file_cache = root / "not_a_dir"
            file_cache.write_text("plain file\n", encoding="utf-8")
            bad_archive = review.ReviewArchive.open_readonly(file_cache)
            with self.assertRaises(review.ReviewError):
                bad_archive.list_runs()
            with self.assertRaises(review.ReviewError):
                bad_archive.load_attestations()
            with self.assertRaises(review.ReviewError):
                bad_archive.load_run("latest")

    def test_sentinel_archive_without_lock_is_read_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            work = root / "work"
            work.mkdir()
            run_old, run_new = _create_sentinel_archive(cache, work, with_lock=False)
            before = _snapshot_archive_state(cache)

            archive = review.ReviewArchive.open_readonly(cache)

            runs_all = archive.list_runs()
            self.assertEqual([r["run_id"] for r in runs_all], [run_new, run_old])
            self.assertEqual([r["run_id"] for r in archive.list_runs(limit=1)], [run_new])
            self.assertEqual(archive.list_runs(limit=0), [])

            attestations = archive.load_attestations()
            self.assertEqual(attestations["codex"]["cli_version"], "codex-cli 0.179.0")
            self.assertTrue(attestations["codex"]["smoke_passed"])

            latest_run = archive.load_run("latest")
            self.assertEqual(latest_run.run_id, run_new)
            self.assertEqual(latest_run.archive_dir, Path(os.path.realpath(cache)) / "runs" / run_new)
            self.assertEqual(latest_run.meta["run_id"], run_new)
            self.assertEqual(latest_run.responses, {"codex": VALID_FIVE_SECTION_REVIEW})

            old_run = archive.load_run(run_old)
            self.assertEqual(old_run.run_id, run_old)
            self.assertEqual(old_run.responses, {"codex": "Old review body\n"})

            self.assertFalse((cache / ".lock").exists())
            self.assertFalse((cache / "locks").exists())
            self.assertEqual(_snapshot_archive_state(cache), before)

    def test_existing_readonly_lock_enforces_shared_lock_across_reads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            work = root / "work"
            work.mkdir()
            _, run_new = _create_sentinel_archive(cache, work, with_lock=True)
            lock_path = cache / ".lock"
            archive = review.ReviewArchive.open_readonly(cache)

            readers: tuple[tuple[str, Callable[[], object]], ...] = (
                ("load_run", lambda: archive.load_run("latest").run_id),
                ("list_runs", lambda: archive.list_runs()[0]["run_id"]),
                ("load_attestations", lambda: archive.load_attestations()["codex"]["cli_version"]),
            )
            for op_name, reader_fn in readers:
                with self.subTest(op=op_name):
                    holder = _spawn_lock_holder(self, lock_path, "EX")
                    done = threading.Event()
                    outcome: list[tuple[str, object]] = []

                    def _worker(
                        fn: Callable[[], object] = reader_fn,
                        ev: threading.Event = done,
                        out: list[tuple[str, object]] = outcome,
                    ) -> None:
                        try:
                            out.append(("ok", fn()))
                        except BaseException as exc:  # pragma: no cover - surfaced by assertion
                            out.append(("err", exc))
                        finally:
                            ev.set()

                    worker = threading.Thread(target=_worker, daemon=True)
                    try:
                        worker.start()
                        self.assertFalse(
                            done.wait(timeout=0.15),
                            f"{op_name} completed while child held LOCK_EX on .lock",
                        )
                        assert holder.stdin is not None
                        holder.stdin.write("RELEASE\n")
                        holder.stdin.flush()
                        holder.stdin.close()
                        self.assertEqual(holder.wait(timeout=5), 0)
                        self.assertTrue(done.wait(timeout=5), f"{op_name} did not unblock after LOCK_EX release")
                        worker.join(timeout=5)
                    finally:
                        _cleanup_child_process(holder)

                    self.assertEqual(len(outcome), 1)
                    self.assertEqual(outcome[0][0], "ok", f"{op_name} raised {outcome[0][1]}")
                    self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o400)

                    # Verify LOCK_SH was released cleanly with no leaked descriptor
                    probe_fd = os.open(lock_path, os.O_RDONLY)
                    try:
                        fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(probe_fd, fcntl.LOCK_UN)
                    finally:
                        os.close(probe_fd)

            # Concurrent LOCK_SH succeeds without blocking while another process holds LOCK_SH
            sh_holder = _spawn_lock_holder(self, lock_path, "SH")
            try:
                self.assertEqual(archive.load_run("latest").run_id, run_new)
                self.assertEqual(archive.list_runs()[0]["run_id"], run_new)
                self.assertTrue(archive.load_attestations()["codex"]["smoke_passed"])
            finally:
                assert sh_holder.stdin is not None
                sh_holder.stdin.write("RELEASE\n")
                sh_holder.stdin.flush()
                sh_holder.stdin.close()
                self.assertEqual(sh_holder.wait(timeout=5), 0)
                for stream in (sh_holder.stdout, sh_holder.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()

    def test_unexpected_lock_file_types_are_rejected_without_hanging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()

            outside = root / "outside.lock"
            outside.write_text("", encoding="utf-8")

            for kind in ("symlink_real", "symlink_dangling", "dir", "fifo"):
                with self.subTest(kind=kind):
                    cache = root / f"cache_{kind}"
                    _create_sentinel_archive(cache, work, with_lock=False)
                    lock_path = cache / ".lock"
                    if kind == "symlink_real":
                        os.symlink(outside, lock_path)
                    elif kind == "symlink_dangling":
                        os.symlink(root / "missing.lock", lock_path)
                    elif kind == "dir":
                        lock_path.mkdir()
                    elif kind == "fifo":
                        os.mkfifo(lock_path)

                    archive = review.ReviewArchive.open_readonly(cache)
                    with self.assertRaises(review.ReviewError):
                        archive.list_runs()
                    with self.assertRaises(review.ReviewError):
                        archive.load_attestations()
                    with self.assertRaises(review.ReviewError):
                        archive.load_run("latest")

    def _assert_symlink_rejected(
        self,
        cache_dir: Path,
        rel_target: Path,
        outside_path: Path,
        action: Callable[[Any], object],
    ) -> None:
        shutil.move(str(cache_dir / rel_target), str(outside_path))
        os.symlink(outside_path, cache_dir / rel_target)
        with self.assertRaises(review.ReviewError) as ctx:
            action(review.ReviewArchive.open_readonly(cache_dir))
        self.assertIn("symlink", str(ctx.exception).lower())

    def test_containment_rejects_symlinks_and_non_regular_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            outside = root / "outside"
            outside.mkdir()
            secret = root / "secret.txt"
            secret.write_text("SECRET\n", encoding="utf-8")

            # 1-4. Symlinks at runs/, runs/<run_id>, meta.json, index.jsonl, verified_backends.json
            symlink_cases: tuple[tuple[str, str, Callable[[str], Path], Callable[[str], Callable[[Any], object]]], ...] = (
                ("runs_dir", "runs", lambda _: Path("runs"), lambda r: (lambda a: a.load_run(r))),
                ("run_dir", "run_dir", lambda r: Path("runs") / r, lambda r: (lambda a: a.load_run(r))),
                ("meta_json", "meta.json", lambda r: Path("runs") / r / "meta.json", lambda r: (lambda a: a.load_run(r))),
                ("index_jsonl", "index.jsonl", lambda _: Path("index.jsonl"), lambda _: (lambda a: a.list_runs())),
                ("verified_json", "verified.json", lambda _: Path("verified_backends.json"), lambda _: (lambda a: a.load_attestations())),
            )
            for label, outside_name, rel_builder, action_builder in symlink_cases:
                with self.subTest(symlink_case=label):
                    cache_sym = root / f"cache_{label}"
                    _, r_id = _create_sentinel_archive(cache_sym, work)
                    self._assert_symlink_rejected(
                        cache_sym,
                        rel_builder(r_id),
                        outside / f"{label}_{outside_name}",
                        action_builder(r_id),
                    )

            # Regular file at runs/
            cache_runs_file = root / "cache_runs_file"
            cache_runs_file.mkdir()
            (cache_runs_file / "runs").write_text("not a dir", encoding="utf-8")
            with self.assertRaises(review.ReviewError):
                review.ReviewArchive.open_readonly(cache_runs_file).load_run("20260102-120000-222222")

            # 5. response_file as external symlink, sibling symlink, dangling symlink, dir, or FIFO
            for kind in ("ext_symlink", "sibling_symlink", "dangling_symlink", "dir", "fifo"):
                with self.subTest(response_kind=kind):
                    cache_resp = root / f"cache_resp_{kind}"
                    _, r_id = _create_sentinel_archive(cache_resp, work)
                    resp_path = cache_resp / "runs" / r_id / "response-codex.md"
                    resp_path.unlink()
                    if kind == "ext_symlink":
                        os.symlink(secret, resp_path)
                    elif kind == "sibling_symlink":
                        (cache_resp / "runs" / r_id / "other.md").write_text("sibling", encoding="utf-8")
                        os.symlink("other.md", resp_path)
                    elif kind == "dangling_symlink":
                        os.symlink(root / "nonexistent.md", resp_path)
                    elif kind == "dir":
                        resp_path.mkdir()
                    elif kind == "fifo":
                        os.mkfifo(resp_path)
                    with self.assertRaises(review.ReviewError):
                        review.ReviewArchive.open_readonly(cache_resp).load_run(r_id)

    def test_latest_run_id_and_response_file_containment_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            outside = root / "outside"
            outside_run = outside / "runs" / "20260109-000000-abcdef"
            outside_run.mkdir(parents=True)
            (outside_run / "meta.json").write_text(
                json.dumps({"run_id": outside_run.name, "reviewers": []}),
                encoding="utf-8",
            )

            cache = root / "cache"
            _, run_new = _create_sentinel_archive(cache, work)
            archive = review.ReviewArchive.open_readonly(cache)

            # Invalid run_ids & raw <reviewer>:<session_id> refs
            for bad_ref in (
                "",
                "   ",
                "../foo",
                "foo/bar",
                "not-a-run-id",
                "20260101-000001-AAAAAA",
                f"{run_new}\n",
                "codex:s1",
                "claude:s2",
                "agy:s3",
            ):
                with self.subTest(bad_ref=bad_ref):
                    with self.assertRaises(review.ReviewError):
                        archive.load_run(bad_ref)

            # latest escaping runs/ or invalid/non-symlink/dangling
            latest_link = cache / "latest"
            for bad_target in (
                f"../outside/runs/{outside_run.name}",
                str(outside_run),
                f"runs/../outside/runs/{outside_run.name}",
                f"runs/{run_new}/sub",
                f"other/{run_new}",
                "runs/not-a-run-id",
                "runs/20260103-000000-333333",  # dangling
            ):
                with self.subTest(latest_target=bad_target):
                    if latest_link.is_symlink() or latest_link.exists():
                        latest_link.unlink()
                    os.symlink(bad_target, latest_link)
                    with self.assertRaises(review.ReviewError):
                        archive.load_run("latest")

            # Non-symlink latest
            latest_link.unlink()
            latest_link.write_text(run_new, encoding="utf-8")
            with self.assertRaises(review.ReviewError):
                archive.load_run("latest")
            latest_link.unlink()
            os.symlink(os.path.join("runs", run_new), latest_link)

            # response_file traversal / invalid values
            meta_path = cache / "runs" / run_new / "meta.json"
            original_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            for bad_resp in ("../secret.txt", "/etc/passwd", "sub/resp.md", "bad\x00.md", "", ".", "..", 123):
                with self.subTest(bad_resp=bad_resp):
                    bad_meta = json.loads(json.dumps(original_meta))
                    bad_meta["reviewers"][0]["response_file"] = bad_resp
                    meta_path.write_text(json.dumps(bad_meta), encoding="utf-8")
                    with self.assertRaises(review.ReviewError):
                        archive.load_run(run_new)

            # Valid plain-basename response_file that does not exist on disk -> omitted cleanly
            missing_ok_meta = json.loads(json.dumps(original_meta))
            missing_ok_meta["reviewers"][0]["response_file"] = "missing-response.md"
            meta_path.write_text(json.dumps(missing_ok_meta), encoding="utf-8")
            loaded_missing_resp = archive.load_run(run_new)
            self.assertEqual(loaded_missing_resp.responses, {})

            # Inconsistent / corrupt meta.json
            for bad_meta_content in (
                "{broken json",
                json.dumps(["not", "a", "dict"]),
                json.dumps({**original_meta, "run_id": "20260109-000000-999999"}),
                json.dumps({**original_meta, "reviewers": "not-a-list"}),
                json.dumps({**original_meta, "reviewers": [123]}),
                json.dumps({**original_meta, "reviewers": [{"status": "ok"}]}),
            ):
                with self.subTest(bad_meta=bad_meta_content):
                    meta_path.write_text(bad_meta_content, encoding="utf-8")
                    with self.assertRaises(review.ReviewError):
                        archive.load_run(run_new)

    def test_malformed_index_warns_without_failing_and_responses_survive_archive_removal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            work = root / "work"
            work.mkdir()
            run_old, run_new = _create_sentinel_archive(cache, work)

            index_path = cache / "index.jsonl"
            valid_lines = index_path.read_text(encoding="utf-8").splitlines()
            ls_entry = {"run_id": run_old, "cwd": f"{work}\u2028subdir"}
            index_path.write_text(
                "\n".join(
                    [
                        valid_lines[0],
                        json.dumps(ls_entry, ensure_ascii=False),
                        "{broken json",
                        json.dumps([1, 2, 3]),
                        json.dumps({"cwd": str(work)}),
                        json.dumps({"run_id": "20260101-000000-000000", "reviewers": "bad"}),
                        json.dumps({"run_id": "20260101-000000-000000", "reviewers": ["bad"]}),
                        valid_lines[1],
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            archive = review.ReviewArchive.open_readonly(cache)
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                entries = archive.list_runs()

            self.assertEqual([e["run_id"] for e in entries], [run_new, run_old, run_old])
            self.assertEqual(entries[1]["cwd"], f"{work}\u2028subdir")
            self.assertIn("skipping malformed index.jsonl", err_buf.getvalue())

            # Materialized responses survive deletion of the archive directory
            loaded = archive.load_run("latest")
            shutil.rmtree(cache)
            self.assertEqual(loaded.responses, {"codex": VALID_FIVE_SECTION_REVIEW})
            self.assertEqual(loaded.meta["run_id"], run_new)


class ReadOnlyCliAndRenderingTests(unittest.TestCase):
    def test_json_and_markdown_rendering_consume_materialized_responses_exclusively(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            work = root / "work"
            work.mkdir()
            _, run_new = _create_sentinel_archive(cache, work)

            archived = review.ReviewArchive.open_readonly(cache).load_run("latest")
            # Overwrite and then delete on-disk archive after materialization
            resp_on_disk = cache / "runs" / run_new / "response-codex.md"
            resp_on_disk.write_text("MUTATED ON DISK\n", encoding="utf-8")
            shutil.rmtree(cache)

            json_payload = review.format_json_report(archived)
            self.assertNotIn("archive_dir", json_payload)
            self.assertEqual(json_payload["run_id"], run_new)
            self.assertEqual(json_payload["responses"], {"codex": VALID_FIVE_SECTION_REVIEW})

            json_with_dir = review.format_json_report(archived, include_archive_dir=True)
            self.assertEqual(json_with_dir["archive_dir"], str(archived.archive_dir))
            self.assertEqual(json_with_dir["responses"], {"codex": VALID_FIVE_SECTION_REVIEW})

            md_report = review.format_markdown_report(archived)
            self.assertIn(f"# Cross-AI Review Report (`{run_new}`)", md_report)
            self.assertIn(f"- **Archive**: `{archived.archive_dir}`", md_report)
            self.assertIn("APPROVE_WITH_COMMENTS", md_report)
            self.assertNotIn("MUTATED ON DISK", md_report)

            # Fresh review runs (JSON & Markdown) use the same materialized rendering path
            bin_dir = root / "bin"
            bin_dir.mkdir()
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
print(json.dumps({{"type": "thread.started", "thread_id": "t-mat-1"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            fresh_cache = root / "fresh_cache"
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                json_buf = io.StringIO()
                with mock.patch("sys.stdin", io.StringIO("Fresh JSON plan")):
                    with mock.patch("sys.stdout", json_buf):
                        rc_json = review.main(
                            [
                                "--host",
                                "agy",
                                "--reviewer",
                                "codex",
                                "--cwd",
                                str(work),
                                "--cache-dir",
                                str(fresh_cache),
                                "--json",
                            ]
                        )
                self.assertEqual(rc_json, 0)
                fresh_json = json.loads(json_buf.getvalue())
                self.assertIn("archive_dir", fresh_json)
                self.assertEqual(fresh_json["responses"], {"codex": VALID_FIVE_SECTION_REVIEW})

                md_buf = io.StringIO()
                with mock.patch("sys.stdin", io.StringIO("Fresh Markdown plan")):
                    with mock.patch("sys.stdout", md_buf):
                        rc_md = review.main(
                            [
                                "--host",
                                "agy",
                                "--reviewer",
                                "codex",
                                "--cwd",
                                str(work),
                                "--cache-dir",
                                str(fresh_cache),
                            ]
                        )
                self.assertEqual(rc_md, 0)
                self.assertIn("## Verdict", md_buf.getvalue())
                self.assertIn("APPROVE_WITH_COMMENTS", md_buf.getvalue())

    def test_cli_list_and_show_skip_cwd_validation_and_never_mutate_archives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing_cwd = root / "missing_cwd"
            absent_cache = root / "absent_cache"

            # 1. Absent archive + missing --cwd: --list exits 0, --show raises ReviewError / exits 1, zero creation
            for argv, expected_out in (
                (["--list", "--cwd", str(missing_cwd), "--cache-dir", str(absent_cache)], "No archived reviews found.\n"),
                (["--list", "--json", "--cwd", str(missing_cwd), "--cache-dir", str(absent_cache)], "[]\n"),
            ):
                out_buf = io.StringIO()
                with mock.patch("sys.stdout", out_buf):
                    rc = review.main(argv)
                self.assertEqual(rc, 0)
                self.assertEqual(out_buf.getvalue(), expected_out)
                self.assertFalse(missing_cwd.exists())
                self.assertFalse(absent_cache.exists())

            with self.assertRaises(review.ReviewError):
                review.main(["--show", "latest", "--cwd", str(missing_cwd), "--cache-dir", str(absent_cache)])
            self.assertFalse(missing_cwd.exists())
            self.assertFalse(absent_cache.exists())

            sub_show_absent = subprocess.run(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--show",
                    "latest",
                    "--cwd",
                    str(missing_cwd),
                    "--cache-dir",
                    str(absent_cache),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub_show_absent.returncode, 1)
            self.assertFalse(missing_cwd.exists())
            self.assertFalse(absent_cache.exists())

            # 2. Sentinel archive inside a Git repo --cwd (proving --cwd Git validation is skipped)
            repo = root / "git_repo"
            repo.mkdir()
            self.assertEqual(_git(repo, "init").returncode, 0)
            inside_cache = repo / ".review-cache"
            run_old, run_new = _create_sentinel_archive(inside_cache, repo, with_lock=False)
            before = _snapshot_archive_state(inside_cache)

            def _run_cli_stdout(*cli_args: str) -> str:
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = review.main(list(cli_args))
                self.assertEqual(rc, 0)
                return buf.getvalue()

            list_text = _run_cli_stdout("--list", "--cwd", str(missing_cwd), "--cache-dir", str(inside_cache))
            self.assertIn(run_new, list_text)
            self.assertIn(run_old, list_text)

            listed = json.loads(_run_cli_stdout("--list", "--json", "--cwd", str(repo), "--cache-dir", str(inside_cache)))
            self.assertEqual([item["run_id"] for item in listed], [run_new, run_old])

            show_md = _run_cli_stdout("--show", "latest", "--cwd", str(missing_cwd), "--cache-dir", str(inside_cache))
            self.assertIn("APPROVE_WITH_COMMENTS", show_md)

            show_latest = json.loads(
                _run_cli_stdout("--show", "latest", "--json", "--cwd", str(repo), "--cache-dir", str(inside_cache))
            )
            self.assertEqual(show_latest["responses"], {"codex": VALID_FIVE_SECTION_REVIEW})

            show_old = json.loads(
                _run_cli_stdout("--show", run_old, "--json", "--cwd", str(missing_cwd), "--cache-dir", str(inside_cache))
            )
            self.assertEqual(show_old["responses"], {"codex": "Old review body\n"})

            self.assertFalse((inside_cache / ".lock").exists())
            self.assertFalse((inside_cache / "locks").exists())
            self.assertEqual(_snapshot_archive_state(inside_cache), before)

            # 3. Minimal/partial meta.json renders cleanly in --show Markdown mode without KeyError
            partial_id = "20260103-000000-333333"
            partial_dir = inside_cache / "runs" / partial_id
            partial_dir.mkdir()
            (partial_dir / "meta.json").write_text(
                json.dumps({"run_id": partial_id, "reviewers": [{"name": "codex"}]}),
                encoding="utf-8",
            )
            partial_md = _run_cli_stdout("--show", partial_id, "--cwd", str(missing_cwd), "--cache-dir", str(inside_cache))
            self.assertIn(f"# Cross-AI Review Report (`{partial_id}`)", partial_md)
            self.assertIn("## Reviewer: `codex` (`?`)", partial_md)

            # 4. Malformed and partial index.jsonl entries emit warnings without failing --list
            index_path = inside_cache / "index.jsonl"
            existing_lines = index_path.read_text(encoding="utf-8").splitlines()
            index_path.write_text(
                "\n".join(
                    [
                        json.dumps({"run_id": run_old}),
                        "{broken json",
                        json.dumps({"cwd": str(repo)}),
                        existing_lines[1],
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc = review.main(["--list", "--cwd", str(missing_cwd), "--cache-dir", str(inside_cache)])
            self.assertEqual(rc, 0)
            self.assertIn(run_new, out_buf.getvalue())
            self.assertIn(run_old, out_buf.getvalue())
            self.assertIn("skipping malformed index.jsonl", err_buf.getvalue())


class ReviewArchiveTests(unittest.TestCase):
    def test_open_enforces_workspace_hygiene_eagerly_without_creating_directories(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            nested = repo / "skills" / "demo"
            nested.mkdir(parents=True)
            self.assertEqual(_git(repo, "init").returncode, 0)

            # Reject cache_dir inside Git repo (direct, root-equal, and via symlink)
            bad_cache = repo / ".review-cache"
            with self.assertRaises(review.ReviewError):
                review.ReviewArchive.open(nested, bad_cache)
            self.assertFalse(bad_cache.exists())

            with self.assertRaises(review.ReviewError):
                review.ReviewArchive.open(repo, repo)

            symlink_cache = root / "link-into-repo"
            os.symlink(bad_cache, symlink_cache)
            with self.assertRaises(review.ReviewError):
                review.ReviewArchive.open(nested, symlink_cache)
            self.assertFalse(bad_cache.exists())

            # Valid outside cache_dir succeeds and performs zero directory creation even on reads
            good_cache = root / "outside-cache" / "sub"
            archive = review.ReviewArchive.open(nested, good_cache)
            self.assertEqual(archive.cwd, Path(os.path.realpath(nested)))
            self.assertEqual(archive.root, Path(os.path.realpath(good_cache)))
            self.assertEqual(archive.git_root, Path(os.path.realpath(repo)))
            self.assertEqual(archive.list_runs(), [])
            self.assertEqual(archive.load_attestations(), {})
            self.assertFalse(good_cache.exists())
            self.assertFalse(good_cache.parent.exists())

            # Reject missing cwd, file cwd, and empty/whitespace cache_dir
            missing_cwd = root / "missing"
            with self.assertRaises(review.ReviewError):
                review.ReviewArchive.open(missing_cwd, good_cache)
            file_cwd = root / "file.txt"
            file_cwd.write_text("x\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError):
                review.ReviewArchive.open(file_cwd, good_cache)
            for empty_cache in ("", "   "):
                with self.assertRaises(review.ReviewError):
                    review.ReviewArchive.open(nested, empty_cache)

    def test_open_non_git_allows_xdg_cache_and_rejects_cwd_and_arbitrary_subdirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            xdg = fake_home / ".cache"
            fake_home.mkdir()
            xdg.mkdir()

            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "XDG_CACHE_HOME": str(xdg)}):
                xdg_cache = xdg / "cross-ai-review"
                archive = review.ReviewArchive.open(fake_home, xdg_cache)
                self.assertIsNone(archive.git_root)
                self.assertEqual(archive.cwd, Path(os.path.realpath(fake_home)))
                self.assertEqual(archive.root, Path(os.path.realpath(xdg_cache)))
                self.assertFalse(xdg_cache.exists())

                with self.assertRaises(review.ReviewError):
                    review.ReviewArchive.open(fake_home, fake_home / "bad-cache")
                self.assertFalse((fake_home / "bad-cache").exists())

                with self.assertRaises(review.ReviewError):
                    review.ReviewArchive.open(fake_home, fake_home)

    def _assert_open_fails_without_creating(
        self, cwd: Path, *cache_dirs: Path
    ) -> None:
        for cache_dir in cache_dirs:
            with self.assertRaises(review.ReviewError):
                review.ReviewArchive.open(cwd, cache_dir)
            self.assertFalse(cache_dir.exists())

    def test_open_fails_fast_on_operational_git_root_errors_without_creating_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside_cache = root / "outside-cache"

            # 1. Real corrupt .git/config in nested workspace
            bad_cfg_repo = root / "bad_cfg_repo"
            bad_cfg_nested = bad_cfg_repo / "nested" / "sub"
            bad_cfg_nested.mkdir(parents=True)
            self.assertEqual(_git(bad_cfg_repo, "init").returncode, 0)
            (bad_cfg_repo / ".git" / "config").write_text("[broken\n", encoding="utf-8")
            self._assert_open_fails_without_creating(
                bad_cfg_nested, bad_cfg_repo / ".review-cache", outside_cache
            )

            # 2. Real broken .git gitdir pointer file in nested workspace
            broken_gf_repo = root / "broken_gitfile"
            broken_gf_nested = broken_gf_repo / "nested" / "sub"
            broken_gf_nested.mkdir(parents=True)
            (broken_gf_repo / ".git").write_text("gitdir: /nonexistent/path\n", encoding="utf-8")
            self._assert_open_fails_without_creating(
                broken_gf_nested, broken_gf_repo / ".review-cache", outside_cache
            )

            # 3. Real cwd inside .git directory ("must be run in a work tree")
            normal_repo = root / "normal_repo"
            normal_repo.mkdir()
            self.assertEqual(_git(normal_repo, "init").returncode, 0)
            self._assert_open_fails_without_creating(normal_repo / ".git", outside_cache)

            # 4. Inaccessible .git subdirs/files & broken symlinks (Git 2.25.1 silently falls back if unchecked)
            if os.geteuid() != 0:
                perm_repo = root / "perm_repo"
                perm_nested = perm_repo / "nested" / "sub"
                perm_nested.mkdir(parents=True)
                self.assertEqual(_git(perm_repo, "init").returncode, 0)
                perm_cache = perm_repo / ".review-cache"
                dot_git = perm_repo / ".git"

                for target, locked_mode, restore_mode in (
                    (dot_git, 0o000, 0o700),
                    (dot_git / "HEAD", 0o000, 0o600),
                    (dot_git / "objects", 0o000, 0o700),
                    (dot_git / "refs", 0o000, 0o700),
                ):
                    with self.subTest(chmod_target=target.name):
                        os.chmod(target, locked_mode)
                        try:
                            self._assert_open_fails_without_creating(perm_nested, perm_cache, outside_cache)
                        finally:
                            os.chmod(target, restore_mode)

                # Symlinked .git -> unreadable dir
                sym_repo = root / "sym_repo"
                sym_nested = sym_repo / "nested" / "sub"
                sym_nested.mkdir(parents=True)
                os.symlink(dot_git, sym_repo / ".git")
                os.chmod(dot_git, 0o000)
                try:
                    self._assert_open_fails_without_creating(sym_nested, sym_repo / ".review-cache", outside_cache)
                finally:
                    os.chmod(dot_git, 0o700)

                # Symlinked .git/HEAD -> unreadable file
                sym_head_repo = root / "sym_head_repo"
                sym_head_nested = sym_head_repo / "nested" / "sub"
                sym_head_nested.mkdir(parents=True)
                self.assertEqual(_git(sym_head_repo, "init").returncode, 0)
                unreadable_head = root / "unreadable_head_target"
                unreadable_head.write_text("ref: refs/heads/master\n", encoding="utf-8")
                (sym_head_repo / ".git" / "HEAD").unlink()
                os.symlink(unreadable_head, sym_head_repo / ".git" / "HEAD")
                os.chmod(unreadable_head, 0o000)
                try:
                    self._assert_open_fails_without_creating(
                        sym_head_nested, sym_head_repo / ".review-cache", outside_cache
                    )
                finally:
                    os.chmod(unreadable_head, 0o600)

            # Dangling symlinked .git in nested workspace
            dangling_repo = root / "dangling_repo"
            dangling_nested = dangling_repo / "nested" / "sub"
            dangling_nested.mkdir(parents=True)
            os.symlink(root / "missing_gitdir", dangling_repo / ".git")
            self._assert_open_fails_without_creating(
                dangling_nested, dangling_repo / ".review-cache", outside_cache
            )

            # 5. Fake git CLI covering dubious ownership, non-128 exit, empty stdout, missing git, and mount boundary
            plain_work = root / "plain_work"
            plain_work.mkdir()
            fake_bin = root / "fake_git_bin"
            fake_bin.mkdir()

            for label, script_body in (
                (
                    "dubious_ownership",
                    "#!/bin/sh\necho 'fatal: detected dubious ownership in repository at /tmp/repo' >&2\nexit 128\n",
                ),
                (
                    "non_128_error",
                    "#!/bin/sh\necho 'fatal: not a git repository (or any of the parent directories): .git' >&2\nexit 1\n",
                ),
                (
                    "empty_stdout",
                    "#!/bin/sh\nexit 0\n",
                ),
            ):
                with self.subTest(fake_git=label):
                    git_shim = fake_bin / "git"
                    git_shim.write_text(script_body, encoding="utf-8")
                    os.chmod(git_shim, 0o755)
                    with mock.patch.dict(os.environ, {"PATH": str(fake_bin)}):
                        with self.assertRaises(review.ReviewError) as ctx:
                            review.ReviewArchive.open(plain_work, outside_cache)
                        self.assertNotIn("No such file or directory", str(ctx.exception))
                    self.assertFalse(outside_cache.exists())

            empty_bin = root / "empty_bin"
            empty_bin.mkdir()
            with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
                with self.assertRaises(review.ReviewError):
                    review.ReviewArchive.open(plain_work, outside_cache)
            self.assertFalse(outside_cache.exists())

            # Mount boundary stderr is still classified as genuine non-Git
            git_shim = fake_bin / "git"
            git_shim.write_text(
                "#!/bin/sh\n"
                "echo 'fatal: not a git repository (or any parent up to mount point /mnt)' >&2\n"
                "echo 'Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).' >&2\n"
                "exit 128\n",
                encoding="utf-8",
            )
            os.chmod(git_shim, 0o755)
            with mock.patch.dict(os.environ, {"PATH": str(fake_bin)}):
                archive = review.ReviewArchive.open(plain_work, outside_cache)
                self.assertIsNone(archive.git_root)
                self.assertFalse(outside_cache.exists())

    def test_record_attestation_creates_and_tightens_layout_without_modifying_ancestors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ancestor = root / "ancestor"
            ancestor.mkdir(mode=0o755)
            os.chmod(ancestor, 0o755)
            cache = ancestor / "nested" / "cache"
            cache.mkdir(parents=True, mode=0o755)
            os.chmod(ancestor / "nested", 0o755)
            os.chmod(cache, 0o755)
            for sub in ("runs", "locks"):
                sub_dir = cache / sub
                sub_dir.mkdir(mode=0o755)
                os.chmod(sub_dir, 0o755)

            lock_file = cache / ".lock"
            lock_file.write_text("", encoding="utf-8")
            os.chmod(lock_file, 0o644)
            attest_file = cache / "verified_backends.json"
            attest_file.write_text("{corrupt json", encoding="utf-8")
            os.chmod(attest_file, 0o644)

            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                review.ReviewArchive.record_attestation(
                    cache,
                    "codex",
                    "codex-cli 0.179.0",
                    Path("/opt/bin/codex"),
                    {"readonly_enforced": True},
                )
            self.assertIn("malformed verified_backends.json", err_buf.getvalue())

            # Ancestors stay 0o755 while pre-existing loose root, runs/, locks/ tighten to 0o700 and .lock/attestation to 0o600
            self.assertEqual(stat.S_IMODE(ancestor.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((ancestor / "nested").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((cache / "runs").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((cache / "locks").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(lock_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(attest_file.stat().st_mode), 0o600)

            # Lazy creation on a brand-new archive creates root, runs/, locks/ at 0o700 without modifying 0o755 ancestor
            fresh_cache = ancestor / "fresh_archive"
            review.ReviewArchive.record_attestation(fresh_cache, "codex", "codex-cli 0.179.0", "/opt/bin/codex", {})
            self.assertEqual(stat.S_IMODE(ancestor.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(fresh_cache.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((fresh_cache / "runs").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((fresh_cache / "locks").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((fresh_cache / ".lock").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((fresh_cache / "verified_backends.json").stat().st_mode), 0o600)

            # Second Reviewer merges cleanly without losing the first
            review.ReviewArchive.record_attestation(
                cache,
                "claude",
                "2.1.335",
                "/opt/bin/claude",
                {"isolated_verified": True},
            )
            loaded = review.ReviewArchive.open_readonly(cache).load_attestations()
            self.assertEqual(set(loaded), {"codex", "claude"})
            self.assertEqual(loaded["codex"]["cli_version"], "codex-cli 0.179.0")
            self.assertEqual(loaded["codex"]["binary_path"], "/opt/bin/codex")
            self.assertTrue(loaded["codex"]["smoke_passed"])
            self.assertTrue(loaded["codex"]["verified_at"])
            self.assertEqual(loaded["codex"]["checks"], {"readonly_enforced": True})
            self.assertEqual(loaded["claude"]["cli_version"], "2.1.335")

            # Non-object verified_backends.json is recovered and replaced cleanly
            attest_file.write_text('["not", "an", "object"]\n', encoding="utf-8")
            review.ReviewArchive.record_attestation(cache, "agy", "1.6.3", "/opt/bin/agy", {"ok": True})
            loaded_after_reset = review.ReviewArchive.open_readonly(cache).load_attestations()
            self.assertEqual(set(loaded_after_reset), {"agy"})

            # Validation errors reject invalid inputs before creating a fresh Review Archive
            bad_cache = root / "bad_arg_cache"
            for bad_args in (
                (bad_cache, "unknown", "1.0", "/bin/x", {}),
                (bad_cache, "codex", "", "/bin/x", {}),
                (bad_cache, "codex", "   ", "/bin/x", {}),
                (bad_cache, "codex", "1.0", "", {}),
                (bad_cache, "codex", "1.0", "   ", {}),
                ("", "codex", "1.0", "/bin/x", {}),
                (bad_cache, "codex", "1.0", "/bin/x", ["not-a-mapping"]),
            ):
                with self.assertRaises(review.ReviewError):
                    review.ReviewArchive.record_attestation(*bad_args)  # type: ignore[arg-type]
            self.assertFalse(bad_cache.exists())

    def test_record_attestation_rejects_symlinks_and_non_regular_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside_dir = root / "outside_dir"
            outside_dir.mkdir(mode=0o755)
            os.chmod(outside_dir, 0o755)
            outside_file = root / "outside_file"
            outside_file.write_text("KEEP", encoding="utf-8")
            os.chmod(outside_file, 0o644)

            # 1. Symlinks and regular files at runs/ and locks/
            for subdir_name in ("runs", "locks"):
                for kind in ("symlink_real", "symlink_dangling", "regular_file"):
                    with self.subTest(subdir=subdir_name, kind=kind):
                        cache = root / f"cache_{subdir_name}_{kind}"
                        cache.mkdir()
                        target_entry = cache / subdir_name
                        if kind == "symlink_real":
                            os.symlink(outside_dir, target_entry)
                        elif kind == "symlink_dangling":
                            os.symlink(root / "missing_dir", target_entry)
                        else:
                            target_entry.write_text("not a dir", encoding="utf-8")

                        with self.assertRaises(review.ReviewError):
                            review.ReviewArchive.record_attestation(cache, "codex", "1.0", "/bin/codex", {})
                        self.assertEqual(stat.S_IMODE(outside_dir.stat().st_mode), 0o755)
                        self.assertFalse((cache / "verified_backends.json").exists())

            # 2. Unexpected types at .lock and verified_backends.json
            for fname in (".lock", "verified_backends.json"):
                for kind in ("symlink_real", "symlink_dangling", "dir", "fifo"):
                    with self.subTest(entry=fname, kind=kind):
                        cache = root / f"cache_{fname}_{kind}"
                        cache.mkdir()
                        entry_path = cache / fname
                        if kind == "symlink_real":
                            os.symlink(outside_file, entry_path)
                        elif kind == "symlink_dangling":
                            os.symlink(root / "missing_file", entry_path)
                        elif kind == "dir":
                            entry_path.mkdir()
                        else:
                            os.mkfifo(entry_path)

                        with self.assertRaises(review.ReviewError):
                            review.ReviewArchive.record_attestation(cache, "codex", "1.0", "/bin/codex", {})
                        self.assertEqual(outside_file.read_text(encoding="utf-8"), "KEEP")
                        self.assertEqual(stat.S_IMODE(outside_file.stat().st_mode), 0o644)

            # 3. Archive root itself is a regular file
            file_root = root / "file_root"
            file_root.write_text("x", encoding="utf-8")
            with self.assertRaises(review.ReviewError):
                review.ReviewArchive.record_attestation(file_root, "codex", "1.0", "/bin/codex", {})

    def test_record_attestation_serializes_with_single_exclusive_flock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            cache.mkdir(mode=0o700)
            lock_path = cache / ".lock"

            # 1. Held LOCK_EX blocks record_attestation until released (proves single .lock ownership)
            holder = _spawn_lock_holder(self, lock_path, "EX", allow_create=True)
            done = threading.Event()
            outcome: list[tuple[str, object]] = []

            def _writer() -> None:
                try:
                    review.ReviewArchive.record_attestation(cache, "codex", "0.179.0", "/bin/codex", {"ok": True})
                    outcome.append(("ok", None))
                except BaseException as exc:  # pragma: no cover - surfaced by assertion
                    outcome.append(("err", exc))
                finally:
                    done.set()

            worker = threading.Thread(target=_writer, daemon=True)
            try:
                worker.start()
                self.assertFalse(done.wait(timeout=0.15), "record_attestation proceeded while LOCK_EX was held")
                assert holder.stdin is not None
                holder.stdin.write("RELEASE\n")
                holder.stdin.flush()
                holder.stdin.close()
                self.assertEqual(holder.wait(timeout=5), 0)
                self.assertTrue(done.wait(timeout=5), "record_attestation did not finish after LOCK_EX release")
                worker.join(timeout=5)
            finally:
                _cleanup_child_process(holder)

            self.assertEqual(outcome, [("ok", None)])

            # Confirm exclusive lock was released cleanly
            probe_fd = os.open(lock_path, os.O_RDONLY)
            try:
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe_fd, fcntl.LOCK_UN)
            finally:
                os.close(probe_fd)

            # 2. Concurrent child + parent record_attestation calls via readiness pipe merge cleanly
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    f"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("cross_ai_review", {str(REVIEW_PY)!r})
mod = importlib.util.module_from_spec(spec)
sys.modules["cross_ai_review"] = mod
spec.loader.exec_module(mod)
print("READY", flush=True)
sys.stdin.readline()
mod.ReviewArchive.record_attestation({str(cache)!r}, "claude", "2.1.335", "/bin/claude", {{"ok": True}})
""",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert child.stdout is not None and child.stdin is not None
                ready = child.stdout.readline().strip()
                if ready != "READY":
                    child.kill()
                    _, err = child.communicate(timeout=5)
                    self.fail(f"Child writer failed to start (ready={ready!r}): {err}")
                child.stdin.write("GO\n")
                child.stdin.flush()
                child.stdin.close()
                review.ReviewArchive.record_attestation(cache, "agy", "1.6.3", "/bin/agy", {"ok": True})
                rc = child.wait(timeout=5)
                stderr_out = child.stderr.read() if child.stderr is not None else ""
                self.assertEqual(rc, 0, stderr_out)
            finally:
                _cleanup_child_process(child)

            loaded = review.ReviewArchive.open_readonly(cache).load_attestations()
            self.assertEqual(set(loaded), {"codex", "claude", "agy"})

    def test_cli_lazy_write_init_and_nested_git_fail_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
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
print(json.dumps({{"type": "thread.started", "thread_id": "cli-t1"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )

            # 1. Nested-workspace operational Git failure creates zero archive dirs across CLI modes
            repo = root / "corrupt_repo"
            nested = repo / "nested" / "sub"
            nested.mkdir(parents=True)
            self.assertEqual(_git(repo, "init").returncode, 0)
            (repo / ".git" / "config").write_text("[broken\n", encoding="utf-8")
            nested_cache = repo / ".review-cache"

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", io.StringIO("Plan")):
                    with self.assertRaises(review.ReviewError):
                        review.main(["--host", "agy", "--reviewer", "codex", "--cwd", str(nested), "--cache-dir", str(nested_cache)])
                with self.assertRaises(review.ReviewError):
                    review.main(["--prune", "--cwd", str(nested), "--cache-dir", str(nested_cache)])
            self.assertFalse(nested_cache.exists())

            # 2. Negative --keep-days fails before creating any archive directory
            work = root / "work"
            work.mkdir()
            neg_cache = root / "neg_cache"
            with self.assertRaises(review.ReviewError):
                review.main(["--prune", "--keep-days", "-1", "--cwd", str(work), "--cache-dir", str(neg_cache)])
            self.assertFalse(neg_cache.exists())

            # 3. Successful write run tightens root, runs/, and locks/ to 0o700 without modifying 0o755 ancestors
            ancestor = root / "ancestor"
            ancestor.mkdir(mode=0o755)
            os.chmod(ancestor, 0o755)
            cli_cache = ancestor / "cache"
            cli_cache.mkdir(mode=0o755)
            os.chmod(cli_cache, 0o755)

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", io.StringIO("CLI plan")):
                    rc = review.main(["--host", "agy", "--reviewer", "codex", "--cwd", str(work), "--cache-dir", str(cli_cache)])
            self.assertEqual(rc, 0)
            self.assertEqual(stat.S_IMODE(ancestor.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(cli_cache.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((cli_cache / "runs").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((cli_cache / "locks").stat().st_mode), 0o700)

            # 4. CLI rejects unexpected symlink at runs/ or locks/ during write init
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()
            for subdir in ("runs", "locks"):
                with self.subTest(symlink_subdir=subdir):
                    sym_cache = root / f"sym_cache_{subdir}"
                    sym_cache.mkdir()
                    os.symlink(outside_dir, sym_cache / subdir)
                    with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                        with mock.patch("sys.stdin", io.StringIO("CLI plan")):
                            with self.assertRaises(review.ReviewError) as ctx:
                                review.main(
                                    ["--host", "agy", "--reviewer", "codex", "--cwd", str(work), "--cache-dir", str(sym_cache)]
                                )
                            self.assertIn("symlink", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main()
