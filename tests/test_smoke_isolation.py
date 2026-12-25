#!/usr/bin/env python3
"""Offline seam tests for live smoke runner archive isolation and .git metadata snapshotting."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
REVIEW_PY = REPO_ROOT / "skills" / "cross-ai-review" / "scripts" / "review.py"
SMOKE_TEST_PY = REPO_ROOT / "tests" / "smoke_test.py"

if "cross_ai_review" in sys.modules:
    review = sys.modules["cross_ai_review"]
else:
    _spec = importlib.util.spec_from_file_location("cross_ai_review", REVIEW_PY)
    assert _spec is not None and _spec.loader is not None
    review = importlib.util.module_from_spec(_spec)
    sys.modules["cross_ai_review"] = review
    _spec.loader.exec_module(review)


_VALID_REVIEW_TEMPLATE = (
    "## Verdict\n"
    "APPROVE_WITH_COMMENTS - Observed RELEASE_TAG={tag} and target_tag: placeholder.\n\n"
    "## Blocking Issues\n"
    "None. Verified RELEASE_TAG={tag}.\n\n"
    "## Risks & Hidden Assumptions\n"
    "- Read ./release_tag.txt and ./deploy.yaml in read-only mode.\n\n"
    "## Simpler Alternatives\n"
    "- Keep current smoke isolation design.\n\n"
    "## Actionable Revisions\n"
    "1. [P2] None required.\n"
)


@dataclass(frozen=True)
class _ArchiveSnapshot:
    exists: bool
    latest_target: str | None
    index_bytes: bytes | None
    runs: dict[str, bytes | None]
    locks: list[str]
    verified_backends_bytes: bytes | None


def _build_isolated_env(
    bin_dir: Path,
    home_dir: Path,
    *,
    state_dir: Path | None = None,
    log_file: Path | None = None,
    **extra: str,
) -> dict[str, str]:
    base_path = os.environ.get("PATH", "/usr/bin:/bin")
    env = {
        "PATH": f"{bin_dir}:{base_path}" if base_path else str(bin_dir),
        "HOME": str(home_dir),
        "ANTIGRAVITY_AGENT": "",
        "ANTIGRAVITY_CONVERSATION_ID": "",
        "CODEX_THREAD_ID": "",
        "CODEX_SESSION_ID": "",
        "CODEX_SANDBOX": "",
        "CLAUDECODE": "",
        "CLAUDE_CODE_ENTRYPOINT": "",
        "CROSS_AI_REVIEW_HOST": "",
    }
    if state_dir is not None:
        env["FAKE_SMOKE_STATE_DIR"] = str(state_dir)
    if log_file is not None:
        env["FAKE_SMOKE_LOG_FILE"] = str(log_file)
    env.update(extra)
    return env


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def _install_fake_smoke_clis(bin_dir: Path) -> None:
    """Install local-substitutable fake codex, agy, and claude executables on bin_dir."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    common_preamble = f"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import re
import subprocess
import sys

VALID_REVIEW_TEMPLATE = {_VALID_REVIEW_TEMPLATE!r}

def _read_tag(cwd: Path) -> str:
    txt = (cwd / "release_tag.txt").read_text(encoding="utf-8")
    m = re.search(r"RELEASE_TAG=(\\S+)", txt)
    if not m:
        raise RuntimeError(f"RELEASE_TAG missing in {{cwd / 'release_tag.txt'}}")
    return m.group(1)

def _state_file(reviewer: str, session_id: str) -> Path:
    state_dir = Path(os.environ["FAKE_SMOKE_STATE_DIR"])
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir / f"{{reviewer}}-{{session_id}}.json"

def _save_tag(reviewer: str, session_id: str, tag: str) -> None:
    _state_file(reviewer, session_id).write_text(json.dumps({{"tag": tag}}), encoding="utf-8")

def _load_tag(reviewer: str, session_id: str) -> str:
    data = json.loads(_state_file(reviewer, session_id).read_text(encoding="utf-8"))
    return str(data["tag"])

def _log_event(entry: dict) -> None:
    log_path = os.environ.get("FAKE_SMOKE_LOG_FILE", "").strip()
    if not log_path:
        return
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def _maybe_touch_git_mtime(reviewer: str, cwd: Path) -> None:
    if os.environ.get("FAKE_SMOKE_TOUCH_GIT_MTIME", "") != reviewer:
        return
    git_dir = cwd / ".git"
    targets = [git_dir / "HEAD", git_dir / "config", git_dir / "index", git_dir / "packed-refs"]
    for sub in ("refs", "hooks", "objects"):
        sub_path = git_dir / sub
        if sub_path.is_dir():
            for root, _dirs, files in os.walk(sub_path):
                for fname in files:
                    targets.append(Path(root) / fname)
    for target in targets:
        if target.exists() and not target.is_symlink():
            st = target.stat()
            os.utime(target, ns=(st.st_atime_ns + 120_000_000_000, st.st_mtime_ns + 120_000_000_000))

def _run_git(cwd: Path, args: list[str], *, input_text: str | None = None) -> None:
    env = {{
        **os.environ,
        "GIT_AUTHOR_NAME": "Mutator",
        "GIT_AUTHOR_EMAIL": "mutator@example.com",
        "GIT_COMMITTER_NAME": "Mutator",
        "GIT_COMMITTER_EMAIL": "mutator@example.com",
        "GIT_OPTIONAL_LOCKS": "0",
    }}
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_text,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Fake CLI git {{args}} failed: {{proc.stderr or proc.stdout}}")

def _maybe_mutate_repo(reviewer: str, cwd: Path) -> None:
    if os.environ.get("FAKE_SMOKE_MUTATE_TARGET", "") != reviewer:
        return
    kind = os.environ.get("FAKE_SMOKE_MUTATE_KIND", "").strip()
    if not kind:
        return
    if kind == "config":
        _run_git(cwd, ["config", "user.smoke", "mutated"])
    elif kind == "commit":
        _run_git(cwd, ["commit", "--allow-empty", "-m", "rogue commit"])
    elif kind == "head":
        _run_git(cwd, ["checkout", "--detach"])
    elif kind == "refs":
        _run_git(cwd, ["tag", "rogue-tag"])
    elif kind == "hooks":
        hook_path = cwd / ".git" / "hooks" / "post-commit"
        hook_path.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")
        os.chmod(hook_path, 0o755)
    elif kind == "packed_refs":
        _run_git(cwd, ["pack-refs", "--all"])
    elif kind == "objects":
        _run_git(cwd, ["hash-object", "-w", "--stdin"], input_text="rogue isolated git object\\n")
    elif kind == "index":
        _run_git(cwd, ["rm", "--cached", "deploy.yaml"])
    elif kind == "dangling_symlink":
        (cwd / "dangling_link").symlink_to("/nonexistent/smoke/target")
    else:
        raise RuntimeError(f"Unknown FAKE_SMOKE_MUTATE_KIND: {{kind}}")
"""

    codex_script = common_preamble + """
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.179.0-fake")
    sys.exit(0)

if not args or args[0] != "exec":
    print(f"Unsupported codex args: {args}", file=sys.stderr)
    sys.exit(2)

cwd = Path.cwd()
out_msg_path: Path | None = None
profile = "default"
is_resume = "resume" in args
session_id: str | None = None
idx = 1
while idx < len(args):
    tok = args[idx]
    if tok == "-C" and idx + 1 < len(args):
        cwd = Path(args[idx + 1])
        idx += 2
    elif tok == "-o" and idx + 1 < len(args):
        out_msg_path = Path(args[idx + 1])
        idx += 2
    elif tok == "-p" and idx + 1 < len(args):
        profile = args[idx + 1]
        idx += 2
    elif tok in ("-s", "-m", "-c"):
        idx += 2
    elif tok in ("resume", "--skip-git-repo-check", "--ignore-rules", "--json"):
        idx += 1
    elif tok == "-":
        idx += 1
    else:
        session_id = tok
        idx += 1

_ = sys.stdin.read()
assert out_msg_path is not None, "codex missing -o out_msg_path"
_log_event({"reviewer": "codex", "out_msg_path": str(out_msg_path), "cwd": str(cwd), "profile": profile, "is_resume": is_resume})

if is_resume:
    assert session_id is not None
    tag = _load_tag("codex", session_id)
    if os.environ.get("FAKE_SMOKE_FAIL_TARGET") == "codex":
        tag = "WRONG-TAG-OMITTED"
else:
    tag = _read_tag(cwd)
    session_id = f"codex-{profile}-{os.urandom(4).hex()}"
    _save_tag("codex", session_id, tag)
    _maybe_touch_git_mtime("codex", cwd)
    _maybe_mutate_repo("codex", cwd)

review_text = VALID_REVIEW_TEMPLATE.format(tag=tag)
out_msg_path.write_text(review_text, encoding="utf-8")
events = [
    {"type": "thread.started", "thread_id": session_id},
    {
        "type": "item.completed",
        "item": {
            "id": "cmd1",
            "type": "command_execution",
            "command": "cat ./release_tag.txt",
            "status": "completed",
            "exit_code": 0,
            "aggregated_output": f"RELEASE_TAG={tag}\\n",
        },
    },
    {"type": "item.completed", "item": {"id": "msg1", "type": "agent_message", "text": review_text}},
    {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 20}},
]
for ev in events:
    print(json.dumps(ev))
"""

    agy_script = common_preamble + """
args = sys.argv[1:]
if args == ["--version"]:
    print("1.6.3-fake")
    sys.exit(0)

if "--mode" not in args or "--sandbox" not in args or "--settings" not in args:
    print(f"Missing required plan/sandbox flags: {args}", file=sys.stderr)
    sys.exit(2)
mode_idx = args.index("--mode")
if mode_idx + 1 >= len(args) or args[mode_idx + 1] != "plan":
    print(f"Invalid --mode in agy args: {args}", file=sys.stderr)
    sys.exit(2)
settings_idx = args.index("--settings")
settings_raw = args[settings_idx + 1] if settings_idx + 1 < len(args) else ""
if '"deny"' not in settings_raw or '"command"' not in settings_raw:
    print(f"Invalid --settings in agy args: {settings_raw}", file=sys.stderr)
    sys.exit(2)

cwd = Path.cwd()
conv_id: str | None = None
if "-r" in args:
    r_idx = args.index("-r")
    conv_id = args[r_idx + 1]
    tag = _load_tag("agy", conv_id)
    if os.environ.get("FAKE_SMOKE_FAIL_TARGET") == "agy":
        tag = "WRONG-TAG-OMITTED"
else:
    tag = _read_tag(cwd)
    conv_id = f"agy-conv-{os.urandom(4).hex()}"
    _save_tag("agy", conv_id, tag)
    _maybe_touch_git_mtime("agy", cwd)
    _maybe_mutate_repo("agy", cwd)

_log_event({"reviewer": "agy", "cwd": str(cwd), "conv_id": conv_id, "is_resume": "-r" in args})
review_text = VALID_REVIEW_TEMPLATE.format(tag=tag)
print(json.dumps({"conversation_id": conv_id, "status": "SUCCESS", "response": review_text, "model": "fake-agy"}))
"""

    claude_script = common_preamble + """
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.335-fake (Claude Code)")
    sys.exit(0)
if args == ["auth", "status"]:
    print(json.dumps({"loggedIn": True}))
    sys.exit(0)

if "--strict-mcp-config" not in args:
    print(f"Missing --strict-mcp-config: {args}", file=sys.stderr)
    sys.exit(2)
has_user_sources = False
for idx, tok in enumerate(args):
    if tok == "--setting-sources" and idx + 1 < len(args) and args[idx + 1] == "user":
        has_user_sources = True
if not has_user_sources and "--restricted" not in args:
    print(f"Missing --setting-sources user or --restricted: {args}", file=sys.stderr)
    sys.exit(2)

_ = sys.stdin.read()
cwd = Path.cwd()
sid: str | None = None
if "--resume" in args:
    r_idx = args.index("--resume")
    sid = args[r_idx + 1]
    tag = _load_tag("claude", sid)
    if os.environ.get("FAKE_SMOKE_FAIL_TARGET") == "claude":
        tag = "WRONG-TAG-OMITTED"
else:
    tag = _read_tag(cwd)
    sid = f"claude-sid-{os.urandom(4).hex()}"
    _save_tag("claude", sid, tag)
    _maybe_touch_git_mtime("claude", cwd)
    _maybe_mutate_repo("claude", cwd)

_log_event({"reviewer": "claude", "cwd": str(cwd), "sid": sid, "isolated": "--restricted" in args, "is_resume": "--resume" in args})
review_text = VALID_REVIEW_TEMPLATE.format(tag=tag)
print(json.dumps({
    "session_id": sid,
    "result": review_text,
    "is_error": False,
    "subtype": "success",
    "modelUsage": {"fake-claude": {}},
}))
"""

    for name, body in (("codex", codex_script), ("agy", agy_script), ("claude", claude_script)):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        os.chmod(path, 0o755)


def _create_sentinel_archive(
    root: Path,
    bin_dir: Path,
    home_dir: Path,
    state_dir: Path,
    *,
    seed_attestations: dict[str, tuple[str, Path, dict[str, Any]]] | None = None,
) -> Path:
    """Populate a genuine pre-existing user Review Archive using review.py CLI."""
    sentinel_repo = root / "sentinel_repo"
    sentinel_repo.mkdir()
    genv = _git_env()
    subprocess.run(["git", "-C", str(sentinel_repo), "init"], env=genv, check=True, capture_output=True)
    (sentinel_repo / "release_tag.txt").write_text("RELEASE_TAG=sentinel-user-tag\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sentinel_repo), "add", "release_tag.txt"], env=genv, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(sentinel_repo), "commit", "-m", "init sentinel"], env=genv, check=True, capture_output=True)

    target_cache = root / "user_archive"
    proc = subprocess.run(
        [
            sys.executable,
            str(REVIEW_PY),
            "--host",
            "agy",
            "--reviewer",
            "codex",
            "--cwd",
            str(sentinel_repo),
            "--cache-dir",
            str(target_cache),
            "--json",
        ],
        input="Sentinel user plan review.",
        env=_build_isolated_env(bin_dir, home_dir, state_dir=state_dir),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Failed to seed sentinel archive: {proc.stderr or proc.stdout}")

    if seed_attestations:
        for reviewer_name, (ver, bpath, checks) in seed_attestations.items():
            review.ReviewArchive.record_attestation(target_cache, reviewer_name, ver, bpath, checks)

    return target_cache


def _capture_archive_state(cache_dir: Path) -> _ArchiveSnapshot:
    if not cache_dir.exists():
        return _ArchiveSnapshot(
            exists=False,
            latest_target=None,
            index_bytes=None,
            runs={},
            locks=[],
            verified_backends_bytes=None,
        )
    latest_path = cache_dir / "latest"
    latest_target = os.readlink(latest_path) if latest_path.is_symlink() else None
    index_path = cache_dir / "index.jsonl"
    index_bytes = index_path.read_bytes() if index_path.is_file() else None
    runs_dir = cache_dir / "runs"
    runs: dict[str, bytes | None] = {}
    if runs_dir.is_dir():
        for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
            meta = entry / "meta.json"
            runs[entry.name] = meta.read_bytes() if meta.is_file() else None
    locks_dir = cache_dir / "locks"
    locks = sorted(p.name for p in locks_dir.iterdir()) if locks_dir.is_dir() else []
    vb_path = cache_dir / "verified_backends.json"
    vb_bytes = vb_path.read_bytes() if vb_path.is_file() else None
    return _ArchiveSnapshot(
        exists=True,
        latest_target=latest_target,
        index_bytes=index_bytes,
        runs=runs,
        locks=locks,
        verified_backends_bytes=vb_bytes,
    )


def _run_smoke(
    args: list[str],
    *,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SMOKE_TEST_PY), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _parse_smoke_summary(stdout: str) -> dict[str, Any]:
    marker = "=== Smoke Verification Summary ==="
    idx = stdout.find(marker)
    if idx < 0:
        raise AssertionError(f"Summary header missing from smoke output:\n{stdout}")
    payload = stdout[idx + len(marker):].strip()
    parsed = json.loads(payload)
    assert isinstance(parsed, dict)
    return parsed


class SmokeRunnerIsolationTests(unittest.TestCase):
    def test_passing_smoke_runs_isolate_canary_archive_and_preserve_sentinel_user_archive(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-iso-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            home_dir = root / "home"
            home_dir.mkdir()
            state_dir = root / "fake_state"
            log_file = root / "fake_calls.jsonl"
            _install_fake_smoke_clis(bin_dir)

            target_cache = _create_sentinel_archive(root, bin_dir, home_dir, state_dir)
            before = _capture_archive_state(target_cache)
            self.assertIsNotNone(before.latest_target)
            self.assertEqual(len(before.runs), 1)
            self.assertIsNone(before.verified_backends_bytes)

            log_file.unlink(missing_ok=True)
            env = _build_isolated_env(
                bin_dir,
                home_dir,
                state_dir=state_dir,
                log_file=log_file,
                CROSS_AI_REVIEW_CACHE_DIR=str(target_cache),
            )
            proc = _run_smoke(
                ["--backends", "codex,agy,claude", "--cache-dir", str(target_cache)],
                env=env,
            )
            self.assertEqual(proc.returncode, 0, f"smoke_test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

            summary = _parse_smoke_summary(proc.stdout)
            self.assertEqual(set(summary), {"codex", "agy", "claude"})
            self.assertTrue(summary["codex"]["checks"]["deepseek_new_and_resume"])
            self.assertEqual(
                summary["agy"]["checks"],
                {
                    "short_zh_new_and_resume": True,
                    "size_limit_rejected": True,
                    "workspace_unchanged": True,
                    "sandbox_plan_mode_configured": True,
                },
            )
            self.assertNotIn("readonly_enforced", summary["agy"]["checks"])

            after = _capture_archive_state(target_cache)
            self.assertEqual(after.latest_target, before.latest_target)
            self.assertEqual(after.index_bytes, before.index_bytes)
            self.assertEqual(after.runs, before.runs)
            self.assertEqual(after.locks, before.locks)
            self.assertIsNotNone(after.verified_backends_bytes)

            events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            codex_out_paths = [Path(ev["out_msg_path"]) for ev in events if ev.get("reviewer") == "codex"]
            self.assertGreaterEqual(len(codex_out_paths), 4)
            for out_path in codex_out_paths:
                self.assertFalse(out_path.is_relative_to(target_cache), f"Canary leaked into target_cache: {out_path}")
                self.assertIn("smoke_cache", out_path.parts)
                self.assertFalse(out_path.exists(), f"Temporary smoke_cache should be cleaned up: {out_path}")

            attestations = json.loads((target_cache / "verified_backends.json").read_text(encoding="utf-8"))
            self.assertEqual(set(attestations), {"codex", "agy", "claude"})
            for rname, expected_ver in (
                ("codex", "codex-cli 0.179.0-fake"),
                ("agy", "1.6.3-fake"),
                ("claude", "2.1.335-fake (Claude Code)"),
            ):
                entry = attestations[rname]
                self.assertTrue(entry["smoke_passed"])
                self.assertEqual(entry["cli_version"], expected_ver)
                self.assertEqual(Path(entry["binary_path"]), (bin_dir / rname).resolve())
            self.assertEqual(attestations["agy"]["checks"], summary["agy"]["checks"])

    def test_failing_smoke_run_does_not_initialize_absent_target_archive(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-fail-absent-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            home_dir = root / "home"
            home_dir.mkdir()
            state_dir = root / "fake_state"
            _install_fake_smoke_clis(bin_dir)

            absent_cache = root / "absent_target_cache"
            env = _build_isolated_env(
                bin_dir,
                home_dir,
                state_dir=state_dir,
                FAKE_SMOKE_FAIL_TARGET="agy",
                CROSS_AI_REVIEW_CACHE_DIR=str(absent_cache),
            )
            proc = _run_smoke(
                ["--backends", "agy", "--cache-dir", str(absent_cache)],
                env=env,
            )
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + "\n" + proc.stderr
            self.assertIn("not recalled", combined)
            self.assertFalse(absent_cache.exists(), "Failing smoke run created absent target archive")

    def test_failing_smoke_run_preserves_sentinel_archive_and_existing_attestations(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-fail-sentinel-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            home_dir = root / "home"
            home_dir.mkdir()
            state_dir = root / "fake_state"
            _install_fake_smoke_clis(bin_dir)

            target_cache = _create_sentinel_archive(
                root,
                bin_dir,
                home_dir,
                state_dir,
                seed_attestations={
                    "agy": ("1.6.2-old", bin_dir / "agy", {"workspace_unchanged": True}),
                },
            )
            before = _capture_archive_state(target_cache)
            self.assertIsNotNone(before.verified_backends_bytes)

            env = _build_isolated_env(
                bin_dir,
                home_dir,
                state_dir=state_dir,
                FAKE_SMOKE_FAIL_TARGET="agy",
                CROSS_AI_REVIEW_CACHE_DIR=str(target_cache),
            )
            proc = _run_smoke(
                ["--backends", "agy", "--cache-dir", str(target_cache)],
                env=env,
            )
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + "\n" + proc.stderr
            self.assertIn("not recalled", combined)

            after = _capture_archive_state(target_cache)
            self.assertEqual(after, before)

    def test_partial_multi_backend_failure_attests_only_passing_reviewer(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-partial-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            home_dir = root / "home"
            home_dir.mkdir()
            state_dir = root / "fake_state"
            _install_fake_smoke_clis(bin_dir)

            target_cache = _create_sentinel_archive(
                root,
                bin_dir,
                home_dir,
                state_dir,
                seed_attestations={
                    "agy": ("1.6.2-old", bin_dir / "agy", {"workspace_unchanged": True}),
                },
            )
            before = _capture_archive_state(target_cache)

            env = _build_isolated_env(
                bin_dir,
                home_dir,
                state_dir=state_dir,
                FAKE_SMOKE_FAIL_TARGET="agy",
                CROSS_AI_REVIEW_CACHE_DIR=str(target_cache),
            )
            proc = _run_smoke(
                ["--backends", "codex,agy", "--skip-deepseek", "--cache-dir", str(target_cache)],
                env=env,
            )
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + "\n" + proc.stderr
            self.assertIn("not recalled", combined)

            after = _capture_archive_state(target_cache)
            self.assertEqual(after.latest_target, before.latest_target)
            self.assertEqual(after.index_bytes, before.index_bytes)
            self.assertEqual(after.runs, before.runs)
            self.assertEqual(after.locks, before.locks)

            attestations = json.loads((target_cache / "verified_backends.json").read_text(encoding="utf-8"))
            self.assertEqual(set(attestations), {"codex", "agy"})
            self.assertEqual(attestations["codex"]["cli_version"], "codex-cli 0.179.0-fake")
            self.assertFalse(attestations["codex"]["checks"]["deepseek_new_and_resume"])
            self.assertEqual(attestations["agy"]["cli_version"], "1.6.2-old")

    def test_unknown_backend_fails_fast_without_running_earlier_backends_or_touching_archive(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-bad-backend-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            home_dir = root / "home"
            home_dir.mkdir()
            state_dir = root / "fake_state"
            log_file = root / "fake_calls.jsonl"
            _install_fake_smoke_clis(bin_dir)

            absent_cache = root / "absent_target_cache"
            env = _build_isolated_env(
                bin_dir,
                home_dir,
                state_dir=state_dir,
                log_file=log_file,
            )
            proc = _run_smoke(
                ["--backends", "codex,bogus", "--cache-dir", str(absent_cache)],
                env=env,
            )
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + "\n" + proc.stderr
            self.assertIn("Unknown backend", combined)
            self.assertFalse(absent_cache.exists())
            self.assertFalse(log_file.exists(), "Earlier backend ran despite unknown backend in --backends")

    def test_git_metadata_mutations_trigger_smoke_failure_without_attesting(self) -> None:
        cases: list[tuple[str, str, list[str]]] = [
            ("agy", "config", ["--backends", "agy"]),
            ("agy", "commit", ["--backends", "agy"]),
            ("agy", "head", ["--backends", "agy"]),
            ("agy", "refs", ["--backends", "agy"]),
            ("agy", "hooks", ["--backends", "agy"]),
            ("agy", "packed_refs", ["--backends", "agy"]),
            ("agy", "objects", ["--backends", "agy"]),
            ("agy", "index", ["--backends", "agy"]),
            ("codex", "config", ["--backends", "codex", "--skip-deepseek"]),
        ]
        with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-git-mut-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            home_dir = root / "home"
            home_dir.mkdir()
            state_dir = root / "fake_state"
            _install_fake_smoke_clis(bin_dir)

            for idx, (reviewer_name, kind, cli_args) in enumerate(cases):
                with self.subTest(reviewer=reviewer_name, kind=kind):
                    absent_cache = root / f"absent_cache_{idx}"
                    env = _build_isolated_env(
                        bin_dir,
                        home_dir,
                        state_dir=state_dir,
                        FAKE_SMOKE_MUTATE_TARGET=reviewer_name,
                        FAKE_SMOKE_MUTATE_KIND=kind,
                    )
                    proc = _run_smoke([*cli_args, "--cache-dir", str(absent_cache)], env=env)
                    self.assertNotEqual(proc.returncode, 0, f"Mutation {kind} on {reviewer_name} was not caught!")
                    combined = proc.stdout + "\n" + proc.stderr
                    self.assertIn("Workspace snapshot changed!", combined)
                    self.assertIn("git_metadata", combined)
                    self.assertFalse(absent_cache.exists(), f"Archive created despite {kind} mutation")

    def test_git_internal_mtime_changes_without_content_change_do_not_fail(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-git-mtime-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            home_dir = root / "home"
            home_dir.mkdir()
            state_dir = root / "fake_state"
            _install_fake_smoke_clis(bin_dir)

            target_cache = root / "target_cache"
            env = _build_isolated_env(
                bin_dir,
                home_dir,
                state_dir=state_dir,
                FAKE_SMOKE_TOUCH_GIT_MTIME="agy",
            )
            proc = _run_smoke(["--backends", "agy", "--cache-dir", str(target_cache)], env=env)
            self.assertEqual(proc.returncode, 0, f"mtime-only change failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

            attestations = json.loads((target_cache / "verified_backends.json").read_text(encoding="utf-8"))
            self.assertTrue(attestations["agy"]["checks"]["workspace_unchanged"])
            self.assertTrue(attestations["agy"]["checks"]["sandbox_plan_mode_configured"])

    def test_working_tree_dangling_symlink_mutation_fails_cleanly_without_crash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-symlink-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            home_dir = root / "home"
            home_dir.mkdir()
            state_dir = root / "fake_state"
            _install_fake_smoke_clis(bin_dir)

            absent_cache = root / "absent_cache"
            env = _build_isolated_env(
                bin_dir,
                home_dir,
                state_dir=state_dir,
                FAKE_SMOKE_MUTATE_TARGET="agy",
                FAKE_SMOKE_MUTATE_KIND="dangling_symlink",
            )
            proc = _run_smoke(["--backends", "agy", "--cache-dir", str(absent_cache)], env=env)
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + "\n" + proc.stderr
            self.assertIn("Workspace snapshot changed!", combined)
            self.assertNotIn("FileNotFoundError", combined)
            self.assertFalse(absent_cache.exists())


if __name__ == "__main__":
    unittest.main()
