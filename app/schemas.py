"""Data shapes shared by every step of the pipeline."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

from app.guardrails import clean_output

# Text written by the model and shown to the user.
ModelText = Annotated[str, AfterValidator(clean_output)]


class Preferences(BaseModel):
    # Optional because the user may leave them out. Then we ask.
    city: str | None = None
    budget: int | None = Field(default=None, ge=0, le=1_000_000, description="Total budget in rupees")
    hours: float | None = Field(default=None, gt=0, le=24, description="Time available")
    mood: str = ""
    interests: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    on_topic: bool = True  # false when the message is not about planning an outing


class Place(BaseModel):
    id: str
    name: str
    category: Literal["activity", "food"]
    lat: float
    lon: float
    address: str = ""
    est_cost: int  # rupees per person, an estimate
    tags: list[str] = Field(default_factory=list)
    source: Literal["osm", "fallback"] = "fallback"


class Stop(BaseModel):
    # Only the id, no name or price: the model cannot invent either.
    place_id: str
    minutes: int = Field(gt=0)  # negative time would cheat the validator
    why: ModelText


class Plan(BaseModel):
    summary: ModelText
    stops: list[Stop] = Field(max_length=5)
    tradeoffs: ModelText = ""


class Estimate(BaseModel):
    total_cost: int  # places plus travel
    total_minutes: int  # stops plus travel
    travel_cost: int
    travel_minutes: int


class Event(BaseModel):
    """One message from the agent to the UI."""

    type: Literal["trace", "question", "plan", "message", "error"]
    message: str
    data: dict = Field(default_factory=dict)
