"""Draw the aerial picture for the last few posted places, to look at. Posts nothing.

Temporary: removed from the pull request once the samples have been seen.
Usage:  GEMINI_API_KEY=... ANTHROPIC_API_KEY=... PREVIEW_DIR=samples \
            python scripts/aerial_samples.py STATE_DIR [COUNT]
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.aerial import aerial_for_candidate


async def main(state_dir: Path, count: int) -> int:
    def rows(table: str) -> list[dict]:
        return [json.loads(x) for x in (state_dir / f"{table}.jsonl").read_text().splitlines()]

    names = {c["id"]: c["place_name"] for c in rows("candidates")}
    briefs = {r["candidate_id"]: r["raw_research"] for r in rows("research")}
    posted = [p["candidate_id"] for p in rows("posts") if not p["dry_run"]]

    async def draw(candidate_id: int) -> Path | None:
        async def brief(*_args) -> str:
            return briefs[candidate_id]

        # Stands in for the database, which the step asks only for the place's brief
        return await aerial_for_candidate(
            SimpleNamespace(fetchval=brief), candidate_id, names[candidate_id]
        )

    made = [p for p in await asyncio.gather(*map(draw, posted[-count:])) if p]
    print(f"{len(made)} of {count} pictures made")
    return 0 if len(made) == count else 1


if __name__ == "__main__":
    raise SystemExit(
        asyncio.run(main(Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 3))
    )
