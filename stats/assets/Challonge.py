"""Read public Challonge brackets for the Host Script and standalone Stats."""

import json
import re
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from curl_cffi.requests import Session
from dateutil.parser import parse as parse_date


class ChallongeFetchError(RuntimeError):
    pass


_STORE = re.compile(r"""(?:window\._initialStoreState)?\[['"]TournamentStore['"]\]\s*=\s*""")
_FLIGHT = re.compile(r"self\.__next_f\.push\(\s*")
_DECODER = json.JSONDecoder()


@dataclass(frozen=True)
class BracketRequest:
    url: str
    tournament_id: str
    start_time: str | None


def _find_summary(value):
    if isinstance(value, dict):
        summary = value.get("tournamentSummary")
        if isinstance(summary, dict):
            data = summary.get("data")
            if isinstance(data, dict) and data.get("type") == "tournament_summary":
                return data
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return None
    for child in children:
        result = _find_summary(child)
        if result is not None:
            return result
    return None


def _load_summary(soup):
    chunks = []
    for script in soup.find_all("script"):
        content = script.string or ""
        for marker in _FLIGHT.finditer(content):
            try:
                chunk, _ = _DECODER.raw_decode(content, marker.end())
            except ValueError:
                continue
            if isinstance(chunk, list) and len(chunk) >= 2 and chunk[0] == 1 and isinstance(chunk[1], str):
                chunks.append(chunk[1])
    for row in "".join(chunks).split("\n"):
        _, _, payload = row.partition(":")
        if '"tournamentSummary"' in payload:
            try:
                summary = _find_summary(json.loads(payload))
            except ValueError:
                continue
            if summary is not None:
                return summary
    return None


def _normalize(data, url):
    if not isinstance(data, dict) or not isinstance(data.get("matches_by_round"), dict):
        raise ChallongeFetchError(f"Unexpected Challonge bracket data for {url}.")
    participants = data.get("participants") or {}
    rounds = {}
    for round_key, matches in data["matches_by_round"].items():
        if isinstance(matches, dict):
            matches = list(matches.values())
        if not isinstance(matches, list):
            raise ChallongeFetchError(f"Invalid match list in round {round_key} for {url}.")
        normal = []
        for match in matches:
            if not isinstance(match, dict):
                raise ChallongeFetchError(f"Invalid match in round {round_key} for {url}.")
            item = dict(match)
            item.setdefault("round", round_key)
            for side in ("player1", "player2"):
                player_id = item.get(f"{side}_id")
                player = item.get(side) or participants.get(str(player_id))
                if (player or player_id is not None) and (
                    not isinstance(player, dict) or player.get("id") is None or not player.get("display_name")
                ):
                    raise ChallongeFetchError(f"Missing {side} in round {round_key} for {url}.")
                item[side] = player or {}
            scores = item.get("scores")
            if isinstance(scores, dict):
                scores = [scores.get(str((item.get(side) or {}).get("id"))) for side in ("player1", "player2")]
            item["scores"] = list(scores[:2]) if isinstance(scores, list) and len(scores) >= 2 else [None, None]
            normal.append(item)
        rounds[round_key] = normal
    return {**data, "matches_by_round": rounds}


def parse_challonge_page(html, url, *, tzinfos=None):
    """Return normalized legacy data or the request for a modern page's bracket."""
    soup = BeautifulSoup(html, "lxml")
    for script in soup.find_all("script"):
        content = script.string or ""
        marker = _STORE.search(content)
        if marker:
            try:
                data, _ = _DECODER.raw_decode(content, marker.end())
            except ValueError as exc:
                raise ChallongeFetchError(f"Invalid embedded Challonge bracket for {url}.") from exc
            result = _normalize(data, url)
            start = soup.select_one(".start-time")
            if start and tzinfos is not None:
                result["time"] = parse_date(start.get_text(strip=True), tzinfos=tzinfos)
            return result

    summary = _load_summary(soup)
    if summary:
        attributes = summary.get("attributes") or {}
        parsed = urlsplit(url)
        slug = attributes.get("url")
        host = parsed.hostname or ""
        if not (host == "challonge.com" or host.endswith(".challonge.com")):
            raise ChallongeFetchError(f"Expected a Challonge tournament link: {url}.")
        if (not isinstance(slug, str) or not re.fullmatch(r"[\w-]+", slug, re.ASCII)
                or slug != parsed.path.rstrip("/").rsplit("/", 1)[-1] or not summary.get("id")):
            raise ChallongeFetchError(f"Challonge returned the wrong tournament for {url}.")
        endpoint = urlunsplit(("https", host, "/api/iris/tournament/bracket.json", urlencode({"url": slug}), ""))
        return BracketRequest(endpoint, str(summary["id"]), attributes.get("start_at") or attributes.get("started_at"))

    if not html.strip():
        detail = "the response body was empty"
    else:
        detail = "no supported bracket data was found"
        if soup.title and soup.title.get_text(strip=True):
            detail += f" (page title: {soup.title.get_text(strip=True)[:120]})"
    raise ChallongeFetchError(f"Could not read Challonge match data for {url}: {detail}.")


def parse_challonge_bracket(response, request, page_url, *, include_time=False):
    _check_response(response, request.url)
    try:
        data = response.json()
    except ValueError as exc:
        raise ChallongeFetchError(f"Challonge did not return bracket JSON for {page_url}.") from exc
    result = _normalize(data, page_url)
    if str((result.get("tournament") or {}).get("id")) != request.tournament_id:
        raise ChallongeFetchError(f"Challonge returned the wrong bracket for {page_url}.")
    if include_time and request.start_time:
        result["time"] = parse_date(request.start_time)
    return result


def _check_response(response, url):
    if response.status_code >= 400:
        raise ChallongeFetchError(f"Could not fetch {url}: HTTP {response.status_code}.")


def _read_page_response(response, url, tzinfos=None):
    _check_response(response, url)
    return parse_challonge_page(response.text, response.url or url, tzinfos=tzinfos)


def load_challonge_matches(url):
    with Session(impersonate="chrome123") as session:
        result = _read_page_response(session.get(url, timeout=20), url)
        if isinstance(result, BracketRequest):
            return parse_challonge_bracket(session.get(result.url, timeout=20), result, url)
        return result


async def load_challonge_matches_async(session, url, *, tzinfos):
    result = _read_page_response(await session.get(url, timeout=20), url, tzinfos)
    if isinstance(result, BracketRequest):
        return parse_challonge_bracket(
            await session.get(result.url, timeout=20), result, url, include_time=True
        )
    return result
