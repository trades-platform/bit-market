"""Zlib-compressed compact UTF-8 JSON SQLAlchemy column type."""

from __future__ import annotations

import json
import zlib
from typing import Any

from sqlalchemy import LargeBinary
from sqlalchemy.types import TypeDecorator

from app.services.strategy.momentum.jsonable import to_jsonable


def dumps_compressed_json(value: Any, *, level: int = 6) -> bytes:
    """Serialize ``value`` as compact UTF-8 JSON and zlib-compress it.

    Non-finite floats (NaN/Infinity) are normalised via :func:`to_jsonable` if
    strict ``json.dumps(..., allow_nan=False)`` fails.
    """
    try:
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError):
        raw = json.dumps(to_jsonable(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return zlib.compress(raw.encode("utf-8"), level=level)


def loads_compressed_json(value: Any) -> Any:
    """Decode a zlib-compressed JSON BLOB (or raw JSON text / already-decoded value)."""
    if value is None:
        return None
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        try:
            text = zlib.decompress(raw).decode("utf-8")
        except zlib.error:
            text = raw.decode("utf-8")
        return json.loads(text)
    if isinstance(value, str):
        return json.loads(value)
    return value


class CompressedJSON(TypeDecorator):
    """Stores JSON values as zlib-compressed compact UTF-8 BLOBs.

    Reads both compressed ``bytes`` and legacy raw JSON ``str`` transparently.
    """

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> bytes | None:
        if value is None:
            return None
        return dumps_compressed_json(value)

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        return loads_compressed_json(value)
