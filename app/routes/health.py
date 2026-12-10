from typing import Literal

from fastapi import APIRouter

from app.schemas import APIModel

router = APIRouter(tags=["health"])


class HealthResponse(APIModel):
    status: Literal["ok"]


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok")
