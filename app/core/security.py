import asyncio
import hashlib
import secrets

import bcrypt

# Personal access tokens are presented as bearer credentials and carry this
# literal prefix so the auth layer can dispatch PAT-vs-JWT without a DB lookup.
PAT_PREFIX = "bmpat_"

# Credential scopes. `read` may only call read endpoints; `write` is full access.
READ_SCOPE = "read"
WRITE_SCOPE = "write"
VALID_SCOPES = frozenset({READ_SCOPE, WRITE_SCOPE})


def validate_scope(scope: str) -> str:
    """Return the scope if recognized, else raise ValueError."""
    if scope not in VALID_SCOPES:
        raise ValueError(
            f"Invalid scope {scope!r}; expected one of {sorted(VALID_SCOPES)}"
        )
    return scope


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode(), hashed_password.encode())


async def averify_password(plain_password: str, hashed_password: str) -> bool:
    return await asyncio.to_thread(verify_password, plain_password, hashed_password)


def generate_pat() -> str:
    """Generate a new personal access token plaintext (shown to the user once)."""
    return f"{PAT_PREFIX}{secrets.token_urlsafe(32)}"


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest stored at rest for a PAT.

    PATs are high-entropy random secrets, so a fast cryptographic hash is
    appropriate and is verified on every request.
    """
    return hashlib.sha256(token.encode()).hexdigest()


def token_display_prefix(token: str) -> str:
    """Return the non-secret leading slice of a token, for listing/auditing."""
    return token[:10]
