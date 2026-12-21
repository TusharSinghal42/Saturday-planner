"""The agent's tools. Each does one job and can be tested on its own."""

import json
import logging
from math import asin, cos, radians, sin, sqrt
from pathlib import Path

from app import osm, prompts
from app.guardrails import as_data
from app.llm import ask_json
from app.schemas import Estimate, Place, Plan, Preferences, Stop

FALLBACK_FILE = Path(__file__).parent / "fallback.json"
DIETS = {"vegetarian", "vegan"}

# Travel assumptions. Rough on purpose, and easy to change.
ROAD_FACTOR = 1.3  # roads are longer than a straight line
WALK_LIMIT_KM = 1.2
WALK_MIN_PER_KM = 12
RIDE_MIN_PER_KM = 4  # city traffic
RIDE_WAIT_MIN = 10
RIDE_BASE_FARE = 30
RIDE_FARE_PER_KM = 18
MAX_STOPS = 3
BUDGET_TARGET = 0.6  # the share of the budget a good plan should try to use
SMALL_BUDGET = 500  # below this, spending less is a good thing
GENEROUS_BUDGET = 1500  # from here up, favour paid experiences

# How many places we shortlist for the model.
MIN_PLACES = 3
MAX_ACTIVITIES = 15
MAX_FOOD = 10
MAX_PER_KIND = 5


def parse_preferences(raw: dict) -> Preferences:
    """Free text goes to Gemini. Form fields are already structured, so they skip it."""
    text = (raw.get("text") or "").strip()
    fields = {k: v for k, v in raw.items() if k != "text" and v not in (None, "", [])}
    if not text:
        return Preferences(**fields)
    parsed = ask_json(prompts.PARSE.format(text=as_data(text)), Preferences)
    # Anything typed into the form wins over what was read from the text.
    return Preferences(**{**parsed.model_dump(), **fields})


def missing_questions(prefs: Preferences) -> list[str]:
    """Questions for anything we cannot plan without. At most two."""
    questions = []
    if not prefs.city:
        questions.append("Which city are you in?")
    if prefs.budget is None:
        questions.append("What's your budget in rupees?")
    if prefs.hours is None:
        questions.append("How many hours do you have?")
    return questions[:2]


class CityNotFound(Exception):
    pass


def find_places(prefs: Preferences, exclude: set[str] = frozenset()) -> tuple[list[Place], str | None]:
    """Live places first, saved places if that fails. Returns (places, warning)."""
    constraints = {c.lower() for c in prefs.constraints}
    # Vegan is the stricter diet, so search for it if both are given.
    diet = next((d for d in ("vegan", "vegetarian") if d in constraints), None)
    try:
        location = osm.geocode(prefs.city.strip())
        if location is None:
            raise CityNotFound(prefs.city)
        found = osm.fetch_places(*location, diet)
        if len(found) >= MIN_PLACES:
            return shortlist([p for p in found if p.name not in exclude], prefs), None
        problem = "Too few live results"
    except osm.OSMError as e:
        logging.warning("Place search failed: %s", e)
        problem = "Live place search is unavailable"

    saved = [p for p in saved_places(prefs) if p.name not in exclude]
    return saved, f"{problem}. Using saved places." if saved else f"{problem}."


def saved_places(prefs: Preferences) -> list[Place]:
    data = json.loads(FALLBACK_FILE.read_text())
    city = prefs.city.strip().lower()
    city = "bangalore" if city == "bengaluru" else city
    places = [Place(**p) for p in data.get(city, [])]
    # Diet is a hard rule, so filter before the model ever sees the options.
    diets = DIETS & {c.lower() for c in prefs.constraints}
    return [p for p in places if p.category != "food" or diets <= set(p.tags)]


def shortlist(places: list[Place], prefs: Preferences) -> list[Place]:
    """A city returns hundreds of places. Keep the best few so the prompt stays small."""
    wanted = {i.lower() for i in prefs.interests}
    avoid_crowds = any("crowd" in c.lower() for c in prefs.constraints)

    def score(p: Place) -> int:
        points = 3 * len(wanted & set(p.tags)) + 2 * ("well documented" in p.tags)
        if (prefs.budget or 0) >= GENEROUS_BUDGET and p.category == "activity" and p.est_cost >= 300:
            points += 3
        if avoid_crowds and "busy" in p.tags:
            points -= 5
        return points

    picked, names, per_kind = [], set(), {}
    for place in sorted(places, key=score, reverse=True):
        kind = place.tags[0]
        # Skip repeat names (chains) and limit each kind, so there is variety.
        if place.name.lower() in names or per_kind.get(kind, 0) >= MAX_PER_KIND:
            continue
        names.add(place.name.lower())
        per_kind[kind] = per_kind.get(kind, 0) + 1
        picked.append(place)

    activities = [p for p in picked if p.category == "activity"][:MAX_ACTIVITIES]
    food = [p for p in picked if p.category == "food"][:MAX_FOOD]
    return activities + food


def generate_plan(prefs: Preferences, places: list[Place], errors: list[str] | None = None) -> Plan:
    """Gemini chooses the stops. `errors` explains why its last attempt was rejected."""
    listing = "\n".join(
        f"{p.id} | {p.name} | {p.category} | about Rs {p.est_cost} | {', '.join(p.tags)} "
        f"| {p.lat},{p.lon}"
        for p in places
    )
    prompt = prompts.PLAN.format(
        preferences=as_data(prefs.model_dump_json()),
        places=as_data(listing),
        minutes=round(prefs.hours * 60),
        budget=prefs.budget,
        target=round(prefs.budget * BUDGET_TARGET),
    )
    if errors:
        prompt += prompts.RETRY.format(errors="\n".join(errors))
    return ask_json(prompt, Plan)


def distance_km(a: Place, b: Place) -> float:
    """Straight-line distance between two places (haversine formula)."""
    lat1, lon1, lat2, lon2 = map(radians, (a.lat, a.lon, b.lat, b.lon))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * asin(sqrt(h))


def travel_between(a: Place, b: Place) -> tuple[int, int]:
    """(minutes, rupees) to get from a to b. Short hops are walked."""
    km = distance_km(a, b) * ROAD_FACTOR
    if km <= WALK_LIMIT_KM:
        return round(km * WALK_MIN_PER_KM), 0
    return (
        round(RIDE_WAIT_MIN + km * RIDE_MIN_PER_KM),
        round(RIDE_BASE_FARE + km * RIDE_FARE_PER_KM),
    )


def estimate_cost(plan: Plan, places: list[Place]) -> Estimate:
    """All the arithmetic happens here, never in the model."""
    by_id = {p.id: p for p in places}
    route = [by_id[s.place_id] for s in plan.stops]
    hops = [travel_between(a, b) for a, b in zip(route, route[1:])]
    travel_minutes = sum(minutes for minutes, _ in hops)
    travel_cost = sum(cost for _, cost in hops)
    return Estimate(
        total_cost=sum(p.est_cost for p in route) + travel_cost,
        total_minutes=sum(s.minutes for s in plan.stops) + travel_minutes,
        travel_cost=travel_cost,
        travel_minutes=travel_minutes,
    )


def validate_plan(plan: Plan, places: list[Place], prefs: Preferences) -> list[str]:
    """Returns what is wrong with the plan. An empty list means it passes."""
    if not plan.stops:
        return ["The plan has no stops."]

    ids = [s.place_id for s in plan.stops]
    known = {p.id for p in places}
    unknown = [i for i in ids if i not in known]
    if unknown:
        # Stop here: we cannot price a place that does not exist.
        return [f"Unknown place ids: {', '.join(unknown)}."]

    errors = []
    if len(ids) != len(set(ids)):
        errors.append("The same place appears twice.")

    estimate = estimate_cost(plan, places)
    if estimate.total_cost > prefs.budget:
        errors.append(
            f"Costs Rs {estimate.total_cost}, over the Rs {prefs.budget} budget "
            f"(Rs {estimate.travel_cost} of it is travel between stops). "
            "Use cheaper places, closer places or fewer stops."
        )
    if estimate.total_minutes > prefs.hours * 60:
        errors.append(
            f"Takes {estimate.total_minutes} min, but only {round(prefs.hours * 60)} are available."
        )

    diets = DIETS & {c.lower() for c in prefs.constraints}
    for place in places:
        if place.id in ids and place.category == "food" and not diets <= set(place.tags):
            errors.append(f"{place.name} is not marked {', '.join(sorted(diets))}.")
    return errors


def trim_plan(plan: Plan, places: list[Place], prefs: Preferences) -> Plan | None:
    """Drop stops from a plan that breaks the limits until it passes. Keeps the AI's work."""
    cost_of = {p.id: p.est_cost for p in places}
    name_of = {p.id: p.name for p in places}
    stops = list({s.place_id: s for s in plan.stops if s.place_id in cost_of}.values())
    dropped = []
    while stops:
        trimmed = plan.model_copy(update={"stops": stops})
        if not validate_plan(trimmed, places, prefs):
            if dropped:
                note = f"I left out {', '.join(dropped)} to stay within your limits."
                trimmed = trimmed.model_copy(update={"tradeoffs": f"{note} {plan.tradeoffs}".strip()})
            return trimmed
        worst = max(stops, key=lambda s: cost_of[s.place_id])
        dropped.append(name_of[worst.place_id])
        stops = [s for s in stops if s is not worst]
    return None


def underspend_feedback(plan: Plan, places: list[Place], prefs: Preferences, cost: int) -> str:
    """Tells the model how much is left, and which pricier places it passed over."""
    used = {s.place_id for s in plan.stops}
    unused = [p for p in places if p.id not in used and p.est_cost <= prefs.budget - cost]
    pricier = sorted(unused, key=lambda p: p.est_cost, reverse=True)[:6]
    options = ", ".join(f"{p.id} {p.name} (Rs {p.est_cost})" for p in pricier)
    return (
        f"It was valid but only spends Rs {cost} of the Rs {prefs.budget} budget. "
        f"Spend more, by adding a stop or swapping in a better paid one, if it suits the mood "
        f"and fits the time. Options: {options or 'none'}."
    )


def build_safe_plan(prefs: Preferences, places: list[Place]) -> Plan:
    """Backup planner with no AI: add good places only while the plan stays valid."""
    wanted = {i.lower() for i in prefs.interests}
    ranked = sorted(places, key=lambda p: (-len(wanted & set(p.tags)), -p.est_cost))
    # Try the best activity and the best food first, so we get a mix.
    firsts = [next((p for p in ranked if p.category == c), None) for c in ("activity", "food")]
    firsts = [p for p in firsts if p]
    ordered = firsts + [p for p in ranked if p not in firsts]

    summary = f"A simple plan in {prefs.city} that stays within your limits."
    stops: list[Stop] = []
    for place in ordered:
        stop = Stop(place_id=place.id, minutes=60, why=f"A {place.tags[0]} that fits your budget and time.")
        if not validate_plan(Plan(summary=summary, stops=stops + [stop]), places, prefs):
            stops.append(stop)
        if len(stops) == MAX_STOPS:
            break
    return Plan(summary=summary, stops=stops)
