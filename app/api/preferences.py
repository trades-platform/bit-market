"""Per-user chart preferences: read the effective document, replace it whole.

``GET`` never creates a row — a user with no stored document gets the
application defaults with ``stored=false`` (which is also the client's
one-time-adoption signal: a device still holding pre-sync local
preferences pushes them up when it sees ``stored=false``). ``PUT``
replaces the whole document, last write wins; writes carrying an older
schema generation are migrated server-side, writes from a newer
generation are rejected so a stale client cannot regress the document.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.chart_preference import ChartPreference
from app.models.user import User
from app.services.chart_prefs import (
    SCHEMA_VERSION,
    ChartPrefsDocument,
    default_document,
    migrate,
)

router = APIRouter(prefix="/preferences", tags=["preferences"])


class ChartPrefsResponse(ChartPrefsDocument):
    stored: bool


def _response(stored: bool, version: int, document: dict) -> ChartPrefsResponse:
    return ChartPrefsResponse(
        stored=stored,
        version=version,
        intervals=document["intervals"],
        config=document["config"],
        gridCols=document["gridCols"],
        gridInterval=document["gridInterval"],
    )


@router.get("/chart", response_model=ChartPrefsResponse)
async def get_chart_preferences(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChartPrefsResponse:
    """The user's chart preferences, or the defaults when none stored yet."""
    row = (
        await db.execute(
            select(ChartPreference).where(ChartPreference.user_id == current_user.id)
        )
    ).scalar_one_or_none()
    if row is None:
        return _response(False, SCHEMA_VERSION, default_document())
    version, document = migrate(row.version, row.document)
    if version != row.version or document != row.document:
        # Migrations persist on read so the work happens once, not per GET.
        row.version, row.document = version, document
        await db.commit()
    return _response(True, version, document)


@router.put("/chart", response_model=ChartPrefsResponse)
async def put_chart_preferences(
    body: ChartPrefsDocument,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChartPrefsResponse:
    """Replace the user's whole preferences document (last write wins)."""
    if body.version > SCHEMA_VERSION:
        raise HTTPException(
            status_code=422,
            detail=f"unsupported preferences schema version {body.version} "
            f"(server is on {SCHEMA_VERSION})",
        )
    # Older generations are accepted (the adoption path pushes them) and
    # migrated forward before storage.
    version, document = migrate(
        body.version,
        {
            "intervals": body.intervals,
            "config": body.config.model_dump(),
            "gridCols": body.gridCols,
            "gridInterval": body.gridInterval,
        },
    )
    row = (
        await db.execute(
            select(ChartPreference).where(ChartPreference.user_id == current_user.id)
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(ChartPreference(user_id=current_user.id, version=version, document=document))
    else:
        row.version, row.document = version, document
    await db.commit()
    return _response(True, version, document)
