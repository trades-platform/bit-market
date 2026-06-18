from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.user import User
from app.models.instrument import InstrumentType
from app.services.screening import ScreeningService
from app.services.screening.provider import SUPPORTED_FREQUENCIES

router = APIRouter(prefix="/screening", tags=["screening"])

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
    # Ad-hoc code list to screen directly (e.g. ETF constituents), bypassing
    # group/type resolution. Names default to the code; the caller enriches.
    codes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_scope(self) -> "ScreenRequest":
        if self.instrument_type is None and not self.group_ids and not self.codes:
            raise ValueError("Provide group_ids, instrument_type, or codes")
        return self


class ScreenResultResponse(BaseModel):
    code: str
    name: str
    score: float
    snapshot: dict[str, Any]


class ScreenRunResponse(BaseModel):
    screener: str
    frequency: str
    results: list[ScreenResultResponse]
    skipped: list[str]
    evaluated: int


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
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return run
