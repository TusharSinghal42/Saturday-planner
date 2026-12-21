"""The web server: serves the page and streams the agent's steps to it."""

import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from app.agent import run_agent
from app.guardrails import allow_request
from app.schemas import Event

INDEX = Path(__file__).parent.parent / "static" / "index.html"

app = FastAPI(title="Perfect Saturday Planner")

Tag = Annotated[str, StringConstraints(max_length=60)]


class PlanRequest(BaseModel):
    # The length limits stop someone burning our free-tier quota with huge input.
    text: str = Field(default="", max_length=1000)
    city: str | None = Field(default=None, max_length=80)
    budget: int | None = Field(default=None, ge=0, le=1_000_000)
    hours: float | None = Field(default=None, gt=0, le=24)
    available_time: str | None = Field(default=None, max_length=40)  # e.g. "4 hours"
    mood: str = Field(default="", max_length=200)
    interests: list[Tag] = Field(default_factory=list, max_length=10)
    constraints: list[Tag] = Field(default_factory=list, max_length=10)
    exclude: list[Annotated[str, StringConstraints(max_length=200)]] = Field(
        default_factory=list, max_length=100
    )  # places already suggested

    def to_agent_input(self) -> dict:
        data = self.model_dump(exclude={"available_time"})
        if data["hours"] is None and self.available_time:
            number = re.search(r"\d+(\.\d+)?", self.available_time)
            if number and 0 < float(number.group()) <= 24:
                data["hours"] = float(number.group())
        return data


def stream(request: PlanRequest) -> Iterator[str]:
    """Each event is sent as soon as it happens, in Server-Sent Events format."""
    try:
        for event in run_agent(request.to_agent_input()):
            yield f"data: {event.model_dump_json()}\n\n"
    except Exception:
        # Log the detail for us; show the user something calm.
        logging.exception("Agent failed")
        error = Event(type="error", message="Something went wrong on our side. Please try again.")
        yield f"data: {error.model_dump_json()}\n\n"


@app.post("/api/plan")
def plan(body: PlanRequest, request: Request) -> StreamingResponse:
    # Behind a host's proxy, the visitor's address arrives in this header.
    forwarded = request.headers.get("x-forwarded-for", "")
    visitor = forwarded.split(",")[0].strip() or (request.client.host if request.client else "")
    if not allow_request(visitor):
        raise HTTPException(status_code=429, detail="Too many requests")
    return StreamingResponse(
        stream(body),
        media_type="text/event-stream",
        # Ask proxies not to hold events back.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/")
def home() -> FileResponse:
    return FileResponse(INDEX)


@app.get("/healthz")
def health() -> dict:
    return {"ok": True}
