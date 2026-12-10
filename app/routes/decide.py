from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app.schemas.responses import encode_http_body
from app.services.decide import DecideService

router = APIRouter(tags=["decide"])


async def get_decide_service(request: Request) -> DecideService:
    return request.app.state.decide_service


DecideServiceDep = Annotated[DecideService, Depends(get_decide_service)]


@router.post("/decide")
async def decide(request: Request, service: DecideServiceDep) -> Response:
    arrived = getattr(request.state, "ingress_arrived_at", None)
    status, body = await service.handle(await request.body(), arrived=arrived)
    return Response(encode_http_body(body), status_code=status, media_type="application/json")
