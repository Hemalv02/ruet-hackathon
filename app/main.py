from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from openai import AsyncOpenAI

from app.exchanges import ExchangeLog, ExchangeMiddleware
from app.log_config import configure_logging
from app.repositories.rule_cache import FileRuleCache
from app.repositories.sessions import InMemorySessionRepository
from app.routes.decide import router as decide_router
from app.routes.health import router as health_router
from app.services.bank import BankService
from app.services.compiler.llm import OpenAIRuleTranslator
from app.services.compiler.prompt import PROMPT_VERSION
from app.services.compiler.service import RuleCompilerService
from app.services.decide import DecideService
from app.services.facts import FactService
from app.services.rule_engine import RuleEngine
from app.services.validation import EventValidator
from app.settings import Settings

settings = Settings()
configure_logging(settings.log_level)
exchange_log = ExchangeLog(settings.exchange_log_path) if settings.capture_exchanges else None


def build_decide_service(client: AsyncOpenAI | None) -> DecideService:
    compiler = None
    if client is not None:
        translator = OpenAIRuleTranslator(
            client,
            model=settings.rule_strong_model,
            reasoning_effort=settings.rule_strong_effort,
            timeout_seconds=settings.openai_timeout_seconds,
        )
        cache = FileRuleCache(
            f"{PROMPT_VERSION}:{settings.rule_fast_model}:{settings.rule_strong_model}", settings.rule_cache_path
        )
        compiler = RuleCompilerService(
            translator,
            cache,
            fast_samples=settings.rule_fast_samples,
            strong_samples=settings.rule_strong_samples,
            max_strong_calls=settings.rule_max_strong_calls,
            fast_model=settings.rule_fast_model,
            fast_effort=settings.rule_fast_effort,
            strong_model=settings.rule_strong_model,
            strong_effort=settings.rule_strong_effort,
            rule_deadline_seconds=settings.rule_deadline_seconds,
        )
    return DecideService(
        InMemorySessionRepository(),
        EventValidator(),
        BankService(FactService(), RuleEngine()),
        compiler=compiler,
        compile_wait_seconds=settings.compile_wait_seconds,
        response_deadline_seconds=settings.response_deadline_seconds,
    )


@asynccontextmanager
async def lifespan(api: FastAPI) -> AsyncIterator[None]:
    if exchange_log is not None:
        exchange_log.prepare()

    api.state.settings = settings
    api.state.openai_client = None
    api_key = settings.openai_api_key.get_secret_value()
    if not api_key:
        api.state.decide_service = build_decide_service(None)
        yield
        return

    async with AsyncOpenAI(
        api_key=api_key,
        base_url=str(settings.openai_base_url),
        timeout=settings.openai_timeout_seconds,
        max_retries=1,
    ) as client:
        api.state.openai_client = client
        api.state.decide_service = build_decide_service(client)
        yield


api = FastAPI(title="Night Watch", lifespan=lifespan)


@api.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    try:
        return await request_validation_exception_handler(request, exc)
    except ValueError:
        detail = [
            {"type": error["type"], "loc": error["loc"], "msg": error["msg"]}
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": detail})


api.include_router(health_router)
api.include_router(decide_router)
app = ExchangeMiddleware(api, exchange_log)
