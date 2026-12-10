from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import httpx2
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from openai import AsyncOpenAI

from app.exchanges import ExchangeLog, ExchangeMiddleware
from app.ingress import DecideIngressMiddleware
from app.log_config import configure_logging
from app.repositories.rule_cache import FileRuleCache, InMemoryRuleCache
from app.repositories.sessions import SQLiteSessionRepository
from app.routes.decide import router as decide_router
from app.routes.health import router as health_router
from app.services.bank import BankService
from app.services.compiler.anthropic import HAIKU, AnthropicRuleTranslator
from app.services.compiler.budget import OpenAIRequestBudget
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
exchange_log = (
    ExchangeLog(
        settings.exchange_log_path,
        max_bytes=settings.exchange_log_max_bytes,
        backups=settings.exchange_log_backups,
    )
    if settings.capture_exchanges
    else None
)


def build_decide_service(client: AsyncOpenAI | None, anthropic: httpx2.AsyncClient | None = None) -> DecideService:
    fast_model = HAIKU if anthropic is not None else settings.rule_fast_model
    strong_model = HAIKU if anthropic is not None else settings.rule_strong_model
    namespace = f"{PROMPT_VERSION}:{fast_model}:{strong_model}"
    translator = None
    cache = (
        FileRuleCache(namespace, settings.rule_cache_path)
        if client is not None or anthropic is not None or settings.rule_cache_path.is_file()
        else InMemoryRuleCache(namespace)
    )
    if anthropic is not None:
        translator = AnthropicRuleTranslator(
            anthropic,
            OpenAIRequestBudget(
                settings.anthropic_budget_path,
                settings.anthropic_requests_per_minute,
                settings.anthropic_requests_per_day,
                settings.anthropic_tokens_per_minute,
                settings.anthropic_spend_limit_usd,
            ),
        )
    elif client is not None:
        translator = OpenAIRuleTranslator(
            client,
            model=settings.rule_strong_model,
            reasoning_effort=settings.rule_strong_effort,
            timeout_seconds=settings.openai_timeout_seconds,
            budget=OpenAIRequestBudget(
                settings.openai_budget_path,
                settings.openai_requests_per_minute,
                settings.openai_requests_per_day,
                settings.openai_tokens_per_minute,
                settings.openai_spend_limit_usd,
            ),
            max_output_tokens=settings.openai_max_output_tokens,
        )
    compiler = RuleCompilerService(
        translator,
        cache,
        fast_samples=settings.rule_fast_samples,
        strong_samples=1 if anthropic is not None else settings.rule_strong_samples,
        max_strong_calls=1 if anthropic is not None else settings.rule_max_strong_calls,
        fast_model=fast_model,
        fast_effort=settings.rule_fast_effort,
        strong_model=strong_model,
        strong_effort=settings.rule_strong_effort,
        rule_deadline_seconds=settings.rule_deadline_seconds,
        max_pending_rules=settings.rule_max_pending,
        batch_effort=settings.rule_batch_effort,
        batching=settings.rule_batching,
        max_concurrency=settings.rule_max_concurrency,
    )
    return DecideService(
        SQLiteSessionRepository(
            settings.session_db_path,
            active_idle_ttl_seconds=settings.session_active_idle_seconds,
            completed_ttl_seconds=settings.session_completed_retention_seconds,
            max_active_sessions=settings.session_max_active,
            max_completed_sessions=settings.session_max_completed,
            max_database_bytes=settings.session_db_max_bytes,
        ),
        EventValidator(),
        BankService(FactService(), RuleEngine()),
        compiler=compiler,
        compile_wait_seconds=settings.compile_wait_seconds,
        response_deadline_seconds=settings.response_deadline_seconds,
        max_events_per_session=settings.session_max_events,
    )


@asynccontextmanager
async def lifespan(api: FastAPI) -> AsyncIterator[None]:
    async with AsyncExitStack() as resources:
        if exchange_log is not None:
            await resources.enter_async_context(exchange_log.running())
        api.state.settings = settings
        api_key = settings.openai_api_key.get_secret_value()
        anthropic_key = settings.anthropic_api_key.get_secret_value()
        client = None
        anthropic = None
        if settings.anthropic_rule_translation_enabled and anthropic_key:
            anthropic = await resources.enter_async_context(httpx2.AsyncClient(
                base_url="https://api.anthropic.com",
                headers={"authorization": f"Bearer {anthropic_key}", "anthropic-version": "2026-10-21"},
                timeout=settings.rule_deadline_seconds,
                follow_redirects=False,
                trust_env=False,
            ))
        elif settings.openai_rule_translation_enabled and api_key:
            client = await resources.enter_async_context(
                AsyncOpenAI(
                    api_key=api_key,
                    base_url=str(settings.openai_base_url),
                    timeout=settings.openai_timeout_seconds,
                    max_retries=0,
                )
            )
        api.state.openai_client = client
        service = build_decide_service(client, anthropic)
        if isinstance(service.compiler, RuleCompilerService):
            resources.push_async_callback(service.compiler.close)
        resources.push_async_callback(service.close)
        api.state.decide_service = service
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
app = ExchangeMiddleware(
    DecideIngressMiddleware(
        api,
        auth_token=settings.decide_auth_token.get_secret_value(),
        max_body_bytes=settings.decide_max_body_bytes,
        body_timeout_seconds=settings.decide_body_timeout_seconds,
        max_in_flight=settings.decide_max_in_flight,
    ),
    exchange_log,
    body_capture_limit=settings.decide_max_body_bytes if settings.exchange_capture_bodies else 0,
)
