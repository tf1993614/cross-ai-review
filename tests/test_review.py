#!/usr/bin/env python3
"""Offline unit & local integration test suite for cross-ai-review."""

from __future__ import annotations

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
import time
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


class CacheAndPathTests(unittest.TestCase):
    def test_git_root_and_subdir_reject_cache_inside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            sub = repo / "skills" / "demo"
            sub.mkdir(parents=True)
            self.assertEqual(_git(repo, "init").returncode, 0)

            bad_cache = repo / ".review-cache"
            with self.assertRaises(review.ReviewError):
                review.resolve_and_validate_paths(str(sub), str(bad_cache))
            self.assertFalse(bad_cache.exists())

            with self.assertRaises(review.ReviewError):
                review.resolve_and_validate_paths(str(repo), str(repo))

            good_cache = root / "outside-cache"
            rcwd, rcache, git_root = review.resolve_and_validate_paths(str(sub), str(good_cache))
            self.assertEqual(rcwd, Path(os.path.realpath(sub)))
            self.assertEqual(rcache, Path(os.path.realpath(good_cache)))
            self.assertEqual(git_root, Path(os.path.realpath(repo)))

    def test_non_git_home_allows_xdg_cache_and_rejects_arbitrary_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            xdg = fake_home / ".cache"
            fake_home.mkdir()
            xdg.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "XDG_CACHE_HOME": str(xdg)}):
                rcwd, rcache, git_root = review.resolve_and_validate_paths(
                    str(fake_home), str(xdg / "cross-ai-review")
                )
                self.assertIsNone(git_root)
                self.assertEqual(rcwd, Path(os.path.realpath(fake_home)))
                self.assertEqual(rcache, Path(os.path.realpath(xdg / "cross-ai-review")))

                with self.assertRaises(review.ReviewError):
                    review.resolve_and_validate_paths(str(fake_home), str(fake_home / "bad-cache"))

                with self.assertRaises(review.ReviewError):
                    review.resolve_and_validate_paths(str(fake_home), str(fake_home))

    def test_permissions_tightened_without_chmodding_ancestors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ancestor = root / "ancestor"
            ancestor.mkdir(mode=0o755)
            os.chmod(ancestor, 0o755)
            cache = ancestor / "cache"
            cache.mkdir(mode=0o755)
            os.chmod(cache, 0o755)
            loose_file = cache / "index.jsonl"
            loose_file.write_text("", encoding="utf-8")
            os.chmod(loose_file, 0o644)

            runs_dir, locks_dir = review.init_cache_tree(cache)
            self.assertEqual(stat.S_IMODE(ancestor.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(runs_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(locks_dir.stat().st_mode), 0o700)

            review.write_private_text(loose_file, "{}\n")
            self.assertEqual(stat.S_IMODE(loose_file.stat().st_mode), 0o600)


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
                # Missing attestation rejects --reviewer auto
                with mock.patch("sys.stdin", io.StringIO("Test plan")):
                    with self.assertRaises(review.ReviewError) as ctx:
                        review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache)])
                    self.assertIn("no matching live smoke attestation", str(ctx.exception))

                # Explicit --reviewer codex succeeds even without attestation (warns & marks smoke_attested=False)
                with mock.patch("sys.stdin", io.StringIO("Test plan")):
                    rc = review.main(["--host", "agy", "--reviewer", "codex", "--cwd", str(cwd), "--cache-dir", str(cache)])
                    self.assertEqual(rc, 0)

                # Write drifted attestation version -> auto still rejects
                review.write_verified_backend(cache, "codex", "codex-cli 0.178.0", bin_dir / "codex", {})
                with mock.patch("sys.stdin", io.StringIO("Test plan")):
                    with self.assertRaises(review.ReviewError):
                        review.main(["--host", "agy", "--cwd", str(cwd), "--cache-dir", str(cache)])

                # Matching version -> auto passes!
                review.write_verified_backend(cache, "codex", "codex-cli 0.179.0", bin_dir / "codex", {})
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
            runs_dir, locks_dir = review.init_cache_tree(cache)

            old1 = runs_dir / "20260101-000001-aaaaaa"
            old2 = runs_dir / "20260101-000002-bbbbbb"
            latest_run = runs_dir / "20261223-120000-cccccc"
            for d, sid in ((old1, "s1"), (old2, "s2"), (latest_run, "s3")):
                d.mkdir()
                review.atomic_write_json(
                    d / "meta.json",
                    {
                        "run_id": d.name,
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "cwd": str(root),
                        "host": "agy",
                        "mode": "plan",
                        "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": sid}],
                    },
                )
                os.utime(d, (1700000000, 1700000000))

            os.symlink(os.path.join("runs", latest_run.name), cache / "latest")
            review.write_private_text(
                cache / "index.jsonl",
                json.dumps({"run_id": old1.name})
                + "\n{broken json\n"
                + json.dumps({"run_id": old2.name})
                + "\n"
                + json.dumps({"run_id": latest_run.name})
                + "\n",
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
            for idx, combo in enumerate(combos):
                cwd = root / f"missing_cwd_{idx}"
                cache = root / f"missing_cache_{idx}"
                self.assertFalse(cwd.exists())
                self.assertFalse(cache.exists())
                with self.subTest(combo=combo):
                    with self.assertRaises(review.ReviewError) as ctx:
                        review.main([*combo, "--cwd", str(cwd), "--cache-dir", str(cache)])
                    self.assertIn("Conflicting", str(ctx.exception))
                    self.assertFalse(cwd.exists(), f"{combo} created cwd")
                    self.assertFalse(cache.exists(), f"{combo} created cache_dir")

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
            for idx, argv in enumerate((["--list", "--show", ""], ["--prune", "--resume", ""])):
                cwd = root / f"conflict_empty_cwd_{idx}"
                cache = root / f"conflict_empty_cache_{idx}"
                with self.subTest(argv=argv):
                    with self.assertRaises(review.ReviewError) as ctx:
                        review.main([*argv, "--cwd", str(cwd), "--cache-dir", str(cache)])
                    self.assertIn("Conflicting", str(ctx.exception))
                    self.assertFalse(cwd.exists())
                    self.assertFalse(cache.exists())

            for idx, argv in enumerate(
                (["--show", ""], ["--show", "   "], ["--resume", ""], ["--resume", "   "])
            ):
                cwd = root / f"standalone_empty_cwd_{idx}"
                cache = root / f"standalone_empty_cache_{idx}"
                with self.subTest(argv=argv):
                    with self.assertRaises(review.ReviewError) as ctx:
                        review.main([*argv, "--cwd", str(cwd), "--cache-dir", str(cache)])
                    self.assertIn("requires a non-empty value", str(ctx.exception))
                    self.assertFalse(cwd.exists())
                    self.assertFalse(cache.exists())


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


if __name__ == "__main__":
    unittest.main()
