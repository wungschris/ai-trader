# Project Rules (must follow)

## Time and Scheduling
- Use UTC for all internal timestamps and computations.
- Convert to user locale only for display.
- Never rely on system local timezone for logic.

## Python
- Use .venv in repo root.
- Provide requirements.txt.
- Python 3.11, type hints, ruff formatting.

## Trading Safety
- Never trade if tick.ask/bid is 0.
- Always check symbol trade_mode != 0 and account trade_allowed.
- Validate volume against volume_min and volume_step.
- For MT5 orders: verify terminal trade_allowed, symbol trade_mode != 0, tick bid/ask > 0, and volume respects min/step.
- Prefer small, testable functions with type hints.

## GitHub Pushes
- Always authenticate GitHub pushes for this repository as wungs.chris (GitHub username: wungschris).
- Verify the authenticated account before pushing. If the wungschris credential is unavailable or lacks write access, stop and report the access issue.

## Git Attribution
- Use Chris Wungs and the verified wungschris GitHub noreply address for both the author and committer of every commit, and for annotated tags.
- Verify the author, committer, tagger, and any co-author trailers against the approved identity before pushing.
