"""CLI script to create a user interactively."""

import asyncio
import getpass

from sqlalchemy.ext.asyncio import AsyncSession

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
