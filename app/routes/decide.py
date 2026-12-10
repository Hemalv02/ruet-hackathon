from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.services.decide import DecideService

router = APIRouter(tags=["decide"])


def get_decide_service(request: Request) -> DecideService:
    return request.app.state.decide_service


DecideServiceDep = Annotated[DecideService, Depends(get_decide_service)]


@router.post("/decide")
async def decide(request: Request, service: DecideServiceDep) -> JSONResponse:
    status, body = await service.handle(await request.body())
    return JSONResponse(status_code=status, content=body)
