"""
Extracts events, dates, links, and structured info from Instagram post/story captions.
"""

import re
from datetime import datetime, timedelta
from dateutil import parser as dateutil_parser


# ── keyword lists ──────────────────────────────────────────────────────────────

EVENT_KEYWORDS = [
    "event", "workshop", "seminar", "webinar", "conference", "meetup",
    "meet up", "hackathon", "summit", "launch", "grand opening", "open house",
    "info session", "information session", "panel", "talk", "lecture",
    "fundraiser", "gala", "concert", "festival", "exhibition", "expo",
    "career fair", "job fair", "networking", "mixer", "social", "party",
    "celebration", "ceremony", "commencement", "graduation", "orientation",
    "recruitment", "tryout", "try out", "audition", "competition",
    "tournament", "game day", "match", "showcase", "demo day",
    "sale", "discount", "promo", "flash sale", "giveaway",
    "deadline", "due date", "last day", "closes", "apply by",
    "register by", "rsvp", "sign up", "signup", "enrollment",
    "gbm", "general body meeting", "meeting",
]

APPLICATION_KEYWORDS = [
    "application", "apply", "applying", "submit", "submission",
    "admission", "admissions", "enroll", "enrollment",
    "scholarship", "fellowship", "internship", "job", "position",
    "opportunity", "opening", "hiring", "recruit", "volunteer",
]

DATE_PATTERNS = [
    # "March 25, 2026" / "Mar 25 2026" / "May 27th"
    r'\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|'
    r'Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|'
    r'Dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?(?:\s*,?\s*\d{4})?\b',
    # "25th of March"
    r'\b\d{1,2}(?:st|nd|rd|th)\s+of\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|'
    r'Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|'
    r'Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b',
    # "3/25/2026" or "03-25-2026" or "03/01" (but NOT time-like "2:00-4:00")
    r'(?<!\d[:\.])\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b',
    # relative: "this Friday", "next Monday", etc.
    r'\b(?:this|next)\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b',
    # Day names: "on Wednesday", "on Sunday"
    r'\bon\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b',
    # "tomorrow", "tonight"
    r'\b(?:tomorrow|tonight|today)\b',
]

TIME_PATTERN = (
    r'\b\d{1,2}(?::\d{2})?\s*(?:am|pm|AM|PM|a\.m\.|p\.m\.)'
    r'(?:\s*[-–—to]+\s*\d{1,2}(?::\d{2})?\s*(?:am|pm|AM|PM|a\.m\.|p\.m\.))?\b'
)

# Also match "from X - Y PM" style ranges
TIME_RANGE_PATTERN = (
    r'\b(?:from\s+)?(\d{1,2}(?::\d{2})?)\s*[-–—to]+\s*'
    r'(\d{1,2}(?::\d{2})?)\s*(am|pm|AM|PM|a\.m\.|p\.m\.)\b'
)

URL_PATTERN = r'https?://[^\s<>\"\')}\]]+'

# Location: capture a short phrase after "at" (up to period, comma-clause, or end of sentence)
LOCATION_PATTERNS = [
    # "at the Kettner Exchange" / "at Geisel 1 West, Room 1041"
    r'\bat\s+(?:the\s+)?([A-Z][A-Za-z0-9\s,]+?)(?:\s+(?:on|from|for|this|next|every|starting|between)\b|[\.!]|\s*$)',
    # "location: X" / "venue: X"
    r'(?:location|venue|where|place)\s*[:\-]\s*([^\n\.]{5,60})',
    # "Room 1041" / "Room B102"
    r'((?:Room|Hall|Building|Bldg)\s+[A-Za-z0-9\s]+?)(?:\s*[\.!,]|\s*$)',
]


def _find_urls(text: str) -> list[str]:
    return re.findall(URL_PATTERN, text)


def _find_dates(text: str) -> list[str]:
    dates = []
    for pat in DATE_PATTERNS:
        found = re.findall(pat, text, re.IGNORECASE)
        dates.extend(found)
    # Deduplicate while preserving order
    seen = set()
    unique = []
    for d in dates:
        d_lower = d.lower().strip()
        if d_lower not in seen:
            seen.add(d_lower)
            unique.append(d.strip())
    return unique


def _find_times(text: str) -> list[str]:
    times = []
    # Try range pattern first: "from 2:00-4:00 pm" → "2:00 - 4:00 pm"
    for m in re.finditer(TIME_RANGE_PATTERN, text, re.IGNORECASE):
        times.append(f"{m.group(1)} - {m.group(2)} {m.group(3)}")
    # Then individual times
    for m in re.finditer(TIME_PATTERN, text, re.IGNORECASE):
        t = m.group(0)
        # Don't add if it's already part of a range we captured
        if not any(t in r for r in times):
            times.append(t)
    # Deduplicate
    seen = set()
    unique = []
    for t in times:
        if t.lower() not in seen:
            seen.add(t.lower())
            unique.append(t)
    return unique


def _find_locations(text: str) -> list[str]:
    locations = []
    for pat in LOCATION_PATTERNS:
        matches = re.findall(pat, text, re.IGNORECASE)
        for m in matches:
            cleaned = m.strip().rstrip(",. ")
            # Filter out overly short or generic matches
            if len(cleaned) > 3 and cleaned.lower() not in (
                "the", "our", "this", "that", "their", "your",
            ):
                if cleaned not in locations:
                    locations.append(cleaned)
    return locations


def _parse_date_safe(date_str: str) -> datetime | None:
    try:
        return dateutil_parser.parse(date_str, fuzzy=True)
    except (ValueError, OverflowError):
        return None


def _has_keywords(text: str, keywords: list[str]) -> list[str]:
    text_lower = text.lower()
    return [kw for kw in keywords if kw in text_lower]


def _extract_deadline_info(text: str) -> dict:
    """Pull out open/close dates for applications."""
    info = {}
    open_match = re.search(
        r'(?:open(?:s|ing)?|start(?:s|ing)?|begin(?:s)?)\s*[:\-]?\s*'
        r'((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{1,2}(?:st|nd|rd|th)?(?:\s*,?\s*\d{4})?)',
        text, re.IGNORECASE,
    )
    if open_match:
        info["opens"] = open_match.group(1).strip()

    close_match = re.search(
        r'(?:close(?:s|d)?|deadline|due\s*(?:by|date)?|last\s*day|ends?)\s*[:\-]?\s*'
        r'((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{1,2}(?:st|nd|rd|th)?(?:\s*,?\s*\d{4})?)',
        text, re.IGNORECASE,
    )
    if close_match:
        info["closes"] = close_match.group(1).strip()

    return info


def _build_description(text: str, max_len: int = 500) -> str:
    """Return a cleaned-up snippet of the caption as a general description."""
    desc = re.sub(URL_PATTERN, '', text)
    desc = re.sub(r'\s+', ' ', desc).strip()
    if len(desc) > max_len:
        desc = desc[:max_len].rsplit(' ', 1)[0] + "…"
    return desc


def _extract_requirements(text: str) -> list[str]:
    """Try to pull out bullet-pointed or numbered requirements."""
    reqs = []
    for line in text.split('\n'):
        stripped = line.strip()
        if re.match(r'^[\-\*•]\s+', stripped) or re.match(r'^\d+[\.\)]\s+', stripped):
            reqs.append(re.sub(r'^[\-\*•\d\.\)]+\s*', '', stripped).strip())
    req_match = re.search(
        r'(?:requirements?|eligibility|qualifications?|must have|must be)\s*[:\-]\s*(.*?)(?:\n\n|\Z)',
        text, re.IGNORECASE | re.DOTALL,
    )
    if req_match:
        section = req_match.group(1).strip()
        for line in section.split('\n'):
            cleaned = re.sub(r'^[\-\*•\d\.\)]+\s*', '', line.strip()).strip()
            if cleaned and cleaned not in reqs:
                reqs.append(cleaned)
    return reqs


# ── main extraction ────────────────────────────────────────────────────────────

def extract_events(caption: str, post_date: datetime, post_url: str = "",
                   media_urls: list[str] | None = None) -> list[dict]:
    """
    Analyse a single caption and return a list of extracted event dicts.
    Returns an empty list if no event/date signal is found.
    """
    if not caption:
        return []

    event_kws = _has_keywords(caption, EVENT_KEYWORDS)
    app_kws = _has_keywords(caption, APPLICATION_KEYWORDS)
    found_dates = _find_dates(caption)

    # Must have at least one keyword OR an explicit date to count
    if not event_kws and not app_kws and not found_dates:
        return []

    urls = _find_urls(caption)
    times = _find_times(caption)
    locations = _find_locations(caption)
    deadline_info = _extract_deadline_info(caption)
    requirements = _extract_requirements(caption)
    description = _build_description(caption)

    # Determine event type
    if app_kws:
        event_type = "Application / Opportunity"
    elif any(kw in ["sale", "discount", "promo", "flash sale", "giveaway"] for kw in event_kws):
        event_type = "Sale / Promotion"
    else:
        event_type = "Event"

    event = {
        "type": event_type,
        "description": description,
        "post_date": post_date.strftime("%Y-%m-%d %H:%M"),
        "post_url": post_url,
        "dates_mentioned": found_dates,
        "times_mentioned": times,
        "locations": locations,
        "links": urls,
        "requirements": requirements,
        "keywords_matched": list(set(event_kws + app_kws)),
        "media_urls": media_urls or [],
    }
    event.update(deadline_info)  # adds "opens" / "closes" if found

    return [event]
