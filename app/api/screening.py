from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Principal, get_current_user, require_write
from app.core.database import get_db
from app.crud import screen_preset as preset_crud
from app.crud.exceptions import ConflictError
from app.models.screen_preset import ScreenPreset
from app.core.markets import SCREEN_MARKETS
from app.models.user import User
from app.models.instrument import InstrumentType
from app.services.screening import ScreeningService
from app.services.screening.service import ScreenJobSpec
from app.services.screening.provider import SUPPORTED_FREQUENCIES

router = APIRouter(prefix="/screening", tags=["screening"])

# Screening pages a preset can be scoped to.
ScreenPage = Literal["stock", "futures", "etf", "sector"]

_service = ScreeningService()

# Display labels for the supported K-line frequencies.
_FREQUENCY_LABELS = {
    "1m": "1分钟",
    "5m": "5分钟",
    "15m": "15分钟",
    "30m": "30分钟",
    "60m": "60分钟",
    "2h": "120分钟",
    "1d": "日线",
    "1w": "周线",
    "1M": "月线",
}


class ScreenRequest(BaseModel):
    group_ids: list[int] = Field(default_factory=list)
    screener: str = Field(min_length=1)
    frequency: str = Field(default="1d")
    params: dict[str, Any] = Field(default_factory=dict)
    # When set, screen every instrument of this type (including ungrouped ones)
    # instead of resolving from ``group_ids``.
    instrument_type: InstrumentType | None = None
    # Narrows a futures screen to one category; ignored for non-futures scopes.
    futures_category: Literal["index", "continuous", "main"] | None = None
    # Ad-hoc code list to screen directly (e.g. ETF constituents, sector boards),
    # bypassing group/type resolution. Names default to the code; the caller enriches.
    codes: list[str] = Field(default_factory=list)
    # Routing domain for ``codes`` — A-share 板块 domains (TDX-only) or equity
    # markets (cn_stock/hk_stock/us_stock). Lets a board name (e.g. 半导体) or
    # HK/US ETF constituent resolve instead of being skipped or routed wrong.
    market: str | None = None

    @model_validator(mode="after")
    def _require_scope(self) -> "ScreenRequest":
        if self.instrument_type is None and not self.group_ids and not self.codes:
            raise ValueError("Provide group_ids, instrument_type, or codes")
        if self.market is not None and self.market not in SCREEN_MARKETS:
            raise ValueError(
                f"unsupported market '{self.market}'; expected one of "
                f"{sorted(SCREEN_MARKETS)}"
            )
        return self


class ScreenResultResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    score: float
    snapshot: dict[str, Any]


class ScreenRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    screener: str
    frequency: str
    results: list[ScreenResultResponse]
    skipped: list[str]
    evaluated: int


class ScreenJobRequest(BaseModel):
    screener: str = Field(min_length=1)
    frequency: str = Field(default="1d")
    params: dict[str, Any] = Field(default_factory=dict)
    # Opaque client correlation id echoed back on the matching result item so
    # the caller can map outcomes to columns without relying on order.
    key: str | None = None


class ScreenBatchRequest(BaseModel):
    group_ids: list[int] = Field(default_factory=list)
    instrument_type: InstrumentType | None = None
    futures_category: Literal["index", "continuous", "main"] | None = None
    codes: list[str] = Field(default_factory=list)
    # Routing domain for ``codes`` — A-share 板块 domains (TDX-only) or equity
    # markets. Lets 板块 boards (e.g. 半导体) resolve to the tdx backend instead
    # of the default chain. Mirrors ``ScreenRequest.market``.
    market: str | None = None
    jobs: list[ScreenJobRequest] = Field(min_length=1)

    @model_validator(mode="after")
    def _require_scope(self) -> "ScreenBatchRequest":
        if self.instrument_type is None and not self.group_ids and not self.codes:
            raise ValueError("Provide group_ids, instrument_type, or codes")
        if self.market is not None and self.market not in SCREEN_MARKETS:
            raise ValueError(
                f"unsupported market '{self.market}'; expected one of "
                f"{sorted(SCREEN_MARKETS)}"
            )
        return self


class ScreenBatchItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str | None = None
    screener: str
    frequency: str
    run: ScreenRunResponse | None = None
    error: str | None = None


class ScreenBatchResponse(BaseModel):
    items: list[ScreenBatchItem]


class FrequencyOption(BaseModel):
    value: str
    label: str


class ScreenerParamSpec(BaseModel):
    name: str
    label: str
    type: str
    default: Any = None
    min: float | None = None
    max: float | None = None
    help: str | None = None
    options: list[dict[str, Any]] | None = None


class ScreenerDescriptor(BaseModel):
    name: str
    label: str
    description: str
    params: list[ScreenerParamSpec]
    # Allowed request frequencies for a single-frequency screener; empty means
    # all catalog frequencies are accepted.
    supported_frequencies: list[str] = Field(default_factory=list)
    # Fixed frequencies a multi-frequency screener evaluates together; empty for
    # ordinary single-frequency screeners (which honor the request frequency).
    frequencies: list[str] = Field(default_factory=list)


class ScreenerCatalog(BaseModel):
    screeners: list[ScreenerDescriptor]
    frequencies: list[FrequencyOption]


@router.get("/screeners", response_model=ScreenerCatalog)
async def list_screeners(user: User = Depends(get_current_user)):
    return {
        "screeners": _service.describe_screeners(),
        "frequencies": [
            {"value": value, "label": _FREQUENCY_LABELS.get(value, value)}
            for value in SUPPORTED_FREQUENCIES
        ],
    }


@router.post("/run", response_model=ScreenRunResponse)
async def run_screen(
    body: ScreenRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        run = await _service.run(
            db,
            user.id,
            body.group_ids,
            body.screener,
            body.params,
            body.frequency,
            body.instrument_type,
            body.futures_category,
            codes=body.codes,
            market=body.market,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return run


@router.post("/run-batch", response_model=ScreenBatchResponse)
async def run_screen_batch(
    body: ScreenBatchRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Run many screener jobs over one shared scope and data fetch.

    Equivalent to issuing several ``/run`` calls but far cheaper: the scope is
    resolved once and each distinct frequency is fetched and deserialized once,
    then shared across every job. Per-job validation errors are reported inline
    (``item.error``) so one bad job never fails the batch. Items are returned in
    request order, each echoing the job's ``key``.
    """
    outcomes = await _service.run_batch(
        db,
        user.id,
        body.group_ids,
        [ScreenJobSpec(job.screener, job.frequency, job.params) for job in body.jobs],
        body.instrument_type,
        body.futures_category,
        codes=body.codes,
        market=body.market,
    )
    items = [
        ScreenBatchItem(
            key=job.key,
            screener=outcome.screener,
            frequency=outcome.frequency,
            run=outcome.run,
            error=outcome.error,
        )
        for job, outcome in zip(body.jobs, outcomes)
    ]
    return {"items": items}


# --- Screening presets ----------------------------------------------------


class ScreenPresetCreate(BaseModel):
    page: ScreenPage
    name: str = Field(min_length=1, max_length=255)
    conditions: list[Any] = Field(default_factory=list)


class ScreenPresetUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    conditions: list[Any] | None = None


class ScreenPresetResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    page: str
    name: str
    conditions: list[Any]


def _preset_response(preset: ScreenPreset) -> ScreenPresetResponse:
    return ScreenPresetResponse(
        id=preset.id,
        page=preset.page,
        name=preset.name,
        conditions=preset.conditions,
    )


@router.get("/presets", response_model=list[ScreenPresetResponse])
async def list_screen_presets(
    page: ScreenPage = Query(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    presets = await preset_crud.list_presets(db, user.id, page)
    return [_preset_response(p) for p in presets]


@router.post(
    "/presets",
    response_model=ScreenPresetResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_write)],
)
async def create_screen_preset(
    body: ScreenPresetCreate,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_write),
):
    try:
        preset = await preset_crud.create_preset(
            db, principal.user.id, body.page, body.name, body.conditions
        )
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return _preset_response(preset)


@router.put(
    "/presets/{preset_id}",
    response_model=ScreenPresetResponse,
    dependencies=[Depends(require_write)],
)
async def update_screen_preset(
    preset_id: int,
    body: ScreenPresetUpdate,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_write),
):
    preset = await preset_crud.get_preset(db, principal.user.id, preset_id)
    if preset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found"
        )
    try:
        preset = await preset_crud.update_preset(
            db, preset, name=body.name, conditions=body.conditions
        )
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return _preset_response(preset)


@router.delete(
    "/presets/{preset_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_write)],
)
async def delete_screen_preset(
    preset_id: int,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_write),
):
    preset = await preset_crud.get_preset(db, principal.user.id, preset_id)
    if preset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found"
        )
    await preset_crud.delete_preset(db, preset)
