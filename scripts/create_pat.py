"""CLI script to mint a personal access token for an existing user.

The plaintext token is printed exactly once and is never stored.
"""

import argparse
import asyncio
import sys

# Run-from-anywhere: make the repo root importable when the script is
# invoked by path (.venv/bin/python scripts/x.py) — python only puts the
# script's own directory on sys.path, so `app` would not resolve.
import sys as _sys
from datetime import UTC, datetime, timedelta
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

from app.core.database import async_session
from app.crud.pat import create_pat
from app.crud.user import get_user_by_username


async def main() -> int:
    parser = argparse.ArgumentParser(description="Create a personal access token.")
    parser.add_argument("username", help="Username the token belongs to")
    parser.add_argument(
        "--name", default="cli", help="Human-readable token name (default: cli)"
    )
    parser.add_argument(
        "--scope",
        choices=["read", "write"],
        default="read",
        help="Token scope (default: read)",
    )
    parser.add_argument(
        "--expires-days",
        type=int,
        default=None,
        help="Optional expiry in days from now (default: never expires)",
    )
    args = parser.parse_args()

    expires_at: datetime | None = None
    if args.expires_days is not None:
        expires_at = (
            datetime.now(UTC) + timedelta(days=args.expires_days)
        ).replace(tzinfo=None)

    async with async_session() as session:
        user = await get_user_by_username(session, args.username)
        if user is None:
            print(f"User '{args.username}' does not exist", file=sys.stderr)
            return 1

        pat, token = await create_pat(
            session,
            user_id=user.id,
            name=args.name,
            scope=args.scope,
            expires_at=expires_at,
        )

    print(f"Token created for '{user.username}' (id={pat.id}, scope={pat.scopes})")
    print("Store this token now; it will not be shown again:")
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
