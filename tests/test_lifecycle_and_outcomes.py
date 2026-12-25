#!/usr/bin/env python3
"""Offline seam tests for lock-free signal cancellation, per-invocation lifecycle, and unified outcome pipeline."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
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


def _create_mock_bin(directory: Path, name: str, script_body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/usr/bin/env python3\n{script_body}\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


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


def _wait_fifo_line(
    fifo_fd: int,
    *,
    timeout: float = 5.0,
    proc: subprocess.Popen[Any] | None = None,
) -> str:
    """Wait for a non-empty line from an O_RDWR | O_NONBLOCK FIFO without deadlocking."""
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
        if proc is not None and proc.poll() is not None and not buf:
            raise AssertionError(f"Child process exited prematurely with code {proc.returncode} before FIFO readiness")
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


def _kill_pid_quiet(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _kill_pids_quiet(pids: Iterable[int]) -> None:
    for pid in pids:
        _kill_pid_quiet(pid)


@contextmanager
def _open_fifo_rw(path: Path) -> Iterator[int]:
    """Open a FIFO read-write non-blocking and guarantee closing it on exit."""
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        yield fd
    finally:
        os.close(fd)


class PerInvocationLifecycleTests(unittest.TestCase):
    def test_module_has_no_global_cancellation_or_pgid_state(self) -> None:
        for legacy_attr in ("_INTERRUPTED", "_ACTIVE_PGIDS", "_ACTIVE_PGIDS_LOCK", "_signal_handler"):
            self.assertFalse(
                hasattr(review, legacy_attr),
                f"Legacy global cancellation state {legacy_attr!r} must be removed from review module",
            )

    def test_signal_handler_is_lock_free_handles_repeated_signals_and_allows_same_process_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            proposal_file = root / "proposal.md"
            proposal_file.write_text("Plan for repeated signal test.\n", encoding="utf-8")

            started_fifo = root / "started.fifo"
            term_fifo = root / "term.fifo"
            release_fifo = root / "release.fifo"
            for fifo_path in (started_fifo, term_fifo, release_fifo):
                os.mkfifo(fifo_path)

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import os, signal, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
got_term = False
def _on_term(signum, frame):
    global got_term
    got_term = True
    fd = os.open({str(term_fifo)!r}, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, b"TERM\\n")
    finally:
        os.close(fd)
signal.signal(signal.SIGTERM, _on_term)
with open({str(started_fifo)!r}, "w", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
    fh.flush()
deadline = time.monotonic() + 10.0
while not got_term and time.monotonic() < deadline:
    time.sleep(0.02)
if got_term:
    with open({str(release_fifo)!r}, "r", encoding="utf-8") as rfh:
        rfh.read(2)
sys.exit(143)
""",
            )

            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            observed_sigint: Any = None
            observed_sigterm: Any = None
            thread_errors: list[BaseException] = []
            child_pid_holder: list[int] = []
            stdout_buf = io.StringIO()

            with ExitStack() as stack:
                started_fd = stack.enter_context(_open_fifo_rw(started_fifo))
                term_fd = stack.enter_context(_open_fifo_rw(term_fifo))
                release_fd = stack.enter_context(_open_fifo_rw(release_fifo))
                stack.callback(_kill_pids_quiet, child_pid_holder)

                def _signal_driver() -> None:
                    nonlocal observed_sigint, observed_sigterm
                    try:
                        pid_line = _wait_fifo_line(started_fd, timeout=5.0)
                        child_pid_holder.append(int(pid_line))
                        observed_sigint = signal.getsignal(signal.SIGINT)
                        observed_sigterm = signal.getsignal(signal.SIGTERM)
                        os.kill(os.getpid(), signal.SIGINT)
                        term_line = _wait_fifo_line(term_fd, timeout=5.0)
                        self.assertEqual(term_line, "TERM")
                        # Deliver repeated signals while main() is still inside install_signal_handlers()
                        os.kill(os.getpid(), signal.SIGINT)
                        os.kill(os.getpid(), signal.SIGTERM)
                        os.write(release_fd, b"GO\n")
                    except BaseException as exc:  # pragma: no cover - surfaced in assertion below
                        thread_errors.append(exc)
                        try:
                            os.write(release_fd, b"GO\n")
                        except OSError:
                            pass

                driver = threading.Thread(target=_signal_driver, daemon=True)
                driver.start()
                stack.callback(driver.join, 5.0)
                env = _clean_host_env(bin_dir, home_dir=root)
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("sys.stdout", stdout_buf),
                ):
                    rc_first = review.main(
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
                            str(proposal_file),
                            "--json",
                        ]
                    )

            self.assertEqual(thread_errors, [])
            self.assertEqual(rc_first, 1)
            self.assertIs(signal.getsignal(signal.SIGINT), prev_sigint)
            self.assertIs(signal.getsignal(signal.SIGTERM), prev_sigterm)
            self.assertIsNotNone(observed_sigint)
            self.assertEqual(observed_sigint, observed_sigterm)
            self.assertNotIn(observed_sigint, (signal.SIG_DFL, signal.SIG_IGN, signal.default_int_handler))

            # AST check proves POSIX signal handler never calls Event.set(), acquires locks, sleeps, or runs killpg
            handler_src = textwrap.dedent(inspect.getsource(observed_sigint))
            handler_ast = ast.parse(handler_src)
            calls = [node for node in ast.walk(handler_ast) if isinstance(node, ast.Call)]
            with_blocks = [node for node in ast.walk(handler_ast) if isinstance(node, (ast.With, ast.AsyncWith))]
            self.assertEqual(calls, [], f"Signal handler must be lock-free with zero calls, found: {handler_src}")
            self.assertEqual(with_blocks, [], f"Signal handler must not acquire locks via with-blocks: {handler_src}")

            first_report = json.loads(stdout_buf.getvalue())
            self.assertEqual(first_report["reviewers"][0]["status"], "error")
            self.assertFalse(first_report["reviewers"][0]["resumable"])
            self.assertIn("Interrupted by parent signal (SIGINT)", first_report["reviewers"][0]["error"])

            # Replace fake CLI with normal healthy responder and reuse the SAME process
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
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "reuse-sid-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            env = _clean_host_env(bin_dir, home_dir=root)
            reused_res = review.run_review(
                review.ReviewRequest(
                    proposal="Same-process reuse via run_review after SIGINT.",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex",
                    host="agy",
                ),
                env=env,
            )
            self.assertEqual(reused_res.exit_code, 0)
            self.assertEqual(reused_res.outcomes[0].status, "ok")
            self.assertTrue(reused_res.outcomes[0].resumable)
            self.assertIsNone(reused_res.outcomes[0].error)

            stdout_second = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stdout", stdout_second),
            ):
                rc_second = review.main(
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
                        str(proposal_file),
                        "--json",
                    ]
                )
            self.assertEqual(rc_second, 0)
            second_report = json.loads(stdout_second.getvalue())
            self.assertEqual(second_report["reviewers"][0]["status"], "ok")
            self.assertTrue(second_report["reviewers"][0]["resumable"])

    def test_cancel_event_and_concurrent_invocations_do_not_poison_same_process(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"

            started_fifo = root / "started.fifo"
            started_b_fifo = root / "started_b.fifo"
            release_b_fifo = root / "release_b.fifo"
            for fifo_path in (started_fifo, started_b_fifo, release_b_fifo):
                os.mkfifo(fifo_path)

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, os, subprocess, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
if not os.path.exists({str(root / "codex_healthy.flag")!r}):
    gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open({str(started_fifo)!r}, "w", encoding="utf-8") as fh:
        fh.write(f"{{os.getpid()}},{{gc.pid}}\\n")
        fh.flush()
    time.sleep(60)
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-ok-sid"}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            _create_mock_bin(
                bin_dir,
                "claude",
                f"""
import json, os, sys
if "--version" in sys.argv:
    print("2.1.335")
    sys.exit(0)
_ = sys.stdin.read()
with open({str(started_b_fifo)!r}, "w", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
    fh.flush()
with open({str(release_b_fifo)!r}, "r", encoding="utf-8") as rfh:
    rfh.read(2)
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False,
    "session_id": "claude-concurrent-ok", "result": {VALID_FIVE_SECTION_REVIEW!r}
}}))
""",
            )

            env = _clean_host_env(bin_dir, home_dir=root)

            # 1. Cancel invocation 1 mid-flight, then immediately succeed in invocation 2
            cancel_ev = threading.Event()
            pids: list[int] = []
            thread_errors: list[BaseException] = []

            with ExitStack() as stack:
                started_fd = stack.enter_context(_open_fifo_rw(started_fifo))
                stack.callback(_kill_pids_quiet, pids)

                def _canceller() -> None:
                    try:
                        line = _wait_fifo_line(started_fd, timeout=5.0)
                        for p in line.split(","):
                            pids.append(int(p))
                    except BaseException as exc:
                        thread_errors.append(exc)
                    finally:
                        cancel_ev.set()

                t_cancel = threading.Thread(target=_canceller, daemon=True)
                t_cancel.start()
                stack.callback(t_cancel.join, 5.0)
                res1 = review.run_review(
                    review.ReviewRequest(
                        proposal="Invocation 1 cancelled",
                        cwd=cwd,
                        cache_dir=cache,
                        reviewer="codex",
                        host="agy",
                        timeout=30,
                    ),
                    env=env,
                    cancel_event=cancel_ev,
                )

            self.assertEqual(thread_errors, [])

            self.assertEqual(res1.exit_code, 1)
            self.assertFalse(res1.outcomes[0].resumable)
            self.assertIn("Cancelled by caller", res1.outcomes[0].error or "")
            self.assertEqual(len(pids), 2)
            for pid in pids:
                _assert_pid_dead(pid)

            (root / "codex_healthy.flag").write_text("ok\n", encoding="utf-8")
            res2 = review.run_review(
                review.ReviewRequest(
                    proposal="Invocation 2 succeeds",
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex",
                    host="agy",
                ),
                env=env,
            )
            self.assertEqual(res2.exit_code, 0)
            self.assertEqual(res2.outcomes[0].status, "ok")

            # 2. Two concurrent run_review invocations with separate cancel_events
            (root / "codex_healthy.flag").unlink()
            cancel_a = threading.Event()
            cancel_b = threading.Event()
            results: dict[str, Any] = {}
            errors: list[BaseException] = []
            pids_a: list[int] = []

            with ExitStack() as stack:
                started_fd_a = stack.enter_context(_open_fifo_rw(started_fifo))
                started_fd_b = stack.enter_context(_open_fifo_rw(started_b_fifo))
                release_fd_b = stack.enter_context(_open_fifo_rw(release_b_fifo))
                stack.callback(_kill_pids_quiet, pids_a)

                def _release_b() -> None:
                    try:
                        os.write(release_fd_b, b"GO\n")
                    except OSError:
                        pass

                def _run_a() -> None:
                    try:
                        results["a"] = review.run_review(
                            review.ReviewRequest(
                                proposal="Concurrent A",
                                cwd=cwd,
                                cache_dir=cache,
                                reviewer="codex",
                                host="agy",
                                timeout=30,
                            ),
                            env=env,
                            cancel_event=cancel_a,
                        )
                    except BaseException as exc:
                        errors.append(exc)

                def _run_b() -> None:
                    try:
                        results["b"] = review.run_review(
                            review.ReviewRequest(
                                proposal="Concurrent B",
                                cwd=cwd,
                                cache_dir=cache,
                                reviewer="claude",
                                host="agy",
                                timeout=30,
                            ),
                            env=env,
                            cancel_event=cancel_b,
                        )
                    except BaseException as exc:
                        errors.append(exc)

                th_a = threading.Thread(target=_run_a, daemon=True)
                th_b = threading.Thread(target=_run_b, daemon=True)
                th_a.start()
                th_b.start()
                stack.callback(th_b.join, 10.0)
                stack.callback(th_a.join, 10.0)
                stack.callback(_release_b)

                line_a = _wait_fifo_line(started_fd_a, timeout=5.0)
                pids_a = [int(p) for p in line_a.split(",")]
                _ = _wait_fifo_line(started_fd_b, timeout=5.0)
                cancel_a.set()
                th_a.join(timeout=10.0)
                self.assertFalse(th_a.is_alive())
                os.write(release_fd_b, b"GO\n")
                th_b.join(timeout=10.0)
                self.assertFalse(th_b.is_alive())

            self.assertEqual(errors, [])
            self.assertEqual(results["a"].exit_code, 1)
            self.assertIn("Cancelled by caller", results["a"].outcomes[0].error or "")
            self.assertFalse(results["a"].outcomes[0].resumable)
            for p in pids_a:
                _assert_pid_dead(p)
            self.assertEqual(results["b"].exit_code, 0)
            self.assertEqual(results["b"].outcomes[0].status, "ok")
            self.assertTrue(results["b"].outcomes[0].resumable)

    def test_subprocess_sigint_and_sigterm_clean_up_child_and_grandchild_process_groups(self) -> None:
        for sig, sig_name in ((signal.SIGINT, "SIGINT"), (signal.SIGTERM, "SIGTERM")):
            with self.subTest(signal=sig_name), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                bin_dir = root / "bin"
                bin_dir.mkdir()
                cwd = root / "work"
                cwd.mkdir()
                cache = root / "cache"
                proposal_file = root / "proposal.md"
                proposal_file.write_text(f"Plan for {sig_name} cleanup.\n", encoding="utf-8")
                started_fifo = root / "started.fifo"
                os.mkfifo(started_fifo)

                _create_mock_bin(
                    bin_dir,
                    "codex",
                    f"""
import json, os, subprocess, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(started_fifo)!r}, "w", encoding="utf-8") as fh:
    fh.write(json.dumps({{"child_pid": os.getpid(), "grandchild_pid": gc.pid}}) + "\\n")
    fh.flush()
time.sleep(60)
""",
                )

                env = _clean_host_env(bin_dir, home_dir=root)
                child_pid: int | None = None
                grandchild_pid: int | None = None
                subproc_pids: list[int] = []
                stdout_text = ""
                stderr_text = ""

                with ExitStack() as stack:
                    started_fd = stack.enter_context(_open_fifo_rw(started_fifo))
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
                            "--input-file",
                            str(proposal_file),
                            "--json",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                    )

                    def _cleanup_subproc(
                        p_obj: subprocess.Popen[Any] = proc,
                        pids: list[int] = subproc_pids,
                    ) -> None:
                        if p_obj.poll() is None:
                            p_obj.kill()
                            p_obj.wait(timeout=5)
                        _kill_pids_quiet(pids)

                    stack.callback(_cleanup_subproc)
                    ready_raw = _wait_fifo_line(started_fd, timeout=5.0, proc=proc)
                    ready_data = json.loads(ready_raw)
                    child_pid = int(ready_data["child_pid"])
                    grandchild_pid = int(ready_data["grandchild_pid"])
                    subproc_pids.extend([child_pid, grandchild_pid])

                    proc.send_signal(sig)
                    stdout_bytes, stderr_bytes = proc.communicate(timeout=10)
                    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
                    stderr_text = stderr_bytes.decode("utf-8", errors="replace")

                self.assertEqual(proc.returncode, 1, f"{sig_name} stderr: {stderr_text}")
                assert child_pid is not None and grandchild_pid is not None
                _assert_pid_dead(child_pid)
                _assert_pid_dead(grandchild_pid)

                report = json.loads(stdout_text)
                rev = report["reviewers"][0]
                self.assertEqual(rev["status"], "error")
                self.assertFalse(rev["execution_ok"])
                self.assertFalse(rev["resumable"])
                self.assertEqual(rev["exit_code"], -int(sig))
                self.assertIn(f"Interrupted by parent signal ({sig_name})", rev["error"])

    def test_sigterm_ignoring_child_and_grandchild_escalate_to_sigkill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            started_fifo = root / "started.fifo"
            gc_ready_fifo = root / "gc_ready.fifo"
            os.mkfifo(started_fifo)
            os.mkfifo(gc_ready_fifo)

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import json, os, signal, subprocess, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
gc_code = (
    "import signal, sys, time; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "fh = open(sys.argv[1], 'w'); fh.write('OK\\\\n'); fh.close(); "
    "time.sleep(60)"
)
gc = subprocess.Popen([sys.executable, "-c", gc_code, {str(gc_ready_fifo)!r}])
with open({str(gc_ready_fifo)!r}, "r", encoding="utf-8") as gfh:
    _ = gfh.read()
with open({str(started_fifo)!r}, "w", encoding="utf-8") as fh:
    fh.write(json.dumps({{"child_pid": os.getpid(), "grandchild_pid": gc.pid}}) + "\\n")
    fh.flush()
time.sleep(60)
""",
            )

            cancel_ev = threading.Event()
            pids: dict[str, int] = {}
            thread_errors: list[BaseException] = []

            with ExitStack() as stack:
                started_fd = stack.enter_context(_open_fifo_rw(started_fifo))
                stack.callback(_kill_pids_quiet, pids.values())

                def _canceller() -> None:
                    try:
                        raw = _wait_fifo_line(started_fd, timeout=5.0)
                        parsed = json.loads(raw)
                        pids["child"] = int(parsed["child_pid"])
                        pids["grandchild"] = int(parsed["grandchild_pid"])
                    except BaseException as exc:
                        thread_errors.append(exc)
                    finally:
                        cancel_ev.set()

                th = threading.Thread(target=_canceller, daemon=True)
                th.start()
                stack.callback(th.join, 5.0)
                res = review.run_review(
                    review.ReviewRequest(
                        proposal="Escalate SIGTERM to SIGKILL",
                        cwd=cwd,
                        cache_dir=cache,
                        reviewer="codex",
                        host="agy",
                        timeout=30,
                    ),
                    env=_clean_host_env(bin_dir, home_dir=root),
                    cancel_event=cancel_ev,
                )

            self.assertEqual(thread_errors, [])

            self.assertEqual(res.exit_code, 1)
            self.assertEqual(res.outcomes[0].status, "error")
            self.assertFalse(res.outcomes[0].resumable)
            self.assertIn("Cancelled by caller", res.outcomes[0].error or "")
            self.assertIn("child", pids)
            self.assertIn("grandchild", pids)
            _assert_pid_dead(pids["child"])
            _assert_pid_dead(pids["grandchild"])

    def test_interrupted_proc_wait_timeout_expired_is_guarded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            started_fifo = root / "started.fifo"
            os.mkfifo(started_fifo)

            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import os, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
with open({str(started_fifo)!r}, "w", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
    fh.flush()
time.sleep(60)
""",
            )

            cancel_ev = threading.Event()
            child_pid_holder: list[int] = []
            spawned_procs: list[subprocess.Popen[Any]] = []
            wait_timeouts_raised = 0
            orig_wait: Callable[..., int] = subprocess.Popen.wait

            def _wait_raising_timeout(self_proc: subprocess.Popen[Any], timeout: float | None = None) -> int:
                nonlocal wait_timeouts_raised
                if child_pid_holder and self_proc.pid == child_pid_holder[0] and timeout is not None:
                    spawned_procs.append(self_proc)
                    wait_timeouts_raised += 1
                    raise subprocess.TimeoutExpired(self_proc.args, timeout)
                return orig_wait(self_proc, timeout=timeout)

            thread_errors: list[BaseException] = []

            with ExitStack() as stack:
                started_fd = stack.enter_context(_open_fifo_rw(started_fifo))

                def _cleanup_procs() -> None:
                    for p_obj in spawned_procs:
                        _kill_pid_quiet(p_obj.pid)
                        try:
                            orig_wait(p_obj, timeout=2)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                    for p in child_pid_holder:
                        _kill_pid_quiet(p)

                stack.callback(_cleanup_procs)

                def _canceller() -> None:
                    try:
                        pid_line = _wait_fifo_line(started_fd, timeout=5.0)
                        child_pid_holder.append(int(pid_line))
                    except BaseException as exc:
                        thread_errors.append(exc)
                    finally:
                        cancel_ev.set()

                th = threading.Thread(target=_canceller, daemon=True)
                th.start()
                stack.callback(th.join, 5.0)
                with mock.patch.object(subprocess.Popen, "wait", _wait_raising_timeout):
                    res = review.run_review(
                        review.ReviewRequest(
                            proposal="Guard interrupted proc.wait TimeoutExpired",
                            cwd=cwd,
                            cache_dir=cache,
                            reviewer="codex",
                            host="agy",
                            timeout=30,
                        ),
                        env=_clean_host_env(bin_dir, home_dir=root),
                        cancel_event=cancel_ev,
                    )

            self.assertEqual(thread_errors, [])

            self.assertGreaterEqual(wait_timeouts_raised, 1)
            self.assertEqual(res.exit_code, 1)
            self.assertEqual(res.outcomes[0].status, "error")
            self.assertFalse(res.outcomes[0].resumable)
            self.assertIn("Cancelled by caller", res.outcomes[0].error or "")


class UnifiedOutcomePipelineTests(unittest.TestCase):
    EXPECTED_META_KEYS: frozenset[str] = frozenset(
        {
            "name",
            "status",
            "execution_ok",
            "review_valid",
            "repo_verification",
            "tool_activity_observed",
            "resumable",
            "validity_warnings",
            "requested_model",
            "actual_model",
            "profile",
            "effort",
            "isolated",
            "cli_version",
            "smoke_attested",
            "session_id",
            "duration_sec",
            "exit_code",
            "payload_file",
            "response_file",
            "raw_file",
            "stderr_file",
            "error",
        }
    )

    def _assert_common_outcome_invariants(
        self,
        result: Any,
        *,
        expected_status: str,
        expected_execution_ok: bool,
        expected_review_valid: str,
        expected_repo_verification: str,
        expected_tool_activity_observed: bool,
        expected_resumable: bool,
        expected_exit_code: int,
        expected_response_file: str | None,
    ) -> Any:
        self.assertEqual(len(result.outcomes), 1)
        outcome = result.outcomes[0]
        meta_dict = outcome.to_meta_dict()
        disk_meta = json.loads((result.archive_dir / "meta.json").read_text(encoding="utf-8"))
        disk_rev = disk_meta["reviewers"][0]

        self.assertEqual(frozenset(meta_dict.keys()), self.EXPECTED_META_KEYS)
        self.assertEqual(frozenset(disk_rev.keys()), self.EXPECTED_META_KEYS)
        self.assertEqual(meta_dict, disk_rev)

        self.assertEqual(outcome.name, "codex")
        self.assertEqual(outcome.status, expected_status)
        self.assertEqual(outcome.execution_ok, expected_execution_ok)
        self.assertEqual(outcome.review_valid, expected_review_valid)
        self.assertEqual(outcome.repo_verification, expected_repo_verification)
        self.assertEqual(outcome.tool_activity_observed, expected_tool_activity_observed)
        self.assertEqual(outcome.resumable, expected_resumable)
        self.assertEqual(outcome.exit_code, expected_exit_code)
        self.assertEqual(outcome.requested_model, "gpt-6.3-astra")
        self.assertEqual(outcome.effort, "high")
        self.assertEqual(outcome.profile, "deepseek")
        self.assertIsNone(outcome.isolated)
        self.assertEqual(outcome.cli_version, "codex-cli 0.179.0")
        self.assertTrue(outcome.smoke_attested)
        self.assertEqual(outcome.payload_file, "payload.md")
        self.assertEqual(outcome.response_file, expected_response_file)
        self.assertEqual(outcome.raw_file, "raw-codex.jsonl")
        self.assertEqual(outcome.stderr_file, "stderr-codex.log")
        self.assertIsInstance(outcome.duration_sec, float)
        self.assertGreaterEqual(outcome.duration_sec, 0.0)
        if expected_status == "error":
            self.assertFalse(outcome.resumable)
            self.assertIsInstance(outcome.error, str)
            assert outcome.error is not None
            self.assertTrue(outcome.error.strip())
            self.assertGreaterEqual(len(outcome.validity_warnings), 1)
            self.assertIn(outcome.error, outcome.validity_warnings)
        else:
            self.assertIsNone(outcome.error)
        return outcome

    def test_unified_outcome_pipeline_across_all_exit_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "work"
            cwd.mkdir()
            cache = root / "cache"
            env = _clean_host_env(bin_dir, home_dir=root)

            def _make_req(proposal: str, timeout: int = 30) -> Any:
                return review.ReviewRequest(
                    proposal=proposal,
                    cwd=cwd,
                    cache_dir=cache,
                    reviewer="codex",
                    host="agy",
                    model="gpt-6.3-astra",
                    effort="high",
                    profile="deepseek",
                    timeout=timeout,
                )

            codex_path = bin_dir / "codex"
            review.ReviewArchive.record_attestation(
                cache,
                "codex",
                "codex-cli 0.179.0",
                codex_path,
                {"workspace_unchanged": True},
            )

            # 1. Completed valid execution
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
open(sys.argv[out_idx], "w", encoding="utf-8").write({VALID_FIVE_SECTION_REVIEW!r})
print(json.dumps({{"type": "thread.started", "thread_id": "codex-unified-sid"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            )
            ok_res = review.run_review(_make_req("Completed valid"), env=env)
            self.assertEqual(ok_res.exit_code, 0)
            ok_outcome = self._assert_common_outcome_invariants(
                ok_res,
                expected_status="ok",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_exit_code=0,
                expected_response_file="response-codex.md",
            )
            self.assertEqual(ok_outcome.session_id, "codex-unified-sid")

            # 2. Completed failed execution (non-zero rc with stderr)
            _create_mock_bin(
                bin_dir,
                "codex",
                """
import sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
sys.stderr.write("simulated backend failure\\n")
sys.exit(1)
""",
            )
            fail_res = review.run_review(_make_req("Completed failed"), env=env)
            self.assertEqual(fail_res.exit_code, 1)
            fail_outcome = self._assert_common_outcome_invariants(
                fail_res,
                expected_status="error",
                expected_execution_ok=False,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_exit_code=1,
                expected_response_file=None,
            )
            self.assertIn("simulated backend failure", fail_outcome.error or "")

            # 3. Pre-spawn cancellation
            preset_ev = threading.Event()
            preset_ev.set()
            preset_cancel_res = review.run_review(
                _make_req("Pre-spawn cancel"),
                env=env,
                cancel_event=preset_ev,
            )
            self.assertEqual(preset_cancel_res.exit_code, 1)
            preset_outcome = self._assert_common_outcome_invariants(
                preset_cancel_res,
                expected_status="error",
                expected_execution_ok=False,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_exit_code=-2,
                expected_response_file=None,
            )
            self.assertEqual(preset_outcome.error, "Cancelled by caller")

            # 4. Mid-flight cancellation
            started_fifo = root / "mid_cancel.fifo"
            os.mkfifo(started_fifo)
            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import os, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
with open({str(started_fifo)!r}, "w", encoding="utf-8") as fh:
    fh.write(f"{{os.getpid()}}\\n")
    fh.flush()
time.sleep(60)
""",
            )
            mid_ev = threading.Event()
            mid_pid: list[int] = []
            mid_errors: list[BaseException] = []

            with ExitStack() as stack:
                started_fd = stack.enter_context(_open_fifo_rw(started_fifo))
                stack.callback(_kill_pids_quiet, mid_pid)

                def _mid_canceller() -> None:
                    try:
                        mid_pid.append(int(_wait_fifo_line(started_fd, timeout=5.0)))
                    except BaseException as exc:
                        mid_errors.append(exc)
                    finally:
                        mid_ev.set()

                th_mid = threading.Thread(target=_mid_canceller, daemon=True)
                th_mid.start()
                stack.callback(th_mid.join, 5.0)
                mid_cancel_res = review.run_review(_make_req("Mid-flight cancel"), env=env, cancel_event=mid_ev)

            self.assertEqual(mid_errors, [])
            self.assertEqual(mid_cancel_res.exit_code, 1)
            mid_outcome = self._assert_common_outcome_invariants(
                mid_cancel_res,
                expected_status="error",
                expected_execution_ok=False,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_exit_code=-2,
                expected_response_file=None,
            )
            self.assertEqual(mid_outcome.error, "Cancelled by caller")

            # 5. Timeout (kills grandchild + exits 124)
            gc_pid_file = root / "timeout_gc.pid"
            _create_mock_bin(
                bin_dir,
                "codex",
                f"""
import subprocess, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
open({str(gc_pid_file)!r}, "w", encoding="utf-8").write(str(gc.pid))
time.sleep(60)
""",
            )
            timeout_res = review.run_review(_make_req("Timeout path", timeout=1), env=env)
            self.assertEqual(timeout_res.exit_code, 1)
            timeout_outcome = self._assert_common_outcome_invariants(
                timeout_res,
                expected_status="error",
                expected_execution_ok=False,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_exit_code=124,
                expected_response_file=None,
            )
            self.assertIn("codex timed out after 1s", timeout_outcome.error or "")
            if gc_pid_file.is_file():
                _assert_pid_dead(int(gc_pid_file.read_text(encoding="utf-8").strip()))

            # 6. Spawn error (binary answers --version then unlinks itself before Popen)
            _create_mock_bin(
                bin_dir,
                "codex",
                """
import os, sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    os.unlink(sys.argv[0])
    sys.exit(0)
""",
            )
            spawn_res = review.run_review(_make_req("Spawn error path"), env=env)
            self.assertEqual(spawn_res.exit_code, 1)
            spawn_outcome = self._assert_common_outcome_invariants(
                spawn_res,
                expected_status="error",
                expected_execution_ok=False,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_exit_code=1,
                expected_response_file=None,
            )
            self.assertIn("Failed to spawn codex:", spawn_outcome.error or "")

            # Verify all four error paths produce distinct, non-empty diagnostic details
            distinct_errors = {
                fail_outcome.error,
                mid_outcome.error,
                timeout_outcome.error,
                spawn_outcome.error,
            }
            self.assertEqual(len(distinct_errors), 4)


