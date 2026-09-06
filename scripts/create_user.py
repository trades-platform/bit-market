"""CLI script to create a user interactively."""

import asyncio
import getpass

# Run-from-anywhere: make the repo root importable when the script is
# invoked by path (.venv/bin/python scripts/x.py) — python only puts the
# script's own directory on sys.path, so `app` would not resolve.
import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

from app.core.database import async_session
from app.crud.user import create_user


async def main() -> None:
    username = input("Username: ").strip()
    if not username:
        print("Username cannot be empty")
        return

    password = getpass.getpass("Password: ")
    if not password:
        print("Password cannot be empty")
        return

    async with async_session() as session:
        user = await create_user(session, username, password)
        print(f"User '{user.username}' created successfully (id={user.id})")


if __name__ == "__main__":
    asyncio.run(main())
