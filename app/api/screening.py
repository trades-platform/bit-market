from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.user import User
from app.services.screening import ScreeningService
from app.services.screening.provider import SUPPORTED_FREQUENCIES

router = APIRouter(prefix="/screening", tags=["screening"])

_service = ScreeningService()

# Display labels for the supported K-line frequencies.
_FREQUENCY_LABELS = {"1d": "日线", "1w": "周线", "1M": "月线"}


class ScreenRequest(BaseModel):
    group_ids: list[int] = Field(min_length=1)
    screener: str = Field(min_length=1)
    frequency: str = Field(default="1d")
    params: dict[str, Any] = Field(default_factory=dict)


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
            db, user.id, body.group_ids, body.screener, body.params, body.frequency
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return run
