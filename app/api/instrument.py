from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, require_write
from app.core.database import get_db
from app.crud import instrument as instrument_crud
from app.crud.exceptions import ConflictError
from app.models.instrument import InstrumentType
from app.models.user import User
from app.services.instrument_import import (
    delete_index_constituents,
    import_index_constituents,
    import_sector_constituents,
)

router = APIRouter(prefix="/instruments", tags=["instruments"])


class InstrumentCreate(BaseModel):
    type: InstrumentType
    code: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=255)


class InstrumentUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class InstrumentResponse(BaseModel):
    id: int
    type: InstrumentType
    code: str
    name: str

    model_config = {"from_attributes": True}


class InstrumentTypeCountResponse(BaseModel):
    type: InstrumentType
    count: int


class InstrumentPageResponse(BaseModel):
    items: list[InstrumentResponse]
    total: int
    page: int
    page_size: int
    type_counts: list[InstrumentTypeCountResponse]


# Curated A-share indices offered by the one-click import dropdown. ``code`` is
# the identifier passed to core-data (the index name); resolved by name or
# numeric code equivalently. Served via cn_index (TDX first, eastmoney fallback).
_IMPORTABLE_INDICES: list[dict[str, str]] = [
    {"code": "科创50", "name": "科创50"},
    {"code": "沪深300", "name": "沪深300"},
    {"code": "上证50", "name": "上证50"},
    {"code": "创业板指", "name": "创业板指"},
    {"code": "科创100", "name": "科创100"},
    {"code": "中证1000", "name": "中证1000"},
    {"code": "中证A500", "name": "中证A500"},
    {"code": "北证50", "name": "北证50"},
]

# Markets whose constituents the import can pull. Constituents are stored as
# cn_stock regardless, so this is the source domain (index universe) only.
_IMPORT_INDEX_MARKETS = frozenset({"cn_index"})


class ImportIndexRequest(BaseModel):
    index: str = Field(min_length=1, max_length=64)
    market: str = "cn_index"
    group_name: str | None = Field(default=None, max_length=255)


class ImportedGroupInfo(BaseModel):
    # Local group shape to avoid a circular import with app.api.group.
    id: int
    type: InstrumentType
    name: str

    model_config = {"from_attributes": True}


class ImportIndexResponse(BaseModel):
    group: ImportedGroupInfo | None = None
    created: int
    skipped: int
    total: int


class ImportableIndex(BaseModel):
    code: str
    name: str


class DeleteIndexResponse(BaseModel):
    group: ImportedGroupInfo | None = None
    deleted: int
    kept: int
    total: int


@router.post(
    "",
    response_model=InstrumentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def create_instrument(
    body: InstrumentCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        return await instrument_crud.create_instrument(
            db, user.id, body.type, body.code, body.name
        )
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("", response_model=list[InstrumentResponse])
async def list_instruments(
    type: InstrumentType | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return await instrument_crud.list_instruments(db, user.id, type)


@router.get("/page", response_model=InstrumentPageResponse)
async def list_instruments_page(
    type: InstrumentType | None = None,
    q: str | None = None,
    group_filter: str = Query("all", pattern="^(all|none|\d+)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
    sort: Annotated[
        Literal["id", "relevance"],
        Query(description="id: by id (default); relevance: with q, best matches first"),
    ] = "id",
    prefer_type: Annotated[
        InstrumentType | None,
        Query(description="Within an ordering rank, rows of this type first (not a filter)"),
    ] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InstrumentPageResponse:
    page_result = await instrument_crud.list_instruments_page(
        db,
        user.id,
        type=type,
        query=q,
        group_filter=group_filter,
        page=page,
        page_size=page_size,
        sort=sort,
        prefer_type=prefer_type,
    )
    return InstrumentPageResponse(
        items=page_result.items,
        total=page_result.total,
        page=page_result.page,
        page_size=page_result.page_size,
        type_counts=[
            InstrumentTypeCountResponse(type=item.type, count=item.count)
            for item in page_result.type_counts
        ],
    )


@router.get("/import-index/options", response_model=list[ImportableIndex])
async def import_index_options(
    _: User = Depends(get_current_user),
) -> list[ImportableIndex]:
    """Curated list of A-share indices the import dropdown offers."""
    return [ImportableIndex(**item) for item in _IMPORTABLE_INDICES]


@router.post(
    "/import-index",
    response_model=ImportIndexResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def import_index(
    body: ImportIndexRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportIndexResponse:
    """One-click import of an index's constituents as cn_stock instruments.

    Fetches the index's constituents via core-data and idempotently creates a
    group named after the index plus a cn_stock instrument per constituent.
    Returns counts so the UI can report created vs already-existing.
    """
    if body.market not in _IMPORT_INDEX_MARKETS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unsupported market '{body.market}'",
        )
    summary = await import_index_constituents(
        db, user.id, body.index, body.market, body.group_name
    )
    return ImportIndexResponse(
        group=ImportedGroupInfo.model_validate(summary.group) if summary.group else None,
        created=summary.created,
        skipped=summary.skipped,
        total=summary.total,
    )


@router.post(
    "/import-sector-constituents",
    response_model=ImportIndexResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def import_sector(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ImportIndexResponse:
    """Import all 申万二级 boards' constituent stocks as cn_stock instruments.

    Each board's constituents are upserted and grouped by the board name (e.g.
    半导体, 银行), giving the user a ready-made classification. Returns aggregate
    counts; ``group`` is ``None`` (multiple groups created, one per board).
    """
    summary = await import_sector_constituents(db, user.id)
    return ImportIndexResponse(
        group=None,
        created=summary.created,
        skipped=summary.skipped,
        total=summary.total,
    )


@router.delete(
    "/import-index",
    response_model=DeleteIndexResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_write)],
)
async def delete_index(
    index: str = Query(..., min_length=1, max_length=64),
    group_name: str | None = Query(default=None, max_length=255),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> DeleteIndexResponse:
    """Tear down an index's tracking.

    Deletes the index's cn_stock group and only the member instruments that
    belong exclusively to it; members shared with other groups are preserved.
    Returns counts so the UI can report deleted vs kept.
    """
    summary = await delete_index_constituents(db, user.id, index, group_name)
    return DeleteIndexResponse(
        group=ImportedGroupInfo.model_validate(summary.group) if summary.group else None,
        deleted=summary.deleted,
        kept=summary.kept,
        total=summary.total,
    )


@router.get("/{instrument_id}", response_model=InstrumentResponse)
async def get_instrument(
    instrument_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    instrument = await instrument_crud.get_instrument(db, user.id, instrument_id)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found"
        )
    return instrument


@router.put(
    "/{instrument_id}",
    response_model=InstrumentResponse,
    dependencies=[Depends(require_write)],
)
async def update_instrument(
    instrument_id: int,
    body: InstrumentUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    instrument = await instrument_crud.get_instrument(db, user.id, instrument_id)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found"
        )
    return await instrument_crud.update_instrument(db, instrument, name=body.name)


@router.delete(
    "/{instrument_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_instrument(
    instrument_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    instrument = await instrument_crud.get_instrument(db, user.id, instrument_id)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Instrument not found"
        )
    await instrument_crud.delete_instrument(db, instrument)
