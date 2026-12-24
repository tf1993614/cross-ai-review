#!/usr/bin/env bash
set -euo pipefail

ROOT="$(CDPATH="" cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

run_with_timeout() {
    local secs="$1"
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout "$secs" "$@"
    else
        "$@"
    fi
}

run_offline_unittest() {
    local secs="$1"
    shift
    (
        sentinel_dir="$(mktemp -d)"
        trap 'rm -rf "$sentinel_dir"' EXIT
        for cli in codex claude agy; do
            cat >"$sentinel_dir/$cli" <<EOF
#!/bin/sh
echo "[check.sh] ERROR: offline test attempted to invoke unmocked host Reviewer CLI '$cli' (\$*)" >&2
exit 99
EOF
            chmod 0755 "$sentinel_dir/$cli"
        done
        run_with_timeout "$secs" env PATH="$sentinel_dir:$PATH" python3 -m unittest "$@"
    )
}

run_o_directory_guardrail() {
    python3 - <<'PY'
import ast
import pathlib
import sys

path = pathlib.Path("skills/cross-ai-review/scripts/review.py")
tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def iter_scope_nodes(fn: ast.AST):
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield cur
        stack.extend(ast.iter_child_nodes(cur))


violations: list[tuple[int, str]] = []
for node in ast.walk(tree):
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        continue
    scoped = list(iter_scope_nodes(node))
    uses_o_dir = any(
        (isinstance(n, ast.Attribute) and n.attr == "O_DIRECTORY")
        or (isinstance(n, ast.Name) and n.id == "O_DIRECTORY")
        for n in scoped
    )
    if not uses_o_dir:
        continue
    classifies = any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "_classify_dir_open_error"
        for n in scoped
    )
    if not classifies:
        violations.append((node.lineno, node.name))

if violations:
    for lineno, name in sorted(violations):
        print(
            f"{path}:{lineno}: error: function {name!r} uses O_DIRECTORY without calling _classify_dir_open_error",
            file=sys.stderr,
        )
    sys.exit(1)
PY
}

run_static_checks() {
    for cmd in bash python3 mypy ruff; do
        if ! command -v "$cmd" >/dev/null 2>&1; then
            echo "Missing required check tool on PATH: $cmd" >&2
            exit 127
        fi
    done

    echo "==> bash -n"
    bash -n install.sh scripts/check.sh

    echo "==> mypy"
    mypy --python-version 3.11 skills/cross-ai-review/scripts/review.py tests/

    echo "==> ruff"
    ruff check --select F,B skills/cross-ai-review/scripts/review.py tests/

    echo "==> ast guardrail (O_DIRECTORY symlink classification)"
    run_o_directory_guardrail
}

if [[ "${1:-}" == "--lint" ]]; then
    shift
    if [[ $# -ne 0 ]]; then
        echo "Usage: ./scripts/check.sh [--lint | --test <unittest-target>...]" >&2
        exit 2
    fi
    run_static_checks
    exit 0
fi

if [[ "${1:-}" == "--test" ]]; then
    shift
    if [[ $# -eq 0 ]]; then
        echo "Usage: ./scripts/check.sh [--lint | --test <unittest-target>...]" >&2
        exit 2
    fi
    run_offline_unittest 30 -b -v "$@"
    exit $?
fi

if [[ $# -ne 0 ]]; then
    echo "Usage: ./scripts/check.sh [--lint | --test <unittest-target>...]" >&2
    exit 2
fi

run_static_checks

echo "==> unittest (full offline suite)"
run_offline_unittest 120 discover -b -s tests -p 'test_*.py' -v
