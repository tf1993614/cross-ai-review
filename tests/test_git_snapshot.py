#!/usr/bin/env python3
"""Offline seam tests for fail-fast code-mode Git snapshot collection and unborn HEAD distinction."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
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


def _git(cwd: Path, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "LC_ALL": "C",
        "LANGUAGE": "C",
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


def _create_mock_bin(
    directory: Path,
    name: str,
    script_body: str,
    *,
    shebang: str | None = "#!/usr/bin/env python3",
) -> Path:
    path = directory / name
    content = f"{shebang}\n{script_body}\n" if shebang else f"{script_body}\n"
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


class GitSnapshotFailFastTests(unittest.TestCase):
    def test_genuine_non_git_directory_returns_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            non_git = Path(td) / "plain"
            non_git.mkdir()

            snap, cov = review.collect_git_snapshot(non_git)
            self.assertEqual(cov, {"is_git_repo": False})
            self.assertIn("[GIT CONTEXT]", snap)
            self.assertIn("not inside a Git work tree", snap)

    def test_missing_or_file_cwd_raises_diagnostic_review_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing = root / "does-not-exist"
            with self.assertRaises(review.ReviewError) as ctx_missing:
                review.collect_git_snapshot(missing)
            self.assertIn("does not exist", str(ctx_missing.exception))

            file_cwd = root / "regular-file.txt"
            file_cwd.write_text("hello\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_file:
                review.collect_git_snapshot(file_cwd)
            self.assertIn("not a directory", str(ctx_file.exception))

    def test_real_operational_git_discovery_failures_raise_review_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside_cache = root / "outside-cache"

            # 1. Corrupt .git/config
            bad_cfg = root / "bad_cfg"
            bad_cfg.mkdir()
            self.assertEqual(_git(bad_cfg, "init").returncode, 0)
            (bad_cfg / ".git" / "config").write_text("[broken\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_cfg:
                review.collect_git_snapshot(bad_cfg)
            self.assertIn("bad config", str(ctx_cfg.exception))

            # 2. Broken gitfile pointer and invalid gitfile format
            broken_gf = root / "broken_gf"
            broken_gf.mkdir()
            (broken_gf / ".git").write_text("gitdir: /nonexistent/path\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_gf:
                review.collect_git_snapshot(broken_gf)
            self.assertIn("not a git repository", str(ctx_gf.exception))

            invalid_gf = root / "invalid_gf"
            invalid_gf.mkdir()
            (invalid_gf / ".git").write_text("garbage\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_inv_gf:
                review.collect_git_snapshot(invalid_gf)
            self.assertIn("gitfile", str(ctx_inv_gf.exception))

            # 3. Inside .git directory and inside a bare repository
            normal_repo = root / "normal_repo"
            normal_repo.mkdir()
            self.assertEqual(_git(normal_repo, "init").returncode, 0)
            with self.assertRaises(review.ReviewError) as ctx_dotgit:
                review.collect_git_snapshot(normal_repo / ".git")
            self.assertIn("work tree", str(ctx_dotgit.exception))

            bare_repo = root / "bare.git"
            bare_repo.mkdir()
            self.assertEqual(_git(bare_repo, "init", "--bare").returncode, 0)
            with self.assertRaises(review.ReviewError) as ctx_bare:
                review.collect_git_snapshot(bare_repo)
            self.assertIn("work tree", str(ctx_bare.exception))

            # 4. Empty, garbage, non-refs/ symref, directory, missing HEAD, and missing/file objects/refs
            def _make_dir_head(r: Path) -> None:
                (r / ".git" / "HEAD").unlink()
                (r / ".git" / "HEAD").mkdir()

            def _replace_dir_with_file(path: Path) -> None:
                shutil.rmtree(path)
                path.write_text("x", encoding="utf-8")

            for label, expected_substr, repo_action in (
                ("empty_head", "HEAD", lambda r: (r / ".git" / "HEAD").write_text("", encoding="utf-8")),
                ("garbage_head", "HEAD", lambda r: (r / ".git" / "HEAD").write_text("not-a-ref\n", encoding="utf-8")),
                ("symref_without_refs_prefix", "HEAD", lambda r: (r / ".git" / "HEAD").write_text("ref: main\n", encoding="utf-8")),
                ("dir_head", "HEAD", _make_dir_head),
                ("missing_head", "HEAD", lambda r: (r / ".git" / "HEAD").unlink()),
                ("missing_objects", "objects", lambda r: shutil.rmtree(r / ".git" / "objects")),
                ("missing_refs", "refs", lambda r: shutil.rmtree(r / ".git" / "refs")),
                ("file_objects", "objects", lambda r: _replace_dir_with_file(r / ".git" / "objects")),
                ("file_refs", "refs", lambda r: _replace_dir_with_file(r / ".git" / "refs")),
            ):
                with self.subTest(corrupt_dotgit=label):
                    repo = root / label
                    repo.mkdir()
                    self.assertEqual(_git(repo, "init").returncode, 0)
                    repo_action(repo)
                    with self.assertRaises(review.ReviewError) as ctx_snap:
                        review.collect_git_snapshot(repo)
                    self.assertIn(expected_substr, str(ctx_snap.exception))
                    with self.assertRaises(review.ReviewError) as ctx_open:
                        review.ReviewArchive.open(repo, outside_cache)
                    self.assertIn(expected_substr, str(ctx_open.exception))
                    self.assertFalse(outside_cache.exists())

            # 5. Dangling .git symlink and inaccessible .git entries
            dangling_repo = root / "dangling_repo"
            dangling_repo.mkdir()
            os.symlink(root / "missing_gitdir", dangling_repo / ".git")
            with self.assertRaises(review.ReviewError) as ctx_dangling:
                review.collect_git_snapshot(dangling_repo)
            self.assertIn("symlink", str(ctx_dangling.exception))

            if os.geteuid() != 0:
                perm_repo = root / "perm_repo"
                perm_repo.mkdir()
                self.assertEqual(_git(perm_repo, "init").returncode, 0)
                dot_git = perm_repo / ".git"
                for target, locked_mode, restore_mode, expected_substr in (
                    (dot_git, 0o000, 0o700, "Inaccessible Git metadata"),
                    (dot_git / "HEAD", 0o000, 0o600, "Unreadable Git HEAD"),
                    (dot_git / "objects", 0o000, 0o700, "Unsearchable Git objects"),
                    (dot_git / "refs", 0o000, 0o700, "Unsearchable Git refs"),
                ):
                    with self.subTest(chmod_target=target.name):
                        os.chmod(target, locked_mode)
                        try:
                            with self.assertRaises(review.ReviewError) as ctx_perm:
                                review.collect_git_snapshot(perm_repo)
                            self.assertIn(expected_substr, str(ctx_perm.exception))
                        finally:
                            os.chmod(target, restore_mode)

    def test_fake_git_discovery_failures_timeout_and_mount_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()

            for label, script_body, expected_substr in (
                (
                    "dubious_ownership",
                    "#!/bin/sh\necho 'fatal: detected dubious ownership in repository at /tmp/repo' >&2\nexit 128\n",
                    "dubious ownership",
                ),
                (
                    "non_128_exit",
                    "#!/bin/sh\necho 'fatal: not a git repository (or any of the parent directories): .git' >&2\nexit 1\n",
                    "exit 1",
                ),
                (
                    "empty_stdout",
                    "#!/bin/sh\nexit 0\n",
                    "empty output",
                ),
            ):
                with self.subTest(fake_git=label):
                    _create_mock_bin(fake_bin, "git", script_body, shebang="")
                    with mock.patch.dict(os.environ, {"PATH": str(fake_bin)}):
                        with self.assertRaises(review.ReviewError) as ctx:
                            review.collect_git_snapshot(work)
                        self.assertIn(expected_substr, str(ctx.exception))

            # Missing git binary on PATH
            empty_bin = root / "empty_bin"
            empty_bin.mkdir()
            with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
                with self.assertRaises(review.ReviewError) as ctx_missing:
                    review.collect_git_snapshot(work)
                self.assertIn("Failed to run Git", str(ctx_missing.exception))

            # Timeout on rev-parse (single Python process so killing closes pipes immediately)
            _create_mock_bin(
                fake_bin,
                "git",
                "import time\ntime.sleep(10)\n",
                shebang=f"#!{sys.executable}",
            )
            with (
                mock.patch.dict(os.environ, {"PATH": str(fake_bin)}),
                mock.patch.object(review, "GIT_SNAPSHOT_TIMEOUT_SEC", 0.2),
            ):
                with self.assertRaises(review.ReviewError) as ctx_timeout:
                    review.collect_git_snapshot(work)
                self.assertIn("timed out", str(ctx_timeout.exception))

            # Mount boundary stderr still returns genuine non-Git fallback
            _create_mock_bin(
                fake_bin,
                "git",
                (
                    "#!/bin/sh\n"
                    "echo 'fatal: not a git repository (or any parent up to mount point /mnt)' >&2\n"
                    "echo 'Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).' >&2\n"
                    "exit 128\n"
                ),
                shebang="",
            )
            with mock.patch.dict(os.environ, {"PATH": str(fake_bin)}):
                snap, cov = review.collect_git_snapshot(work)
                self.assertEqual(cov, {"is_git_repo": False})
                self.assertIn("not inside a Git work tree", snap)


def _install_delegating_git_wrapper(bin_dir: Path, real_git: str) -> None:
    """Install a git wrapper on bin_dir that fails only a targeted subcommand."""
    _create_mock_bin(
        bin_dir,
        "git",
        f"""
import os, sys, time
REAL_GIT = {real_git!r}
args = sys.argv[1:]
i = 0
subcmd = ""
subargs = []
while i < len(args):
    tok = args[i]
    if tok in ("-C", "-c"):
        i += 2
        continue
    if tok.startswith("-"):
        i += 1
        continue
    subcmd = tok
    subargs = args[i + 1 :]
    break

target = os.environ.get("FAIL_GIT_TARGET", "")
matched = False
if target == "config" and subcmd == "config":
    matched = True
elif target == "status" and subcmd == "status":
    matched = True
elif target == "ls-files" and subcmd == "ls-files":
    matched = True
elif target == "diff_stat" and subcmd == "diff" and "--stat" in subargs and "--cached" not in subargs:
    matched = True
elif target == "diff_patch" and subcmd == "diff" and "--stat" not in subargs and "--cached" not in subargs:
    matched = True
elif target == "diff_cached_stat" and subcmd == "diff" and "--stat" in subargs and "--cached" in subargs:
    matched = True
elif target == "diff_cached_patch" and subcmd == "diff" and "--stat" not in subargs and "--cached" in subargs:
    matched = True
elif target == "diff_timeout" and subcmd == "diff":
    time.sleep(10)
    sys.exit(0)
elif target == "rev_parse_head" and subcmd == "rev-parse" and "--verify" in subargs and any("HEAD" in a for a in subargs):
    matched = True
elif target == "show_ref" and subcmd == "show-ref":
    matched = True

if matched:
    out_msg = os.environ.get("FAIL_GIT_STDOUT", "")
    if out_msg:
        sys.stdout.write(out_msg)
    err_msg = os.environ.get("FAIL_GIT_STDERR", "")
    if err_msg:
        sys.stderr.write(err_msg + "\\n")
    sys.exit(int(os.environ.get("FAIL_GIT_CODE", "128")))

os.execv(REAL_GIT, [REAL_GIT, *args])
""",
        shebang=f"#!{sys.executable}",
    )


class GitSnapshotCommandFailureTests(unittest.TestCase):
    def test_real_corrupt_index_and_permission_errors_fail_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            self.assertEqual(_git(repo, "init").returncode, 0)
            tracked = repo / "tracked.txt"
            tracked.write_text("base\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "tracked.txt").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "init").returncode, 0)

            # 1. Corrupt .git/index
            index_path = repo / ".git" / "index"
            orig_index = index_path.read_bytes()
            index_path.write_bytes(b"CORRUPT_INDEX_DATA")
            try:
                with self.assertRaises(review.ReviewError) as ctx_corrupt:
                    review.collect_git_snapshot(repo)
                self.assertIn("index", str(ctx_corrupt.exception).lower())
            finally:
                index_path.write_bytes(orig_index)

            if os.geteuid() != 0:
                # 2. Unreadable .git/index
                os.chmod(index_path, 0o000)
                try:
                    with self.assertRaises(review.ReviewError) as ctx_unr_idx:
                        review.collect_git_snapshot(repo)
                    self.assertIn("permission denied", str(ctx_unr_idx.exception).lower())
                finally:
                    os.chmod(index_path, 0o600)

                # 3. Unreadable tracked working-tree file fails during diff
                os.chmod(tracked, 0o000)
                try:
                    with self.assertRaises(review.ReviewError) as ctx_unr_file:
                        review.collect_git_snapshot(repo)
                    err_lower = str(ctx_unr_file.exception).lower()
                    self.assertTrue("permission denied" in err_lower or "cannot hash" in err_lower, err_lower)
                finally:
                    os.chmod(tracked, 0o644)

    def test_delegating_git_command_failures_and_diff_timeout_fail_fast(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "committed_repo"
            repo.mkdir()
            self.assertEqual(_git(repo, "init").returncode, 0)
            (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "app.py").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "init").returncode, 0)
            (repo / "app.py").write_text("v = 2\n", encoding="utf-8")

            unborn = root / "unborn_repo"
            unborn.mkdir()
            self.assertEqual(_git(unborn, "init").returncode, 0)
            (unborn / "new.py").write_text("a = 1\n", encoding="utf-8")
            self.assertEqual(_git(unborn, "add", "new.py").returncode, 0)
            (unborn / "new.py").write_text("a = 2\n", encoding="utf-8")

            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            _install_delegating_git_wrapper(fake_bin, real_git)

            committed_cases = (
                ("config", "1", "config read failure", "config read failure"),
                ("config", "128", "fatal: bad config line", "bad config line"),
                ("status", "128", "synthetic status failure", "synthetic status failure"),
                ("ls-files", "128", "synthetic ls-files failure", "synthetic ls-files failure"),
                ("diff_stat", "128", "synthetic stat failure", "synthetic stat failure"),
                ("diff_patch", "128", "synthetic diff failure", "synthetic diff failure"),
            )
            for target, code, stderr_msg, expected_substr in committed_cases:
                with self.subTest(repo="committed", target=target, code=code):
                    with mock.patch.dict(
                        os.environ,
                        {
                            "PATH": str(fake_bin),
                            "FAIL_GIT_TARGET": target,
                            "FAIL_GIT_CODE": code,
                            "FAIL_GIT_STDERR": stderr_msg,
                        },
                    ):
                        with self.assertRaises(review.ReviewError) as ctx:
                            review.collect_git_snapshot(repo)
                        self.assertIn(expected_substr, str(ctx.exception))

            unborn_cases = (
                ("diff_cached_stat", "128", "synthetic cached stat failure"),
                ("diff_stat", "128", "synthetic work stat failure"),
                ("diff_cached_patch", "128", "synthetic cached diff failure"),
                ("diff_patch", "128", "synthetic work diff failure"),
            )
            for target, code, stderr_msg in unborn_cases:
                with self.subTest(repo="unborn", target=target):
                    with mock.patch.dict(
                        os.environ,
                        {
                            "PATH": str(fake_bin),
                            "FAIL_GIT_TARGET": target,
                            "FAIL_GIT_CODE": code,
                            "FAIL_GIT_STDERR": stderr_msg,
                        },
                    ):
                        with self.assertRaises(review.ReviewError) as ctx:
                            review.collect_git_snapshot(unborn)
                        self.assertIn(stderr_msg, str(ctx.exception))

            # Timeout during diff
            with (
                mock.patch.dict(os.environ, {"PATH": str(fake_bin), "FAIL_GIT_TARGET": "diff_timeout"}),
                mock.patch.object(review, "GIT_SNAPSHOT_TIMEOUT_SEC", 0.2),
            ):
                with self.assertRaises(review.ReviewError) as ctx_timeout:
                    review.collect_git_snapshot(repo)
                self.assertIn("timed out", str(ctx_timeout.exception))


class GitUnbornHeadTests(unittest.TestCase):
    def test_genuine_unborn_head_orphan_subdir_and_poison_neutralization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Fresh unborn repo with UTF-8 paths, staged + unstaged + untracked changes
            unborn = root / "unborn"
            unborn.mkdir()
            self.assertEqual(_git(unborn, "init").returncode, 0)
            tracked = unborn / "中文文件.txt"
            tracked.write_text("第一行\n", encoding="utf-8")
            self.assertEqual(_git(unborn, "add", "中文文件.txt").returncode, 0)
            tracked.write_text("第一行\n第二行\n", encoding="utf-8")
            (unborn / "未跟踪.txt").write_text("untracked content\n", encoding="utf-8")

            snap, cov = review.collect_git_snapshot(unborn)
            self.assertTrue(cov["is_git_repo"])
            self.assertEqual(cov["untracked_count"], 1)
            self.assertEqual(cov["untracked_files"], ["未跟踪.txt"])
            self.assertFalse(cov["diff_truncated"])
            self.assertGreater(cov["diff_total_bytes"], 0)
            self.assertIn("[GIT DIFF STAT]", snap)
            self.assertIn("[GIT DIFF]", snap)
            self.assertIn("[staged]", snap)
            self.assertIn("[unstaged]", snap)
            self.assertIn("+第一行", snap)
            self.assertIn("+第二行", snap)

            # 2. git checkout --orphan, nested subdirectory cwd, and nested unborn branch name
            orphan_repo = root / "orphan_repo"
            orphan_repo.mkdir()
            self.assertEqual(_git(orphan_repo, "init").returncode, 0)
            (orphan_repo / "base.txt").write_text("base\n", encoding="utf-8")
            self.assertEqual(_git(orphan_repo, "add", "base.txt").returncode, 0)
            self.assertEqual(_git(orphan_repo, "commit", "-m", "init").returncode, 0)
            self.assertEqual(_git(orphan_repo, "checkout", "--orphan", "feat/init").returncode, 0)
            self.assertEqual(_git(orphan_repo, "rm", "-rf", ".").returncode, 0)

            nested_dir = orphan_repo / "sub"
            nested_dir.mkdir()
            (nested_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(_git(orphan_repo, "add", "sub/mod.py").returncode, 0)
            (nested_dir / "mod.py").write_text("x = 1\ny = 2\n", encoding="utf-8")

            snap_orphan, cov_orphan = review.collect_git_snapshot(nested_dir)
            self.assertTrue(cov_orphan["is_git_repo"])
            self.assertIn("[staged]", snap_orphan)
            self.assertIn("[unstaged]", snap_orphan)
            self.assertIn("+x = 1", snap_orphan)
            self.assertIn("+y = 2", snap_orphan)

            # 3. Unborn repo neutralizes poisoned drivers/filters
            poisoned = root / "poisoned_unborn"
            poisoned.mkdir()
            self.assertEqual(_git(poisoned, "init").returncode, 0)
            poison_marker = root / "unborn_poison_executed.txt"
            poison_script = root / "unborn_poison.sh"
            poison_script.write_text(f"#!/usr/bin/env bash\necho HIT >> {poison_marker}\ncat\n", encoding="utf-8")
            os.chmod(poison_script, 0o755)
            (poisoned / ".gitattributes").write_text("*.txt diff=poison filter=poison\n", encoding="utf-8")
            (poisoned / "note.txt").write_text("staged line\n", encoding="utf-8")
            self.assertEqual(_git(poisoned, "add", ".gitattributes", "note.txt").returncode, 0)
            for key, val in (
                ("core.fsmonitor", str(poison_script)),
                ("diff.external", str(poison_script)),
                ("diff.poison.textconv", str(poison_script)),
                ("filter.poison.clean", str(poison_script)),
                ("filter.poison.process", str(poison_script)),
                ("filter.poison.smudge", str(poison_script)),
                ("filter.poison.required", "true"),
            ):
                self.assertEqual(_git(poisoned, "config", key, val).returncode, 0)
            (poisoned / "note.txt").write_text("staged line\nunstaged line\n", encoding="utf-8")

            snap_p, cov_p = review.collect_git_snapshot(poisoned)
            self.assertFalse(poison_marker.exists(), "Poisoned driver executed in unborn repo!")
            self.assertTrue(cov_p["is_git_repo"])
            self.assertIn("filter.poison.clean", cov_p["filters_neutralized"])
            self.assertIn("filter.poison.required", cov_p["filters_neutralized"])
            self.assertIn("+unstaged line", snap_p)

    def test_corrupt_or_operational_head_errors_never_fall_back_to_unborn(self) -> None:
        real_git = shutil.which("git")
        assert real_git is not None
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Corrupt branch ref file (HEAD -> refs/heads/<branch> with garbage content)
            corrupt_ref = root / "corrupt_ref"
            corrupt_ref.mkdir()
            self.assertEqual(_git(corrupt_ref, "init").returncode, 0)
            branch_ref = _git(corrupt_ref, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
            ref_file = corrupt_ref / ".git" / branch_ref
            ref_file.parent.mkdir(parents=True, exist_ok=True)
            ref_file.write_text("not-a-sha\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_corrupt_ref:
                review.collect_git_snapshot(corrupt_ref)
            self.assertIn("HEAD", str(ctx_corrupt_ref.exception))

            # 2. Deleted commit object behind valid branch ref
            del_obj = root / "deleted_commit_obj"
            del_obj.mkdir()
            self.assertEqual(_git(del_obj, "init").returncode, 0)
            (del_obj / "a.txt").write_text("a\n", encoding="utf-8")
            self.assertEqual(_git(del_obj, "add", "a.txt").returncode, 0)
            self.assertEqual(_git(del_obj, "commit", "-m", "init").returncode, 0)
            head_sha = _git(del_obj, "rev-parse", "--verify", "HEAD").stdout.strip()
            (del_obj / ".git" / "objects" / head_sha[:2] / head_sha[2:]).unlink()
            with self.assertRaises(review.ReviewError) as ctx_del_obj:
                review.collect_git_snapshot(del_obj)
            self.assertIn("bad object HEAD", str(ctx_del_obj.exception))

            # 3. Corrupt detached HEAD (all zeros) and truncated symref ("ref: refs/")
            corrupt_detached = root / "corrupt_detached"
            corrupt_detached.mkdir()
            self.assertEqual(_git(corrupt_detached, "init").returncode, 0)
            (corrupt_detached / ".git" / "HEAD").write_text("0" * 40 + "\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_detached:
                review.collect_git_snapshot(corrupt_detached)
            self.assertIn("detached", str(ctx_detached.exception))

            empty_refs_sym = root / "symref_empty_refs_prefix"
            empty_refs_sym.mkdir()
            self.assertEqual(_git(empty_refs_sym, "init").returncode, 0)
            (empty_refs_sym / ".git" / "HEAD").write_text("ref: refs/\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_empty_refs:
                review.collect_git_snapshot(empty_refs_sym)
            self.assertIn("No such ref", str(ctx_empty_refs.exception))

            # 4. HEAD pointing to a blob or tree object instead of a commit
            blob_head = root / "blob_head"
            blob_head.mkdir()
            self.assertEqual(_git(blob_head, "init").returncode, 0)
            (blob_head / "b.txt").write_text("blob content\n", encoding="utf-8")
            blob_sha = _git(blob_head, "hash-object", "-w", "b.txt").stdout.strip()
            blob_branch = _git(blob_head, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
            blob_ref = blob_head / ".git" / blob_branch
            blob_ref.parent.mkdir(parents=True, exist_ok=True)
            blob_ref.write_text(blob_sha + "\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_blob:
                review.collect_git_snapshot(blob_head)
            self.assertIn("bad tree object HEAD", str(ctx_blob.exception))

            tree_head = root / "tree_head"
            tree_head.mkdir()
            self.assertEqual(_git(tree_head, "init").returncode, 0)
            (tree_head / "t.txt").write_text("tree content\n", encoding="utf-8")
            self.assertEqual(_git(tree_head, "add", "t.txt").returncode, 0)
            self.assertEqual(_git(tree_head, "commit", "-m", "init").returncode, 0)
            tree_sha = _git(tree_head, "rev-parse", "HEAD^{tree}").stdout.strip()
            tree_branch = _git(tree_head, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
            (tree_head / ".git" / tree_branch).write_text(tree_sha + "\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_tree:
                review.collect_git_snapshot(tree_head)
            self.assertIn("expected commit type", str(ctx_tree.exception))

            # 5. Corrupt .git/packed-refs in an unborn repo
            corrupt_packed = root / "corrupt_packed"
            corrupt_packed.mkdir()
            self.assertEqual(_git(corrupt_packed, "init").returncode, 0)
            (corrupt_packed / ".git" / "packed-refs").write_text("GARBAGE LINE NOT PACKED REFS\n", encoding="utf-8")
            with self.assertRaises(review.ReviewError) as ctx_packed:
                review.collect_git_snapshot(corrupt_packed)
            self.assertIn("packed-refs", str(ctx_packed.exception))

            # 6. Permission errors on packed-refs / branch ref / refs/heads
            if os.geteuid() != 0:
                unr_packed = root / "unreadable_packed"
                unr_packed.mkdir()
                self.assertEqual(_git(unr_packed, "init").returncode, 0)
                packed_path = unr_packed / ".git" / "packed-refs"
                packed_path.write_text("# pack-refs with: peeled fully-peeled sorted\n", encoding="utf-8")
                os.chmod(packed_path, 0o000)
                try:
                    with self.assertRaises(review.ReviewError) as ctx_unr_packed:
                        review.collect_git_snapshot(unr_packed)
                    self.assertIn("packed-refs", str(ctx_unr_packed.exception))
                finally:
                    os.chmod(packed_path, 0o600)

                unr_branch = root / "unreadable_branch"
                unr_branch.mkdir()
                self.assertEqual(_git(unr_branch, "init").returncode, 0)
                (unr_branch / "x.txt").write_text("x\n", encoding="utf-8")
                self.assertEqual(_git(unr_branch, "add", "x.txt").returncode, 0)
                self.assertEqual(_git(unr_branch, "commit", "-m", "init").returncode, 0)
                unr_branch_name = _git(unr_branch, "symbolic-ref", "--quiet", "HEAD").stdout.strip()
                unr_branch_path = unr_branch / ".git" / unr_branch_name
                os.chmod(unr_branch_path, 0o000)
                try:
                    with self.assertRaises(review.ReviewError) as ctx_unr_branch:
                        review.collect_git_snapshot(unr_branch)
                    self.assertIn("HEAD", str(ctx_unr_branch.exception))
                finally:
                    os.chmod(unr_branch_path, 0o600)

                unsearch_heads = root / "unsearchable_refs_heads"
                unsearch_heads.mkdir()
                self.assertEqual(_git(unsearch_heads, "init").returncode, 0)
                refs_heads_dir = unsearch_heads / ".git" / "refs" / "heads"
                os.chmod(refs_heads_dir, 0o000)
                try:
                    with self.assertRaises(review.ReviewError) as ctx_unsearch_heads:
                        review.collect_git_snapshot(unsearch_heads)
                    self.assertIn("HEAD", str(ctx_unsearch_heads.exception))
                finally:
                    os.chmod(refs_heads_dir, 0o700)

            # 7. Delegating git wrapper failures during HEAD inspection
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            _install_delegating_git_wrapper(fake_bin, real_git)

            unborn = root / "wrapper_unborn"
            unborn.mkdir()
            self.assertEqual(_git(unborn, "init").returncode, 0)

            wrapper_cases = (
                (
                    "rev_parse_head",
                    "128",
                    "fatal: detected dubious ownership in repository at /tmp/repo",
                    "",
                    "dubious ownership",
                ),
                (
                    "rev_parse_head",
                    "1",
                    "fatal: Needed a single revision",
                    "",
                    "exit 1",
                ),
                (
                    "rev_parse_head",
                    "0",
                    "",
                    "",
                    "empty output",
                ),
                (
                    "show_ref",
                    "0",
                    "",
                    "",
                    "unexpectedly exists",
                ),
                (
                    "show_ref",
                    "128",
                    "synthetic show-ref failure",
                    "",
                    "synthetic show-ref failure",
                ),
            )
            for target, code, stderr_msg, stdout_msg, expected_substr in wrapper_cases:
                with self.subTest(target=target, code=code, expected_substr=expected_substr):
                    with mock.patch.dict(
                        os.environ,
                        {
                            "PATH": str(fake_bin),
                            "FAIL_GIT_TARGET": target,
                            "FAIL_GIT_CODE": code,
                            "FAIL_GIT_STDERR": stderr_msg,
                            "FAIL_GIT_STDOUT": stdout_msg,
                        },
                    ):
                        with self.assertRaises(review.ReviewError) as ctx_wrap:
                            review.collect_git_snapshot(unborn)
                        self.assertIn(expected_substr, str(ctx_wrap.exception))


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


def _clean_host_env(bin_dir: Path, *, home_dir: Path) -> dict[str, str]:
    base_path = os.environ.get("PATH", "/usr/bin:/bin")
    return {
        "PATH": f"{bin_dir}:{base_path}",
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


def _install_fake_codex(
    bin_dir: Path,
    *,
    prompt_log: Path | None = None,
    spawn_marker: Path | None = None,
) -> None:
    spawn_stmt = (
        "pass"
        if spawn_marker is None
        else f'open({str(spawn_marker)!r}, "w", encoding="utf-8").write("SPAWNED\\n")'
    )
    prompt_stmt = (
        "pass"
        if prompt_log is None
        else f'open({str(prompt_log)!r}, "w", encoding="utf-8").write(_prompt)'
    )
    _create_mock_bin(
        bin_dir,
        "codex",
        f"""
import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
{spawn_stmt}
_prompt = sys.stdin.read()
{prompt_stmt}
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-code-sid-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat app.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
        shebang=f"#!{sys.executable}",
    )


class CodeModeRunReviewIntegrationTests(unittest.TestCase):
    def test_run_review_code_mode_injects_git_snapshot_into_reviewer_prompt_and_persists_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            prompt_log = root / "received_prompt.md"
            _install_fake_codex(bin_dir, prompt_log=prompt_log)
            env = _clean_host_env(bin_dir, home_dir=root)

            # 1. Committed repository
            repo = root / "committed_repo"
            repo.mkdir()
            self.assertEqual(_git(repo, "init").returncode, 0)
            (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "app.py").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "init").returncode, 0)
            (repo / "app.py").write_text("value = 42\n", encoding="utf-8")
            (repo / "notes.md").write_text("untracked\n", encoding="utf-8")

            cache_committed = root / "cache_committed"
            res = review.run_review(
                review.ReviewRequest(
                    proposal="Audit app.py change.",
                    cwd=repo,
                    cache_dir=cache_committed,
                    reviewer="codex",
                    host="agy",
                    mode="code",
                ),
                env=env,
            )
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.mode, "code")
            self.assertIsNotNone(res.git_coverage)
            assert res.git_coverage is not None
            self.assertTrue(res.git_coverage["is_git_repo"])
            self.assertEqual(res.git_coverage["untracked_count"], 1)
            self.assertEqual(res.git_coverage["untracked_files"], ["notes.md"])
            self.assertFalse(res.git_coverage["diff_truncated"])
            self.assertGreater(res.git_coverage["diff_total_bytes"], 0)

            payload_text = (res.archive_dir / "payload.md").read_text(encoding="utf-8")
            received_prompt = prompt_log.read_text(encoding="utf-8")
            for text in (payload_text, received_prompt):
                self.assertIn("[GIT STATUS (--porcelain=v1 -uall)]", text)
                self.assertIn("[GIT DIFF STAT]", text)
                self.assertIn("[GIT DIFF]", text)
                self.assertIn("+value = 42", text)

            meta_on_disk = json.loads((res.archive_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta_on_disk["git_coverage"], res.git_coverage)

            # 2. Genuine unborn HEAD repository
            unborn = root / "unborn_repo"
            unborn.mkdir()
            self.assertEqual(_git(unborn, "init").returncode, 0)
            (unborn / "main.py").write_text("stage_one = True\n", encoding="utf-8")
            self.assertEqual(_git(unborn, "add", "main.py").returncode, 0)
            (unborn / "main.py").write_text("stage_one = True\nunstaged_two = True\n", encoding="utf-8")

            cache_unborn = root / "cache_unborn"
            res_unborn = review.run_review(
                review.ReviewRequest(
                    proposal="Audit initial unborn repo.",
                    cwd=unborn,
                    cache_dir=cache_unborn,
                    reviewer="codex",
                    host="agy",
                    mode="code",
                ),
                env=env,
            )
            self.assertEqual(res_unborn.exit_code, 0)
            self.assertIsNotNone(res_unborn.git_coverage)
            assert res_unborn.git_coverage is not None
            self.assertTrue(res_unborn.git_coverage["is_git_repo"])
            unborn_payload = (res_unborn.archive_dir / "payload.md").read_text(encoding="utf-8")
            unborn_received = prompt_log.read_text(encoding="utf-8")
            for text in (unborn_payload, unborn_received):
                self.assertIn("[staged]", text)
                self.assertIn("[unstaged]", text)
                self.assertIn("+stage_one = True", text)
                self.assertIn("+unstaged_two = True", text)

            unborn_meta = json.loads((res_unborn.archive_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(unborn_meta["git_coverage"], res_unborn.git_coverage)

    def test_run_review_code_mode_fails_fast_on_corrupt_index_before_spawning_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            spawn_marker = root / "reviewer_spawned.txt"
            _install_fake_codex(bin_dir, spawn_marker=spawn_marker)
            env = _clean_host_env(bin_dir, home_dir=root)

            repo = root / "repo"
            repo.mkdir()
            self.assertEqual(_git(repo, "init").returncode, 0)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(_git(repo, "add", "app.py").returncode, 0)
            self.assertEqual(_git(repo, "commit", "-m", "init").returncode, 0)
            (repo / ".git" / "index").write_bytes(b"CORRUPT_INDEX")

            cache = root / "absent_cache"
            with self.assertRaises(review.ReviewError) as ctx:
                review.run_review(
                    review.ReviewRequest(
                        proposal="Should fail before spawning reviewer.",
                        cwd=repo,
                        cache_dir=cache,
                        reviewer="codex",
                        host="agy",
                        mode="code",
                    ),
                    env=env,
                )
            self.assertIn("index", str(ctx.exception).lower())
            self.assertFalse(spawn_marker.exists())
            self.assertFalse(cache.exists())

    def test_utf8_boundary_truncation_multiline_and_single_oversized_line(self) -> None:
        def _assert_truncated_utf8_diff(repo: Path) -> None:
            snap, cov = review.collect_git_snapshot(repo)
            self.assertTrue(cov["diff_truncated"])
            self.assertGreater(cov["diff_total_bytes"], review.GIT_DIFF_MAX_BYTES)
            diff_sec = snap.split("[GIT DIFF]\n", 1)[1].split("\n\n[COVERAGE NOTE]", 1)[0]
            self.assertLessEqual(len(diff_sec.encode("utf-8")), review.GIT_DIFF_MAX_BYTES)
            self.assertEqual(snap.encode("utf-8").decode("utf-8"), snap)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Multi-line multi-byte UTF-8 diff exceeding 64 KiB
            multi_repo = root / "multi_utf8"
            multi_repo.mkdir()
            self.assertEqual(_git(multi_repo, "init").returncode, 0)
            (multi_repo / "multi.txt").write_text("base\n", encoding="utf-8")
            self.assertEqual(_git(multi_repo, "add", "multi.txt").returncode, 0)
            self.assertEqual(_git(multi_repo, "commit", "-m", "init").returncode, 0)
            (multi_repo / "multi.txt").write_text(("中文多字节截断边界测试行。\n") * 2500, encoding="utf-8")
            _assert_truncated_utf8_diff(multi_repo)

            # 2. Single oversized multi-byte UTF-8 line (> 64 KiB on one line)
            single_repo = root / "single_utf8"
            single_repo.mkdir()
            self.assertEqual(_git(single_repo, "init").returncode, 0)
            (single_repo / "single.txt").write_text("base\n", encoding="utf-8")
            self.assertEqual(_git(single_repo, "add", "single.txt").returncode, 0)
            self.assertEqual(_git(single_repo, "commit", "-m", "init").returncode, 0)
            (single_repo / "single.txt").write_text(("汉" * 25000) + "\n", encoding="utf-8")
            _assert_truncated_utf8_diff(single_repo)
