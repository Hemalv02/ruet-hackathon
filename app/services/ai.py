from typing import Annotated

from fastapi import Depends, HTTPException, Request
from openai import AsyncOpenAI


def get_openai_client(request: Request) -> AsyncOpenAI:
    client = request.app.state.openai_client
    if client is None:
        raise HTTPException(status_code=503, detail="OpenAI is not configured")
    return client


OpenAIClient = Annotated[AsyncOpenAI, Depends(get_openai_client)]
