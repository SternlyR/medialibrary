"""Games diary: which games were played in which years, with cover art.

Covers and search come from IGDB (the database Backloggd also uses), which
needs a free Twitch developer app. History can be imported once from a
public Backloggd profile; that import runs on the server, since Backloggd's
bot shield blocks datacenter addresses.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

import httpx
from bs4 import BeautifulSoup

from medialibrary.config import settings

IGDB_URL = "https://api.igdb.com/v4/games"
COVER_URL = "https://images.igdb.com/igdb/image/upload/t_cover_big_2x/{}.jpg"
DEBUG_DIR = Path(__file__).resolve().parent.parent / "data"

_token: dict = {"value": None, "expires": 0.0}


def igdb_configured() -> bool:
    return bool(settings.twitch_client_id and settings.twitch_client_secret)


async def _igdb_token(client: httpx.AsyncClient) -> str:
    if _token["value"] and time.time() < _token["expires"] - 300:
        return _token["value"]
    r = await client.post("https://id.twitch.tv/oauth2/token", params={
        "client_id": settings.twitch_client_id,
        "client_secret": settings.twitch_client_secret,
        "grant_type": "client_credentials",
    })
    r.raise_for_status()
    data = r.json()
    _token["value"] = data["access_token"]
    _token["expires"] = time.time() + int(data.get("expires_in", 3600))
    return _token["value"]


def _year(ts) -> Optional[int]:
    if not ts:
        return None
    return time.gmtime(int(ts)).tm_year


async def search_igdb(query: str, limit: int = 15) -> list[dict]:
    """Games matching `query`, best first, each with a cover URL when IGDB has one."""
    q = query.replace('"', " ").replace("\\", " ").strip()
    if not q:
        return []
    async with httpx.AsyncClient(timeout=15) as client:
        token = await _igdb_token(client)
        body = (f'search "{q}"; fields name,first_release_date,cover.image_id,platforms.abbreviation; '
                f'where version_parent = null; limit {int(limit)};')
        r = await client.post(IGDB_URL, content=body, headers={
            "Client-ID": settings.twitch_client_id, "Authorization": f"Bearer {token}",
        })
        r.raise_for_status()
    out = []
    for g in r.json():
        cover = (g.get("cover") or {}).get("image_id")
        out.append({
            "igdb_id": g["id"],
            "title": g.get("name") or "",
            "release_year": _year(g.get("first_release_date")),
            "cover_url": COVER_URL.format(cover) if cover else None,
            "platforms": [p.get("abbreviation") for p in g.get("platforms") or [] if p.get("abbreviation")],
        })
    return out


# ── Backloggd import ─────────────────────────────────────────────────────────

_DATE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),\s+((?:19|20)\d{2})(?!\d)")
_MON = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _big_cover(src: str) -> Optional[str]:
    if not src or "igdb.com" not in src:
        return None
    src = "https:" + src if src.startswith("//") else src
    return re.sub(r"/t_[a-z0-9_]+/", "/t_cover_big_2x/", src)


def parse_backloggd_page(html: str) -> list[dict]:
    """Game cards on a Backloggd list page -> [{slug, title, cover_url, year}].

    Written to tolerate layout changes: a card is any link to /games/<slug>/
    that wraps a cover image; the date is any "Mon D, YYYY" text near it.
    """
    soup = BeautifulSoup(html, "html.parser")
    games, seen = [], set()
    for a in soup.select('a[href*="/games/"]'):
        m = re.search(r"/games/([^/?#]+)/?", a.get("href", ""))
        img = a.find("img")
        if not m or not img or m.group(1) in seen:
            continue
        slug = m.group(1)
        if slug in ("lib", "played", "playing", "backlog", "wishlist"):
            continue
        seen.add(slug)
        title = (img.get("alt") or a.get("title") or a.get_text(" ", strip=True) or slug).strip()
        cover = _big_cover(img.get("src") or img.get("data-src") or "")
        year = date = None
        node = a
        for _ in range(4):       # look for a date in the card around the link
            node = node.parent
            if node is None:
                break
            found = _DATE.search(node.get_text(" ", strip=True))
            if found:
                year = int(found.group(3))
                date = f"{year}-{_MON[found.group(1)[:3].lower()]:02d}-{int(found.group(2)):02d}"
                break
        games.append({"slug": slug, "title": title, "cover_url": cover, "year": year, "date": date})
    return games


def _fetch(url: str) -> tuple[int, str]:
    try:
        from curl_cffi import requests as cffi   # gets past bot shields better than httpx
        r = cffi.get(url, impersonate="chrome", timeout=30)
    except ImportError:
        r = httpx.get(url, timeout=30, follow_redirects=True,
                      headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"})
    return r.status_code, r.text


def fetch_backloggd(username: str, max_pages: int = 30) -> dict:
    """Played (with last-played dates) and Playing lists from a public profile."""
    lists = {
        "played": f"https://backloggd.com/u/{username}/games/played/by/last_played/type:played;/",
        "playing": f"https://backloggd.com/u/{username}/games/added/type:playing;/",
    }
    out: dict = {}
    for name, base in lists.items():
        games: list[dict] = []
        seen: set = set()
        for page in range(1, max_pages + 1):
            status, html = _fetch(base if page == 1 else f"{base}?page={page}")
            if "anubis" in html[:20000].lower() or "not a bot" in html[:5000].lower():
                raise RuntimeError("Backloggd answered with its bot check (Anubis), which only a real browser "
                                   "can pass. Use the export script and upload the file instead.")
            if status != 200:
                if page == 1:
                    raise RuntimeError(f"Backloggd returned HTTP {status} for the {name} list")
                break
            found = [g for g in parse_backloggd_page(html) if g["slug"] not in seen]
            if not found:
                if page == 1:
                    DEBUG_DIR.mkdir(exist_ok=True)
                    (DEBUG_DIR / f"backloggd_{name}_debug.html").write_text(html)
                break
            for g in found:
                seen.add(g["slug"])
                games.append(g)
            time.sleep(0.5)
        out[name] = games
    return out


# ── Steam (optional): the games you own but haven't played ─────────────────────

STEAM_API = "https://api.steampowered.com"
_steam_id: dict = {"value": None}


def steam_configured() -> bool:
    return bool(settings.steam_api_key and settings.steam_id)


def steam_cover(appid: int) -> str:
    """Steam's portrait library art (the 'box' look); some older games lack it."""
    return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/library_600x900.jpg"


async def _resolve_steam_id(client: httpx.AsyncClient) -> str:
    raw = settings.steam_id.strip().rstrip("/")
    raw = re.sub(r"^https?://steamcommunity\.com/(id|profiles)/", "", raw)
    if re.fullmatch(r"\d{17}", raw):
        return raw
    if _steam_id["value"]:
        return _steam_id["value"]
    r = await client.get(f"{STEAM_API}/ISteamUser/ResolveVanityURL/v1/",
                         params={"key": settings.steam_api_key, "vanityurl": raw})
    r.raise_for_status()
    data = r.json().get("response", {})
    if data.get("success") != 1:
        raise RuntimeError(f"Steam doesn't know a profile called “{raw}”. Use your SteamID64 or custom URL name.")
    _steam_id["value"] = data["steamid"]
    return data["steamid"]


async def steam_owned_games() -> list[dict]:
    """Every game on the Steam account with its playtime in minutes."""
    async with httpx.AsyncClient(timeout=20) as client:
        steamid = await _resolve_steam_id(client)
        r = await client.get(f"{STEAM_API}/IPlayerService/GetOwnedGames/v1/",
                             params={"key": settings.steam_api_key, "steamid": steamid,
                                     "include_appinfo": 1, "include_played_free_games": 0, "format": "json"})
        r.raise_for_status()
        games = r.json().get("response", {}).get("games")
    if games is None:
        raise RuntimeError("Steam returned no games. Set your profile's Game details to Public "
                           "(Steam → Profile → Edit Profile → Privacy Settings).")
    return [{"appid": g["appid"], "title": g.get("name") or f"App {g['appid']}",
             "minutes": int(g.get("playtime_forever") or 0), "cover_url": steam_cover(g["appid"])}
            for g in games]
