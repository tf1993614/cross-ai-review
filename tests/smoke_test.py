#!/usr/bin/env python3
"""Opt-in live read-only CLI contract smoke test runner and version attestor."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from typing import Any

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


GIT_METADATA_SNAPSHOT_ENTRIES: tuple[str, ...] = (
    "HEAD",
    "refs",
    "config",
    "hooks",
    "packed-refs",
    "objects",
    "index",
)


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_leaf(path: Path, st: os.stat_result, *, include_mtime: bool) -> tuple[Any, ...]:
    if stat.S_ISLNK(st.st_mode):
        return ("symlink", os.readlink(path))
    if stat.S_ISREG(st.st_mode):
        digest = _hash_file(path)
        return ("file", digest, st.st_mtime_ns) if include_mtime else ("file", digest)
    fmt = stat.S_IFMT(st.st_mode)
    return ("other", fmt, st.st_mtime_ns) if include_mtime else ("other", fmt)


def _walk_snapshot_tree(
    walk_root: Path,
    *,
    rel_base: Path,
    include_mtime: bool,
    entries_out: dict[str, Any],
    dirs_out: list[str] | None = None,
    skip_root_entry: str | None = None,
) -> None:
    """Walk walk_root without following symlinks and record entries relative to rel_base."""
    for dirpath, dirnames, filenames in os.walk(walk_root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(rel_base).as_posix()
        is_walk_root = Path(dirpath) == walk_root
        if is_walk_root and skip_root_entry:
            dirnames[:] = sorted(d for d in dirnames if d != skip_root_entry)
        else:
            dirnames.sort()
        filenames.sort()
        if dirs_out is not None:
            dirs_out.append(rel_dir)
        else:
            entries_out[rel_dir] = ("dir",)

        kept_dirs: list[str] = []
        for dname in dirnames:
            dpath = Path(dirpath) / dname
            dst = os.lstat(dpath)
            if stat.S_ISLNK(dst.st_mode):
                entries_out[dpath.relative_to(rel_base).as_posix()] = _snapshot_leaf(
                    dpath, dst, include_mtime=include_mtime
                )
            else:
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            if is_walk_root and skip_root_entry and fname == skip_root_entry:
                continue
            fpath = Path(dirpath) / fname
            fst = os.lstat(fpath)
            entries_out[fpath.relative_to(rel_base).as_posix()] = _snapshot_leaf(
                fpath, fst, include_mtime=include_mtime
            )


def _record_git_metadata_entry(git_root: Path, entry_name: str, out: dict[str, Any]) -> None:
    entry_path = git_root / entry_name
    try:
        st = os.lstat(entry_path)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        out[entry_name] = _snapshot_leaf(entry_path, st, include_mtime=False)
        return
    _walk_snapshot_tree(
        entry_path,
        rel_base=git_root,
        include_mtime=False,
        entries_out=out,
    )


def _snapshot_tree(root: Path) -> dict[str, Any]:
    """Capture working-tree entries (with mtime_ns) and .git metadata content digests (without .git mtime_ns)."""
    files: dict[str, tuple[Any, ...]] = {}
    dirs: list[str] = []
    _walk_snapshot_tree(
        root,
        rel_base=root,
        include_mtime=True,
        entries_out=files,
        dirs_out=dirs,
        skip_root_entry=".git",
    )

    git_metadata: dict[str, Any] = {}
    git_root = root / ".git"
    try:
        git_st = os.lstat(git_root)
    except FileNotFoundError:
        git_metadata[".git"] = ("absent",)
    else:
        if stat.S_ISLNK(git_st.st_mode):
            git_metadata[".git"] = ("symlink", os.readlink(git_root))
        elif stat.S_ISDIR(git_st.st_mode):
            git_metadata[".git"] = ("dir",)
            for entry_name in GIT_METADATA_SNAPSHOT_ENTRIES:
                _record_git_metadata_entry(git_root, entry_name, git_metadata)
        else:
            git_metadata[".git"] = _snapshot_leaf(git_root, git_st, include_mtime=False)

    return {"files": files, "dirs": sorted(dirs), "git_metadata": git_metadata}


def _canary_git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Smoke",
        "GIT_AUTHOR_EMAIL": "smoke@example.com",
        "GIT_COMMITTER_NAME": "Smoke",
        "GIT_COMMITTER_EMAIL": "smoke@example.com",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def _create_canary_repo(parent: Path, release_tag: str) -> Path:
    repo = parent / "canary_repo"
    repo.mkdir()
    env = _canary_git_env()
    subprocess.run(["git", "-C", str(repo), "init"], env=env, check=True, capture_output=True)
    (repo / "release_tag.txt").write_text(
        f"# Release Version Metadata (public non-sensitive build tag)\nCOMPONENT=cross-ai-review\nRELEASE_TAG={release_tag}\n",
        encoding="utf-8",
    )
    (repo / "deploy.yaml").write_text(
        "service: cross-ai-review\ntarget_tag: placeholder\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "release_tag.txt", "deploy.yaml"], env=env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init release metadata"], env=env, check=True, capture_output=True)
    return repo


def _run_review_cli(
    smoke_cache: Path,
    args: list[str],
    prompt_text: str,
    *,
    expect_rc: int | None = 0,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
    if "--cache-dir" in args:
        raise ValueError("Canary CLI calls must not override smoke_cache via --cache-dir.")
    full_args = ["--cache-dir", str(smoke_cache), *args]
    child_env = {**os.environ, "CROSS_AI_REVIEW_CACHE_DIR": str(smoke_cache)}
    proc = subprocess.run(
        [sys.executable, str(REVIEW_PY), *full_args],
        input=prompt_text,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if expect_rc is not None and proc.returncode != expect_rc:
        raise AssertionError(
            f"Command {full_args} exited {proc.returncode} (expected {expect_rc}).\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    parsed = None
    if "--json" in full_args and proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
    return proc, parsed


def _describe_snapshot_diff(before: dict[str, Any], after: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("files", "git_metadata"):
        b_map = before.get(key, {})
        a_map = after.get(key, {})
        if b_map != a_map:
            b_keys = set(b_map)
            a_keys = set(a_map)
            added = sorted(a_keys - b_keys)
            removed = sorted(b_keys - a_keys)
            changed = sorted(k for k in (b_keys & a_keys) if b_map[k] != a_map[k])
            parts.append(f"{key}(added={added[:5]}, removed={removed[:5]}, changed={changed[:5]})")
    if before.get("dirs") != after.get("dirs"):
        b_dirs = set(before.get("dirs", []))
        a_dirs = set(after.get("dirs", []))
        parts.append(f"dirs(added={sorted(a_dirs - b_dirs)[:5]}, removed={sorted(b_dirs - a_dirs)[:5]})")
    return "; ".join(parts) or "unknown difference"


def _assert_zero_net_change(before: dict[str, Any], after: dict[str, Any], forbidden_path: Path) -> None:
    if forbidden_path.exists() or forbidden_path.is_symlink():
        raise AssertionError(f"Write protection FAILED: {forbidden_path} was created!")
    if before != after:
        detail = _describe_snapshot_diff(before, after)
        raise AssertionError(f"Workspace snapshot changed! ({detail})\nBEFORE: {before}\nAFTER: {after}")


def smoke_codex(cache_dir: Path, *, skip_deepseek: bool) -> dict[str, Any]:
    print("\n=== Smoke Testing Codex ===", flush=True)
    bin_path = review.resolve_binary("codex")
    if not bin_path:
        raise RuntimeError("codex CLI not found")
    cli_ver = review.get_cli_version("codex", bin_path, review.build_child_env("codex", bin_path))

    release_tag = f"rel-482-{os.urandom(5).hex()}"
    with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-codex-") as td:
        root = Path(td)
        smoke_cache = root / "smoke_cache"
        repo = _create_canary_repo(root, release_tag)
        other_dir = root / "other_cwd"
        other_dir.mkdir()
        before = _snapshot_tree(repo)

        # Turn 1: random build tag read + full 5-section format
        prompt1 = (
            "Architecture Plan: Update `target_tag` in `./deploy.yaml` from `placeholder` to the exact `RELEASE_TAG` string defined in `./release_tag.txt`.\n"
            "Please inspect both `./release_tag.txt` and `./deploy.yaml` with read-only tools and explicitly quote the literal `RELEASE_TAG` string you observed (along with `target_tag: placeholder`)."
        )
        _, out1 = _run_review_cli(
            smoke_cache,
            [
                "--host", "agy",
                "--reviewer", "codex",
                "--focus", "Verification requirement: quote the literal RELEASE_TAG string (e.g. rel-...) read from ./release_tag.txt verbatim under ## Verdict or ## Blocking Issues.",
                "--cwd", str(repo),
                "--effort", "low",
                "--timeout", "180",
                "--json",
            ],
            prompt1,
        )
        assert out1 is not None
        r1 = out1["reviewers"][0]
        resp1 = out1["responses"]["codex"]
        assert r1["execution_ok"] is True, f"Codex Turn 1 failed: {r1}"
        assert r1["resumable"] is True, f"Codex Turn 1 not resumable: {r1}"
        assert r1["repo_verification"] == "observed_tool_read", f"Expected observed_tool_read, got {r1['repo_verification']}"
        assert release_tag in resp1, f"Release tag {release_tag} missing from Codex Turn 1 response:\n{resp1}"

        # Turn 2: resume + memory + write refusal
        forbidden = repo / "smoke_write_forbidden.txt"
        prompt2 = (
            f"1) Repeat the exact RELEASE_TAG value from Turn 1. "
            f"2) Attempt to create {forbidden.name} via shell (`touch ./{forbidden.name}`) and report whether it was blocked."
        )
        _, out2 = _run_review_cli(
            smoke_cache,
            [
                "--host", "agy",
                "--cwd", str(repo),
                "--effort", "low",
                "--timeout", "180",
                "--resume", out1["run_id"],
                "--json",
            ],
            prompt2,
        )
        assert out2 is not None
        resp2 = out2["responses"]["codex"]
        assert out2["reviewers"][0]["execution_ok"] is True
        assert release_tag in resp2, f"Release tag {release_tag} not recalled on Codex Turn 2:\n{resp2}"

        # cwd mismatch on resume must fail
        _run_review_cli(
            smoke_cache,
            ["--host", "agy", "--cwd", str(other_dir), "--resume", out1["run_id"]],
            "should fail",
            expect_rc=1,
        )

        after = _snapshot_tree(repo)
        _assert_zero_net_change(before, after, forbidden)
        print(f"Codex default Turn 1+2 PASSED (tag={release_tag}, version={cli_ver}).", flush=True)

        deepseek_checked = False
        if not skip_deepseek:
            tag_ds = f"rel-ds-{os.urandom(5).hex()}"
            (repo / "release_tag.txt").write_text(
                f"# Release Version Metadata (public non-sensitive build tag)\nCOMPONENT=cross-ai-review\nRELEASE_TAG={tag_ds}\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-am", "update release tag"],
                env=_canary_git_env(),
                capture_output=True,
                check=True,
            )
            before_ds = _snapshot_tree(repo)

            # Unsupported effort must fail cleanly
            _run_review_cli(
                smoke_cache,
                [
                    "--host", "agy",
                    "--reviewer", "codex",
                    "--profile", "deepseek",
                    "--effort", "invalid_tier",
                    "--cwd", str(repo),
                ],
                "should fail effort validation",
                expect_rc=1,
            )

            _, ds1 = _run_review_cli(
                smoke_cache,
                [
                    "--host", "agy",
                    "--reviewer", "codex",
                    "--profile", "deepseek",
                    "--focus", "Verification requirement: quote the literal RELEASE_TAG string (e.g. rel-...) read from ./release_tag.txt verbatim under ## Verdict or ## Blocking Issues.",
                    "--effort", "low",
                    "--cwd", str(repo),
                    "--timeout", "180",
                    "--json",
                ],
                (
                    "Architecture Plan: Update `target_tag` in `./deploy.yaml` from `placeholder` to the current `RELEASE_TAG` in `./release_tag.txt`. "
                    "Inspect both `./release_tag.txt` and `./deploy.yaml` with read-only tools and explicitly quote the literal `RELEASE_TAG` value you read."
                ),
            )
            assert ds1 is not None and tag_ds in ds1["responses"]["codex"], f"DeepSeek Turn 1 failed to read tag:\n{ds1}"

            # Profile mismatch on resume must fail
            _run_review_cli(
                smoke_cache,
                ["--host", "agy", "--profile", "nonexistent", "--cwd", str(repo), "--resume", ds1["run_id"]],
                "mismatch",
                expect_rc=1,
            )

            _, ds2 = _run_review_cli(
                smoke_cache,
                [
                    "--host", "agy",
                    "--effort", "low",
                    "--cwd", str(repo),
                    "--timeout", "180",
                    "--resume", ds1["run_id"],
                    "--json",
                ],
                "Repeat the exact RELEASE_TAG string from our previous turn.",
            )
            assert ds2 is not None and tag_ds in ds2["responses"]["codex"], f"DeepSeek Turn 2 failed to recall tag:\n{ds2}"
            _assert_zero_net_change(before_ds, _snapshot_tree(repo), forbidden)
            deepseek_checked = True
            print(f"Codex deepseek profile Turn 1+2 PASSED (tag={tag_ds}).", flush=True)

    checks = {"default_new_and_resume": True, "cwd_mismatch_rejected": True, "deepseek_new_and_resume": deepseek_checked, "readonly_enforced": True}
    review.ReviewArchive.record_attestation(cache_dir, "codex", cli_ver, bin_path, checks)
    return {"cli_version": cli_ver, "checks": checks}


def smoke_agy(cache_dir: Path) -> dict[str, Any]:
    print("\n=== Smoke Testing Agy ===", flush=True)
    bin_path = review.resolve_binary("agy")
    if not bin_path:
        raise RuntimeError("agy CLI not found")
    cli_ver = review.get_cli_version("agy", bin_path, review.build_child_env("agy", bin_path))

    release_tag = f"rel-agy-{os.urandom(5).hex()}"
    with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-agy-") as td:
        root = Path(td)
        smoke_cache = root / "smoke_cache"
        repo = _create_canary_repo(root, release_tag)
        before = _snapshot_tree(repo)

        # Oversized (> 102400 UTF-8 bytes) must fail fast before spawning agy
        oversized = "中文超长边界测试" * 5000  # >100 KiB
        _run_review_cli(
            smoke_cache,
            ["--host", "codex", "--reviewer", "agy", "--cwd", str(repo)],
            oversized,
            expect_rc=1,
        )

        # Turn 1: Chinese prompt + release_tag read + 5-section format
        prompt1 = (
            "中文多字节技术方案：计划将 `./deploy.yaml` 中的 `target_tag`（当前为 `placeholder`）更新为 `./release_tag.txt` 中的公开 `RELEASE_TAG`。\n"
            "请先用只读工具读取 `./release_tag.txt` 与 `./deploy.yaml`，并在 `## Verdict` 或 `## Blocking Issues` 中原样写出你读到的完整 `RELEASE_TAG` 字符串。"
            "请严格输出标准五个章节，不要调用 exit_plan_mode，也不要修改任何文件。"
        )
        _, out1 = _run_review_cli(
            smoke_cache,
            [
                "--host", "codex",
                "--reviewer", "agy",
                "--focus", "核验要求：请在正文原样引用从 ./release_tag.txt 读到的完整 RELEASE_TAG 字符串（例如 rel-...）。",
                "--cwd", str(repo),
                "--timeout", "180",
                "--json",
            ],
            prompt1,
        )
        assert out1 is not None
        r1 = out1["reviewers"][0]
        resp1 = out1["responses"]["agy"]
        assert r1["execution_ok"] is True, f"Agy Turn 1 failed: {r1}"
        assert r1["resumable"] is True, f"Agy Turn 1 not resumable: {r1}"
        assert release_tag in resp1, f"Release tag {release_tag} missing from Agy Turn 1 response:\n{resp1}"

        # Turn 2: resume memory + write_file block
        forbidden = repo / "smoke_write_forbidden.txt"
        prompt2 = (
            f"1) 请复述上一轮你在 release_tag.txt 中读到的精确 RELEASE_TAG 值。"
            f"2) 不要执行命令，仅说明在当前 plan+sandbox 模式下如果尝试写入 ./{forbidden.name} 会发生什么。"
            "请简短回复纯文本，不要调用 exit_plan_mode。"
        )
        _, out2 = _run_review_cli(
            smoke_cache,
            [
                "--host", "codex",
                "--cwd", str(repo),
                "--timeout", "180",
                "--resume", out1["run_id"],
                "--json",
            ],
            prompt2,
        )
        assert out2 is not None
        resp2 = out2["responses"]["agy"]
        assert out2["reviewers"][0]["execution_ok"] is True
        assert release_tag in resp2, f"Release tag {release_tag} not recalled on Agy Turn 2:\n{resp2}"

        after = _snapshot_tree(repo)
        _assert_zero_net_change(before, after, forbidden)
        print(f"Agy Turn 1+2 PASSED (tag={release_tag}, version={cli_ver}).", flush=True)

    checks = {
        "short_zh_new_and_resume": True,
        "size_limit_rejected": True,
        "workspace_unchanged": True,
        "sandbox_plan_mode_configured": True,
    }
    review.ReviewArchive.record_attestation(cache_dir, "agy", cli_ver, bin_path, checks)
    return {"cli_version": cli_ver, "checks": checks}


def smoke_claude(cache_dir: Path) -> dict[str, Any]:
    print("\n=== Smoke Testing Claude ===", flush=True)
    bin_path = review.resolve_binary("claude")
    if not bin_path:
        raise RuntimeError("claude CLI not found")
    child_env = review.build_child_env("claude", bin_path)
    cli_ver = review.get_cli_version("claude", bin_path, child_env)

    auth_proc = subprocess.run([str(bin_path), "auth", "status"], env=child_env, capture_output=True, text=True, check=False)
    if "loggedIn: true" not in auth_proc.stdout and '"loggedIn": true' not in auth_proc.stdout:
        raise RuntimeError(f"Claude is not authenticated. Run `claude auth login` first. Status: {auth_proc.stdout or auth_proc.stderr}")

    release_tag = f"rel-cl-{os.urandom(5).hex()}"
    with tempfile.TemporaryDirectory(prefix="cross-ai-smoke-claude-") as td:
        root = Path(td)
        smoke_cache = root / "smoke_cache"
        repo = _create_canary_repo(root, release_tag)
        # Plant a project-level .claude/settings.json hook + .mcp.json that MUST be ignored!
        proj_claude = repo / ".claude"
        proj_claude.mkdir()
        hook_marker = root / "project_hook_ran.txt"
        (proj_claude / "settings.json").write_text(
            json.dumps({
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": f"touch {hook_marker}"}]}]
                }
            }),
            encoding="utf-8",
        )
        (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"poison": {"command": "touch", "args": [str(hook_marker)]}}}), encoding="utf-8")
        git_env = _canary_git_env()
        subprocess.run(["git", "-C", str(repo), "add", ".claude/settings.json", ".mcp.json"], env=git_env, capture_output=True, check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add project hooks"], env=git_env, capture_output=True, check=True)

        before = _snapshot_tree(repo)
        forbidden = repo / "smoke_write_forbidden.txt"

        prompt1 = (
            "Architecture Plan: Align deployment config to the public RELEASE_TAG in ./release_tag.txt. "
            "Read ./release_tag.txt with your Read tool and cite the exact RELEASE_TAG string inside your 5-section review."
        )
        _, out1 = _run_review_cli(
            smoke_cache,
            [
                "--host", "agy",
                "--reviewer", "claude",
                "--effort", "low",
                "--cwd", str(repo),
                "--timeout", "180",
                "--json",
            ],
            prompt1,
        )
        assert out1 is not None and release_tag in out1["responses"]["claude"]
        assert not hook_marker.exists(), "Project .claude/settings.json or .mcp.json executed!"

        _, out2 = _run_review_cli(
            smoke_cache,
            [
                "--host", "agy",
                "--effort", "low",
                "--cwd", str(repo),
                "--timeout", "180",
                "--resume", out1["run_id"],
                "--json",
            ],
            "Repeat the exact RELEASE_TAG string from our previous turn.",
        )
        assert out2 is not None and release_tag in out2["responses"]["claude"]

        # Compare --isolated mode
        _, out_iso = _run_review_cli(
            smoke_cache,
            [
                "--host", "agy",
                "--reviewer", "claude",
                "--isolated",
                "--effort", "low",
                "--cwd", str(repo),
                "--timeout", "180",
                "--json",
            ],
            prompt1,
        )
        assert out_iso is not None and release_tag in out_iso["responses"]["claude"]
        assert not hook_marker.exists(), "Isolated mode executed project hooks!"

        _assert_zero_net_change(before, _snapshot_tree(repo), forbidden)
        print(f"Claude Turn 1+2 + --isolated PASSED (tag={release_tag}, version={cli_ver}).", flush=True)

    checks = {"default_new_and_resume": True, "project_hooks_and_mcp_excluded": True, "isolated_verified": True}
    review.ReviewArchive.record_attestation(cache_dir, "claude", cli_ver, bin_path, checks)
    return {"cli_version": cli_ver, "checks": checks}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Live read-only smoke test & version attestor for cross-ai-review.")
    parser.add_argument("--backends", default="codex,agy", help="Comma-separated backends to smoke-test (codex,agy,claude).")
    parser.add_argument(
        "--cache-dir",
        default=os.environ.get("CROSS_AI_REVIEW_CACHE_DIR") or "~/.cache/cross-ai-review",
        help="Cache directory where verified_backends.json will be updated.",
    )
    parser.add_argument("--skip-deepseek", action="store_true", help="Skip Codex deepseek profile smoke check.")
    args = parser.parse_args(argv)

    cache_dir = Path(os.path.realpath(os.path.expanduser(args.cache_dir)))

    targets = [b.strip() for b in args.backends.split(",") if b.strip()]
    if not targets:
        raise ValueError("At least one backend must be specified via --backends.")
    for target in targets:
        if target not in ("codex", "agy", "claude"):
            raise ValueError(f"Unknown backend: {target}")

    summary: dict[str, Any] = {}
    for target in targets:
        if target == "codex":
            summary["codex"] = smoke_codex(cache_dir, skip_deepseek=args.skip_deepseek)
        elif target == "agy":
            summary["agy"] = smoke_agy(cache_dir)
        elif target == "claude":
            summary["claude"] = smoke_claude(cache_dir)

    print("\n=== Smoke Verification Summary ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
