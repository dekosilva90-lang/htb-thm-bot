"""HTB and THM public-profile scraping.

Design notes
------------
* Only public profile pages are requested. No API keys, cookies, login walls,
  headless browsers or Cloudflare/challenge solving are used.
* Every fetch is cached in SQLite for 10 minutes. A per-user lock also stops
  two concurrent commands from scraping the same profile at the same time.
* HTB has two public profile systems. Numeric IDs/URLs read
  ``labs.hackthebox.com/api/v4/profile/<id>`` for Labs rank, points and owns.
  New ``profile.hackthebox.com/profile/<uuid>`` URLs read the same public JSON
  routes the page calls: profile details, Experience level/XP/streaks, and
  badges. HTB does not expose a public username-to-ID lookup, so plain
  usernames are rejected with instructions. The HTML parser remains for
  future server-rendered payloads and for tests.
* THM profiles are Next.js App Router pages. The parser reads the embedded
  ``self.__next_f`` payload first. Because THM keeps the stats out of the RSC
  payload, it falls back to the public JSON endpoint the profile page itself
  calls. That endpoint needs no authentication.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable
from urllib.parse import quote, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config
import db

logger = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

_BASE_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Upgrade-Insecure-Requests": "1",
    "DNT": "1",
    "Connection": "keep-alive",
}

_CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser before accessing",
    "cf-challenge",
    "cf_chl_opt",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "challenge-platform",
    "ddos protection by",
)

_NOT_FOUND_MARKERS = (
    "profile not found",
    "user not found",
    "profile does not exist",
    "this page could not be found",
    "page not found",
    "no results for this user",
    "404 not found",
)


class ScrapeError(Exception):
    """Base class for a scrape that could not produce stats."""

    code = "fetch_failed"
    user_message = config.FETCH_ERROR_MESSAGE

    def __init__(self, detail: str = "") -> None:
        super().__init__(detail or self.user_message)
        self.detail = detail


class ProfileNotFound(ScrapeError):
    code = "not_found"
    user_message = (
        "That profile doesn't exist. Double-check the username or profile ID "
        "and try again."
    )


class ScrapeBlocked(ScrapeError):
    code = "blocked"


class StatsUnavailable(ScrapeError):
    code = "stats_unavailable"


class HtbIdRequired(ScrapeError):
    code = "htb_id_required"
    user_message = (
        "HTB doesn't provide a public username lookup. Use a full HTB profile "
        "URL instead, e.g. "
        "`/htb login https://profile.hackthebox.com/profile/<uuid>` or "
        "`/htb login https://app.hackthebox.com/users/12345`. The first URL "
        "shows Experience level/XP/badges; the numeric URL also shows Labs "
        "rank/points/owns."
    )


@dataclass(slots=True)
class ProfileResult:
    platform: str
    username: str
    valid: bool | None
    profile: dict[str, Any] | None
    error: str | None = None
    message: str | None = None
    fetched_at: float = field(default_factory=time.time)
    from_cache: bool = False
    notes: list[str] = field(default_factory=list)

    def to_cache(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "username": self.username,
            "valid": self.valid,
            "profile": self.profile,
            "error": self.error,
            "message": self.message,
            "fetched_at": self.fetched_at,
            "notes": self.notes,
        }

    @classmethod
    def from_cached(cls, data: dict[str, Any]) -> "ProfileResult":
        return cls(
            platform=str(data.get("platform", "")),
            username=str(data.get("username", "")),
            valid=data.get("valid"),
            profile=data.get("profile"),
            error=data.get("error"),
            message=data.get("message"),
            fetched_at=float(data.get("fetched_at", 0.0)),
            from_cache=True,
            notes=list(data.get("notes") or []),
        )


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def _request(
    url: str,
    *,
    accept: str | None = None,
    params: dict[str, Any] | None = None,
    referer: str | None = None,
) -> requests.Response:
    headers = dict(_BASE_HEADERS)
    if accept:
        headers["Accept"] = accept
    if referer:
        headers["Referer"] = referer
        headers["Sec-Fetch-Site"] = "same-origin"
    retry = Retry(
        total=1,
        connect=1,
        read=1,
        status=1,
        backoff_factor=0.5,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
    )
    with requests.Session() as session:
        session.headers.update(headers)
        session.mount("https://", HTTPAdapter(max_retries=retry))
        return session.get(
            url,
            params=params,
            timeout=config.REQUEST_TIMEOUT,
            allow_redirects=True,
        )


def _challenge_reason(response: requests.Response) -> str | None:
    if response.status_code in (403, 429, 503):
        return f"HTTP {response.status_code}"
    body = response.text[:50_000].lower()
    for marker in _CHALLENGE_MARKERS:
        if marker in body:
            return f"challenge marker: {marker}"
    return None


def _visible_text(soup: BeautifulSoup) -> str:
    parts: list[str] = []
    for string in soup.find_all(string=True):
        parent = getattr(string, "parent", None)
        if parent is not None and parent.name in {"script", "style", "noscript"}:
            continue
        text = str(string).strip()
        if text:
            parts.append(text)
    return " ".join(parts)


def _is_not_found(response: requests.Response, soup: BeautifulSoup | None = None) -> bool:
    if response.status_code in (404, 410):
        return True
    text = ""
    if soup is not None:
        text = _visible_text(soup).lower()
    else:
        text = response.text[:100_000].lower()
    if any(marker in text for marker in _NOT_FOUND_MARKERS):
        return True
    return False


def _redirected_away(response: requests.Response, expected_prefix: str) -> bool:
    parsed = urlparse(response.url)
    if expected_prefix not in parsed.path:
        return True
    if "login" in parsed.path.lower() or "register" in parsed.path.lower():
        return True
    return False


# ---------------------------------------------------------------------------
# Generic parsing helpers
# ---------------------------------------------------------------------------
def _iter_dicts(value: Any) -> Iterable[dict[str, Any]]:
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            yield current
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def _best_dict(value: Any, scorer) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_score = -1
    for candidate in _iter_dicts(value):
        score = scorer(candidate)
        if score > best_score:
            best = candidate
            best_score = score
    return best if best_score > 0 else None


def _extract_json_scripts(soup: BeautifulSoup) -> Iterable[Any]:
    for script in soup.find_all("script"):
        raw = script.string if script.string is not None else script.get_text()
        if not raw or not raw.strip():
            continue
        script_id = (script.get("id") or "").lower()
        script_type = (script.get("type") or "").lower()
        looks_json = (
            "json" in script_type
            or script_id in {
                "__next_data__",
                "__nuxt_data__",
                "__initial_state__",
                "__preloaded_state__",
            }
            or script_id.startswith("__")
        )
        if not looks_json:
            continue
        try:
            yield json.loads(raw)
        except (TypeError, ValueError):
            continue


def _extract_window_state(html: str) -> Iterable[Any]:
    markers = (
        "window.__INITIAL_STATE__",
        "window.__PRELOADED_STATE__",
        "window.__NUXT__",
        "window.__DATA__",
    )
    decoder = json.JSONDecoder()
    for marker in markers:
        start = html.find(marker)
        if start == -1:
            continue
        brace = html.find("{", start)
        if brace == -1:
            continue
        try:
            value, _ = decoder.raw_decode(html[brace:])
            yield value
        except ValueError:
            continue


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace(" ", "")
        match = re.search(r"-?\d+", cleaned)
        if match:
            try:
                return int(match.group(0))
            except ValueError:
                return None
    return None


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value.replace(",", ""))
        if match:
            try:
                return float(match.group(0))
            except ValueError:
                return None
    return None


def _as_percent(value: Any) -> float | None:
    """Normalise 0.42, 42 and "42%" to 42.0."""
    if value is None or isinstance(value, bool):
        return None
    is_string_percent = isinstance(value, str) and "%" in value
    number = _as_float(value)
    if number is None:
        return None
    if is_string_percent:
        return number
    # Some JSON APIs use 0..1 fractions; integers such as 1 almost always
    # mean 1%, so only scale genuine fractional values below 1.
    if isinstance(value, float) and 0 <= number < 1:
        return number * 100.0
    return number


def _first_value(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _first_int(mapping: dict[str, Any], *keys: str) -> int | None:
    return _as_int(_first_value(mapping, *keys))


def _first_percent(mapping: dict[str, Any], *keys: str) -> float | None:
    return _as_percent(_first_value(mapping, *keys))


def _first_str(mapping: dict[str, Any], *keys: str) -> str | None:
    value = _first_value(mapping, *keys)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------------------
# HTB
# ---------------------------------------------------------------------------
_HTB_NUMERIC_ID_RE = re.compile(r"^(?:#|@)?(\d{1,12})$")
_HTB_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_HTB_PATH_ID_RE = re.compile(
    r"(?:^|/)(?:profile|users?|public/users|u)/(\d{1,12})(?:[/?#]|$)",
    re.IGNORECASE,
)
_HTB_QUERY_ID_RE = re.compile(
    r"[?&](?:id|user_id|userid|profile_id|profileid)=(\d{1,12})(?:&|$)",
    re.IGNORECASE,
)
_HTB_UUID_PATH_RE = re.compile(
    r"/profile/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})(?:[/?#]|$)",
    re.IGNORECASE,
)
_HTB_UUID_ANY_RE = re.compile(
    r"(?:^|/)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})(?:[/?#]|$)",
    re.IGNORECASE,
)
_HTB_QUERY_UUID_RE = re.compile(
    r"[?&](?:id|profile_id|profileid)=([0-9a-f]{8}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:&|$)",
    re.IGNORECASE,
)


def is_htb_uuid(value: str) -> bool:
    """Return True when *value* is an HTB Experience profile UUID."""
    return bool(_HTB_UUID_RE.fullmatch(str(value or "").strip()))


def parse_htb_identifier(value: str) -> str | None:
    """Return a canonical HTB identifier from an ID or a profile URL.

    Two public profile formats are supported:

    * numeric Labs IDs / URLs (``/users/12345``) for Labs rank/points/owns;
    * Experience UUIDs / URLs
      (``https://profile.hackthebox.com/profile/<uuid>``) for level/XP/badges.

    HTB has no public username-to-ID lookup, so a bare username is rejected.
    """
    raw = str(value or "").strip()
    if not raw:
        return None

    raw_value = raw.rstrip("/")
    uuid = _HTB_UUID_RE.fullmatch(raw_value)
    if uuid:
        return uuid.group(0).lower()

    numeric = _HTB_NUMERIC_ID_RE.match(raw_value)
    if numeric:
        number = int(numeric.group(1))
        return str(number) if number > 0 else None

    lower = raw.lower()
    if "://" in raw and "hackthebox.com" not in lower:
        return None
    if "hackthebox.com" not in lower and "/" not in raw:
        return None

    uuid_match = (
        _HTB_UUID_PATH_RE.search(raw)
        or _HTB_UUID_ANY_RE.search(raw)
        or _HTB_QUERY_UUID_RE.search(raw)
    )
    if uuid_match is not None:
        return uuid_match.group(1).lower()

    match = _HTB_PATH_ID_RE.search(raw) or _HTB_QUERY_ID_RE.search(raw)
    if match is None:
        return None
    number = int(match.group(1))
    return str(number) if number > 0 else None


_HTB_STAT_KEYS = {
    "points",
    "total_points",
    "user_owns",
    "system_owns",
    "rank",
    "rank_id",
    "rank_ownership",
    "level",
    "ranking",
}


def _htb_score(candidate: dict[str, Any]) -> int:
    keys = set(candidate)
    if not keys.intersection(_HTB_STAT_KEYS):
        return -1
    score = 0
    if "name" in keys or "username" in keys:
        score += 10
    if "points" in keys or "total_points" in keys:
        score += 5
    if "rank" in keys:
        score += 4
    if "rank_id" in keys:
        score += 3
    if "rank_ownership" in keys:
        score += 4
    if "user_owns" in keys or "system_owns" in keys:
        score += 3
    if "avatar" in keys or "avatar_url" in keys:
        score += 1
    return score


def _normalise_htb(data: dict[str, Any], username: str) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    profile = data.get("profile") if isinstance(data.get("profile"), dict) else data

    rank = _first_str(profile, "rank", "rank_name", "rankName")
    ranking = _first_int(profile, "ranking", "global_ranking", "globalRanking")
    if rank is not None and rank.isdigit() and ranking is None:
        ranking = int(rank)
        rank = None

    level = _first_int(profile, "level", "user_level", "rank_id", "rankId")
    points = _first_int(profile, "points", "total_points", "totalPoints", "score")
    ownership = _first_percent(
        profile,
        "rank_ownership",
        "ownership",
        "ownership_percentage",
        "ownershipPercent",
        "rank_progress",
    )
    user_owns = _first_int(profile, "user_owns", "userOwns")
    system_owns = _first_int(profile, "system_owns", "systemOwns")
    avatar = _first_str(profile, "avatar", "avatar_url", "avatarUrl")
    display_name = _first_str(profile, "name", "username", "user_name") or username
    country = _first_str(profile, "country_name", "country")

    if all(
        value is None
        for value in (rank, ranking, level, points, ownership, user_owns, system_owns)
    ):
        return None

    return {
        "platform": "htb",
        "username": username,
        "display_name": display_name,
        "rank": rank,
        "level": level,
        "points": points,
        "ownership_pct": ownership,
        "user_owns": user_owns,
        "system_owns": system_owns,
        "ranking": ranking,
        "avatar": avatar,
        "country": country,
        "url": config.HTB_PROFILE_URL.format(username=quote(username, safe="")),
    }


def _parse_htb_html(html: str, username: str) -> dict[str, Any] | None:
    soup = BeautifulSoup(html, "html.parser")

    for payload in _extract_json_scripts(soup):
        candidate = _best_dict(payload, _htb_score)
        if candidate is not None:
            profile = _normalise_htb(candidate, username)
            if profile is not None:
                return profile

    for payload in _extract_window_state(html):
        candidate = _best_dict(payload, _htb_score)
        if candidate is not None:
            profile = _normalise_htb(candidate, username)
            if profile is not None:
                return profile

    # Last resort for a future server-rendered HTB page: read visible labels.
    text = soup.get_text(" ", strip=True)
    points = None
    ownership = None
    match = re.search(r"\bPoints\b\s*:?\s*([\d,]+)", text, re.I)
    if match:
        points = _as_int(match.group(1))
    match = re.search(r"\bOwnership\b\s*:?\s*([\d.]+)\s*%", text, re.I)
    if match:
        ownership = _as_float(match.group(1))
    match = re.search(r"\bRank\b\s*:?\s*([A-Za-z][A-Za-z .-]{1,32})", text, re.I)
    rank = match.group(1).strip() if match else None
    if points is not None or ownership is not None:
        return {
            "platform": "htb",
            "username": username,
            "display_name": username,
            "rank": rank,
            "level": None,
            "points": points,
            "ownership_pct": ownership,
            "user_owns": None,
            "system_owns": None,
            "ranking": None,
            "avatar": None,
            "country": None,
            "url": config.HTB_PROFILE_URL.format(username=quote(username, safe="")),
        }
    return None


def _fetch_json(
    url: str,
    *,
    referer: str,
    label: str,
) -> Any:
    """Fetch a public JSON route with consistent error handling."""
    try:
        response = _request(
            url,
            accept="application/json, text/plain, */*",
            referer=referer,
        )
    except requests.RequestException as exc:
        raise StatsUnavailable(f"{label} request failed: {exc}") from exc
    reason = _challenge_reason(response)
    if reason:
        raise ScrapeBlocked(f"{label} blocked ({reason})")
    if response.status_code in (404, 410):
        raise ProfileNotFound(f"{label} returned 404")
    if response.status_code != 200:
        raise StatsUnavailable(f"{label} returned HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise StatsUnavailable(f"{label} did not return JSON") from exc


def _count_awarded_badges(payload: Any) -> int | None:
    if not isinstance(payload, dict):
        return None
    categories = payload.get("categories")
    if not isinstance(categories, list):
        return None
    count = 0
    for category in categories:
        if not isinstance(category, dict):
            continue
        badges = category.get("badges")
        if not isinstance(badges, list):
            continue
        count += sum(
            1 for badge in badges
            if isinstance(badge, dict) and badge.get("awarded") is True
        )
    return count


def _fetch_htb_badges(profile_id: str) -> list[str]:
    """Fetch awarded badge names from HTB's Experience profile APIs.

    Returns a list of badge name strings that have been awarded.
    Calls via ``asyncio.to_thread`` in the background task so HTTP requests
    do not block the event loop.
    """
    UA = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }
    awarded: list[str] = []
    for category in ("labs", "academy"):
        try:
            r = requests.get(
                f"https://profile.hackthebox.com/api/v1/public/profile/"
                f"{profile_id}/badges/{category}",
                headers=UA,
                timeout=20,
            )
            if r.status_code != 200:
                continue
            data = r.json()
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        cats = data.get("categories")
        if not isinstance(cats, list):
            continue
        for cat in cats:
            badges = cat.get("badges")
            if not isinstance(badges, list):
                continue
            for b in badges:
                if isinstance(b, dict) and b.get("awarded") is True:
                    name = b.get("name")
                    if name and name not in awarded:
                        awarded.append(name)
    return awarded
def _normalise_htb_experience(
    data: dict[str, Any],
    experience: dict[str, Any],
    profile_id: str,
    badges: int | None,
) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    experience = experience if isinstance(experience, dict) else {}

    level = _first_int(experience, "level")
    level_title = _first_str(experience, "levelTitle", "level_title")
    level_grade = _first_str(experience, "levelGrade", "level_grade")
    points = _first_int(
        experience,
        "totalExperiencePoints",
        "total_experience_points",
        "points",
    )
    level_xp = _first_int(
        experience,
        "levelExperiencePoints",
        "level_experience_points",
    )
    next_xp = _first_int(
        experience,
        "experienceUntilNextLevel",
        "experience_until_next_level",
    )
    level_progress = None
    if level_xp is not None and next_xp is not None and level_xp + next_xp > 0:
        level_progress = level_xp / (level_xp + next_xp) * 100.0

    streak_data = experience.get("streakData")
    if not isinstance(streak_data, dict):
        streak_data = {}
    streak = _first_int(streak_data, "counter", "currentExperiencePoints")
    max_streak = _first_int(streak_data, "maxStreak", "max_streak")

    display_name = (
        _first_str(data, "name", "full_name", "username") or profile_id
    )
    avatar = _first_str(data, "avatar", "avatar_thumb", "avatar_url")
    country_data = data.get("country")
    if isinstance(country_data, dict):
        country = _first_str(country_data, "name")
    else:
        country = _first_str(data, "country_name", "country")

    if all(
        value is None
        for value in (level, level_title, points, streak, max_streak, badges)
    ):
        return None

    return {
        "platform": "htb",
        "username": profile_id,
        "display_name": display_name,
        "rank": level_title,
        "level": level,
        "level_title": level_title,
        "level_grade": level_grade,
        "points": points,
        "points_kind": "xp",
        "experience_points": points,
        "level_progress_pct": level_progress,
        "streak": streak,
        "max_streak": max_streak,
        "badges": badges,
        "ownership_pct": None,
        "user_owns": None,
        "system_owns": None,
        "ranking": None,
        "avatar": avatar,
        "country": country,
        "profile_kind": "experience",
        "url": config.HTB_EXPERIENCE_PROFILE_URL.format(
            profile_id=quote(profile_id, safe="")
        ),
    }


def _fetch_htb_experience(profile_id: str) -> dict[str, Any]:
    """Read HTB's public Experience profile routes (UUID profiles)."""
    profile_url = config.HTB_EXPERIENCE_PROFILE_URL.format(
        profile_id=quote(profile_id, safe="")
    )
    payload = _fetch_json(
        config.HTB_EXPERIENCE_PROFILE_API.format(
            profile_id=quote(profile_id, safe="")
        ),
        referer=profile_url,
        label="HTB Experience profile API",
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise StatsUnavailable("HTB Experience profile API had no data object")
    account_id = _first_str(data, "account_id", "accountId")
    if account_id is None:
        raise StatsUnavailable("HTB Experience profile API had no account ID")

    experience = _fetch_json(
        config.HTB_EXPERIENCE_ACCOUNT_API.format(
            account_id=quote(account_id, safe="")
        ),
        referer=profile_url,
        label="HTB Experience account API",
    )
    if not isinstance(experience, dict):
        raise StatsUnavailable("HTB Experience account API returned unexpected data")

    badge_counts: dict[str, int] = {}
    for category in ("labs", "academy"):
        try:
            badge_payload = _fetch_json(
                config.HTB_EXPERIENCE_BADGES_API.format(
                    profile_id=quote(profile_id, safe=""),
                    category=category,
                ),
                referer=profile_url,
                label=f"HTB Experience {category} badges API",
            )
        except ScrapeError:
            logger.debug(
                "HTB Experience %s badges unavailable for %s",
                category,
                profile_id,
                exc_info=True,
            )
            continue
        count = _count_awarded_badges(badge_payload)
        if count is not None:
            badge_counts[category] = count
    badges = sum(badge_counts.values()) if badge_counts else None

    profile = _normalise_htb_experience(data, experience, profile_id, badges)
    if profile is None:
        raise StatsUnavailable("HTB Experience profile had no usable fields")
    return profile


def _fetch_htb_api(user_id: str) -> dict[str, Any]:
    url = config.HTB_PUBLIC_PROFILE_API.format(user_id=quote(user_id, safe=""))
    try:
        response = _request(
            url,
            accept="application/json, text/plain, */*",
            referer=config.HTB_PROFILE_URL.format(username=quote(user_id, safe="")),
        )
    except requests.RequestException as exc:
        raise StatsUnavailable(f"HTB profile API request failed: {exc}") from exc
    reason = _challenge_reason(response)
    if reason:
        raise ScrapeBlocked(f"HTB profile API blocked ({reason})")
    if response.status_code in (404, 410):
        raise ProfileNotFound("HTB profile API returned 404")
    if response.status_code != 200:
        raise StatsUnavailable(f"HTB profile API returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise StatsUnavailable("HTB profile API did not return JSON") from exc
    profile = payload.get("profile") if isinstance(payload, dict) else None
    if not isinstance(profile, dict):
        raise StatsUnavailable("HTB profile API response had no profile object")
    normalised = _normalise_htb(profile, user_id)
    if normalised is None:
        raise StatsUnavailable("HTB profile API response had no usable fields")
    return normalised


async def _fetch_htb(username: str) -> ProfileResult:
    identifier = parse_htb_identifier(username)
    if identifier is None:
        raise HtbIdRequired("HTB requires a profile URL or profile ID")

    if is_htb_uuid(identifier):
        # New Experience profiles are UUID-based. The page calls these public
        # JSON routes itself; no cookies or login are involved.
        profile = await asyncio.to_thread(_fetch_htb_experience, identifier)
        return ProfileResult(
            platform="htb",
            username=identifier,
            valid=True,
            profile=profile,
            notes=[
                "Used HTB's public Experience profile, account and badges JSON "
                "endpoints (UUID profile URL)."
            ],
        )

    # Numeric IDs use the public Labs profile JSON endpoint, which includes
    # rank, points, ownership and machine owns.
    profile = await asyncio.to_thread(_fetch_htb_api, identifier)
    return ProfileResult(
        platform="htb",
        username=identifier,
        valid=True,
        profile=profile,
        notes=["Used HTB's public profile JSON endpoint (numeric profile ID)."],
    )


# ---------------------------------------------------------------------------
# THM
# ---------------------------------------------------------------------------
_THM_STAT_KEYS = {
    "level",
    "totalPoints",
    "points",
    "completedRoomsNumber",
    "completedRooms",
    "badgesNumber",
    "badges",
    "rank",
    "topPercentage",
}


def _thm_score(candidate: dict[str, Any]) -> int:
    keys = set(candidate)
    if not keys.intersection(_THM_STAT_KEYS):
        return -1
    score = 0
    if "username" in keys:
        score += 10
    if "level" in keys:
        score += 5
    if "totalPoints" in keys or "points" in keys:
        score += 4
    if "completedRoomsNumber" in keys or "completedRooms" in keys:
        score += 4
    if "badgesNumber" in keys or "badges" in keys:
        score += 3
    if "rank" in keys:
        score += 2
    return score


def _normalise_thm(data: dict[str, Any], username: str) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    profile = data.get("data") if isinstance(data.get("data"), dict) else data

    level = _first_int(profile, "level", "user_level", "userLevel")
    points = _first_int(profile, "totalPoints", "total_points", "points")
    completed_rooms = _first_int(
        profile,
        "completedRoomsNumber",
        "completedRooms",
        "completed_rooms",
        "roomsCompleted",
    )
    badges_value = _first_value(profile, "badgesNumber", "badges", "badgeCount")
    if isinstance(badges_value, list):
        badges = len(badges_value)
    else:
        badges = _as_int(badges_value)
    rank = _first_str(profile, "rank", "rankName")
    top_percentage = _first_int(profile, "topPercentage", "top_percentage")
    if top_percentage is None and rank:
        match = re.search(r"(\d+(?:\.\d+)?)\s*%", rank)
        if match:
            top_percentage = int(float(match.group(1)))
    streak = _first_int(profile, "streak", "currentStreak")
    largest_streak = _first_int(profile, "largestStreak", "largest_streak")
    avatar = _first_str(profile, "avatar", "avatar_url", "avatarUrl")
    display_name = _first_str(profile, "username", "name", "user_name") or username
    is_private = profile.get("isPrivateProfile")

    if all(
        value is None
        for value in (level, points, completed_rooms, badges, rank, top_percentage)
    ):
        return None

    return {
        "platform": "thm",
        "username": username,
        "display_name": display_name,
        "rank": rank or (f"Top {top_percentage}%" if top_percentage is not None else None),
        "level": level,
        "points": points,
        "completed_rooms": completed_rooms,
        "badges": badges,
        "top_percentage": top_percentage,
        "streak": streak,
        "largest_streak": largest_streak,
        "avatar": avatar,
        "is_private": bool(is_private) if is_private is not None else None,
        # TryHackMe does not expose per-room completion or CTF status through its
        # unauthenticated public profile API (room endpoints require auth). This
        # stays None until a public source for it exists.
        "ctf_complete": None,
        "url": config.THM_PROFILE_URL.format(username=quote(username, safe="")),
    }


def _next_f_payload(soup: BeautifulSoup) -> str:
    chunks: list[str] = []
    pattern = re.compile(
        r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)',
        re.DOTALL,
    )
    for script in soup.find_all("script"):
        raw = script.string if script.string is not None else script.get_text()
        if not raw or "self.__next_f.push" not in raw:
            continue
        for match in pattern.finditer(raw):
            try:
                chunks.append(json.loads(match.group(1)))
            except ValueError:
                continue
    return "".join(chunks)


def _parse_thm_text_payload(payload: str, username: str) -> dict[str, Any] | None:
    if not payload:
        return None

    def first_int(*names: str) -> int | None:
        for name in names:
            match = re.search(rf'"{re.escape(name)}"\s*:\s*(-?\d+)', payload)
            if match:
                return _as_int(match.group(1))
        return None

    def first_str(*names: str) -> str | None:
        for name in names:
            match = re.search(
                rf'"{re.escape(name)}"\s*:\s*"((?:[^"\\]|\\.){{0,300}})"',
                payload,
            )
            if match:
                try:
                    return json.loads(f'"{match.group(1)}"')
                except ValueError:
                    return match.group(1)
        return None

    level = first_int("level")
    points = first_int("totalPoints", "total_points", "points")
    completed_rooms = first_int(
        "completedRoomsNumber",
        "completedRooms",
        "completed_rooms",
        "roomsCompleted",
    )
    badges = first_int("badgesNumber", "badges", "badgeCount")
    rank = first_str("rank", "rankName")
    top_percentage = first_int("topPercentage", "top_percentage")
    streak = first_int("streak", "currentStreak")
    largest_streak = first_int("largestStreak", "largest_streak")
    display_name = first_str("username", "name")
    avatar = first_str("avatar", "avatarUrl", "avatar_url")

    if all(
        value is None
        for value in (level, points, completed_rooms, badges, rank, top_percentage)
    ):
        return None

    if top_percentage is None and rank:
        match = re.search(r"(\d+(?:\.\d+)?)\s*%", rank)
        if match:
            top_percentage = int(float(match.group(1)))

    return {
        "platform": "thm",
        "username": username,
        "display_name": display_name or username,
        "rank": rank or (f"Top {top_percentage}%" if top_percentage is not None else None),
        "level": level,
        "points": points,
        "completed_rooms": completed_rooms,
        "badges": badges,
        "top_percentage": top_percentage,
        "streak": streak,
        "largest_streak": largest_streak,
        "avatar": avatar,
        "is_private": None,
        "url": config.THM_PROFILE_URL.format(username=quote(username, safe="")),
    }


def _parse_thm_html(html: str, username: str) -> dict[str, Any] | None:
    soup = BeautifulSoup(html, "html.parser")

    for payload in _extract_json_scripts(soup):
        candidate = _best_dict(payload, _thm_score)
        if candidate is not None:
            profile = _normalise_thm(candidate, username)
            if profile is not None:
                return profile

    rsc_payload = _next_f_payload(soup)
    profile = _parse_thm_text_payload(rsc_payload, username)
    if profile is not None:
        return profile

    for payload in _extract_window_state(html):
        candidate = _best_dict(payload, _thm_score)
        if candidate is not None:
            profile = _normalise_thm(candidate, username)
            if profile is not None:
                return profile

    return None


def _fetch_thm_api(username: str) -> dict[str, Any]:
    profile_url = config.THM_PROFILE_URL.format(username=quote(username, safe=""))
    try:
        response = _request(
            config.THM_PUBLIC_PROFILE_API,
            accept="application/json, text/plain, */*",
            params={"username": username},
            referer=profile_url,
        )
    except requests.RequestException as exc:
        raise StatsUnavailable(f"THM public profile API request failed: {exc}") from exc
    reason = _challenge_reason(response)
    if reason:
        raise ScrapeBlocked(f"THM public profile API blocked ({reason})")
    if response.status_code in (404, 410):
        raise ProfileNotFound("THM public profile API returned 404")
    if response.status_code != 200:
        raise StatsUnavailable(f"THM public profile API returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise StatsUnavailable("THM public profile API did not return JSON") from exc
    if not isinstance(payload, dict):
        raise StatsUnavailable("THM public profile API returned an unexpected payload")
    if payload.get("status") != "success":
        message = str(payload.get("message", "")).lower()
        if "not found" in message:
            raise ProfileNotFound("THM public profile API returned 'Profile not found'")
        raise StatsUnavailable(f"THM public profile API error: {payload.get('message')}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise StatsUnavailable("THM public profile API returned no data object")
    normalised = _normalise_thm(data, username)
    if normalised is None:
        raise StatsUnavailable("THM public profile API returned no usable fields")
    return normalised


async def _fetch_thm(username: str) -> ProfileResult:
    url = config.THM_PROFILE_URL.format(username=quote(username, safe=""))
    page_failure: Exception | None = None
    try:
        response = await asyncio.to_thread(_request, url)
        reason = _challenge_reason(response)
        if reason:
            page_failure = ScrapeBlocked(f"THM page blocked ({reason})")
        else:
            soup = BeautifulSoup(response.text, "html.parser")
            if _is_not_found(response, soup):
                raise ProfileNotFound(f"THM profile not found (HTTP {response.status_code})")
            if _redirected_away(response, "/p/"):
                raise ProfileNotFound(f"THM redirected to {response.url}")
            profile = _parse_thm_html(response.text, username)
            if profile is not None:
                return ProfileResult(
                    platform="thm",
                    username=username,
                    valid=True,
                    profile=profile,
                )
            page_failure = StatsUnavailable(
                "THM page contained no embedded profile statistics"
            )
    except ProfileNotFound:
        raise
    except requests.RequestException as exc:
        page_failure = ScrapeError(f"THM page request failed: {exc}")
    except ScrapeError as exc:
        page_failure = exc

    # The page is JS-only (or blocked). Try the same public JSON endpoint the
    # page calls. This is not a bypass; it is an unauthenticated public route.
    try:
        profile = await asyncio.to_thread(_fetch_thm_api, username)
    except ProfileNotFound:
        raise
    except ScrapeError as exc:
        if page_failure is not None:
            logger.info("THM scrape failed for %s: page=%s api=%s", username, page_failure, exc)
        raise exc from page_failure

    return ProfileResult(
        platform="thm",
        username=username,
        valid=True,
        profile=profile,
        notes=["Used THM's public profile JSON fallback; the HTML was JS-only."],
    )


# ---------------------------------------------------------------------------
# Cache + public API
# ---------------------------------------------------------------------------
_locks: dict[tuple[str, str], tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def _lock_for(key: tuple[str, str]) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    entry = _locks.get(key)
    if entry is None or entry[0] is not loop:
        lock = asyncio.Lock()
        _locks[key] = (loop, lock)
        return lock
    return entry[1]


async def get_profile(platform: str, username: str) -> ProfileResult:
    """Return a cached or freshly scraped profile result.

    This function never raises for ordinary fetch/not-found failures; callers
    inspect ``valid``/``profile``/``message``. Unexpected bugs are also caught
    and reported as a generic fetch failure so the bot always responds.
    """

    platform = platform.lower()
    if platform not in {"htb", "thm"}:
        raise ValueError(f"Unknown platform: {platform!r}")

    username = username.strip()
    cache_key = username.lower()
    lock = _lock_for((platform, cache_key))

    async with lock:
        database = db.get_db()
        cached = database.get_cache(platform, cache_key)
        now = time.time()
        if cached is not None:
            data, fetched_at = cached
            if now - fetched_at < config.CACHE_TTL_SECONDS:
                return ProfileResult.from_cached(data)

        since = now
        try:
            if platform == "htb":
                result = await _fetch_htb(username)
            else:
                result = await _fetch_thm(username)
        except (ProfileNotFound, HtbIdRequired) as exc:
            result = ProfileResult(
                platform=platform,
                username=username,
                valid=False,
                profile=None,
                error=exc.code,
                message=exc.user_message,
                fetched_at=since,
            )
        except ScrapeError as exc:
            logger.warning("%s scrape failed for %s: %s", platform, username, exc)
            result = ProfileResult(
                platform=platform,
                username=username,
                valid=None,
                profile=None,
                error=exc.code,
                message=exc.user_message,
                fetched_at=since,
            )
        except Exception:  # Defensive: a parser bug must not crash the bot.
            logger.exception("Unexpected %s scrape error for %s", platform, username)
            result = ProfileResult(
                platform=platform,
                username=username,
                valid=None,
                profile=None,
                error="fetch_failed",
                message=config.FETCH_ERROR_MESSAGE,
                fetched_at=since,
            )

        result.fetched_at = since
        database.set_cache(platform, cache_key, result.to_cache(), since)
        return result


async def get_stats(platform: str, username: str) -> dict[str, Any]:
    """Return normalised stats or raise a user-safe ScrapeError."""
    result = await get_profile(platform, username)
    if result.profile is not None:
        return result.profile
    if result.valid is False:
        raise ProfileNotFound(result.message or ProfileNotFound.user_message)
    raise StatsUnavailable(result.message or config.FETCH_ERROR_MESSAGE)


def clear_locks() -> None:
    """Test helper: release per-user locks between event loops."""
    _locks.clear()
