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

if [[ "${1:-}" == "--test" ]]; then
    shift
    if [[ $# -eq 0 ]]; then
        echo "Usage: ./scripts/check.sh --test <unittest-target>..." >&2
        exit 2
    fi
    run_offline_unittest 30 -v "$@"
    exit $?
fi

if [[ $# -ne 0 ]]; then
    echo "Usage: ./scripts/check.sh [--test <unittest-target>...]" >&2
    exit 2
fi

for cmd in bash python3 mypy ruff; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
        echo "Missing required check tool on PATH: $cmd" >&2
        exit 127
    fi
done

echo "==> bash -n"
bash -n install.sh scripts/check.sh

echo "==> mypy"
mypy --python-version 3.11 skills/cross-ai-review/scripts/review.py tests/test_review.py tests/smoke_test.py

echo "==> ruff"
ruff check --select F,B skills/cross-ai-review/scripts/review.py tests/test_review.py tests/smoke_test.py

echo "==> unittest (full offline suite)"
run_offline_unittest 120 discover -s tests -p 'test_*.py' -v
