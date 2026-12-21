"""The pipeline: calls the tools in order and reports each step."""

import logging
import time
from collections.abc import Iterator

from app import tools
from app.llm import LLMError
from app.schemas import Event


log = logging.getLogger(__name__)

MAX_ATTEMPTS = 2  # one try plus one retry, to save free-tier quota


def run_agent(raw_input: dict) -> Iterator[Event]:
    """Runs the pipeline, stamping each event with the time since the request began."""
    start = time.perf_counter()
    for event in _pipeline(raw_input):
        event.data["elapsed_ms"] = round((time.perf_counter() - start) * 1000)
        yield event


def _pipeline(raw_input: dict) -> Iterator[Event]:
    # A generator, so the UI can show each step as soon as it happens.
    yield Event(type="trace", message="Reading your preferences")
    try:
        prefs = tools.parse_preferences(raw_input)
    except LLMError as e:
        log.warning("Reading the message failed: %s", e)
        yield Event(type="question", message="Please fill in your city, budget and hours.")
        return

    if not prefs.on_topic:
        yield Event(
            type="message",
            message="I can only help plan your Saturday. Tell me your city, budget and how long you have.",
        )
        return

    questions = tools.missing_questions(prefs)
    if questions:
        yield Event(type="question", message=" ".join(questions))
        return

    yield Event(type="trace", message=f"Searching for places around {prefs.city}")
    try:
        exclude = set(raw_input.get("exclude") or [])
        places, warning = tools.find_places(prefs, exclude)
    except tools.CityNotFound:
        yield Event(type="error", message=f"I couldn't find a city called {prefs.city}. Check the spelling?")
        return
    if warning:
        log.warning(warning)
        if places:
            yield Event(type="trace", message="Choosing from our saved list of places")
    # Anything dearer than the whole budget can never be in the plan, so don't offer it.
    places = [p for p in places if p.est_cost <= prefs.budget]
    if not places:
        if exclude:
            # Better to say so than to show the same places again.
            message = "You've seen everything I can find for this. Try a different budget, interest or city."
            yield Event(type="message", message=message)
        else:
            yield Event(type="error", message=f"I couldn't find places in {prefs.city} for that budget.")
        return
    if exclude:
        yield Event(type="trace", message="Leaving out places you've already seen")
    yield Event(type="trace", message=f"Found {len(places)} places that fit your budget")

    best, best_cost = None, -1  # the valid plan that makes most of the budget
    feedback: list[str] = []
    rejected = None  # the last plan that broke a limit
    for attempt in range(1, MAX_ATTEMPTS + 1):
        yield Event(
            type="trace",
            message="Designing your plan" if attempt == 1 else "Refining your plan",
        )
        try:
            plan = tools.generate_plan(prefs, places, feedback)
        except LLMError as e:
            log.warning("Plan generation failed: %s", e)
            break

        yield Event(type="trace", message="Checking budget, time and diet")
        errors = tools.validate_plan(plan, places, prefs)
        if errors:
            # Users see calm progress; the exact reason goes to the log.
            log.warning("Plan rejected: %s", " ".join(errors))
            yield Event(type="trace", message="Adjusting to fit your budget and time")
            feedback, rejected = errors, plan
            continue

        yield Event(type="trace", message="Everything fits")
        cost = tools.estimate_cost(plan, places).total_cost
        if cost > best_cost:
            best, best_cost = plan, cost
        # Underspending is not an error, but it is worth one more try.
        enough = cost >= prefs.budget * tools.BUDGET_TARGET or prefs.budget < tools.SMALL_BUDGET
        if enough or attempt == MAX_ATTEMPTS:
            break
        yield Event(
            type="trace",
            message="Looking for more to do within your budget",
        )
        feedback = [tools.underspend_feedback(plan, places, prefs, cost)]

    plan = best
    if plan is None and rejected and (plan := tools.trim_plan(rejected, places, prefs)):
        yield Event(type="trace", message="Fine-tuning the stops to fit your budget")
    if plan is None:
        log.warning("Using the backup planner")
        yield Event(type="trace", message="Picking the best places for your budget")
        plan = tools.build_safe_plan(prefs, places)
        if not plan.stops:
            yield Event(
                type="error",
                message="Nothing fits those limits. Try a bigger budget or more time.",
            )
            return
    estimate = tools.estimate_cost(plan, places)

    # Names and prices come from our data, looked up by id.
    by_id = {p.id: p for p in places}
    stops, previous = [], None
    for s in plan.stops:
        place = by_id[s.place_id]
        travel = tools.travel_between(previous, place) if previous else None
        previous = place
        stops.append(
            {
                **s.model_dump(),
                "name": place.name,
                "cost": place.est_cost,
                "lat": place.lat,
                "lon": place.lon,
                "source": place.source,
                # Searching by name and address opens the place itself, not a bare pin.
                "map_query": place.address or f"{place.name}, {prefs.city}",
                "travel": {"minutes": travel[0], "cost": travel[1]} if travel else None,
            }
        )
    yield Event(
        type="plan",
        message=plan.summary,
        data={
            "stops": stops,
            "estimate": estimate.model_dump(),
            "tradeoffs": plan.tradeoffs,
            "budget": prefs.budget,
            "hours": prefs.hours,
            "preferences": prefs.model_dump(),
        },
    )
