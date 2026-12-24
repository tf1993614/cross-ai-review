#!/usr/bin/env python3
"""Offline seam tests for pinned ResumeParent, open_resume_run, and CLI --resume."""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import fcntl
import hashlib
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from typing import Any, Callable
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


def _create_mock_bin(directory: Path, name: str, script_body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/usr/bin/env python3\n{script_body}\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _adr0002_session_lock_name(reviewer: str, session_id: str) -> str:
    """Independently derive ADR-0002 <reviewer>-<sha16>.lock filename."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    return f"{reviewer}-{digest}.lock"


def _write_run_record(
    cache_dir: Path,
    run_id: str,
    meta: dict[str, Any],
    *,
    responses: dict[str, str] | None = None,
    mtime: float | None = None,
    loose_perms: bool = False,
) -> Path:
    """Create an archived run directory with meta.json and optional response files."""
    run_dir = cache_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if responses:
        for fname, body in responses.items():
            fpath = run_dir / fname
            fpath.write_text(body, encoding="utf-8")
            if loose_perms:
                os.chmod(fpath, 0o644)
    meta_path = run_dir / "meta.json"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if loose_perms:
        os.chmod(meta_path, 0o644)
        os.chmod(run_dir, 0o755)
    if mtime is not None:
        os.utime(run_dir, (mtime, mtime))
    return run_dir


def _snapshot_tree_state(cache_dir: Path) -> dict[str, tuple[str, int, bytes | str]]:
    """Capture entries, mode bits, and contents under cache_dir without mutating permissions."""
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
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None and not stream.closed:
            stream.close()


def _fail_on_child_error(
    test_case: unittest.TestCase,
    proc: subprocess.Popen[str],
    context_msg: str,
) -> None:
    if proc.poll() is None:
        proc.kill()
    _, stderr_out = proc.communicate(timeout=5)
    _cleanup_child_process(proc)
    test_case.fail(f"{context_msg}: {stderr_out}")


def _run_cli_prune_json(
    test_case: unittest.TestCase,
    work: Path,
    cache: Path,
    *,
    keep_days: int = 0,
) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            str(REVIEW_PY),
            "--prune",
            "--keep-days",
            str(keep_days),
            "--cwd",
            str(work),
            "--cache-dir",
            str(cache),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    test_case.assertEqual(proc.returncode, 0, proc.stderr)
    return json.loads(proc.stdout)


def _spawn_lock_holder(
    test_case: unittest.TestCase,
    lock_path: Path,
    mode: str,
    *,
    allow_create: bool = False,
) -> subprocess.Popen[str]:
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
        _cleanup_child_process(proc)
        test_case.fail(f"Lock holder failed (ready={ready!r}): {stderr_out}")
    return proc


def _release_lock_holder(test_case: unittest.TestCase, proc: subprocess.Popen[str]) -> None:
    try:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.write("RELEASE\n")
            proc.stdin.flush()
            proc.stdin.close()
        test_case.assertEqual(proc.wait(timeout=5), 0)
    finally:
        _cleanup_child_process(proc)


def _assert_lock_unlocked(test_case: unittest.TestCase, lock_path: Path) -> None:
    test_case.assertTrue(lock_path.is_file(), f"Expected persistent lock file: {lock_path}")
    fd = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _assert_lock_held(test_case: unittest.TestCase, lock_path: Path) -> None:
    test_case.assertTrue(lock_path.is_file(), f"Expected lock file to exist: {lock_path}")
    fd = os.open(lock_path, os.O_RDONLY)
    try:
        with test_case.assertRaises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


class ResumeParentResolutionTests(unittest.TestCase):
    def test_resolve_resume_parent_latest_and_run_id_are_frozen_opaque_and_pinned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            cache = root / "cache"
            run_1 = "20260101-100000-111111"
            run_2 = "20260102-120000-222222"

            _write_run_record(
                cache,
                run_1,
                {
                    "run_id": run_1,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "code",
                    "isolated": False,
                    "parent_run_id": None,
                    "reviewers": [
                        {
                            "name": "codex",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-r1-codex",
                            "profile": None,
                            "response_file": "response-codex.md",
                        }
                    ],
                },
                responses={"response-codex.md": VALID_FIVE_SECTION_REVIEW},
            )
            _write_run_record(
                cache,
                run_2,
                {
                    "run_id": run_2,
                    "created_at": "2026-01-02T12:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": True,
                    "parent_run_id": run_1,
                    "reviewers": [
                        {
                            "name": "codex",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-r2-codex",
                            "profile": "deepseek",
                            "response_file": "response-codex.md",
                        },
                        {
                            "name": "claude",
                            "status": "error",
                            "resumable": False,
                            "session_id": "sid-r2-claude",
                            "profile": None,
                            "response_file": None,
                        },
                    ],
                },
                responses={"response-codex.md": VALID_FIVE_SECTION_REVIEW},
            )
            os.symlink(os.path.join("runs", run_2), cache / "latest")

            archive = review.ReviewArchive.open(work, cache)
            p_latest = archive.resolve_resume_parent("latest")
            p_explicit = archive.resolve_resume_parent(run_1)

            self.assertIsInstance(p_latest, review.ResumeParent)
            self.assertEqual(p_latest.run_id, run_2)
            self.assertEqual(p_latest.cwd, str(work))
            self.assertEqual(p_latest.mode, "plan")
            self.assertTrue(p_latest.isolated)
            self.assertEqual(p_latest.reviewer_names, ("codex", "claude"))
            self.assertEqual(p_latest.resumable_reviewers, ("codex",))
            self.assertTrue(p_latest.has_reviewer("codex"))
            self.assertTrue(p_latest.has_reviewer("claude"))
            self.assertFalse(p_latest.has_reviewer("agy"))
            self.assertTrue(p_latest.is_resumable("codex"))
            self.assertFalse(p_latest.is_resumable("claude"))
            self.assertFalse(p_latest.is_resumable("agy"))
            self.assertEqual(p_latest.reviewer_profile("codex"), "deepseek")
            self.assertIsNone(p_latest.reviewer_profile("claude"))

            self.assertEqual(p_explicit.run_id, run_1)
            self.assertEqual(p_explicit.mode, "code")
            self.assertFalse(p_explicit.isolated)
            self.assertEqual(p_explicit.resumable_reviewers, ("codex",))
            self.assertIsNone(p_explicit.reviewer_profile("codex"))

            # Frozen & opaque: cannot mutate and repr does not leak internal paths/sessions
            with self.assertRaises((dataclasses.FrozenInstanceError, AttributeError)):
                p_latest.run_id = run_1  # type: ignore[misc]
            rep = repr(p_latest)
            self.assertNotIn("sid-r2-codex", rep)
            self.assertNotIn("sid-r2-claude", rep)
            self.assertNotIn("_archive_root", rep)
            self.assertNotIn("_run_dir_dev_ino", rep)
            self.assertNotIn(str(cache), rep)

            # One-shot pinning survives subsequent latest retargeting and run removal
            (cache / "latest").unlink()
            os.symlink(os.path.join("runs", run_1), cache / "latest")
            shutil.rmtree(cache / "runs" / run_2)
            self.assertEqual(p_latest.run_id, run_2)
            self.assertEqual(p_latest.resumable_reviewers, ("codex",))

    def test_resolve_resume_parent_zero_mutation_on_absent_and_sentinel_archives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            absent = root / "absent_cache"

            absent_archive = review.ReviewArchive.open(work, absent)
            with self.assertRaises(review.ReviewError) as ctx_latest:
                absent_archive.resolve_resume_parent("latest")
            self.assertIn("latest", str(ctx_latest.exception).lower())
            with self.assertRaises(review.ReviewError) as ctx_id:
                absent_archive.resolve_resume_parent("20260101-100000-111111")
            self.assertIn("not found", str(ctx_id.exception).lower())
            self.assertFalse(absent.exists())

            for with_lock in (False, True):
                with self.subTest(with_lock=with_lock):
                    cache = root / f"sentinel_{with_lock}"
                    run_1 = "20260101-100000-111111"
                    _write_run_record(
                        cache,
                        run_1,
                        {
                            "run_id": run_1,
                            "created_at": "2026-01-01T10:00:00+00:00",
                            "cwd": str(work),
                            "host": "agy",
                            "mode": "plan",
                            "isolated": False,
                            "reviewers": [
                                {
                                    "name": "codex",
                                    "status": "ok",
                                    "resumable": True,
                                    "session_id": "sid-1",
                                    "response_file": "response-codex.md",
                                }
                            ],
                        },
                        responses={"response-codex.md": VALID_FIVE_SECTION_REVIEW},
                        loose_perms=True,
                    )
                    os.symlink(os.path.join("runs", run_1), cache / "latest")
                    if with_lock:
                        (cache / ".lock").write_text("", encoding="utf-8")
                        os.chmod(cache / ".lock", 0o400)
                    os.chmod(cache / "runs", 0o755)
                    os.chmod(cache, 0o755)

                    before = _snapshot_tree_state(cache)
                    archive = review.ReviewArchive.open(work, cache)
                    parent = archive.resolve_resume_parent("latest")
                    self.assertEqual(parent.run_id, run_1)
                    after = _snapshot_tree_state(cache)
                    self.assertEqual(before, after)

    def test_resolve_resume_parent_never_prereads_response_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            outside = root / "outside.md"
            outside.write_text("SECRET", encoding="utf-8")

            cases: tuple[str, ...] = ("symlink", "fifo", "missing")
            if os.geteuid() != 0:
                cases = (*cases, "unreadable")

            for kind in cases:
                with self.subTest(kind=kind):
                    cache = root / f"cache_{kind}"
                    run_id = "20260101-100000-111111"
                    run_dir = _write_run_record(
                        cache,
                        run_id,
                        {
                            "run_id": run_id,
                            "created_at": "2026-01-01T10:00:00+00:00",
                            "cwd": str(work),
                            "host": "agy",
                            "mode": "plan",
                            "isolated": False,
                            "reviewers": [
                                {
                                    "name": "codex",
                                    "status": "ok",
                                    "resumable": True,
                                    "session_id": "sid-1",
                                    "response_file": "response-codex.md",
                                }
                            ],
                        },
                    )
                    resp_path = run_dir / "response-codex.md"
                    if kind == "symlink":
                        os.symlink(outside, resp_path)
                    elif kind == "fifo":
                        os.mkfifo(resp_path)
                    elif kind == "unreadable":
                        resp_path.write_text("UNREADABLE", encoding="utf-8")
                        os.chmod(resp_path, 0o000)

                    try:
                        archive = review.ReviewArchive.open(work, cache)
                        if kind in ("symlink", "fifo", "unreadable"):
                            with self.assertRaises(review.ReviewError):
                                archive.load_run(run_id)
                        parent = archive.resolve_resume_parent(run_id)
                        self.assertEqual(parent.run_id, run_id)
                        self.assertEqual(parent.resumable_reviewers, ("codex",))
                    finally:
                        if kind == "unreadable" and resp_path.exists():
                            os.chmod(resp_path, 0o600)

    def test_resolve_resume_parent_rejects_invalid_refs_symlinks_and_corrupt_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            outside = root / "outside"
            outside.mkdir()
            outside_file = outside / "file.txt"
            outside_file.write_text("OUTSIDE", encoding="utf-8")
            valid_id = "20260101-100000-111111"

            def _base_meta(rid: str = valid_id, **overrides: Any) -> dict[str, Any]:
                data: dict[str, Any] = {
                    "run_id": rid,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [
                        {
                            "name": "codex",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-1",
                        }
                    ],
                }
                data.update(overrides)
                return data

            # Bad refs
            cache_ref = root / "cache_ref"
            _write_run_record(cache_ref, valid_id, _base_meta())
            archive_ref = review.ReviewArchive.open(work, cache_ref)
            for bad_ref, needle in (
                ("", "non-empty"),
                ("   ", "non-empty"),
                ("codex:sid-1", "disabled"),
                ("../20260101-100000-111111", "Invalid run_id"),
                ("20260101-100000-111111/sub", "Invalid run_id"),
                ("not-a-run-id", "Invalid run_id"),
            ):
                with self.subTest(bad_ref=bad_ref):
                    with self.assertRaises(review.ReviewError) as ctx:
                        archive_ref.resolve_resume_parent(bad_ref)
                    self.assertIn(needle, str(ctx.exception))

            # Bad latest targets
            for label, setup_fn, needle in (
                ("missing_latest", lambda c: None, "No archived 'latest'"),
                (
                    "non_symlink_latest",
                    lambda c: (c / "latest").write_text("runs/" + valid_id, encoding="utf-8"),
                    "non-symlink",
                ),
                ("escape_latest", lambda c: os.symlink("../outside", c / "latest"), "escaping"),
                (
                    "dangling_latest",
                    lambda c: os.symlink(os.path.join("runs", "20260101-100000-999999"), c / "latest"),
                    "missing run",
                ),
            ):
                with self.subTest(latest_case=label):
                    c = root / f"cache_latest_{label}"
                    _write_run_record(c, valid_id, _base_meta())
                    setup_fn(c)
                    with self.assertRaises(review.ReviewError) as ctx:
                        review.ReviewArchive.open(work, c).resolve_resume_parent("latest")
                    self.assertIn(needle, str(ctx.exception))

            # Symlinks and special files
            def _sym_runs(c: Path) -> None:
                shutil.rmtree(c / "runs")
                os.symlink(outside, c / "runs")

            def _sym_run_dir(c: Path) -> None:
                shutil.rmtree(c / "runs" / valid_id)
                os.symlink(outside, c / "runs" / valid_id)

            def _sym_meta(c: Path) -> None:
                (c / "runs" / valid_id / "meta.json").unlink()
                os.symlink(outside_file, c / "runs" / valid_id / "meta.json")

            def _fifo_meta(c: Path) -> None:
                (c / "runs" / valid_id / "meta.json").unlink()
                os.mkfifo(c / "runs" / valid_id / "meta.json")

            def _sym_lock(c: Path) -> None:
                os.symlink(outside_file, c / ".lock")

            def _fifo_lock(c: Path) -> None:
                os.mkfifo(c / ".lock")

            fs_cases: list[tuple[str, Callable[[Path], None], str]] = [
                ("runs_symlink", _sym_runs, "symlink"),
                ("run_dir_symlink", _sym_run_dir, "symlink"),
                ("meta_symlink", _sym_meta, "symlink"),
                ("meta_fifo", _fifo_meta, "regular file"),
                ("lock_symlink", _sym_lock, "symlink"),
                ("lock_fifo", _fifo_lock, "regular file"),
            ]
            for label, fs_setup, needle in fs_cases:
                with self.subTest(fs_case=label):
                    c = root / f"cache_fs_{label}"
                    _write_run_record(c, valid_id, _base_meta())
                    fs_setup(c)
                    with self.assertRaises(review.ReviewError) as ctx:
                        review.ReviewArchive.open(work, c).resolve_resume_parent(valid_id)
                    self.assertIn(needle, str(ctx.exception).lower())

            # Corrupt/invalid meta.json cases
            bad_metas: list[tuple[str, Any, str]] = [
                ("invalid_json", "{broken", "parse meta.json"),
                ("non_dict", [], "Corrupted meta.json"),
                ("mismatched_run_id", _base_meta(rid="20260101-100000-222222"), "Inconsistent run_id"),
                ("missing_cwd", {k: v for k, v in _base_meta().items() if k != "cwd"}, "cwd"),
                ("empty_cwd", _base_meta(cwd=""), "cwd"),
                ("invalid_mode", _base_meta(mode="badmode"), "mode"),
                ("bad_isolated", _base_meta(isolated="yes"), "isolated"),
                ("missing_reviewers", {k: v for k, v in _base_meta().items() if k != "reviewers"}, "reviewers"),
                (
                    "duplicate_reviewers",
                    _base_meta(
                        reviewers=[
                            {"name": "codex", "resumable": True, "session_id": "s1"},
                            {"name": "codex", "resumable": True, "session_id": "s2"},
                        ]
                    ),
                    "Duplicate reviewer",
                ),
                (
                    "bad_resumable_type",
                    _base_meta(reviewers=[{"name": "codex", "resumable": "true", "session_id": "s1"}]),
                    "resumable",
                ),
                (
                    "bad_profile_type",
                    _base_meta(reviewers=[{"name": "codex", "resumable": True, "session_id": "s1", "profile": 123}]),
                    "profile",
                ),
                (
                    "bad_session_id",
                    _base_meta(reviewers=[{"name": "codex", "resumable": True, "session_id": "a\x00b"}]),
                    "session_id",
                ),
            ]
            for label, payload, needle in bad_metas:
                with self.subTest(meta_case=label):
                    c = root / f"cache_meta_{label}"
                    run_dir = c / "runs" / valid_id
                    run_dir.mkdir(parents=True)
                    text = payload if isinstance(payload, str) else json.dumps(payload)
                    (run_dir / "meta.json").write_text(text, encoding="utf-8")
                    with self.assertRaises(review.ReviewError) as ctx:
                        review.ReviewArchive.open(work, c).resolve_resume_parent(valid_id)
                    self.assertIn(needle, str(ctx.exception))

    def test_resolve_resume_parent_holds_shared_archive_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            cache = root / "cache"
            run_1 = "20260101-100000-111111"
            _write_run_record(
                cache,
                run_1,
                {
                    "run_id": run_1,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [
                        {"name": "codex", "status": "ok", "resumable": True, "session_id": "sid-1"}
                    ],
                },
            )
            os.symlink(os.path.join("runs", run_1), cache / "latest")
            (cache / ".lock").write_text("", encoding="utf-8")

            ex_holder = _spawn_lock_holder(self, cache / ".lock", "EX")
            done = threading.Event()
            resolved: list[Any] = []
            errs: list[BaseException] = []

            def _worker() -> None:
                try:
                    resolved.append(review.ReviewArchive.open(work, cache).resolve_resume_parent("latest"))
                except BaseException as exc:  # pragma: no cover
                    errs.append(exc)
                finally:
                    done.set()

            t = threading.Thread(target=_worker, daemon=True)
            try:
                t.start()
                self.assertFalse(
                    done.wait(timeout=0.15),
                    "resolve_resume_parent bypassed exclusive .lock",
                )
                _release_lock_holder(self, ex_holder)
                self.assertTrue(done.wait(timeout=5), "resolve_resume_parent did not unblock after .lock release")
                t.join(timeout=5)
            finally:
                _cleanup_child_process(ex_holder)

            self.assertEqual(errs, [])
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0].run_id, run_1)


class OpenResumeRunTests(unittest.TestCase):
    def test_open_resume_run_single_and_multi_reviewer_raii_locks_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            cache = root / "cache"
            parent_id = "20260101-100000-111111"
            _write_run_record(
                cache,
                parent_id,
                {
                    "run_id": parent_id,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": True,
                    "parent_run_id": None,
                    "reviewers": [
                        {
                            "name": "codex",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-codex-1",
                            "profile": "deepseek",
                        },
                        {
                            "name": "claude",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-claude-1",
                            "profile": None,
                        },
                    ],
                },
                loose_perms=True,
            )
            os.symlink(os.path.join("runs", parent_id), cache / "latest")
            os.chmod(cache / "runs", 0o755)
            os.chmod(cache, 0o755)

            archive = review.ReviewArchive.open(work, cache)
            with archive.open_new_run() as active_new:
                self.assertIsNone(active_new.parent_run_id)
                self.assertIsInstance(active_new.resumed_sessions, Mapping)
                self.assertEqual(dict(active_new.resumed_sessions), {})

            parent = archive.resolve_resume_parent("latest")
            codex_lock = cache / "locks" / _adr0002_session_lock_name("codex", "sid-codex-1")
            claude_lock = cache / "locks" / _adr0002_session_lock_name("claude", "sid-claude-1")

            with archive.open_resume_run(parent, ["codex", "claude"]) as active:
                child_id = active.run_id
                self.assertNotEqual(child_id, parent_id)
                self.assertEqual(active.parent_run_id, parent_id)
                self.assertEqual(
                    dict(active.resumed_sessions),
                    {"codex": "sid-codex-1", "claude": "sid-claude-1"},
                )
                with self.assertRaises(TypeError):
                    active.resumed_sessions["codex"] = "tampered"  # type: ignore[index]

                self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((cache / "runs").stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((cache / "locks").stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(active.run_dir.stat().st_mode), 0o700)

                child_lock = cache / "locks" / f"run-{child_id}.lock"
                for lpath in (codex_lock, claude_lock, child_lock):
                    self.assertEqual(stat.S_IMODE(lpath.stat().st_mode), 0o600)
                    _assert_lock_held(self, lpath)

                # Mismatched parent_run_id on commit() fails before writing meta.json
                with self.assertRaises(review.ReviewError) as ctx_bad_parent:
                    active.commit(
                        {
                            "run_id": child_id,
                            "parent_run_id": "20260101-000000-999999",
                            "reviewers": [],
                        },
                        update_latest=True,
                    )
                self.assertIn("parent_run_id", str(ctx_bad_parent.exception))
                self.assertFalse((active.run_dir / "meta.json").exists())

                active.write_text("response-codex.md", VALID_FIVE_SECTION_REVIEW)
                active.write_text("response-claude.md", VALID_FIVE_SECTION_REVIEW)
                archived = active.commit(
                    {
                        "run_id": child_id,
                        "created_at": "2026-01-01T10:05:00+00:00",
                        "cwd": str(work),
                        "host": "agy",
                        "mode": "plan",
                        "isolated": True,
                        "parent_run_id": parent_id,
                        "reviewers": [
                            {
                                "name": "codex",
                                "status": "ok",
                                "resumable": True,
                                "session_id": "sid-codex-1",
                                "response_file": "response-codex.md",
                            },
                            {
                                "name": "claude",
                                "status": "ok",
                                "resumable": True,
                                "session_id": "sid-claude-1",
                                "response_file": "response-claude.md",
                            },
                        ],
                    },
                    update_latest=True,
                )
                # Locks stay held after commit() until __exit__
                for lpath in (codex_lock, claude_lock, child_lock):
                    _assert_lock_held(self, lpath)

            # All locks remain persistent on disk and are unlocked after __exit__
            for lpath in (codex_lock, claude_lock, child_lock):
                _assert_lock_unlocked(self, lpath)
            self.assertEqual(
                archived.responses,
                {"codex": VALID_FIVE_SECTION_REVIEW, "claude": VALID_FIVE_SECTION_REVIEW},
            )

    def test_open_resume_run_pre_filesystem_validation_and_duplicate_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            other_work = root / "other_work"
            work.mkdir()
            other_work.mkdir()
            cache = root / "cache"
            other_cache = root / "other_cache"
            parent_id = "20260101-100000-111111"

            _write_run_record(
                cache,
                parent_id,
                {
                    "run_id": parent_id,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [
                        {"name": "codex", "status": "ok", "resumable": True, "session_id": "sid-1"},
                        {"name": "claude", "status": "error", "resumable": False, "session_id": "sid-fail"},
                    ],
                },
            )

            archive = review.ReviewArchive.open(work, cache)
            parent = archive.resolve_resume_parent(parent_id)
            before_runs = sorted(p.name for p in (cache / "runs").iterdir())

            # Non-ResumeParent, wrong archive, wrong cwd, bad reviewers arg, missing/non-resumable reviewer
            invalid_calls: list[tuple[str, Callable[[], Any], str]] = [
                ("non_parent", lambda: archive.open_resume_run(parent_id, ["codex"]), "ResumeParent"),  # type: ignore[arg-type]
                (
                    "wrong_archive",
                    lambda: review.ReviewArchive.open(work, other_cache).open_resume_run(parent, ["codex"]),
                    "belongs to archive",
                ),
                (
                    "wrong_cwd",
                    lambda: review.ReviewArchive.open(other_work, cache).open_resume_run(parent, ["codex"]),
                    "cwd mismatch",
                ),
                ("str_reviewers", lambda: archive.open_resume_run(parent, "codex"), "sequence"),
                ("empty_reviewers", lambda: archive.open_resume_run(parent, []), "At least one reviewer"),
                ("unknown_reviewer", lambda: archive.open_resume_run(parent, ["bogus"]), "Unknown reviewer"),
                ("missing_in_parent", lambda: archive.open_resume_run(parent, ["agy"]), "not part"),
                ("non_resumable", lambda: archive.open_resume_run(parent, ["claude"]), "not resumable"),
            ]
            for label, fn, needle in invalid_calls:
                with self.subTest(case=label):
                    with self.assertRaises(review.ReviewError) as ctx:
                        fn()
                    self.assertIn(needle, str(ctx.exception))
            self.assertFalse(other_cache.exists())
            self.assertEqual(sorted(p.name for p in (cache / "runs").iterdir()), before_runs)

            # Duplicate reviewers deduplicate without self-contention
            with archive.open_resume_run(parent, ["codex", "codex"]) as active_dup:
                self.assertEqual(dict(active_dup.resumed_sessions), {"codex": "sid-1"})

            # Deleted archive between resolve and open fails without recreating absent cache
            shutil.rmtree(cache)
            with self.assertRaises(review.ReviewError) as ctx_absent:
                archive.open_resume_run(parent, ["codex"])
            self.assertIn("no longer exists", str(ctx_absent.exception))
            self.assertFalse(cache.exists())

    def test_open_resume_run_one_shot_latest_pinning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            cache = root / "cache"
            run_1 = "20260101-100000-111111"
            run_2 = "20260102-120000-222222"

            for rid, sid in ((run_1, "sid-1"), (run_2, "sid-2")):
                _write_run_record(
                    cache,
                    rid,
                    {
                        "run_id": rid,
                        "created_at": "2026-01-01T10:00:00+00:00",
                        "cwd": str(work),
                        "host": "agy",
                        "mode": "plan",
                        "isolated": False,
                        "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": sid}],
                    },
                )
            os.symlink(os.path.join("runs", run_1), cache / "latest")

            archive = review.ReviewArchive.open(work, cache)
            pinned = archive.resolve_resume_parent("latest")
            self.assertEqual(pinned.run_id, run_1)

            # Repoint latest to run_2 after resolution -> open_resume_run still uses pinned run_1
            (cache / "latest").unlink()
            os.symlink(os.path.join("runs", run_2), cache / "latest")
            with archive.open_resume_run(pinned, ["codex"]) as active_a:
                self.assertEqual(active_a.parent_run_id, run_1)
                self.assertEqual(dict(active_a.resumed_sessions), {"codex": "sid-1"})

            # Delete latest completely -> open_resume_run still succeeds against pinned run_1
            (cache / "latest").unlink()
            with archive.open_resume_run(pinned, ["codex"]) as active_b:
                self.assertEqual(active_b.parent_run_id, run_1)
                self.assertEqual(dict(active_b.resumed_sessions), {"codex": "sid-1"})

    def test_open_resume_run_sorted_lock_order_partial_unwind_and_zero_fd_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            outside = root / "outside.lock"
            outside.write_text("OUTSIDE", encoding="utf-8")
            parent_id = "20260101-100000-111111"

            def _make_archive(sub: str) -> tuple[Path, Any, Any]:
                c = root / sub
                _write_run_record(
                    c,
                    parent_id,
                    {
                        "run_id": parent_id,
                        "created_at": "2026-01-01T10:00:00+00:00",
                        "cwd": str(work),
                        "host": "agy",
                        "mode": "plan",
                        "isolated": False,
                        "reviewers": [
                            {"name": "codex", "status": "ok", "resumable": True, "session_id": "sid-codex"},
                            {"name": "claude", "status": "ok", "resumable": True, "session_id": "sid-claude"},
                        ],
                    },
                )
                (c / "locks").mkdir()
                arch = review.ReviewArchive.open(work, c)
                return c, arch, arch.resolve_resume_parent(parent_id)

            # 1. Contention on first sorted lock (claude) never touches second sorted lock (codex)
            c1, arch1, p1 = _make_archive("case1")
            claude_lock_1 = c1 / "locks" / _adr0002_session_lock_name("claude", "sid-claude")
            codex_lock_1 = c1 / "locks" / _adr0002_session_lock_name("codex", "sid-codex")
            holder1 = _spawn_lock_holder(self, claude_lock_1, "EX", allow_create=True)
            try:
                fd_before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
                with self.assertRaises(review.ReviewError) as ctx1:
                    arch1.open_resume_run(p1, ["codex", "claude"])
                self.assertIn("locked", str(ctx1.exception).lower())
                if fd_before is not None:
                    self.assertEqual(len(os.listdir("/proc/self/fd")), fd_before)
                self.assertFalse(codex_lock_1.exists())
                self.assertEqual(sorted(p.name for p in (c1 / "runs").iterdir()), [parent_id])
            finally:
                _release_lock_holder(self, holder1)

            # 2. Contention on second sorted lock (codex) unwinds already-acquired first lock (claude)
            c2, arch2, p2 = _make_archive("case2")
            claude_lock_2 = c2 / "locks" / _adr0002_session_lock_name("claude", "sid-claude")
            codex_lock_2 = c2 / "locks" / _adr0002_session_lock_name("codex", "sid-codex")
            holder2 = _spawn_lock_holder(self, codex_lock_2, "EX", allow_create=True)
            try:
                fd_before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
                with self.assertRaises(review.ReviewError) as ctx2:
                    arch2.open_resume_run(p2, ["codex", "claude"])
                self.assertIn("locked", str(ctx2.exception).lower())
                if fd_before is not None:
                    self.assertEqual(len(os.listdir("/proc/self/fd")), fd_before)
                _assert_lock_unlocked(self, claude_lock_2)
                self.assertEqual(sorted(p.name for p in (c2 / "runs").iterdir()), [parent_id])
            finally:
                _release_lock_holder(self, holder2)

            # 3. Symlink or FIFO on second sorted lock (codex) unwinds first lock and leaks zero FDs
            for kind in ("symlink", "fifo"):
                with self.subTest(second_lock_kind=kind):
                    c3, arch3, p3 = _make_archive(f"case3_{kind}")
                    claude_lock_3 = c3 / "locks" / _adr0002_session_lock_name("claude", "sid-claude")
                    codex_lock_3 = c3 / "locks" / _adr0002_session_lock_name("codex", "sid-codex")
                    if kind == "symlink":
                        os.symlink(outside, codex_lock_3)
                    else:
                        os.mkfifo(codex_lock_3)

                    fd_before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
                    with self.assertRaises(review.ReviewError) as ctx3:
                        arch3.open_resume_run(p3, ["codex", "claude"])
                    expected_needle = "symlink" if kind == "symlink" else "regular file"
                    self.assertIn(expected_needle, str(ctx3.exception).lower())
                    if fd_before is not None:
                        self.assertEqual(len(os.listdir("/proc/self/fd")), fd_before)
                    _assert_lock_unlocked(self, claude_lock_3)
                    self.assertEqual(sorted(p.name for p in (c3 / "runs").iterdir()), [parent_id])

            # 4. Run ID collision exhaustion after acquiring session locks unwinds all session locks cleanly
            c4, arch4, p4 = _make_archive("case4_exhaust")
            claude_lock_4 = c4 / "locks" / _adr0002_session_lock_name("claude", "sid-claude")
            codex_lock_4 = c4 / "locks" / _adr0002_session_lock_name("codex", "sid-codex")
            fd_before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
            with mock.patch.object(review, "_new_run_id", side_effect=itertools.repeat(parent_id)):
                with self.assertRaises(review.ReviewError) as ctx4:
                    arch4.open_resume_run(p4, ["codex", "claude"])
            self.assertIn("allocate unique run_id", str(ctx4.exception))
            if fd_before is not None:
                self.assertEqual(len(os.listdir("/proc/self/fd")), fd_before)
            _assert_lock_unlocked(self, claude_lock_4)
            _assert_lock_unlocked(self, codex_lock_4)
            self.assertEqual(sorted(p.name for p in (c4 / "runs").iterdir()), [parent_id])


class ResumeDriftAndConcurrencyTests(unittest.TestCase):
    def test_parent_metadata_and_identity_drift_between_lookup_and_lock_acquisition(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()
            outside_file = root / "outside.json"
            outside_file.write_text("{}", encoding="utf-8")
            parent_id = "20260101-100000-111111"

            def _base_meta(**overrides: Any) -> dict[str, Any]:
                data: dict[str, Any] = {
                    "run_id": parent_id,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [
                        {
                            "name": "codex",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-codex",
                            "profile": "deepseek",
                        },
                        {
                            "name": "claude",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-claude",
                            "profile": None,
                        },
                    ],
                }
                data.update(overrides)
                return data

            def _write_meta(run_dir: Path, payload: Any) -> None:
                text = payload if isinstance(payload, str) else json.dumps(payload)
                (run_dir / "meta.json").write_text(text, encoding="utf-8")

            def _drift_recreate_inode(run_dir: Path) -> None:
                meta_text = (run_dir / "meta.json").read_text(encoding="utf-8")
                replacement = run_dir.parent / ".swap-inode-tmp"
                replacement.mkdir()
                (replacement / "meta.json").write_text(meta_text, encoding="utf-8")
                shutil.rmtree(run_dir)
                replacement.rename(run_dir)

            def _drift_dir_symlink(run_dir: Path) -> None:
                shutil.rmtree(run_dir)
                os.symlink(outside_dir, run_dir)

            def _drift_meta_symlink(run_dir: Path) -> None:
                (run_dir / "meta.json").unlink()
                os.symlink(outside_file, run_dir / "meta.json")

            drift_cases: list[tuple[str, Callable[[Path], None], str, bool]] = [
                ("dir_removed", lambda d: shutil.rmtree(d), "no longer exists", False),
                ("dir_replaced_inode", _drift_recreate_inode, "directory identity changed", True),
                ("dir_symlink", _drift_dir_symlink, "symlink", True),
                ("meta_deleted", lambda d: (d / "meta.json").unlink(), "Missing meta.json", True),
                ("meta_symlink", _drift_meta_symlink, "symlink", True),
                ("meta_corrupt_json", lambda d: _write_meta(d, "{broken"), "parse meta.json", True),
                ("meta_run_id_drift", lambda d: _write_meta(d, _base_meta(run_id="20260101-100000-222222")), "Inconsistent run_id", True),
                ("meta_cwd_drift", lambda d: _write_meta(d, _base_meta(cwd=str(root / "other"))), "cwd changed", True),
                ("meta_mode_drift", lambda d: _write_meta(d, _base_meta(mode="code")), "mode changed", True),
                ("meta_isolated_drift", lambda d: _write_meta(d, _base_meta(isolated=True)), "isolated changed", True),
                (
                    "reviewer_removed",
                    lambda d: _write_meta(
                        d,
                        _base_meta(
                            reviewers=[{"name": "claude", "status": "ok", "resumable": True, "session_id": "sid-claude"}]
                        ),
                    ),
                    "removed",
                    True,
                ),
                (
                    "resumable_flipped_false",
                    lambda d: _write_meta(
                        d,
                        _base_meta(
                            reviewers=[
                                {"name": "codex", "resumable": False, "session_id": "sid-codex", "profile": "deepseek"},
                                {"name": "claude", "resumable": True, "session_id": "sid-claude"},
                            ]
                        ),
                    ),
                    "session binding drifted",
                    True,
                ),
                (
                    "session_id_changed",
                    lambda d: _write_meta(
                        d,
                        _base_meta(
                            reviewers=[
                                {"name": "codex", "resumable": True, "session_id": "sid-other", "profile": "deepseek"},
                                {"name": "claude", "resumable": True, "session_id": "sid-claude"},
                            ]
                        ),
                    ),
                    "session binding drifted",
                    True,
                ),
                (
                    "session_id_cleared",
                    lambda d: _write_meta(
                        d,
                        _base_meta(
                            reviewers=[
                                {"name": "codex", "resumable": True, "session_id": None, "profile": "deepseek"},
                                {"name": "claude", "resumable": True, "session_id": "sid-claude"},
                            ]
                        ),
                    ),
                    "session binding drifted",
                    True,
                ),
                (
                    "profile_changed",
                    lambda d: _write_meta(
                        d,
                        _base_meta(
                            reviewers=[
                                {"name": "codex", "resumable": True, "session_id": "sid-codex", "profile": "other"},
                                {"name": "claude", "resumable": True, "session_id": "sid-claude"},
                            ]
                        ),
                    ),
                    "profile drifted",
                    True,
                ),
            ]

            for label, mutate_fn, needle, expect_parent_present in drift_cases:
                with self.subTest(drift=label):
                    cache = root / f"cache_{label}"
                    parent_dir = _write_run_record(cache, parent_id, _base_meta())
                    archive = review.ReviewArchive.open(work, cache)
                    parent = archive.resolve_resume_parent(parent_id)
                    mutate_fn(parent_dir)

                    fd_before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
                    with self.assertRaises(review.ReviewError) as ctx:
                        archive.open_resume_run(parent, ["codex", "claude"])
                    self.assertIn(needle, str(ctx.exception))
                    if fd_before is not None:
                        self.assertEqual(len(os.listdir("/proc/self/fd")), fd_before)

                    expected_runs = [parent_id] if expect_parent_present else []
                    self.assertEqual(sorted(p.name for p in (cache / "runs").iterdir()), expected_runs)
                    _assert_lock_unlocked(self, cache / "locks" / _adr0002_session_lock_name("codex", "sid-codex"))
                    _assert_lock_unlocked(self, cache / "locks" / _adr0002_session_lock_name("claude", "sid-claude"))

    def test_cross_process_active_resumed_run_protects_expired_parent_and_child_from_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            cache = root / "cache"
            parent_id = "20260101-100000-111111"
            _write_run_record(
                cache,
                parent_id,
                {
                    "run_id": parent_id,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "parent_run_id": None,
                    "reviewers": [
                        {
                            "name": "codex",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-parent",
                            "response_file": "response-codex.md",
                        }
                    ],
                },
                responses={"response-codex.md": VALID_FIVE_SECTION_REVIEW},
                mtime=1700000000.0,
            )

            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    f"""
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("cross_ai_review", {str(REVIEW_PY)!r})
mod = importlib.util.module_from_spec(spec)
sys.modules["cross_ai_review"] = mod
spec.loader.exec_module(mod)
archive = mod.ReviewArchive.open({str(work)!r}, {str(cache)!r})
parent = archive.resolve_resume_parent({parent_id!r})
with archive.open_resume_run(parent, ["codex"]) as active:
    active.write_text("response-codex.md", {VALID_FIVE_SECTION_REVIEW!r})
    os.utime(active.run_dir, (1700000000.0, 1700000000.0))
    print(f"IN_FLIGHT:{{active.run_id}}", flush=True)
    sys.stdin.readline()
    active.commit(
        {{
            "run_id": active.run_id,
            "created_at": "2026-01-01T10:05:00+00:00",
            "cwd": {str(work)!r},
            "host": "agy",
            "mode": "plan",
            "isolated": False,
            "parent_run_id": parent.run_id,
            "reviewers": [
                {{
                    "name": "codex",
                    "status": "ok",
                    "resumable": False,
                    "session_id": "sid-parent",
                    "response_file": "response-codex.md",
                }}
            ],
        }},
        update_latest=False,
    )
    os.utime(active.run_dir, (1700000000.0, 1700000000.0))
    print(f"COMMITTED:{{active.run_id}}", flush=True)
    sys.stdin.readline()
""",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert child.stdout is not None and child.stdin is not None
                line1 = child.stdout.readline().strip()
                if not line1.startswith("IN_FLIGHT:"):
                    _fail_on_child_error(self, child, f"Child failed to enter open_resume_run (got {line1!r})")
                child_id = line1.split(":", 1)[1]

                # In-flight resumed run protects BOTH expired non-latest parent and expired child
                res1 = _run_cli_prune_json(self, work, cache, keep_days=0)
                self.assertEqual(res1["deleted"], [])
                self.assertEqual(sorted(res1["skipped_locked"]), sorted([parent_id, child_id]))

                child.stdin.write("COMMIT\n")
                child.stdin.flush()
                line2 = child.stdout.readline().strip()
                if line2 != f"COMMITTED:{child_id}":
                    _fail_on_child_error(self, child, f"Child failed at commit (got {line2!r})")

                # Post-commit while still inside ActiveRun context protects BOTH parent and child
                res2 = _run_cli_prune_json(self, work, cache, keep_days=0)
                self.assertEqual(res2["deleted"], [])
                self.assertEqual(sorted(res2["skipped_locked"]), sorted([parent_id, child_id]))

                child.stdin.write("EXIT\n")
                child.stdin.flush()
                child.stdin.close()
                rc = child.wait(timeout=5)
                stderr_child = child.stderr.read() if child.stderr is not None else ""
                self.assertEqual(rc, 0, stderr_child)
            finally:
                _cleanup_child_process(child)

            # Once ActiveRun exits, prune deletes both expired runs while locks remain persistent
            res3 = _run_cli_prune_json(self, work, cache, keep_days=0)
            self.assertEqual(sorted(res3["deleted"]), sorted([parent_id, child_id]))
            self.assertFalse((cache / "runs" / parent_id).exists())
            self.assertFalse((cache / "runs" / child_id).exists())
            _assert_lock_unlocked(self, cache / "locks" / _adr0002_session_lock_name("codex", "sid-parent"))
            _assert_lock_unlocked(self, cache / "locks" / f"run-{child_id}.lock")

    def test_cross_process_concurrent_open_resume_run_contention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            cache = root / "cache"
            parent_id = "20260101-100000-111111"
            _write_run_record(
                cache,
                parent_id,
                {
                    "run_id": parent_id,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": "sid-shared"}],
                },
            )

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
archive = mod.ReviewArchive.open({str(work)!r}, {str(cache)!r})
parent = archive.resolve_resume_parent({parent_id!r})
with archive.open_resume_run(parent, ["codex"]) as active:
    print(f"HELD:{{active.run_id}}", flush=True)
    sys.stdin.readline()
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
                if not ready.startswith("HELD:"):
                    _fail_on_child_error(self, child, f"Child failed to acquire resume lock (got {ready!r})")
                held_child_id = ready.split(":", 1)[1]

                archive = review.ReviewArchive.open(work, cache)
                # resolve_resume_parent still works under shared .lock while session lock is held
                parent = archive.resolve_resume_parent(parent_id)
                with self.assertRaises(review.ReviewError) as ctx:
                    archive.open_resume_run(parent, ["codex"])
                self.assertIn("locked", str(ctx.exception).lower())
                self.assertEqual(sorted(p.name for p in (cache / "runs").iterdir()), sorted([parent_id, held_child_id]))

                child.stdin.write("RELEASE\n")
                child.stdin.flush()
                child.stdin.close()
                rc = child.wait(timeout=5)
                stderr_child = child.stderr.read() if child.stderr is not None else ""
                self.assertEqual(rc, 0, stderr_child)
            finally:
                _cleanup_child_process(child)

            with archive.open_resume_run(parent, ["codex"]) as active2:
                self.assertEqual(active2.parent_run_id, parent_id)

    def test_cross_process_prune_deletes_parent_between_resolve_and_open_resume_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            cache = root / "cache"
            parent_id = "20260101-100000-111111"
            _write_run_record(
                cache,
                parent_id,
                {
                    "run_id": parent_id,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": "sid-pruned"}],
                },
                mtime=1700000000.0,
            )

            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    f"""
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("cross_ai_review", {str(REVIEW_PY)!r})
mod = importlib.util.module_from_spec(spec)
sys.modules["cross_ai_review"] = mod
spec.loader.exec_module(mod)
archive = mod.ReviewArchive.open({str(work)!r}, {str(cache)!r})
parent = archive.resolve_resume_parent({parent_id!r})
print("RESOLVED", flush=True)
sys.stdin.readline()
try:
    with archive.open_resume_run(parent, ["codex"]):
        print("UNEXPECTED_SUCCESS", flush=True)
except mod.ReviewError as exc:
    print(json.dumps({{"error": str(exc), "runs": sorted(os.listdir({str(cache / 'runs')!r}))}}), flush=True)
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
                if ready != "RESOLVED":
                    _fail_on_child_error(self, child, f"Child failed to resolve parent (got {ready!r})")

                prune_res = _run_cli_prune_json(self, work, cache, keep_days=0)
                self.assertEqual(prune_res["deleted"], [parent_id])

                child.stdin.write("PROCEED\n")
                child.stdin.flush()
                child.stdin.close()
                outcome_line = child.stdout.readline().strip()
                rc = child.wait(timeout=5)
                stderr_child = child.stderr.read() if child.stderr is not None else ""
                self.assertEqual(rc, 0, stderr_child)
            finally:
                _cleanup_child_process(child)

            outcome = json.loads(outcome_line)
            self.assertIn("no longer exists", outcome["error"])
            self.assertEqual(outcome["runs"], [])
            _assert_lock_unlocked(self, cache / "locks" / _adr0002_session_lock_name("codex", "sid-pruned"))


class CliResumeIntegrationTests(unittest.TestCase):
    def test_legacy_archive_and_lock_helpers_are_retired(self) -> None:
        self.assertFalse(hasattr(review, "SessionLock"))
        self.assertFalse(hasattr(review, "resolve_run_ref"))
        self.assertFalse(hasattr(review, "load_run_meta"))
        self.assertFalse(hasattr(review.ReviewArchive, "_ensure_writable_layout"))

    def test_cli_resume_latest_resolves_once_and_ignores_parent_response_bodies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            work = root / "work"
            work.mkdir()
            cache = root / "cache"
            outside = root / "outside.md"
            outside.write_text("SECRET", encoding="utf-8")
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
    f.write(json.dumps({{"argv": sys.argv}}) + "\\n")
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": sys.argv[sys.argv.index("resume") + 1]}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )

            run_1 = "20260101-100000-111111"
            run_2 = "20260102-120000-222222"
            dir_1 = _write_run_record(
                cache,
                run_1,
                {
                    "run_id": run_1,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [
                        {
                            "name": "codex",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-pinned-r1",
                            "response_file": "response-codex.md",
                        }
                    ],
                },
            )
            os.symlink(outside, dir_1 / "response-codex.md")
            dir_2 = _write_run_record(
                cache,
                run_2,
                {
                    "run_id": run_2,
                    "created_at": "2026-01-02T12:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [
                        {
                            "name": "codex",
                            "status": "ok",
                            "resumable": True,
                            "session_id": "sid-retargeted-r2",
                            "response_file": "response-codex.md",
                        }
                    ],
                },
            )
            os.mkfifo(dir_2 / "response-codex.md")
            os.symlink(os.path.join("runs", run_1), cache / "latest")

            class _HookedStdin(io.StringIO):
                def __init__(self, text: str, hook: Callable[[], None]) -> None:
                    super().__init__(text)
                    self._hook = hook

                def read(self, size: int | None = -1) -> str:
                    self._hook()
                    return super().read(size)

            def _retarget_latest() -> None:
                (cache / "latest").unlink()
                os.symlink(os.path.join("runs", run_2), cache / "latest")

            out_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", _HookedStdin("Followup", _retarget_latest)):
                    with mock.patch("sys.stdout", out_buf):
                        rc = review.main(
                            [
                                "--host",
                                "agy",
                                "--cwd",
                                str(work),
                                "--cache-dir",
                                str(cache),
                                "--resume",
                                "latest",
                                "--json",
                            ]
                        )
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertEqual(payload["parent_run_id"], run_1)
            invoked_argv = json.loads(cmd_log.read_text(encoding="utf-8").splitlines()[-1])["argv"]
            self.assertIn("sid-pinned-r1", invoked_argv)
            self.assertNotIn("sid-retargeted-r2", invoked_argv)

            # Also verify FIFO parent response body succeeds directly
            out_buf2 = io.StringIO()
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", io.StringIO("Followup on FIFO parent")):
                    with mock.patch("sys.stdout", out_buf2):
                        rc2 = review.main(
                            [
                                "--host",
                                "agy",
                                "--cwd",
                                str(work),
                                "--cache-dir",
                                str(cache),
                                "--resume",
                                run_2,
                                "--json",
                            ]
                        )
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(out_buf2.getvalue())["parent_run_id"], run_2)

    def test_cli_resume_fails_cleanly_on_concurrent_prune_drift_and_duplicate_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            work = root / "work"
            work.mkdir()

            _create_mock_bin(
                bin_dir,
                "codex",
                """
import sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0"); sys.exit(0)
sys.exit(0)
""",
            )

            class _HookedStdin(io.StringIO):
                def __init__(self, text: str, hook: Callable[[], None]) -> None:
                    super().__init__(text)
                    self._hook = hook

                def read(self, size: int | None = -1) -> str:
                    self._hook()
                    return super().read(size)

            # 1. Concurrent prune removes parent between lookup and lock acquisition
            cache_prune = root / "cache_prune"
            run_p = "20260101-100000-111111"
            _write_run_record(
                cache_prune,
                run_p,
                {
                    "run_id": run_p,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": "sid-1"}],
                },
                mtime=1700000000.0,
            )

            def _prune_parent() -> None:
                res = review.ReviewArchive.open(work, cache_prune).prune(keep_days=0)
                self.assertEqual(res["deleted"], [run_p])

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", _HookedStdin("Followup", _prune_parent)):
                    with self.assertRaises(review.ReviewError) as ctx_p:
                        review.main(["--host", "agy", "--cwd", str(work), "--cache-dir", str(cache_prune), "--resume", run_p])
            self.assertIn("no longer exists", str(ctx_p.exception))
            self.assertEqual(list((cache_prune / "runs").iterdir()), [])

            # 2. Metadata drift between lookup and lock acquisition
            cache_drift = root / "cache_drift"
            run_d = "20260101-100000-222222"
            dir_d = _write_run_record(
                cache_drift,
                run_d,
                {
                    "run_id": run_d,
                    "created_at": "2026-01-01T10:00:00+00:00",
                    "cwd": str(work),
                    "host": "agy",
                    "mode": "plan",
                    "isolated": False,
                    "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": "sid-orig"}],
                },
            )

            def _drift_meta() -> None:
                (dir_d / "meta.json").write_text(
                    json.dumps(
                        {
                            "run_id": run_d,
                            "created_at": "2026-01-01T10:00:00+00:00",
                            "cwd": str(work),
                            "host": "agy",
                            "mode": "plan",
                            "isolated": False,
                            "reviewers": [{"name": "codex", "status": "ok", "resumable": True, "session_id": "sid-drifted"}],
                        }
                    ),
                    encoding="utf-8",
                )

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", _HookedStdin("Followup", _drift_meta)):
                    with self.assertRaises(review.ReviewError) as ctx_d:
                        review.main(["--host", "agy", "--cwd", str(work), "--cache-dir", str(cache_drift), "--resume", run_d])
            self.assertIn("drifted", str(ctx_d.exception))
            self.assertEqual([p.name for p in (cache_drift / "runs").iterdir()], [run_d])

            # 3. Duplicate reviewer names rejected cleanly
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
                with mock.patch("sys.stdin", io.StringIO("Followup")):
                    with self.assertRaises(review.ReviewError) as ctx_dup:
                        review.main(
                            [
                                "--host",
                                "agy",
                                "--reviewer",
                                "codex,codex",
                                "--cwd",
                                str(work),
                                "--cache-dir",
                                str(cache_drift),
                                "--resume",
                                run_d,
                            ]
                        )
            self.assertIn("Duplicate reviewer", str(ctx_dup.exception))


if __name__ == "__main__":
    unittest.main()
