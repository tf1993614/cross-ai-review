# Keep review.py as a single stdlib-only executable script

`skills/cross-ai-review/scripts/review.py` remains a standalone single-file Python 3.11+ script using only the standard library, rather than splitting into an internal Python package. Architectural depth is achieved through cohesive internal modules inside the file rather than physical file splitting.

## Considered Options

- **Split into an internal Python package (`scripts/cross_ai_review/`)**: shorter per-file length, but adds package path bootstrapping, complicates standalone script invocation and `importlib` loading in tests, and weakens the portable single-script distribution model documented in `README.md` and `SKILL.md`.

## Consequences

- Callers, `install.sh`, `tests/test_review.py`, and `tests/smoke_test.py` continue to invoke or load one self-contained executable with zero install-time packaging steps.
- Internal module seams inside `review.py` must stay disciplined and clearly sectioned so the file remains navigable as it evolves.
