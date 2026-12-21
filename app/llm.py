"""The only file that talks to Gemini. Built to be gentle on the free tier."""

import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from functools import lru_cache
from typing import TypeVar

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

# Each model has its own quota and load, so the later ones are spares.
MODELS = os.getenv("GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.5-flash,gemini-3.1-flash-lite").split(",")
HEDGE_AFTER_S = 3  # a healthy reply takes about 1s, so by now something is wrong
DEADLINE_S = 12  # the longest we make the user wait
HTTP_TIMEOUT_MS = 15_000  # cleans up abandoned requests

T = TypeVar("T", bound=BaseModel)
_pool = ThreadPoolExecutor(max_workers=8)


class LLMError(Exception):
    """Gemini could not give us a usable answer."""


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    if not os.getenv("GEMINI_API_KEY"):
        raise LLMError("GEMINI_API_KEY is not set")
    return genai.Client(http_options=types.HttpOptions(timeout=HTTP_TIMEOUT_MS))


def _call(model: str, prompt: str, schema: type[BaseModel]) -> str:
    response = _client().models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_json_schema=schema.model_json_schema(),
            temperature=0.4,
        ),
    )
    # Raises if the shape is wrong, so a bad answer is never used or cached.
    schema.model_validate_json(response.text or "")
    return response.text


def _reason(error: Exception) -> str:
    if isinstance(error, errors.APIError):
        return "free-tier limit reached" if error.code == 429 else f"API error {error.code}"
    if isinstance(error, ValidationError):
        return "the answer had the wrong shape"
    return str(error) if isinstance(error, LLMError) else type(error).__name__


# Identical prompts reuse the earlier answer and cost no quota. Failures are not cached.
@lru_cache(maxsize=128)
def _ask(prompt: str, schema: type[BaseModel]) -> str:
    """Hedged request: if a model is slow or fails, start another and take the first answer."""
    queue = [*MODELS, MODELS[0]]  # the last entry is one more try, for brief outages
    running = set()
    reason = "no reply in time"
    deadline = time.monotonic() + DEADLINE_S

    while (remaining := deadline - time.monotonic()) > 0 and (queue or running):
        if queue:
            running.add(_pool.submit(_call, queue.pop(0), prompt, schema))
        done, running = wait(
            running,
            timeout=min(HEDGE_AFTER_S, remaining) if queue else remaining,
            return_when=FIRST_COMPLETED,
        )
        for future in done:
            if error := future.exception():
                reason = _reason(error)
            else:
                return future.result()
    raise LLMError(reason)


def ask_json(prompt: str, schema: type[T]) -> T:
    """Send a prompt, get back an instance of `schema`."""
    return schema.model_validate_json(_ask(prompt, schema))
