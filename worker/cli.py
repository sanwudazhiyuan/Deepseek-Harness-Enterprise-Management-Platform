"""One-shot worker commands, for operators and for the acceptance smoke."""

from __future__ import annotations

import argparse
import asyncio
import json

from platform_core.config import get_config
from platform_core.db import make_engine, make_sessionmaker
from worker.archive import archive_all
from worker.quota import rollover_all


async def _run(command: str) -> int:
    config = get_config()
    engine = make_engine(config.database_url)
    try:
        sessionmaker = make_sessionmaker(engine)
        async with sessionmaker() as db:
            if command == "archive":
                result: dict[str, int] = await archive_all(db, config.data_root)
            elif command == "quota":
                result = {"projects": await rollover_all(db)}
            else:  # pragma: no cover - argparse constrains the values
                return 2
            await db.commit()
    finally:
        await engine.dispose()
    print(json.dumps(result))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one worker task and exit.")
    parser.add_argument("command", choices=["archive", "quota"])
    args = parser.parse_args()
    return asyncio.run(_run(args.command))


if __name__ == "__main__":
    raise SystemExit(main())
