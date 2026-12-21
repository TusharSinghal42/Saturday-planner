"""Protection against misuse. Assume any text from a user or a public dataset may be hostile."""

import re
import time
from collections import defaultdict, deque

LINK = re.compile(r"(https?://|www\.)\S+", re.IGNORECASE)
MAX_OUTPUT_CHARS = 500

REQUESTS_PER_MINUTE = 10
_recent: dict[str, deque] = defaultdict(deque)


def as_data(text: str) -> str:
    """Remove angle brackets, so input cannot close the tags that fence it off in a prompt."""
    return text.replace("<", "").replace(">", "")


def clean_output(text: str) -> str:
    """The model's wording is shown to users: no links, and no walls of text."""
    return LINK.sub("", text).strip()[:MAX_OUTPUT_CHARS]


def allow_request(client: str) -> bool:
    """Simple per-visitor rate limit, to protect the free-tier quota. Resets on restart."""
    now = time.monotonic()
    times = _recent[client]
    while times and now - times[0] > 60:
        times.popleft()
    if len(times) >= REQUESTS_PER_MINUTE:
        return False
    times.append(now)
    return True
