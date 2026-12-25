#!/usr/bin/env python3
"""Offline seam tests for Repo Verification telemetry fixtures and outcome evaluator truth table."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
REVIEW_PY = REPO_ROOT / "skills" / "cross-ai-review" / "scripts" / "review.py"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "telemetry"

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

LONG_REVIEW_PADDING = (
    "\nAdditional verified analysis across repository modules and call paths. " * 12
)
assert len(VALID_FIVE_SECTION_REVIEW) < 800
assert len(VALID_FIVE_SECTION_REVIEW + LONG_REVIEW_PADDING) >= 800


def _long_five_section_review(extra_body: str = "") -> str:
    return (
        "## Verdict\n"
        "APPROVE_WITH_COMMENTS - Verified target files.\n\n"
        "## Blocking Issues\n"
        "None.\n\n"
        "## Risks & Hidden Assumptions\n"
        f"- {extra_body or 'Verified under cwd.'}\n"
        f"{LONG_REVIEW_PADDING}\n\n"
        "## Simpler Alternatives\n"
        "- Keep single helper.\n\n"
        "## Actionable Revisions\n"
        "1. [P2] Add docstring.\n"
    )


@dataclass(frozen=True)
class _TruthRow:
    case: str
    parsed_kwargs: dict[str, Any]
    is_resume: bool
    mode: str
    expected_execution_ok: bool
    expected_review_valid: str
    expected_repo_verification: str
    expected_tool_activity_observed: bool
    expected_resumable: bool
    expected_status: str
    expected_warning_substrings: tuple[str, ...]
    exact_warnings: list[str] | None = None


class OutcomeEvaluatorTruthTableTests(unittest.TestCase):
    def test_evaluate_review_result_truth_table(self) -> None:
        rows: tuple[_TruthRow, ...] = (
            # 1. Execution failure rows
            _TruthRow(
                case="exec_failed_with_detail_and_no_tool_activity",
                parsed_kwargs={
                    "text": "",
                    "session_id": "sid-1",
                    "execution_ok": False,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "error_detail": "boom",
                    "tool_activity_observed": False,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=False,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=("boom",),
                exact_warnings=["boom"],
            ),
            _TruthRow(
                case="exec_failed_default_detail_with_tool_activity",
                parsed_kwargs={
                    "text": "",
                    "session_id": "sid-1",
                    "execution_ok": False,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "error_detail": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=False,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=("Execution failed",),
                exact_warnings=["Execution failed"],
            ),
            _TruthRow(
                case="exec_failed_observed_read_coerces_tool_activity",
                parsed_kwargs={
                    "text": "",
                    "session_id": "sid-1",
                    "execution_ok": False,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "error_detail": "exit 1",
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=False,
                expected_review_valid="invalid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=("exit 1",),
                exact_warnings=["exit 1"],
            ),
            # 2. Generic tool activity + unverified + inability_hit -> MUST be invalid & non-resumable
            _TruthRow(
                case="tool_activity_unverified_inability_english_with_all_headings",
                parsed_kwargs={
                    "text": _long_five_section_review("Unable to read the repository files due to sandbox."),
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=(
                    "inability to access/read repository files",
                    "repo_verification=unverified",
                ),
            ),
            _TruthRow(
                case="tool_activity_unverified_inability_chinese_with_all_headings",
                parsed_kwargs={
                    "text": _long_five_section_review("无法读取当前仓库文件，请提供上下文。"),
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="code",
                expected_execution_ok=True,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=(
                    "inability to access/read repository files",
                    "repo_verification=unverified",
                ),
            ),
            _TruthRow(
                case="no_tool_activity_unverified_inability_with_all_headings",
                parsed_kwargs={
                    "text": _long_five_section_review("Cannot access the workspace files."),
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "tool_activity_observed": False,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=(
                    "inability to access/read repository files",
                    "repo_verification=unverified",
                ),
            ),
            # 3. Observed repo read + inability phrase -> NOT invalidated
            _TruthRow(
                case="observed_read_with_inability_phrase_explicit_tool_activity",
                parsed_kwargs={
                    "text": _long_five_section_review("Previously unable to read the repository files before inspect."),
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok",
                expected_warning_substrings=(),
                exact_warnings=[],
            ),
            _TruthRow(
                case="observed_read_with_inability_phrase_omitted_tool_activity_coerced",
                parsed_kwargs={
                    "text": _long_five_section_review("Previously unable to read the repository files before inspect."),
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok",
                expected_warning_substrings=(),
                exact_warnings=[],
            ),
            # 4. Auth/block hit
            _TruthRow(
                case="auth_block_without_headings",
                parsed_kwargs={
                    "text": "Failed to authenticate: OAuth session expired.",
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "tool_activity_observed": False,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=("authentication, permission, or runtime execution block",),
            ),
            _TruthRow(
                case="auth_block_short_even_with_all_headings",
                parsed_kwargs={
                    "text": VALID_FIVE_SECTION_REVIEW.replace("None.", "Failed to authenticate."),
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="invalid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=("authentication, permission, or runtime execution block",),
            ),
            _TruthRow(
                case="auth_phrase_inside_long_structured_review_stays_valid",
                parsed_kwargs={
                    "text": _long_five_section_review("Checked path where failed to authenticate could occur."),
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok",
                expected_warning_substrings=(),
                exact_warnings=[],
            ),
            # 5. Refusal without headings
            _TruthRow(
                case="refusal_without_headings",
                parsed_kwargs={
                    "text": "Permission denied: I cannot review this workspace.",
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "tool_activity_observed": False,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=False,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=("refused or declined",),
            ),
            _TruthRow(
                case="refusal_phrase_inside_long_structured_review_stays_valid",
                parsed_kwargs={
                    "text": _long_five_section_review("Explained permission denied error handling."),
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok",
                expected_warning_substrings=(),
                exact_warnings=[],
            ),
            # 6. Missing rubric headings
            _TruthRow(
                case="missing_rubric_headings_fresh_plan_suspect",
                parsed_kwargs={
                    "text": "## Verdict\nREVISE - missing remaining sections.",
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="suspect",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok_with_warnings",
                expected_warning_substrings=(
                    "Missing expected rubric heading(s):",
                    "Blocking Issues",
                    "Actionable Revisions",
                ),
            ),
            _TruthRow(
                case="missing_rubric_headings_fresh_code_suspect",
                parsed_kwargs={
                    "text": "## Verdict\nREVISE - missing remaining sections.",
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="code",
                expected_execution_ok=True,
                expected_review_valid="suspect",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok_with_warnings",
                expected_warning_substrings=("Missing expected rubric heading(s):",),
            ),
            _TruthRow(
                case="missing_rubric_headings_fresh_general_suspect",
                parsed_kwargs={
                    "text": "## Verdict\nREVISE - missing remaining sections.",
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="general",
                expected_execution_ok=True,
                expected_review_valid="suspect",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok_with_warnings",
                expected_warning_substrings=("Missing expected rubric heading(s):",),
            ),
            _TruthRow(
                case="missing_rubric_headings_on_resume_stays_valid",
                parsed_kwargs={
                    "text": "Follow-up confirmation without headings.",
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=True,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok",
                expected_warning_substrings=(),
                exact_warnings=[],
            ),
            # 7. Permission denials
            _TruthRow(
                case="permission_denials_without_headings_short_invalid",
                parsed_kwargs={
                    "text": "Could not run command.",
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "permission_denials": [{"action": "command", "display_name": "Bash"}],
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="invalid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="error",
                expected_warning_substrings=(
                    "Permission denials prevented completing a structured review.",
                    "repo_verification=unverified",
                ),
            ),
            _TruthRow(
                case="permission_denials_with_all_headings_suspect",
                parsed_kwargs={
                    "text": VALID_FIVE_SECTION_REVIEW,
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "permission_denials": [{"tool_name": "Bash"}],
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="suspect",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok_with_warnings",
                expected_warning_substrings=("CLI reported 1 permission denial(s).",),
            ),
            # 8. Missing session_id
            _TruthRow(
                case="missing_session_id_none_non_resumable",
                parsed_kwargs={
                    "text": VALID_FIVE_SECTION_REVIEW,
                    "session_id": None,
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="ok",
                expected_warning_substrings=("Missing session_id in CLI output; session cannot be resumed.",),
            ),
            _TruthRow(
                case="missing_session_id_empty_string_non_resumable",
                parsed_kwargs={
                    "text": VALID_FIVE_SECTION_REVIEW,
                    "session_id": "",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="ok",
                expected_warning_substrings=("Missing session_id in CLI output; session cannot be resumed.",),
            ),
            _TruthRow(
                case="suspect_review_without_session_id_non_resumable",
                parsed_kwargs={
                    "text": "## Verdict\nPartial output.",
                    "session_id": None,
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="suspect",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=False,
                expected_status="ok_with_warnings",
                expected_warning_substrings=(
                    "Missing expected rubric heading(s):",
                    "Missing session_id in CLI output; session cannot be resumed.",
                ),
            ),
            # 9. Clean valid reviews
            _TruthRow(
                case="clean_valid_observed_read",
                parsed_kwargs={
                    "text": VALID_FIVE_SECTION_REVIEW,
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "observed_tool_read",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="observed_tool_read",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok",
                expected_warning_substrings=(),
                exact_warnings=[],
            ),
            _TruthRow(
                case="clean_valid_unverified_with_tool_activity_no_inability",
                parsed_kwargs={
                    "text": VALID_FIVE_SECTION_REVIEW,
                    "session_id": "sid-1",
                    "execution_ok": True,
                    "repo_verification": "unverified",
                    "actual_model": None,
                    "tool_activity_observed": True,
                },
                is_resume=False,
                mode="plan",
                expected_execution_ok=True,
                expected_review_valid="valid",
                expected_repo_verification="unverified",
                expected_tool_activity_observed=True,
                expected_resumable=True,
                expected_status="ok",
                expected_warning_substrings=("repo_verification=unverified",),
            ),
        )

        for row in rows:
            with self.subTest(case=row.case):
                parsed = review.ParsedBackendOutput(**row.parsed_kwargs)
                verdict = review.evaluate_review_result(
                    parsed,
                    is_resume=row.is_resume,
                    mode=row.mode,
                )
                self.assertEqual(verdict["execution_ok"], row.expected_execution_ok)
                self.assertEqual(verdict["review_valid"], row.expected_review_valid)
                self.assertEqual(verdict["repo_verification"], row.expected_repo_verification)
                self.assertEqual(verdict["tool_activity_observed"], row.expected_tool_activity_observed)
                self.assertEqual(verdict["resumable"], row.expected_resumable)
                self.assertEqual(verdict["status"], row.expected_status)
                warnings_joined = "\n".join(verdict["validity_warnings"])
                for substr in row.expected_warning_substrings:
                    self.assertIn(substr, warnings_joined)
                if row.exact_warnings is not None:
                    self.assertEqual(verdict["validity_warnings"], row.exact_warnings)


class CodexTelemetryFixtureTests(unittest.TestCase):
    def _parse_codex_lines(
        self,
        lines: list[str],
        *,
        rc: int = 0,
        out_msg_text: str | None = VALID_FIVE_SECTION_REVIEW,
        stderr_text: str = "",
    ) -> Any:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            raw_path = d / "raw-codex.jsonl"
            stderr_path = d / "stderr-codex.log"
            out_msg_path = d / "last-codex.md"
            raw_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            stderr_path.write_text(stderr_text, encoding="utf-8")
            if out_msg_text is not None:
                out_msg_path.write_text(out_msg_text, encoding="utf-8")
            return review.ADAPTERS["codex"].parse_output(
                rc=rc,
                raw_path=raw_path,
                stderr_path=stderr_path,
                out_msg_path=out_msg_path,
            )

    def test_versioned_codex_cli_0_179_0_fixtures(self) -> None:
        adapter = review.ADAPTERS["codex"]
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            err_path = d / "stderr-codex.log"
            err_path.write_text("", encoding="utf-8")

            # 1. Completed workspace read fixture
            read_raw = FIXTURES_DIR / "codex-cli-0.179.0-read-success.jsonl"
            missing_out = d / "missing-out.md"
            res_read = adapter.parse_output(
                rc=0,
                raw_path=read_raw,
                stderr_path=err_path,
                out_msg_path=missing_out,
            )
            self.assertTrue(res_read.execution_ok)
            self.assertEqual(res_read.repo_verification, "observed_tool_read")
            self.assertTrue(res_read.tool_activity_observed)
            self.assertEqual(res_read.session_id, "00000000-0000-4000-8000-000000000101")
            self.assertIn("APPROVE_WITH_COMMENTS", res_read.text)
            self.assertIsNone(res_read.error_detail)

            # 2. Non-read activity fixture (tool_call stub, web_search, item.started, pwd/echo/true, failed, empty output)
            nonread_raw = FIXTURES_DIR / "codex-cli-0.179.0-nonread-activity.jsonl"
            res_nonread = adapter.parse_output(
                rc=0,
                raw_path=nonread_raw,
                stderr_path=err_path,
                out_msg_path=missing_out,
            )
            self.assertTrue(res_nonread.execution_ok)
            self.assertEqual(res_nonread.repo_verification, "unverified")
            self.assertTrue(res_nonread.tool_activity_observed)
            self.assertEqual(res_nonread.session_id, "00000000-0000-4000-8000-000000000102")

            # 3. Silent failure fixture even when rc=0 and -o output file is populated
            silent_raw = FIXTURES_DIR / "codex-cli-0.179.0-silent-failure.jsonl"
            populated_out = d / "populated-out.md"
            populated_out.write_text(VALID_FIVE_SECTION_REVIEW, encoding="utf-8")
            res_silent = adapter.parse_output(
                rc=0,
                raw_path=silent_raw,
                stderr_path=err_path,
                out_msg_path=populated_out,
            )
            self.assertFalse(res_silent.execution_ok)
            self.assertEqual(res_silent.repo_verification, "unverified")
            self.assertFalse(res_silent.tool_activity_observed)
            self.assertIn("upstream stream interrupted", res_silent.error_detail or "")

    def test_codex_pure_text_records_no_tool_activity(self) -> None:
        parsed = self._parse_codex_lines(
            [
                json.dumps({"type": "thread.started", "thread_id": "t-text"}),
                json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "thinking"}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": VALID_FIVE_SECTION_REVIEW}}),
                json.dumps({"type": "turn.completed"}),
            ],
            out_msg_text=None,
        )
        self.assertTrue(parsed.execution_ok)
        self.assertEqual(parsed.repo_verification, "unverified")
        self.assertFalse(parsed.tool_activity_observed)

    def test_codex_non_read_item_matrix_stays_unverified_with_tool_activity(self) -> None:
        non_read_events: list[tuple[str, dict[str, Any]]] = [
            (
                "item_started_command_execution_alone",
                {
                    "type": "item.started",
                    "item": {
                        "type": "command_execution",
                        "status": "completed",
                        "exit_code": 0,
                        "aggregated_output": "ok",
                        "command": "cat a.py",
                    },
                },
            ),
            ("stub_tool_call_started", {"type": "item.started", "item": {"type": "tool_call", "tool": "exec"}}),
            ("stub_tool_call_completed", {"type": "item.completed", "item": {"type": "tool_call", "tool": "exec"}}),
            ("web_search_started", {"type": "item.started", "item": {"type": "web_search", "query": "x"}}),
            ("web_search_completed", {"type": "item.completed", "item": {"type": "web_search", "query": "x", "results": []}}),
            (
                "completed_cmd_failed_status_even_zero_exit",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "failed", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_in_progress_status",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "in_progress", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_missing_status",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "exit_code": 0, "aggregated_output": "ok", "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_nonzero_exit_code",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "completed", "exit_code": 1, "aggregated_output": "err", "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_none_exit_code",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "completed", "exit_code": None, "aggregated_output": "ok", "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_bool_false_exit_code",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "completed", "exit_code": False, "aggregated_output": "ok", "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_empty_output",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "", "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_whitespace_output",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": " \n\t ", "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_missing_output",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "completed", "exit_code": 0, "command": "cat a.py"},
                },
            ),
            (
                "completed_cmd_missing_command",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok"},
                },
            ),
            (
                "completed_cmd_empty_command",
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok", "command": "   "},
                },
            ),
        ]
        trivial_commands = [
            "pwd",
            "/bin/pwd",
            "pwd -P",
            "echo",
            "echo hello",
            "echo 'a && cat foo'",
            "true",
            "/bin/bash -lc pwd",
            "/bin/bash -lc 'pwd'",
            '/bin/bash -lc "echo hi"',
            "/bin/sh -c true",
            "/usr/bin/env bash -lc 'pwd && echo ok'",
            "/bin/bash -lc 'pwd;\necho hi'",
            "/bin/bash -lc 'LC_ALL=C pwd'",
            "/bin/bash -lc ''",
        ]
        for cmd in trivial_commands:
            non_read_events.append(
                (
                    f"trivial_cmd:{cmd}",
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "command_execution",
                            "status": "completed",
                            "exit_code": 0,
                            "aggregated_output": "output\n",
                            "command": cmd,
                        },
                    },
                )
            )

        for label, event in non_read_events:
            with self.subTest(label=label):
                parsed = self._parse_codex_lines(
                    [
                        json.dumps({"type": "thread.started", "thread_id": "t-nr"}),
                        json.dumps(event),
                        json.dumps({"type": "turn.completed"}),
                    ]
                )
                self.assertTrue(parsed.execution_ok)
                self.assertEqual(parsed.repo_verification, "unverified")
                self.assertTrue(parsed.tool_activity_observed)

    def test_codex_accepted_read_commands_and_jsonl_line_splitting(self) -> None:
        accepted_cmds = [
            "cat a.py",
            '/bin/bash -lc "pwd && ls -la && sed -n \'1,80p\' ./canary.txt"',
            "/bin/bash -lc 'rg -n foo src/'",
            '/bin/bash -lc "pwd\ncat a.py"',
            '/bin/bash -lc "echo hi; cat a.py"',
            "LC_ALL=C cat a.py",
        ]
        for cmd in accepted_cmds:
            with self.subTest(cmd=cmd):
                parsed = self._parse_codex_lines(
                    [
                        json.dumps({"type": "thread.started", "thread_id": "t-ok"}),
                        json.dumps(
                            {
                                "type": "item.completed",
                                "item": {
                                    "type": "command_execution",
                                    "status": "completed",
                                    "exit_code": 0,
                                    "aggregated_output": "file contents\n",
                                    "command": cmd,
                                },
                            }
                        ),
                        json.dumps({"type": "turn.completed"}),
                    ]
                )
                self.assertTrue(parsed.execution_ok)
                self.assertEqual(parsed.repo_verification, "observed_tool_read")
                self.assertTrue(parsed.tool_activity_observed)

        # Unescaped U+2028 inside JSON string must not split JSONL record
        raw_line_with_u2028 = (
            '{"type": "item.completed", "item": {"type": "agent_message", '
            '"text": "line1\u2028line2"}}'
        )
        parsed_u2028 = self._parse_codex_lines(
            [
                json.dumps({"type": "thread.started", "thread_id": "t-u2028"}),
                raw_line_with_u2028,
                json.dumps({"type": "turn.completed"}),
            ],
            out_msg_text=None,
        )
        self.assertTrue(parsed_u2028.execution_ok)
        self.assertEqual(parsed_u2028.text, "line1\u2028line2")

    def test_codex_silent_failure_variants(self) -> None:
        # 1. Top-level error message without nested "error" dict
        p_top_err = self._parse_codex_lines(
            [
                json.dumps({"type": "thread.started", "thread_id": "t-e1"}),
                json.dumps({"type": "error", "message": "rate limit reached"}),
            ],
            rc=0,
        )
        self.assertFalse(p_top_err.execution_ok)
        self.assertIn("rate limit reached", p_top_err.error_detail or "")

        # 2. Missing turn.completed with rc=0 and populated -o file
        p_no_turn = self._parse_codex_lines(
            [json.dumps({"type": "thread.started", "thread_id": "t-e2"})],
            rc=0,
        )
        self.assertFalse(p_no_turn.execution_ok)
        self.assertIn("turn.completed", p_no_turn.error_detail or "")

        # 3. turn.failed even if turn.completed also appears
        p_turn_failed = self._parse_codex_lines(
            [
                json.dumps({"type": "thread.started", "thread_id": "t-e3"}),
                json.dumps({"type": "turn.failed", "error": {"message": "turn aborted"}}),
                json.dumps({"type": "turn.completed"}),
            ],
            rc=0,
        )
        self.assertFalse(p_turn_failed.execution_ok)
        self.assertIn("turn aborted", p_turn_failed.error_detail or "")

        # 4. rc=0 + turn.completed + empty -o and empty agent_message
        p_empty = self._parse_codex_lines(
            [
                json.dumps({"type": "thread.started", "thread_id": "t-e4"}),
                json.dumps({"type": "turn.completed"}),
            ],
            rc=0,
            out_msg_text="   \n",
        )
        self.assertFalse(p_empty.execution_ok)
        self.assertIn("empty output", p_empty.error_detail or "")


class ClaudeAndAgyTelemetryFixtureTests(unittest.TestCase):
    def _parse_json_reviewer(
        self,
        reviewer: str,
        payload: dict[str, Any],
        *,
        rc: int = 0,
        stderr_text: str = "",
    ) -> Any:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            raw_path = d / f"raw-{reviewer}.json"
            stderr_path = d / f"stderr-{reviewer}.log"
            out_msg_path = d / f"last-{reviewer}.md"
            raw_path.write_text(json.dumps(payload), encoding="utf-8")
            stderr_path.write_text(stderr_text, encoding="utf-8")
            return review.ADAPTERS[reviewer].parse_output(
                rc=rc,
                raw_path=raw_path,
                stderr_path=stderr_path,
                out_msg_path=out_msg_path,
            )

    def test_versioned_claude_and_agy_1_6_3_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            err_path = d / "stderr.log"
            err_path.write_text("", encoding="utf-8")
            unused_out = d / "unused.md"

            # Claude fixtures
            c_missing = review.ADAPTERS["claude"].parse_output(
                rc=0,
                raw_path=FIXTURES_DIR / "claude-2.1.335-missing-telemetry.json",
                stderr_path=err_path,
                out_msg_path=unused_out,
            )
            self.assertTrue(c_missing.execution_ok)
            self.assertEqual(c_missing.repo_verification, "unverified")
            self.assertFalse(c_missing.tool_activity_observed)
            self.assertEqual(c_missing.session_id, "00000000-0000-4000-8000-000000000201")
            self.assertEqual(c_missing.actual_model, "claude-sonnet-4-5-20250929")
            self.assertEqual(c_missing.permission_denials, [])
            self.assertIsNone(c_missing.error_detail)

            c_read = review.ADAPTERS["claude"].parse_output(
                rc=0,
                raw_path=FIXTURES_DIR / "claude-2.1.335-read-event-success.json",
                stderr_path=err_path,
                out_msg_path=unused_out,
            )
            self.assertTrue(c_read.execution_ok)
            self.assertEqual(c_read.repo_verification, "observed_tool_read")
            self.assertTrue(c_read.tool_activity_observed)
            self.assertEqual(c_read.session_id, "00000000-0000-4000-8000-000000000202")
            self.assertEqual(c_read.actual_model, "claude-sonnet-4-5-20250929")

            c_nonread = review.ADAPTERS["claude"].parse_output(
                rc=0,
                raw_path=FIXTURES_DIR / "claude-2.1.335-nonread-and-failed-telemetry.json",
                stderr_path=err_path,
                out_msg_path=unused_out,
            )
            self.assertTrue(c_nonread.execution_ok)
            self.assertEqual(c_nonread.repo_verification, "unverified")
            self.assertTrue(c_nonread.tool_activity_observed)

            c_silent = review.ADAPTERS["claude"].parse_output(
                rc=0,
                raw_path=FIXTURES_DIR / "claude-2.1.335-silent-failure.json",
                stderr_path=err_path,
                out_msg_path=unused_out,
            )
            self.assertFalse(c_silent.execution_ok)
            self.assertEqual(c_silent.repo_verification, "unverified")
            self.assertFalse(c_silent.tool_activity_observed)
            self.assertIn("OAuth session expired", c_silent.error_detail or "")

            # Agy 1.6.3 fixtures
            a_missing = review.ADAPTERS["agy"].parse_output(
                rc=0,
                raw_path=FIXTURES_DIR / "agy-1.6.3-missing-telemetry.json",
                stderr_path=err_path,
                out_msg_path=unused_out,
            )
            self.assertTrue(a_missing.execution_ok)
            self.assertEqual(a_missing.repo_verification, "unverified")
            self.assertFalse(a_missing.tool_activity_observed)
            self.assertEqual(a_missing.session_id, "00000000-0000-4000-8000-000000000301")
            self.assertIsNone(a_missing.actual_model)
            self.assertIsNone(a_missing.error_detail)

            a_read = review.ADAPTERS["agy"].parse_output(
                rc=0,
                raw_path=FIXTURES_DIR / "agy-1.6.3-read-event-success.json",
                stderr_path=err_path,
                out_msg_path=unused_out,
            )
            self.assertTrue(a_read.execution_ok)
            self.assertEqual(a_read.repo_verification, "observed_tool_read")
            self.assertTrue(a_read.tool_activity_observed)
            self.assertEqual(a_read.session_id, "00000000-0000-4000-8000-000000000302")

            a_nonread = review.ADAPTERS["agy"].parse_output(
                rc=0,
                raw_path=FIXTURES_DIR / "agy-1.6.3-nonread-and-failed-telemetry.json",
                stderr_path=err_path,
                out_msg_path=unused_out,
            )
            self.assertTrue(a_nonread.execution_ok)
            self.assertEqual(a_nonread.repo_verification, "unverified")
            self.assertTrue(a_nonread.tool_activity_observed)

            a_denied = review.ADAPTERS["agy"].parse_output(
                rc=0,
                raw_path=FIXTURES_DIR / "agy-1.6.3-silent-failure-denied.json",
                stderr_path=err_path,
                out_msg_path=unused_out,
            )
            self.assertFalse(a_denied.execution_ok)
            self.assertEqual(a_denied.repo_verification, "unverified")
            self.assertFalse(a_denied.tool_activity_observed)
            self.assertEqual(
                a_denied.permission_denials,
                [{"action": "command", "display_name": "Bash"}],
            )
            self.assertIn("denied_actions", a_denied.error_detail or "")

    def test_claude_telemetry_matrix(self) -> None:
        base: dict[str, Any] = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": "cl-sid",
            "result": VALID_FIVE_SECTION_REVIEW,
        }
        cases: list[tuple[str, dict[str, Any], str, bool]] = [
            ("missing_telemetry", {}, "unverified", False),
            ("zero_count_dict", {"tool_uses": {"Read": 0}}, "unverified", False),
            ("zero_count_int", {"tool_calls": 0}, "unverified", False),
            ("empty_list", {"tool_uses": []}, "unverified", False),
            ("aggregate_count_dict", {"tool_uses": {"Read": 2}}, "unverified", True),
            ("aggregate_int_count", {"tool_calls": 2}, "unverified", True),
            ("generic_string_list", {"tools_used": ["Read", "Grep"]}, "unverified", True),
            ("nonread_glob_completed", {"tool_uses": [{"name": "Glob", "status": "completed"}]}, "unverified", True),
            ("nonread_websearch_completed", {"tool_uses": [{"name": "WebSearch", "status": "completed"}]}, "unverified", True),
            ("nonread_bash_completed", {"tool_uses": [{"name": "Bash", "status": "completed"}]}, "unverified", True),
            ("failed_read_is_error", {"tool_uses": [{"name": "Read", "is_error": True}]}, "unverified", True),
            ("failed_read_status_error", {"tool_uses": [{"name": "Read", "status": "error"}]}, "unverified", True),
            ("failed_read_status_failed", {"tool_uses": [{"name": "Read", "status": "failed"}]}, "unverified", True),
            ("failed_read_ok_false", {"tool_uses": [{"name": "Read", "ok": False}]}, "unverified", True),
            ("failed_read_success_false", {"tool_uses": [{"name": "Read", "success": False}]}, "unverified", True),
            ("failed_read_error_field", {"tool_uses": [{"name": "Read", "error": "ENOENT"}]}, "unverified", True),
            ("failed_read_exit_code_1", {"tool_uses": [{"name": "Read", "exit_code": 1}]}, "unverified", True),
            ("failed_read_exit_code_bool_false", {"tool_uses": [{"name": "Read", "exit_code": False}]}, "unverified", True),
            ("failed_read_denied_true", {"tool_uses": [{"name": "Read", "denied": True}]}, "unverified", True),
            (
                "failed_read_completed_plus_is_error",
                {"tool_uses": [{"name": "Read", "status": "completed", "is_error": True}]},
                "unverified",
                True,
            ),
            (
                "failed_read_completed_plus_error",
                {"tool_uses": [{"name": "Read", "status": "completed", "error": "denied"}]},
                "unverified",
                True,
            ),
            ("statusless_read_event", {"tool_uses": [{"name": "Read"}]}, "unverified", True),
            ("nonterminal_started_read_event", {"tool_uses": [{"name": "Read", "status": "started"}]}, "unverified", True),
            (
                "nonterminal_in_progress_with_is_error_false",
                {"tool_uses": [{"name": "Read", "status": "in_progress", "is_error": False}]},
                "unverified",
                True,
            ),
            ("explicit_read_completed_tool_uses", {"tool_uses": [{"name": "Read", "status": "completed"}]}, "observed_tool_read", True),
            ("explicit_read_is_error_false_toolUses", {"toolUses": [{"tool": "Read", "is_error": False}]}, "observed_tool_read", True),
            ("explicit_grep_success_tools_used", {"tools_used": [{"tool_name": "Grep", "status": "success"}]}, "observed_tool_read", True),
            ("explicit_read_completed_tool_calls", {"tool_calls": [{"name": "Read", "status": "completed"}]}, "observed_tool_read", True),
            (
                "mixed_generic_earlier_key_plus_explicit_later_key",
                {"tools_used": ["Glob"], "tool_uses": [{"name": "Read", "status": "completed"}]},
                "observed_tool_read",
                True,
            ),
        ]
        for label, extra, expected_ver, expected_act in cases:
            with self.subTest(label=label):
                payload = {**base, **extra}
                parsed = self._parse_json_reviewer("claude", payload)
                self.assertTrue(parsed.execution_ok)
                self.assertEqual(parsed.repo_verification, expected_ver)
                self.assertEqual(parsed.tool_activity_observed, expected_act)

    def test_agy_telemetry_matrix(self) -> None:
        base: dict[str, Any] = {
            "conversation_id": "agy-sid",
            "status": "SUCCESS",
            "response": VALID_FIVE_SECTION_REVIEW,
        }
        cases: list[tuple[str, dict[str, Any], str, bool]] = [
            ("missing_telemetry", {}, "unverified", False),
            ("zero_count_dict", {"tool_calls": {"read_file": 0}}, "unverified", False),
            ("zero_count_int", {"tool_calls": 0}, "unverified", False),
            ("empty_list", {"tool_calls": []}, "unverified", False),
            ("aggregate_count_dict", {"tool_calls": {"read_file": 2}}, "unverified", True),
            ("aggregate_int_count", {"tool_calls": 2}, "unverified", True),
            ("generic_string_list", {"tools_used": ["read_file"]}, "unverified", True),
            ("nonread_find_by_name_success", {"tool_calls": [{"name": "find_by_name", "status": "SUCCESS"}]}, "unverified", True),
            ("nonread_list_dir_success", {"tool_calls": [{"name": "list_dir", "status": "SUCCESS"}]}, "unverified", True),
            ("nonread_search_web_success", {"tool_calls": [{"name": "search_web", "status": "SUCCESS"}]}, "unverified", True),
            ("nonread_run_command_success", {"tool_calls": [{"name": "run_command", "status": "SUCCESS"}]}, "unverified", True),
            ("failed_read_is_error", {"tool_calls": [{"name": "read_file", "is_error": True}]}, "unverified", True),
            ("failed_read_status_error", {"tool_calls": [{"name": "read_file", "status": "ERROR"}]}, "unverified", True),
            ("failed_read_ok_false", {"tool_calls": [{"name": "read_file", "ok": False}]}, "unverified", True),
            ("failed_read_success_false", {"tool_calls": [{"name": "read_file", "success": False}]}, "unverified", True),
            ("failed_read_error_field", {"tool_calls": [{"name": "read_file", "error": "ENOENT"}]}, "unverified", True),
            ("failed_read_exit_code_bool_false", {"tool_calls": [{"name": "read_file", "exit_code": False}]}, "unverified", True),
            ("failed_read_denied_true", {"tool_calls": [{"name": "read_file", "denied": True}]}, "unverified", True),
            (
                "failed_read_success_status_plus_error",
                {"tool_calls": [{"name": "read_file", "status": "SUCCESS", "error": "denied"}]},
                "unverified",
                True,
            ),
            ("statusless_read_event", {"tool_calls": [{"name": "read_file"}]}, "unverified", True),
            ("nonterminal_pending_read_event", {"tool_calls": [{"name": "read_file", "status": "pending"}]}, "unverified", True),
            ("explicit_read_file_success_tool_calls", {"tool_calls": [{"name": "read_file", "status": "SUCCESS"}]}, "observed_tool_read", True),
            ("explicit_view_file_completed_tool_uses", {"tool_uses": [{"tool": "view_file", "status": "completed"}]}, "observed_tool_read", True),
            ("explicit_grep_search_ok_tools_used", {"tools_used": [{"tool_name": "grep_search", "ok": True}]}, "observed_tool_read", True),
            ("explicit_read_file_success_bool", {"tool_calls": [{"name": "read_file", "success": True}]}, "observed_tool_read", True),
            (
                "mixed_generic_earlier_key_plus_explicit_later_key",
                {"tool_uses": ["run_command"], "tool_calls": [{"name": "read_file", "status": "SUCCESS"}]},
                "observed_tool_read",
                True,
            ),
        ]
        for label, extra, expected_ver, expected_act in cases:
            with self.subTest(label=label):
                payload = {**base, **extra}
                parsed = self._parse_json_reviewer("agy", payload)
                self.assertTrue(parsed.execution_ok)
                self.assertEqual(parsed.repo_verification, expected_ver)
                self.assertEqual(parsed.tool_activity_observed, expected_act)

    def test_claude_and_agy_silent_failure_variants(self) -> None:
        # Claude rc=0 + subtype=error_max_turns with is_error=False and non-empty result
        p_cl_subtype = self._parse_json_reviewer(
            "claude",
            {
                "type": "result",
                "subtype": "error_max_turns",
                "is_error": False,
                "session_id": "cl-err",
                "result": VALID_FIVE_SECTION_REVIEW,
            },
            rc=0,
        )
        self.assertFalse(p_cl_subtype.execution_ok)
        self.assertIn("error_max_turns", p_cl_subtype.error_detail or "")

        # Claude rc=0 + empty result
        p_cl_empty = self._parse_json_reviewer(
            "claude",
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": "cl-empty",
                "result": "   ",
            },
            rc=0,
        )
        self.assertFalse(p_cl_empty.execution_ok)
        self.assertIn("claude failed", p_cl_empty.error_detail or "")

        # Agy rc=0 + status=ERROR with error string
        p_agy_err = self._parse_json_reviewer(
            "agy",
            {
                "conversation_id": "agy-err",
                "status": "ERROR",
                "response": VALID_FIVE_SECTION_REVIEW,
                "error": "model blocked",
            },
            rc=0,
        )
        self.assertFalse(p_agy_err.execution_ok)
        self.assertIn("model blocked", p_agy_err.error_detail or "")

        # Agy rc=0 + status=SUCCESS with empty response and no denials
        p_agy_empty = self._parse_json_reviewer(
            "agy",
            {
                "conversation_id": "agy-empty",
                "status": "SUCCESS",
                "response": "   ",
            },
            rc=0,
        )
        self.assertFalse(p_agy_empty.execution_ok)
        self.assertIn("empty response", p_agy_empty.error_detail or "")


def _create_mock_bin(directory: Path, name: str, script_body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/usr/bin/env python3\n{script_body}\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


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


class RepoVerificationRunReviewIntegrationTests(unittest.TestCase):
    def _run_codex_review(
        self,
        root: Path,
        *,
        proposal: str,
        review_text: str,
        events: list[dict[str, Any]],
    ) -> Any:
        bin_dir = root / "bin"
        bin_dir.mkdir()
        cwd = root / "work"
        cwd.mkdir()
        archive_dir = root / "archive"
        env = _clean_host_env(bin_dir, home_dir=root)
        events_jsonl = "\n".join(json.dumps(ev) for ev in events) + "\n"
        _create_mock_bin(
            bin_dir,
            "codex",
            f"""
import sys
if "--version" in sys.argv:
    print("codex-cli 0.179.0")
    sys.exit(0)
_ = sys.stdin.read()
out_idx = sys.argv.index("-o") + 1
open(sys.argv[out_idx], "w", encoding="utf-8").write({review_text!r})
sys.stdout.write({events_jsonl!r})
""",
        )
        return review.run_review(
            review.ReviewRequest(
                proposal=proposal,
                cwd=cwd,
                cache_dir=archive_dir,
                reviewer="codex",
                host="agy",
                timeout=30,
            ),
            env=env,
        )

    def test_run_review_propagates_tool_activity_and_does_not_suppress_inability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inability_review = _long_five_section_review(
                "Unable to read the repository files in this environment."
            )
            res = self._run_codex_review(
                Path(td),
                proposal="Audit this change.",
                review_text=inability_review,
                events=[
                    {"type": "thread.started", "thread_id": "codex-nonread-1"},
                    {"type": "item.completed", "item": {"type": "web_search", "query": "x", "results": []}},
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "command_execution",
                            "status": "completed",
                            "exit_code": 0,
                            "aggregated_output": "/workspace\n",
                            "command": "/bin/bash -lc pwd",
                        },
                    },
                    {"type": "turn.completed"},
                ],
            )
            self.assertEqual(res.exit_code, 1)
            self.assertEqual(len(res.outcomes), 1)
            outcome = res.outcomes[0]
            self.assertTrue(outcome.execution_ok)
            self.assertEqual(outcome.repo_verification, "unverified")
            self.assertTrue(outcome.tool_activity_observed)
            self.assertEqual(outcome.review_valid, "invalid")
            self.assertFalse(outcome.resumable)
            self.assertEqual(outcome.status, "error")

            disk_meta = json.loads((res.archive_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_meta["reviewers"][0], outcome.to_meta_dict())
            self.assertTrue(disk_meta["reviewers"][0]["tool_activity_observed"])

            json_report = review.format_json_report(res.archived_run)
            self.assertEqual(json_report["reviewers"][0]["repo_verification"], "unverified")
            self.assertTrue(json_report["reviewers"][0]["tool_activity_observed"])

            md_report = review.format_markdown_report(res.archived_run)
            self.assertIn("`repo_verification`: `unverified`", md_report)
            self.assertIn("`tool_activity_observed`: `True`", md_report)

    def test_run_review_marks_observed_tool_read_on_completed_non_trivial_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = self._run_codex_review(
                Path(td),
                proposal="Review app.py",
                review_text=VALID_FIVE_SECTION_REVIEW,
                events=[
                    {"type": "thread.started", "thread_id": "codex-read-1"},
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "command_execution",
                            "status": "completed",
                            "exit_code": 0,
                            "aggregated_output": "def main(): pass\n",
                            "command": '/bin/bash -lc "sed -n \'1,20p\' ./app.py"',
                        },
                    },
                    {"type": "turn.completed"},
                ],
            )
            self.assertEqual(res.exit_code, 0)
            outcome = res.outcomes[0]
            self.assertTrue(outcome.execution_ok)
            self.assertEqual(outcome.repo_verification, "observed_tool_read")
            self.assertTrue(outcome.tool_activity_observed)
            self.assertEqual(outcome.review_valid, "valid")
            self.assertTrue(outcome.resumable)
            self.assertEqual(outcome.status, "ok")

    def test_format_markdown_report_handles_legacy_meta_without_tool_activity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / "20261223-120000-abc123"
            run_dir.mkdir(parents=True)
            legacy_meta = {
                "run_id": "20261223-120000-abc123",
                "host": "agy",
                "mode": "plan",
                "cwd": "/workspace/demo",
                "reviewers": [
                    {
                        "name": "codex",
                        "status": "ok",
                        "execution_ok": True,
                        "review_valid": "valid",
                        "repo_verification": "observed_tool_read",
                        "resumable": True,
                    }
                ],
            }
            archived = review.ArchivedRun(
                run_id="20261223-120000-abc123",
                archive_dir=run_dir,
                meta=legacy_meta,
                responses={"codex": VALID_FIVE_SECTION_REVIEW},
            )
            md = review.format_markdown_report(archived)
            self.assertIn("`repo_verification`: `observed_tool_read`", md)
            self.assertIn("`tool_activity_observed`: `?`", md)


if __name__ == "__main__":
    unittest.main()
