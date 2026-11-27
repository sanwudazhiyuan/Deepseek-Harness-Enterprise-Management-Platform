from __future__ import annotations

import argparse
import asyncio
import getpass

from sqlalchemy import select

from platform_api.security.passwords import hash_password
from platform_api.services.audit import record
from platform_core.config import get_config
from platform_core.db import make_engine, make_sessionmaker
from platform_core.models import User


async def create_admin(username: str, password: str) -> int:
    cfg = get_config()
    engine = make_engine(cfg.database_url)
    sessionmaker = make_sessionmaker(engine)
    try:
        async with sessionmaker() as db:
            if await db.scalar(select(User).where(User.username == username)) is not None:
                print(f"user {username} already exists")
                return 1
            user = User(
                username=username,
                display_name="Administrator",
                password_hash=hash_password(password),
                role="admin",
                must_change_password=True,
            )
            db.add(user)
            await db.flush()
            await record(
                db,
                action="user.bootstrap_admin",
                actor_type="system",
                target_type="user",
                target_id=str(user.id),
                detail={"username": user.username, "source": "cli"},
            )
            await db.commit()
    finally:
        await engine.dispose()
    print(f"created admin {username}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m platform_api.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    admin = sub.add_parser("create-admin")
    admin.add_argument("--username", default="admin")
    admin.add_argument("--password", default="")
    args = parser.parse_args()
    if args.command == "create-admin":
        password = args.password or getpass.getpass("password: ")
        return asyncio.run(create_admin(args.username, password))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
