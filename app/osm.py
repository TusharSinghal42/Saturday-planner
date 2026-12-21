"""Real places from OpenStreetMap data, served by Geoapify (free tier)."""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from hashlib import sha1

import httpx

from app.schemas import Place

GEOCODE_URL = "https://api.geoapify.com/v1/geocode/search"
PLACES_URL = "https://api.geoapify.com/v2/places"
# Normal replies take 1-2s. A connection that takes 2s is stuck, so retry it.
TIMEOUT = httpx.Timeout(5, connect=2)
ATTEMPTS = 2
RADIUS_M = 6000  # stay central, so stops are close to each other

ACTIVITY_CATEGORIES = (
    "leisure.park,entertainment.museum,entertainment.culture,entertainment.cinema,"
    "tourism.attraction,commercial.books,commercial.marketplace,education.library,"
    "entertainment.bowling_alley,entertainment.escape_game,leisure.spa"
)
FOOD_CATEGORIES = "catering.restaurant,catering.cafe,catering.ice_cream"

# OpenStreetMap type -> (tags to match interests against, typical cost in rupees).
# OSM has no reliable prices, so these are our estimates.
KINDS = {
    "park": (["walks", "nature", "quiet"], 20),
    "garden": (["walks", "nature", "quiet"], 30),
    "viewpoint": (["walks", "views"], 0),
    "museum": (["art", "history", "quiet"], 100),
    "gallery": (["art", "quiet"], 50),
    "attraction": (["sightseeing"], 100),
    "theatre": (["theatre", "music"], 300),
    "arts_centre": (["art", "music"], 100),
    "music_venue": (["music"], 500),
    "cinema": (["movies"], 300),
    "library": (["books", "quiet"], 0),
    "books": (["books", "quiet"], 300),
    "marketplace": (["shopping", "busy"], 200),
    "bowling_alley": (["games", "fun"], 500),
    "escape_game": (["games", "fun"], 700),
    "spa": (["relax", "quiet"], 1500),
    "restaurant": (["food"], 500),
    "cafe": (["food", "coffee"], 250),
    "ice_cream": (["food", "dessert"], 150),
}
FOOD_KINDS = {"restaurant", "cafe", "ice_cream"}


_http = httpx.Client(timeout=TIMEOUT)  # reuses connections between requests


class OSMError(Exception):
    """The places service could not be reached."""


def _get(url: str, params: dict) -> dict:
    key = os.getenv("GEOAPIFY_API_KEY")
    if not key:
        raise OSMError("GEOAPIFY_API_KEY is not set")
    # Error messages never include the exception text: it contains the URL with our key.
    reason = ""
    for _ in range(ATTEMPTS):
        try:
            response = _http.get(url, params={**params, "apiKey": key})
            response.raise_for_status()
            return response.json()
        except httpx.TransportError as e:  # timeouts and dropped connections: retry
            reason = type(e).__name__
        except httpx.HTTPStatusError as e:
            raise OSMError(f"service returned {e.response.status_code}") from None
        except ValueError:
            raise OSMError("unreadable reply") from None
    raise OSMError(reason)


@lru_cache(maxsize=64)
def geocode(city: str) -> tuple[float, float] | None:
    """City name -> (lat, lon). None means no such city."""
    results = _get(GEOCODE_URL, {"text": city, "type": "city", "format": "json", "limit": 1})
    matches = results.get("results", [])
    # A low confidence means it guessed at a misspelling, so treat that as not found.
    if not matches or matches[0].get("rank", {}).get("confidence", 0) < 0.5:
        return None
    return matches[0]["lat"], matches[0]["lon"]


def _to_place(feature: dict) -> Place | None:
    props = feature.get("properties", {})
    tags = props.get("datasource", {}).get("raw", {})  # the original OpenStreetMap tags
    kind = next(
        (tags[k] for k in ("amenity", "leisure", "tourism", "shop") if tags.get(k) in KINDS), None
    )
    name = props.get("name")
    if not kind or not name or "lat" not in props:
        return None

    interests, cost = KINDS[kind]
    labels = [kind.replace("_", " "), *interests]
    if tags.get("diet:vegan") in ("yes", "only"):
        labels += ["vegan", "vegetarian"]
    elif tags.get("diet:vegetarian") in ("yes", "only"):
        labels.append("vegetarian")
    # A Wikipedia link, website or opening hours suggest a real, established place.
    if any(k in tags for k in ("wikidata", "website", "opening_hours")):
        labels.append("well documented")

    return Place(
        # Geoapify ids are very long. A short hash keeps the prompt small.
        id="p" + sha1(props["place_id"].encode()).hexdigest()[:8],
        name=tags.get("name:en") or name,
        category="food" if kind in FOOD_KINDS else "activity",
        lat=props["lat"],
        lon=props["lon"],
        address=props.get("formatted", ""),  # starts with the place name
        est_cost=0 if tags.get("fee") == "no" else cost,
        tags=labels,
        source="osm",
    )


@lru_cache(maxsize=64)
def fetch_places(lat: float, lon: float, diet: str | None) -> tuple[Place, ...]:
    area = {
        "filter": f"circle:{lon},{lat},{RADIUS_M}",
        "bias": f"proximity:{lon},{lat}",
        "lang": "en",
    }
    activities = {**area, "categories": ACTIVITY_CATEGORIES, "limit": 100}
    food = {**area, "categories": FOOD_CATEGORIES, "limit": 60}
    if diet:
        food["conditions"] = diet

    # Both requests at once, so we wait for the slower one rather than the sum.
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda params: _get(PLACES_URL, params), [activities, food]))

    places = [p for r in responses for p in map(_to_place, r.get("features", [])) if p]
    # The search already filtered food by diet, so record that on each result.
    if diet:
        for p in places:
            if p.category == "food" and diet not in p.tags:
                p.tags.append(diet)
    return tuple(places)
