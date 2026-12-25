#!/usr/bin/env python3
"""Offline seam tests for --check-backends probing, installer parity, version probing, and effective payloads."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
REVIEW_PY = REPO_ROOT / "skills" / "cross-ai-review" / "scripts" / "review.py"
INSTALL_SH = REPO_ROOT / "install.sh"

if "cross_ai_review" in sys.modules:
    review = sys.modules["cross_ai_review"]
else:
    _spec = importlib.util.spec_from_file_location("cross_ai_review", REVIEW_PY)
    assert _spec is not None and _spec.loader is not None
    review = importlib.util.module_from_spec(_spec)
    sys.modules["cross_ai_review"] = review
    _spec.loader.exec_module(review)


def _create_mock_bin(directory: Path, name: str, script_body: str, *, shebang: str = "#!/usr/bin/env python3") -> Path:
    path = directory / name
    path.write_text(f"{shebang}\n{script_body}\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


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


class _RaisingStdin:
    """Sentinel verifying CLI preflight rejects empty --reviewer before reading stdin."""

    def __init__(self) -> None:
        self.touched = False

    def read(self, size: int | None = -1) -> str:
        self.touched = True
        raise AssertionError("Unexpected read from sys.stdin")

    def readline(self, size: int | None = -1) -> str:
        self.touched = True
        raise AssertionError("Unexpected readline from sys.stdin")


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


def _install_fake_reviewers(bin_dir: Path, *, cmd_log: Path | None = None) -> None:
    log_stmt = (
        "pass"
        if cmd_log is None
        else f'with open({str(cmd_log)!r}, "a", encoding="utf-8") as _lf: '
        '_lf.write(json.dumps({"reviewer": _NAME, "argv": sys.argv, "stdin": _STDIN}) + "\\n")'
    )
    _create_mock_bin(
        bin_dir,
        "codex",
        f"""
import json, sys
_NAME = "codex"
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_STDIN = sys.stdin.read()
{log_stmt}
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-sid-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
    )
    _create_mock_bin(
        bin_dir,
        "claude",
        f"""
import json, sys
_NAME = "claude"
if "--version" in sys.argv:
    print("2.1.335")
    sys.exit(0)
_STDIN = sys.stdin.read()
{log_stmt}
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "claude-sid-1", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
    )
    _create_mock_bin(
        bin_dir,
        "agy",
        f"""
import json, sys
_NAME = "agy"
if "--version" in sys.argv:
    print("1.6.3")
    sys.exit(0)
_STDIN = ""
{log_stmt}
print(json.dumps({{
    "status": "SUCCESS", "conversation_id": "agy-sid-1",
    "response": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
    )


class VersionProbeContractTests(unittest.TestCase):
    def test_get_cli_version_success_and_failure_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            child_env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(root)}

            # 1. Exit 0 + stdout single/multi-line -> returns first non-empty stripped line
            single_bin = _create_mock_bin(
                bin_dir,
                "codex-single",
                'import sys\nprint("  codex-cli 0.179.0  ")\n',
            )
            self.assertEqual(review.get_cli_version("codex", single_bin, child_env), "codex-cli 0.179.0")

            multi_bin = _create_mock_bin(
                bin_dir,
                "codex-multi",
                'import sys\nprint("\\n  codex-cli 0.180.0\\nbuild 1234\\n")\n',
            )
            self.assertEqual(review.get_cli_version("codex", multi_bin, child_env), "codex-cli 0.180.0")

            # 2. Exit 0 + empty stdout + stderr version -> returns stderr line
            stderr_bin = _create_mock_bin(
                bin_dir,
                "claude-stderr",
                'import sys\nsys.stderr.write("  2.1.335 (Claude Code)  \\nextra line\\n")\n',
            )
            self.assertEqual(review.get_cli_version("claude", stderr_bin, child_env), "2.1.335 (Claude Code)")

            # 3. Exit 0 + whitespace-only stdout + stderr version -> returns stderr line
            ws_stdout_bin = _create_mock_bin(
                bin_dir,
                "agy-ws-stdout",
                'import sys\nsys.stdout.write("   \\n\\n  \\t\\n")\nsys.stderr.write("1.6.3\\n")\n',
            )
            self.assertEqual(review.get_cli_version("agy", ws_stdout_bin, child_env), "1.6.3")

            # 4. Exit 1 + stderr error message -> ReviewError containing "exit code 1" and error detail
            err1_bin = _create_mock_bin(
                bin_dir,
                "codex-err1",
                'import sys\nsys.stderr.write("node: error loading shared library\\n")\nsys.exit(1)\n',
            )
            with self.assertRaises(review.ReviewError) as ctx_err1:
                review.get_cli_version("codex", err1_bin, child_env)
            self.assertIn("exit code 1", str(ctx_err1.exception))
            self.assertIn("error loading shared library", str(ctx_err1.exception))

            # 5. Exit 2 + stdout version string -> ReviewError containing "exit code 2"
            err2_bin = _create_mock_bin(
                bin_dir,
                "claude-err2",
                'import sys\nprint("2.1.335")\nsys.exit(2)\n',
            )
            with self.assertRaises(review.ReviewError) as ctx_err2:
                review.get_cli_version("claude", err2_bin, child_env)
            self.assertIn("exit code 2", str(ctx_err2.exception))

            # 6. Exit 127 + empty stdout & stderr -> ReviewError containing "exit code 127"
            err127_bin = _create_mock_bin(
                bin_dir,
                "agy-err127",
                "import sys\nsys.exit(127)\n",
            )
            with self.assertRaises(review.ReviewError) as ctx_err127:
                review.get_cli_version("agy", err127_bin, child_env)
            self.assertIn("exit code 127", str(ctx_err127.exception))

            # 7. Exit 0 + empty stdout & stderr -> ReviewError containing "empty version output"
            empty_bin = _create_mock_bin(
                bin_dir,
                "codex-empty",
                "import sys\nsys.exit(0)\n",
            )
            with self.assertRaises(review.ReviewError) as ctx_empty:
                review.get_cli_version("codex", empty_bin, child_env)
            self.assertIn("empty version output", str(ctx_empty.exception))

            # 8. Exit 0 + whitespace-only stdout & stderr -> ReviewError containing "empty version output"
            ws_both_bin = _create_mock_bin(
                bin_dir,
                "claude-ws",
                'import sys\nsys.stdout.write(" \\n\\t\\n")\nsys.stderr.write("  \\n")\n',
            )
            with self.assertRaises(review.ReviewError) as ctx_ws:
                review.get_cli_version("claude", ws_both_bin, child_env)
            self.assertIn("empty version output", str(ctx_ws.exception))

            # 9. Unspawnable script -> ReviewError containing "Failed to query"
            unspawnable_bin = _create_mock_bin(
                bin_dir,
                "agy-bad-shebang",
                'print("1.6.3")',
                shebang="#!/nonexistent/missing_interpreter",
            )
            with self.assertRaises(review.ReviewError) as ctx_unspawn:
                review.get_cli_version("agy", unspawnable_bin, child_env)
            self.assertIn("Failed to query", str(ctx_unspawn.exception))


class AutoRouteAttestationTests(unittest.TestCase):
    def test_empty_and_auto_reviewer_enforce_attestation_gate_identically(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            _install_fake_reviewers(bin_dir)
            env = _clean_host_env(bin_dir, home_dir=root)

            for reviewer_val in ("", "   ", "auto", "  auto  "):
                with self.subTest(reviewer=reviewer_val):
                    absent_cache = root / f"absent_{abs(hash(reviewer_val))}"
                    with self.assertRaises(review.ReviewError) as ctx_absent:
                        review.run_review(
                            review.ReviewRequest(
                                proposal="Plan",
                                cwd=cwd,
                                cache_dir=absent_cache,
                                reviewer=reviewer_val,
                                host="agy",
                            ),
                            env=env,
                        )
                    self.assertIn("no matching live smoke attestation", str(ctx_absent.exception))
                    self.assertFalse(absent_cache.exists())

                    stale_cache = root / f"stale_{abs(hash(reviewer_val))}"
                    review.ReviewArchive.record_attestation(
                        stale_cache, "codex", "codex-cli 0.178.0", bin_dir / "codex", {}
                    )
                    with self.assertRaises(review.ReviewError) as ctx_stale:
                        review.run_review(
                            review.ReviewRequest(
                                proposal="Plan",
                                cwd=cwd,
                                cache_dir=stale_cache,
                                reviewer=reviewer_val,
                                host="agy",
                            ),
                            env=env,
                        )
                    self.assertIn("no matching live smoke attestation", str(ctx_stale.exception))

                    ok_cache = root / f"ok_{abs(hash(reviewer_val))}"
                    review.ReviewArchive.record_attestation(
                        ok_cache, "codex", "codex-cli 0.179.0", bin_dir / "codex", {}
                    )
                    res = review.run_review(
                        review.ReviewRequest(
                            proposal="Plan",
                            cwd=cwd,
                            cache_dir=ok_cache,
                            reviewer=reviewer_val,
                            host="agy",
                        ),
                        env=env,
                    )
                    self.assertEqual(res.exit_code, 0)
                    self.assertEqual([o.name for o in res.outcomes], ["codex"])
                    self.assertTrue(res.outcomes[0].smoke_attested)

            # Unknown host fails identically for "" and "auto"
            unknown_cache = root / "unknown_cache"
            for reviewer_val in ("", "auto"):
                with self.assertRaises(review.ReviewError) as ctx_host:
                    review.run_review(
                        review.ReviewRequest(
                            proposal="Plan",
                            cwd=cwd,
                            cache_dir=unknown_cache,
                            reviewer=reviewer_val,
                            host="auto",
                        ),
                        env=env,
                    )
                self.assertIn("without a known --host", str(ctx_host.exception))
            self.assertFalse(unknown_cache.exists())

            # CLI main() with --reviewer "" enforces attestation gate before reading stdin
            cli_cache = root / "cli_cache"
            stdin_sentinel = _RaisingStdin()
            with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stdin", stdin_sentinel):
                with self.assertRaises(review.ReviewError) as ctx_cli:
                    review.main(
                        [
                            "--host",
                            "agy",
                            "--reviewer",
                            "",
                            "--cwd",
                            str(cwd),
                            "--cache-dir",
                            str(cli_cache),
                        ]
                    )
            self.assertFalse(stdin_sentinel.touched)
            self.assertIn("no matching live smoke attestation", str(ctx_cli.exception))
            self.assertFalse(cli_cache.exists())


class EffectivePayloadArchivalTests(unittest.TestCase):
    def test_agy_effective_payload_persisted_across_single_parallel_resume_and_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            cmd_log = root / "cmds.jsonl"
            _install_fake_reviewers(bin_dir, cmd_log=cmd_log)
            env = _clean_host_env(bin_dir, home_dir=root)

            # 1. Single agy run: payload.md stays shared (without note), payload-agy.md has note (0o600)
            single_res = review.run_review(
                review.ReviewRequest(
                    proposal="Inspect single agy payload",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="agy",
                    host="codex",
                ),
                env=env,
            )
            self.assertEqual(single_res.exit_code, 0)
            shared_payload = (single_res.archive_dir / "payload.md").read_text(encoding="utf-8")
            agy_payload_path = single_res.archive_dir / "payload-agy.md"
            self.assertTrue(agy_payload_path.is_file())
            self.assertEqual(stat.S_IMODE(agy_payload_path.stat().st_mode), 0o600)
            agy_payload = agy_payload_path.read_text(encoding="utf-8")
            self.assertNotIn(review.AGY_HEADLESS_TOOL_NOTE, shared_payload)
            self.assertTrue(agy_payload.startswith(review.AGY_HEADLESS_TOOL_NOTE))
            self.assertEqual(agy_payload, f"{review.AGY_HEADLESS_TOOL_NOTE}{shared_payload}")
            self.assertEqual(single_res.outcomes[0].payload_file, "payload-agy.md")
            disk_meta_single = json.loads((single_res.archive_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_meta_single["reviewers"][0]["payload_file"], "payload-agy.md")

            single_cmd = json.loads(cmd_log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(single_cmd["reviewer"], "agy")
            self.assertEqual(single_cmd["argv"][single_cmd["argv"].index("-p") + 1], agy_payload)

            # 2. Parallel codex,claude,agy run
            cmd_log.write_text("", encoding="utf-8")
            parallel_res = review.run_review(
                review.ReviewRequest(
                    proposal="Inspect parallel payloads",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex,claude,agy",
                    host="unknown",
                ),
                env=env,
            )
            self.assertEqual(parallel_res.exit_code, 0)
            p_shared = (parallel_res.archive_dir / "payload.md").read_text(encoding="utf-8")
            p_agy = (parallel_res.archive_dir / "payload-agy.md").read_text(encoding="utf-8")
            self.assertNotIn(review.AGY_HEADLESS_TOOL_NOTE, p_shared)
            self.assertEqual(p_agy, f"{review.AGY_HEADLESS_TOOL_NOTE}{p_shared}")
            self.assertFalse((parallel_res.archive_dir / "payload-codex.md").exists())
            self.assertFalse((parallel_res.archive_dir / "payload-claude.md").exists())

            by_name = {o.name: o for o in parallel_res.outcomes}
            self.assertEqual(by_name["codex"].payload_file, "payload.md")
            self.assertEqual(by_name["claude"].payload_file, "payload.md")
            self.assertEqual(by_name["agy"].payload_file, "payload-agy.md")
            disk_meta_parallel = json.loads((parallel_res.archive_dir / "meta.json").read_text(encoding="utf-8"))
            disk_by_name = {r["name"]: r for r in disk_meta_parallel["reviewers"]}
            self.assertEqual(disk_by_name["codex"]["payload_file"], "payload.md")
            self.assertEqual(disk_by_name["claude"]["payload_file"], "payload.md")
            self.assertEqual(disk_by_name["agy"]["payload_file"], "payload-agy.md")

            recorded = {
                entry["reviewer"]: entry
                for entry in (json.loads(line) for line in cmd_log.read_text(encoding="utf-8").splitlines())
            }
            self.assertEqual(recorded["codex"]["stdin"], p_shared)
            self.assertEqual(recorded["claude"]["stdin"], p_shared)
            self.assertEqual(recorded["agy"]["argv"][recorded["agy"]["argv"].index("-p") + 1], p_agy)

            # 3. Resumed agy run preserves shared payload.md and persists payload-agy.md
            resume_res = review.run_review(
                review.ReviewRequest(
                    proposal="Follow-up on agy",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="agy",
                    host="codex",
                    resume=single_res.run_id,
                ),
                env=env,
            )
            self.assertEqual(resume_res.exit_code, 0)
            r_shared = (resume_res.archive_dir / "payload.md").read_text(encoding="utf-8")
            r_agy = (resume_res.archive_dir / "payload-agy.md").read_text(encoding="utf-8")
            self.assertNotIn(review.AGY_HEADLESS_TOOL_NOTE, r_shared)
            self.assertEqual(r_agy, f"{review.AGY_HEADLESS_TOOL_NOTE}{r_shared}")
            self.assertEqual(resume_res.outcomes[0].payload_file, "payload-agy.md")
            disk_meta_resume = json.loads((resume_res.archive_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_meta_resume["reviewers"][0]["payload_file"], "payload-agy.md")

            # 4. Pre-spawn cancelled agy run still persists payload-agy.md referenced in meta.json
            cancel_ev = threading.Event()
            cancel_ev.set()
            cancelled_res = review.run_review(
                review.ReviewRequest(
                    proposal="Cancelled agy run",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="agy",
                    host="codex",
                ),
                env=env,
                cancel_event=cancel_ev,
            )
            self.assertEqual(cancelled_res.exit_code, 1)
            c_shared = (cancelled_res.archive_dir / "payload.md").read_text(encoding="utf-8")
            c_agy_path = cancelled_res.archive_dir / "payload-agy.md"
            self.assertTrue(c_agy_path.is_file())
            self.assertEqual(c_agy_path.read_text(encoding="utf-8"), f"{review.AGY_HEADLESS_TOOL_NOTE}{c_shared}")
            self.assertEqual(cancelled_res.outcomes[0].payload_file, "payload-agy.md")
            disk_meta_cancel = json.loads((cancelled_res.archive_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_meta_cancel["reviewers"][0]["payload_file"], "payload-agy.md")


def _snapshot_tree_with_mtime(cache_dir: Path) -> dict[str, tuple[str, int, int, bytes | str]]:
    """Capture exact entries, mode bits, mtime_ns, and symlink/file contents."""
    state: dict[str, tuple[str, int, int, bytes | str]] = {}
    for root_str, dirnames, filenames in os.walk(cache_dir, followlinks=False):
        root_path = Path(root_str)
        rel_root = "." if root_path == cache_dir else str(root_path.relative_to(cache_dir))
        st_dir = os.lstat(root_path)
        state[rel_root] = ("dir", stat.S_IMODE(st_dir.st_mode), st_dir.st_mtime_ns, "")
        for name in sorted(dirnames + filenames):
            p = root_path / name
            rel = str(p.relative_to(cache_dir))
            st = os.lstat(p)
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                state[rel] = ("symlink", mode, st.st_mtime_ns, os.readlink(p))
            elif stat.S_ISREG(st.st_mode):
                state[rel] = ("file", mode, st.st_mtime_ns, p.read_bytes())
    return state


def _make_isolated_sys_bin(directory: Path) -> Path:
    """Create a minimal bin directory containing only python3 and env (no host CLIs)."""
    directory.mkdir(parents=True, exist_ok=True)
    os.symlink(sys.executable, directory / "python3")
    env_exe = shutil.which("env")
    if env_exe:
        os.symlink(env_exe, directory / "env")
    return directory


def _git_run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=False)


class CheckBackendsCliTests(unittest.TestCase):
    def test_absent_paths_and_sentinel_archive_zero_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_bin = _make_isolated_sys_bin(root / "sys_bin")
            empty_home = root / "empty_home"
            empty_home.mkdir()
            missing_cwd = root / "missing_cwd"
            absent_cache = root / "absent_cache"
            env = {"PATH": str(sys_bin), "HOME": str(empty_home)}

            # 1. Absent --cwd and absent --cache-dir via main() (text & --json)
            with mock.patch.dict(os.environ, env, clear=True):
                text_buf = io.StringIO()
                with mock.patch("sys.stdout", text_buf):
                    rc_text = review.main(
                        ["--check-backends", "--cwd", str(missing_cwd), "--cache-dir", str(absent_cache)]
                    )
                self.assertEqual(rc_text, 0)
                self.assertFalse(missing_cwd.exists())
                self.assertFalse(absent_cache.exists())
                for name in ("codex", "claude", "agy"):
                    self.assertIn(f"MISSING: {name} CLI not found", text_buf.getvalue())

                json_buf = io.StringIO()
                with mock.patch("sys.stdout", json_buf):
                    rc_json = review.main(
                        ["--check-backends", "--json", "--cwd", str(missing_cwd), "--cache-dir", str(absent_cache)]
                    )
                self.assertEqual(rc_json, 0)
                self.assertFalse(missing_cwd.exists())
                self.assertFalse(absent_cache.exists())
                parsed_absent = json.loads(json_buf.getvalue())
                self.assertEqual([r["name"] for r in parsed_absent["reviewers"]], ["codex", "claude", "agy"])
                for rec in parsed_absent["reviewers"]:
                    self.assertEqual(rec["status"], "missing")
                    self.assertFalse(rec["found"])
                    self.assertIsNone(rec["binary_path"])
                    self.assertIsNone(rec["cli_version"])
                    self.assertFalse(rec["smoke_attested"])
                    self.assertIsNone(rec["error"])

            # Subprocess check on absent paths
            sub_absent = subprocess.run(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--check-backends",
                    "--json",
                    "--cwd",
                    str(missing_cwd),
                    "--cache-dir",
                    str(absent_cache),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub_absent.returncode, 0, sub_absent.stderr)
            self.assertFalse(missing_cwd.exists())
            self.assertFalse(absent_cache.exists())
            self.assertEqual(len(json.loads(sub_absent.stdout)["reviewers"]), 3)

            # 2. Sentinel archive inside a Git repo --cwd (proving --cwd Git validation skipped & zero mutation)
            repo = root / "git_repo"
            repo.mkdir()
            self.assertEqual(_git_run(repo, "init").returncode, 0)
            inside_cache = repo / ".review-cache"
            runs_dir = inside_cache / "runs" / "20260102-120000-222222"
            runs_dir.mkdir(parents=True)
            (runs_dir / "meta.json").write_text(
                json.dumps({"run_id": "20260102-120000-222222", "reviewers": []}) + "\n",
                encoding="utf-8",
            )
            os.symlink("runs/20260102-120000-222222", inside_cache / "latest")
            attest_file = inside_cache / "verified_backends.json"
            attest_file.write_text(
                json.dumps(
                    {
                        "codex": {
                            "cli_version": "codex-cli 0.179.0",
                            "binary_path": "/usr/local/bin/codex",
                            "smoke_passed": True,
                            "verified_at": "2026-01-02T12:00:00+00:00",
                            "checks": {"workspace_unchanged": True},
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            os.chmod(attest_file, 0o644)
            os.chmod(inside_cache, 0o755)
            before = _snapshot_tree_with_mtime(inside_cache)

            extra_flag_cases: tuple[list[str], ...] = ([], ["--json"])
            for extra_flag in extra_flag_cases:
                sub_sentinel = subprocess.run(
                    [
                        sys.executable,
                        str(REVIEW_PY),
                        "--check-backends",
                        *extra_flag,
                        "--cwd",
                        str(repo),
                        "--cache-dir",
                        str(inside_cache),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(sub_sentinel.returncode, 0, sub_sentinel.stderr)
            self.assertFalse((inside_cache / ".lock").exists())
            self.assertFalse((inside_cache / "locks").exists())
            self.assertEqual(_snapshot_tree_with_mtime(inside_cache), before)

    def test_discovery_env_isolation_attestation_and_probe_error_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_bin = _make_isolated_sys_bin(root / "sys_bin")
            path_bin = root / "path_bin"
            path_bin.mkdir()
            fake_home = root / "home"
            fake_home.mkdir()
            cache = root / "cache"
            missing_cwd = root / "missing_cwd"

            # 1. codex ONLY under ~/.nvm/versions/node/v22.14.0/bin/codex symlink -> ../lib/...
            nvm_ver_dir = fake_home / ".nvm" / "versions" / "node" / "v22.14.0"
            nvm_bin = nvm_ver_dir / "bin"
            nvm_pkg_bin = nvm_ver_dir / "lib" / "node_modules" / "@openai" / "codex" / "bin"
            nvm_bin.mkdir(parents=True)
            nvm_pkg_bin.mkdir(parents=True)
            _create_mock_bin(
                nvm_bin,
                "node",
                "import runpy, sys\nsys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name='__main__')\n",
                shebang=f"#!{sys.executable}",
            )
            codex_js = _create_mock_bin(
                nvm_pkg_bin,
                "codex.js",
                """
import os, sys
for forbidden in ("ANTIGRAVITY_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
    assert forbidden not in os.environ, f"Leaked {forbidden} into codex"
print("codex-cli 0.179.0")
""",
                shebang="#!/usr/bin/env node",
            )
            nvm_codex_link = nvm_bin / "codex"
            os.symlink(os.path.relpath(codex_js, nvm_bin), nvm_codex_link)

            # 2. claude ONLY under ~/.local/bin/claude
            local_bin = fake_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            claude_bin = _create_mock_bin(
                local_bin,
                "claude",
                """
import os, sys
for forbidden in ("ANTIGRAVITY_AGENT", "CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
    assert forbidden not in os.environ, f"Leaked {forbidden} into claude"
print("2.1.335 (Claude Code)")
""",
            )

            # 3. agy on PATH
            agy_bin = _create_mock_bin(
                path_bin,
                "agy",
                """
import os, sys
for forbidden in ("CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
    assert forbidden not in os.environ, f"Leaked {forbidden} into agy"
print("1.6.3")
""",
            )

            review.ReviewArchive.record_attestation(
                cache, "codex", "codex-cli 0.179.0", nvm_codex_link, {"workspace_unchanged": True}
            )
            review.ReviewArchive.record_attestation(
                cache, "claude", "2.1.330 (Claude Code)", claude_bin, {"workspace_unchanged": True}
            )

            mixed_env = {
                "PATH": f"{path_bin}:{sys_bin}",
                "HOME": str(fake_home),
                "ANTIGRAVITY_AGENT": "1",
                "CODEX_THREAD_ID": "t-ambient",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_ENTRYPOINT": "cli",
            }
            sub_json = subprocess.run(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--check-backends",
                    "--json",
                    "--cwd",
                    str(missing_cwd),
                    "--cache-dir",
                    str(cache),
                ],
                env=mixed_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub_json.returncode, 0, sub_json.stderr)
            report = json.loads(sub_json.stdout)
            by_name = {r["name"]: r for r in report["reviewers"]}

            self.assertEqual(by_name["codex"]["status"], "attested")
            self.assertTrue(by_name["codex"]["found"])
            self.assertEqual(by_name["codex"]["binary_path"], str(nvm_bin.resolve() / "codex"))
            self.assertEqual(by_name["codex"]["cli_version"], "codex-cli 0.179.0")
            self.assertTrue(by_name["codex"]["smoke_attested"])
            self.assertEqual(by_name["codex"]["attested_version"], "codex-cli 0.179.0")
            self.assertIsNotNone(by_name["codex"]["verified_at"])
            self.assertIsNone(by_name["codex"]["error"])
            self.assertIn("ATTESTED (", by_name["codex"]["summary"])

            self.assertEqual(by_name["claude"]["status"], "stale")
            self.assertTrue(by_name["claude"]["found"])
            self.assertEqual(by_name["claude"]["binary_path"], str(claude_bin.resolve()))
            self.assertEqual(by_name["claude"]["cli_version"], "2.1.335 (Claude Code)")
            self.assertFalse(by_name["claude"]["smoke_attested"])
            self.assertEqual(by_name["claude"]["attested_version"], "2.1.330 (Claude Code)")
            self.assertIn("STALE_ATTESTATION", by_name["claude"]["summary"])

            self.assertEqual(by_name["agy"]["status"], "unattested")
            self.assertTrue(by_name["agy"]["found"])
            self.assertEqual(by_name["agy"]["binary_path"], str(agy_bin.resolve()))
            self.assertEqual(by_name["agy"]["cli_version"], "1.6.3")
            self.assertFalse(by_name["agy"]["smoke_attested"])
            self.assertIsNone(by_name["agy"]["attested_version"])
            self.assertIn("UNATTESTED", by_name["agy"]["summary"])

            sub_text = subprocess.run(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--check-backends",
                    "--cwd",
                    str(missing_cwd),
                    "--cache-dir",
                    str(cache),
                ],
                env=mixed_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub_text.returncode, 0, sub_text.stderr)
            self.assertEqual(
                sub_text.stdout.splitlines(),
                [r["summary"] for r in report["reviewers"]],
            )

            # 4. Probe error matrix: codex exits 1, claude prints empty output, agy missing
            err_path_bin = root / "err_path_bin"
            err_path_bin.mkdir()
            err_home = root / "err_home"
            err_home.mkdir()
            _create_mock_bin(
                err_path_bin,
                "codex",
                'import sys\nsys.stderr.write("broken codex binary\\n")\nsys.exit(1)\n',
            )
            _create_mock_bin(err_path_bin, "claude", "import sys\nsys.exit(0)\n")
            err_env = {"PATH": f"{err_path_bin}:{sys_bin}", "HOME": str(err_home)}

            sub_err_json = subprocess.run(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--check-backends",
                    "--json",
                    "--cwd",
                    str(missing_cwd),
                    "--cache-dir",
                    str(cache),
                ],
                env=err_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub_err_json.returncode, 0, sub_err_json.stderr)
            err_by_name = {r["name"]: r for r in json.loads(sub_err_json.stdout)["reviewers"]}
            self.assertEqual(err_by_name["codex"]["status"], "probe_error")
            self.assertTrue(err_by_name["codex"]["found"])
            self.assertIsNotNone(err_by_name["codex"]["binary_path"])
            self.assertIsNone(err_by_name["codex"]["cli_version"])
            self.assertIn("exit code 1", err_by_name["codex"]["error"] or "")

            self.assertEqual(err_by_name["claude"]["status"], "probe_error")
            self.assertTrue(err_by_name["claude"]["found"])
            self.assertIsNotNone(err_by_name["claude"]["binary_path"])
            self.assertIsNone(err_by_name["claude"]["cli_version"])
            self.assertIn("empty version output", err_by_name["claude"]["error"] or "")

            self.assertEqual(err_by_name["agy"]["status"], "missing")
            self.assertFalse(err_by_name["agy"]["found"])

            sub_err_text = subprocess.run(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--check-backends",
                    "--cwd",
                    str(missing_cwd),
                    "--cache-dir",
                    str(cache),
                ],
                env=err_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub_err_text.returncode, 0, sub_err_text.stderr)
            self.assertIn("PROBE_ERROR (", sub_err_text.stdout)
            self.assertIn("MISSING: agy CLI not found", sub_err_text.stdout)

            # 5. Archive containment: symlinked verified_backends.json fails fast
            sym_cache = root / "sym_cache"
            sym_cache.mkdir()
            outside = root / "outside.json"
            outside.write_text("{}\n", encoding="utf-8")
            os.symlink(outside, sym_cache / "verified_backends.json")
            sub_sym = subprocess.run(
                [
                    sys.executable,
                    str(REVIEW_PY),
                    "--check-backends",
                    "--cwd",
                    str(missing_cwd),
                    "--cache-dir",
                    str(sym_cache),
                ],
                env=err_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sub_sym.returncode, 1)
            self.assertIn("symlink", sub_sym.stderr.lower())


def _make_installer_sys_bin(directory: Path) -> Path:
    """Create isolated sys_bin with POSIX/shell tools used by install.sh, excluding Reviewer CLIs."""
    _make_isolated_sys_bin(directory)
    for tool in ("bash", "cat", "dirname", "mkdir", "ln", "chmod", "rm", "tr", "sed"):
        found = shutil.which(tool)
        if found and not (directory / tool).exists():
            os.symlink(found, directory / tool)
    return directory


class InstallerCheckParityTests(unittest.TestCase):
    def _stage_repo(self, root: Path) -> tuple[Path, Path, Path, Path, Path]:
        repo = root / "repo"
        skill_src = repo / "skills" / "cross-ai-review"
        scripts_dir = skill_src / "scripts"
        scripts_dir.mkdir(parents=True)
        install_sh = repo / "install.sh"
        shutil.copy2(INSTALL_SH, install_sh)
        os.chmod(install_sh, 0o755)
        review_py = scripts_dir / "review.py"
        shutil.copy2(REVIEW_PY, review_py)
        os.chmod(review_py, 0o755)
        (skill_src / "SKILL.md").write_text("---\nname: cross-ai-review\n---\n", encoding="utf-8")

        fake_home = root / "home"
        fake_home.mkdir()
        cache_dir = root / "cache"
        sys_bin = _make_installer_sys_bin(root / "sys_bin")
        return install_sh, review_py, fake_home, cache_dir, sys_bin

    def test_installer_check_delegation_parity_permissions_and_zero_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install_sh, review_py, fake_home, cache_dir, sys_bin = self._stage_repo(root)
            path_bin = root / "path_bin"
            path_bin.mkdir()

            # 1. Install symlinks first
            base_env = {
                "PATH": f"{path_bin}:{sys_bin}",
                "HOME": str(fake_home),
                "CROSS_AI_REVIEW_CACHE_DIR": str(cache_dir),
                "ANTIGRAVITY_AGENT": "1",
                "CODEX_THREAD_ID": "t-ambient",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_ENTRYPOINT": "cli",
            }
            init_proc = subprocess.run([str(install_sh)], env=base_env, capture_output=True, text=True, check=False)
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)

            # 2. nvm-symlinked codex (sibling node, not on PATH) supporting --version and mcp list
            nvm_ver_dir = fake_home / ".nvm" / "versions" / "node" / "v22.14.0"
            nvm_bin = nvm_ver_dir / "bin"
            nvm_pkg_bin = nvm_ver_dir / "lib" / "node_modules" / "@openai" / "codex" / "bin"
            nvm_bin.mkdir(parents=True)
            nvm_pkg_bin.mkdir(parents=True)
            _create_mock_bin(
                nvm_bin,
                "node",
                "import runpy, sys\nsys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name='__main__')\n",
                shebang=f"#!{sys.executable}",
            )
            codex_js = _create_mock_bin(
                nvm_pkg_bin,
                "codex.js",
                """
import os, sys
if "--version" in sys.argv:
    for forbidden in ("ANTIGRAVITY_AGENT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        assert forbidden not in os.environ
    print("codex-cli 0.179.0")
    sys.exit(0)
if sys.argv[1:3] == ["mcp", "list"]:
    print("Name  Command")
    print("fs    npx server-fs")
    print("extra third line")
    sys.exit(0)
sys.exit(1)
""",
                shebang="#!/usr/bin/env node",
            )
            nvm_codex_link = nvm_bin / "codex"
            os.symlink(os.path.relpath(codex_js, nvm_bin), nvm_codex_link)

            # 3. ~/.local/bin/claude (not on PATH) supporting --version and auth status
            local_bin = fake_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            _create_mock_bin(
                local_bin,
                "claude",
                """
import os, sys
for forbidden in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
    assert forbidden not in os.environ, f"Leaked {forbidden} into claude"
if "--version" in sys.argv:
    print("2.1.335 (Claude Code)")
    sys.exit(0)
if sys.argv[1:3] == ["auth", "status"]:
    print("Logged in as verifier@example.com")
    sys.exit(0)
sys.exit(1)
""",
            )

            # 4. agy on PATH returning empty output on --version (must not crash install.sh --check)
            _create_mock_bin(path_bin, "agy", "import sys\nsys.exit(0)\n")

            # Seed attestation + sentinel archive state at loose modes
            review.ReviewArchive.record_attestation(
                cache_dir, "codex", "codex-cli 0.179.0", nvm_codex_link, {"workspace_unchanged": True}
            )
            os.chmod(cache_dir, 0o755)
            os.chmod(cache_dir / "verified_backends.json", 0o644)
            os.remove(cache_dir / ".lock")
            before_cache = _snapshot_tree_with_mtime(cache_dir)

            expected_probe = subprocess.run(
                [sys.executable, str(review_py), "--check-backends", "--cache-dir", str(cache_dir)],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(expected_probe.returncode, 0, expected_probe.stderr)

            os.chmod(review_py, 0o700)
            chk_proc = subprocess.run(
                [str(install_sh), "--check"],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk_proc.returncode, 0, f"STDERR:\n{chk_proc.stderr}\nSTDOUT:\n{chk_proc.stdout}")
            self.assertIn("Check PASSED.", chk_proc.stdout)
            self.assertNotIn("unbound variable", chk_proc.stderr)
            for line in expected_probe.stdout.splitlines():
                self.assertIn(line, chk_proc.stdout.splitlines())
            self.assertIn("claude auth status: Logged in as verifier@example.com", chk_proc.stdout)
            self.assertIn("Codex MCP list: Name  Command fs    npx server-fs", chk_proc.stdout)
            self.assertNotIn("extra third line", chk_proc.stdout)
            self.assertEqual(stat.S_IMODE(review_py.stat().st_mode), 0o700)
            self.assertEqual(_snapshot_tree_with_mtime(cache_dir), before_cache)
            self.assertFalse((cache_dir / ".lock").exists())

            # Non-executable review.py fails --check without changing 0o644 permissions
            os.chmod(review_py, 0o644)
            chk_nonexec = subprocess.run(
                [str(install_sh), "--check"],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(chk_nonexec.returncode, 0)
            self.assertIn("not executable", chk_nonexec.stderr)
            self.assertEqual(stat.S_IMODE(review_py.stat().st_mode), 0o644)

    def test_installer_check_set_u_edge_cases_absent_cache_and_symlink_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install_sh, _, fake_home, _, sys_bin = self._stage_repo(root)
            path_bin = root / "path_bin"
            path_bin.mkdir()

            base_env = {"PATH": f"{path_bin}:{sys_bin}", "HOME": str(fake_home)}
            self.assertEqual(
                subprocess.run([str(install_sh)], env=base_env, capture_output=True, text=True, check=False).returncode,
                0,
            )

            # 1. All-missing CLIs + absent CROSS_AI_REVIEW_CACHE_DIR -> exits 0, no cache created, no unbound variable
            chk_missing = subprocess.run(
                [str(install_sh), "--check"],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk_missing.returncode, 0, chk_missing.stderr)
            self.assertNotIn("unbound variable", chk_missing.stderr)
            for name in ("codex", "claude", "agy"):
                self.assertIn(f"MISSING: {name} CLI not found", chk_missing.stdout)
            self.assertFalse((fake_home / ".cache" / "cross-ai-review").exists())

            # 2. Only claude present
            claude_exe = _create_mock_bin(
                path_bin,
                "claude",
                """
import sys
if "--version" in sys.argv:
    print("2.1.335"); sys.exit(0)
if sys.argv[1:3] == ["auth", "status"]:
    print("Authenticated"); sys.exit(0)
""",
            )
            chk_claude = subprocess.run(
                [str(install_sh), "--check"],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk_claude.returncode, 0, chk_claude.stderr)
            self.assertNotIn("unbound variable", chk_claude.stderr)
            self.assertIn("claude auth status: Authenticated", chk_claude.stdout)
            self.assertNotIn("Codex MCP list:", chk_claude.stdout)
            claude_exe.unlink()

            # 3. Only codex present
            _create_mock_bin(
                path_bin,
                "codex",
                """
import sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
if sys.argv[1:3] == ["mcp", "list"]:
    print("No MCP servers configured."); sys.exit(0)
""",
            )
            chk_codex = subprocess.run(
                [str(install_sh), "--check"],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk_codex.returncode, 0, chk_codex.stderr)
            self.assertNotIn("unbound variable", chk_codex.stderr)
            self.assertIn("Codex MCP list: No MCP servers configured.", chk_codex.stdout)
            self.assertNotIn("claude auth status:", chk_codex.stdout)

            # 4. Symlinked verified_backends.json fails cleanly under set -u
            sym_cache = root / "sym_cache"
            sym_cache.mkdir()
            outside = root / "outside.json"
            outside.write_text("{}\n", encoding="utf-8")
            os.symlink(outside, sym_cache / "verified_backends.json")
            chk_sym = subprocess.run(
                [str(install_sh), "--check"],
                env={**base_env, "CROSS_AI_REVIEW_CACHE_DIR": str(sym_cache)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk_sym.returncode, 1)
            self.assertNotIn("unbound variable", chk_sym.stderr)
            self.assertIn("--check-backends failed", chk_sym.stderr)


class AdapterCommandContractTests(unittest.TestCase):
    def test_codex_adapter_command_and_validation_contract(self) -> None:
        adapter = review.ADAPTERS["codex"]
        self.assertTrue(adapter.uses_stdin_file)
        self.assertEqual(adapter.format_prompt("raw prompt"), "raw prompt")

        bin_path = Path("/opt/bin/codex")
        cwd = Path("/tmp/workspace")
        out_msg = Path("/tmp/cache/last-codex.md")

        minimal_cmd = adapter.build_command(
            bin_path=bin_path,
            resolved_cwd=cwd,
            out_msg_path=out_msg,
            assembled_prompt="ignored",
            model=None,
            effort=None,
            profile=None,
            isolated=False,
            timeout=600,
            session_id=None,
        )
        self.assertEqual(
            minimal_cmd,
            [
                str(bin_path),
                "exec",
                "-s",
                "read-only",
                "-C",
                str(cwd),
                "--skip-git-repo-check",
                "--ignore-rules",
                "--json",
                "-o",
                str(out_msg),
                "-",
            ],
        )

        resume_cmd = adapter.build_command(
            bin_path=bin_path,
            resolved_cwd=cwd,
            out_msg_path=out_msg,
            assembled_prompt="ignored",
            model="gpt-6.3-astra",
            effort="xhigh",
            profile="deepseek",
            isolated=False,
            timeout=300,
            session_id="codex-sid-9",
        )
        self.assertEqual(
            resume_cmd,
            [
                str(bin_path),
                "exec",
                "-s",
                "read-only",
                "-C",
                str(cwd),
                "-p",
                "deepseek",
                "resume",
                "--skip-git-repo-check",
                "--ignore-rules",
                "--json",
                "-o",
                str(out_msg),
                "-m",
                "gpt-6.3-astra",
                "-c",
                'model_reasoning_effort="xhigh"',
                "codex-sid-9",
                "-",
            ],
        )

        adapter.validate_inputs(
            assembled_prompt="x" * 200_000,
            model=None,
            effort="ultra",
            profile="deepseek",
            isolated=False,
        )
        with self.assertRaises(review.ReviewError) as ctx_eff:
            adapter.validate_inputs(
                assembled_prompt="ok",
                model=None,
                effort="none",
                profile=None,
                isolated=False,
            )
        self.assertIn("Unsupported --effort", str(ctx_eff.exception))

    def test_claude_adapter_command_and_validation_contract(self) -> None:
        adapter = review.ADAPTERS["claude"]
        self.assertTrue(adapter.uses_stdin_file)
        self.assertEqual(adapter.format_prompt("raw prompt"), "raw prompt")

        bin_path = Path("/opt/bin/claude")
        cwd = Path("/tmp/workspace")
        out_msg = Path("/tmp/cache/last-claude.md")

        default_cmd = adapter.build_command(
            bin_path=bin_path,
            resolved_cwd=cwd,
            out_msg_path=out_msg,
            assembled_prompt="ignored",
            model=None,
            effort=None,
            profile=None,
            isolated=False,
            timeout=600,
            session_id=None,
        )
        self.assertEqual(
            default_cmd,
            [
                str(bin_path),
                "-p",
                "--output-format",
                "json",
                "--setting-sources",
                "user",
                "--strict-mcp-config",
                "--tools",
                "Read,Glob,Grep",
                "--allowedTools",
                "Read,Glob,Grep",
                "--permission-mode",
                "plan",
                "--permission-prompts",
                "none",
                "--disable-slash-commands",
            ],
        )
        self.assertNotIn("--restricted", default_cmd)

        isolated_cmd = adapter.build_command(
            bin_path=bin_path,
            resolved_cwd=cwd,
            out_msg_path=out_msg,
            assembled_prompt="ignored",
            model="opus",
            effort="xhigh",
            profile=None,
            isolated=True,
            timeout=600,
            session_id="claude-sid-9",
        )
        self.assertEqual(
            isolated_cmd,
            [
                str(bin_path),
                "-p",
                "--output-format",
                "json",
                "--restricted",
                "--strict-mcp-config",
                "--tools",
                "Read,Glob,Grep",
                "--allowedTools",
                "Read,Glob,Grep",
                "--permission-mode",
                "plan",
                "--permission-prompts",
                "none",
                "--disable-slash-commands",
                "--model",
                "opus",
                "--effort",
                "xhigh",
                "--resume",
                "claude-sid-9",
            ],
        )
        self.assertNotIn("--setting-sources", isolated_cmd)

        adapter.validate_inputs(
            assembled_prompt="ok",
            model="opus",
            effort="max",
            profile=None,
            isolated=True,
        )
        with self.assertRaises(review.ReviewError) as ctx_prof:
            adapter.validate_inputs(
                assembled_prompt="ok",
                model=None,
                effort=None,
                profile="deepseek",
                isolated=False,
            )
        self.assertIn("--profile is only supported", str(ctx_prof.exception))

        with self.assertRaises(review.ReviewError) as ctx_eff:
            adapter.validate_inputs(
                assembled_prompt="ok",
                model=None,
                effort="ultra",
                profile=None,
                isolated=False,
            )
        self.assertIn("Unsupported --effort", str(ctx_eff.exception))

    def test_agy_adapter_command_prompt_and_utf8_byte_cap_contract(self) -> None:
        adapter = review.ADAPTERS["agy"]
        self.assertFalse(adapter.uses_stdin_file)

        formatted = adapter.format_prompt("hi")
        self.assertEqual(formatted, f"{review.AGY_HEADLESS_TOOL_NOTE}hi")
        self.assertEqual(adapter.format_prompt(formatted), formatted)

        bin_path = Path("/opt/bin/agy")
        cwd = Path("/tmp/workspace")
        out_msg = Path("/tmp/cache/last-agy.md")

        minimal_cmd = adapter.build_command(
            bin_path=bin_path,
            resolved_cwd=cwd,
            out_msg_path=out_msg,
            assembled_prompt="hi",
            model=None,
            effort=None,
            profile=None,
            isolated=False,
            timeout=600,
            session_id=None,
        )
        self.assertEqual(
            minimal_cmd,
            [
                str(bin_path),
                "--mode",
                "plan",
                "--sandbox",
                "--settings",
                '{"permissions":{"deny":["command"]}}',
                "--output-format",
                "json",
                "--print-timeout",
                "600s",
                "-p",
                f"{review.AGY_HEADLESS_TOOL_NOTE}hi",
            ],
        )
        self.assertNotIn("--disable-slash-commands", minimal_cmd)

        full_cmd = adapter.build_command(
            bin_path=bin_path,
            resolved_cwd=cwd,
            out_msg_path=out_msg,
            assembled_prompt="hi",
            model="gemini-4-neon-high",
            effort="low",
            profile=None,
            isolated=False,
            timeout=120,
            session_id="agy-conv-9",
        )
        self.assertEqual(
            full_cmd,
            [
                str(bin_path),
                "--mode",
                "plan",
                "--sandbox",
                "--settings",
                '{"permissions":{"deny":["command"]}}',
                "--output-format",
                "json",
                "--print-timeout",
                "120s",
                "--model",
                "gemini-4-neon-high",
                "--effort",
                "low",
                "-r",
                "agy-conv-9",
                "-p",
                f"{review.AGY_HEADLESS_TOOL_NOTE}hi",
            ],
        )

        # Exact 102400-byte UTF-8 boundary for both ASCII and multi-byte UTF-8 chars
        note_bytes = len(review.AGY_HEADLESS_TOOL_NOTE.encode("utf-8"))
        budget = review.AGY_MAX_PROMPT_BYTES - note_bytes
        ascii_ok = "a" * budget
        ascii_over = "a" * (budget + 1)
        mb_count, rem = divmod(budget, 3)
        utf8_ok = ("中" * mb_count) + ("a" * rem)
        utf8_over = utf8_ok + "a"
        self.assertEqual(len(adapter.format_prompt(ascii_ok).encode("utf-8")), review.AGY_MAX_PROMPT_BYTES)
        self.assertEqual(len(adapter.format_prompt(utf8_ok).encode("utf-8")), review.AGY_MAX_PROMPT_BYTES)
        self.assertEqual(len(adapter.format_prompt(utf8_over).encode("utf-8")), review.AGY_MAX_PROMPT_BYTES + 1)

        adapter.validate_inputs(assembled_prompt=ascii_ok, model="gemini-4", effort="none", profile=None, isolated=False)
        adapter.validate_inputs(assembled_prompt=utf8_ok, model=None, effort=None, profile=None, isolated=False)
        for oversized in (ascii_over, utf8_over):
            with self.assertRaises(review.ReviewError) as ctx_cap:
                adapter.validate_inputs(assembled_prompt=oversized, model=None, effort=None, profile=None, isolated=False)
            self.assertIn("UTF-8 bytes", str(ctx_cap.exception))

        with self.assertRaises(review.ReviewError) as ctx_no_model:
            adapter.validate_inputs(assembled_prompt="ok", model=None, effort="low", profile=None, isolated=False)
        self.assertIn("requires explicit --model", str(ctx_no_model.exception))

        with self.assertRaises(review.ReviewError) as ctx_eff:
            adapter.validate_inputs(assembled_prompt="ok", model="gemini-4", effort="ultra", profile=None, isolated=False)
        self.assertIn("Unsupported --effort", str(ctx_eff.exception))

        with self.assertRaises(review.ReviewError) as ctx_prof:
            adapter.validate_inputs(assembled_prompt="ok", model=None, effort=None, profile="deepseek", isolated=False)
        self.assertIn("--profile is only supported", str(ctx_prof.exception))
