"""Instrument trend-analysis endpoint."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.instrument import InstrumentType
from app.models.user import User
from app.services.analysis import AnalysisService

router = APIRouter(prefix="/analysis", tags=["analysis"])

_service = AnalysisService()


class AnalysisRequest(BaseModel):
    group_ids: list[int] = Field(default_factory=list)
    # When set, analyse every instrument of this type (including ungrouped ones)
    # instead of resolving from ``group_ids``.
    instrument_type: InstrumentType | None = None

    @model_validator(mode="after")
    def _require_scope(self) -> "AnalysisRequest":
        if self.instrument_type is None and not self.group_ids:
            raise ValueError("Provide group_ids or instrument_type")
        return self


class AnalysisResultResponse(BaseModel):
    code: str
    name: str
    short_score: float
    long_score: float
    group: int
    snapshot: dict[str, Any]


class AnalysisRunResponse(BaseModel):
    results: list[AnalysisResultResponse]
    skipped: list[str]


@router.post("/run", response_model=AnalysisRunResponse)
async def run_analysis(
    body: AnalysisRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        run = await _service.run(
            db,
            user.id,
            body.group_ids,
            body.instrument_type,
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return run
