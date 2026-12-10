"""FastAPI server — REST API for the media library.

This is the foundation for the long-term mobile/visual app.

Endpoints:
    POST /releases/lookup          Look up metadata without saving
    POST /releases                 Add a release to the library
    GET  /releases                 List all releases
    GET  /releases/{id}            Get a single release
    PATCH /releases/{id}           Update a release
    DELETE /releases/{id}          Remove a release
    GET  /releases/search?q=...    Search the library
    GET  /export/csv               Download CSV for Google Sheets

Run with:
    uvicorn medialibrary.server:app --reload
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime
from typing import Optional

from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from medialibrary.database import init_db, get_session, Movie, PhysicalRelease, AcquisitionItem, WatchlistItem
from medialibrary.metadata import enrich
from medialibrary.reference import (
    SOURCES as REF_SOURCES, build_picks, ensure_reference_loaded, serialize as serialize_pick,
    store_letterboxd_films,
)
from medialibrary.config import settings

app = FastAPI(
    title="Media Library API",
    description="Physical disc media library — metadata lookup and management.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # Tighten this for production
    allow_methods=["*"],
    allow_headers=["*"],
)

_engine = None
_engine_lock = None


async def get_engine():
    # A lock so concurrent first callers (a request plus the streaming refresh)
    # don't both run init_db's CREATE TABLEs / migrations.
    global _engine, _engine_lock
    if _engine is None:
        import asyncio
        _engine_lock = _engine_lock or asyncio.Lock()
        async with _engine_lock:
            if _engine is None:
                _engine = await init_db()
    return _engine


# ── Pydantic schemas ──────────────────────────────────────────────────────────

class LookupRequest(BaseModel):
    upc: Optional[str] = None
    title: Optional[str] = None
    year: Optional[int] = None
    label: Optional[str] = None
    bluray_com_id: Optional[int] = None
    bluray_com_url: Optional[str] = None
    tmdb_id: Optional[int] = None


class AddReleaseRequest(LookupRequest):
    set_name: Optional[str] = None
    notes: Optional[str] = None
    condition: Optional[str] = None


class UpdateReleaseRequest(BaseModel):
    # Movie fields
    title: Optional[str] = None
    year: Optional[int] = None
    director: Optional[str] = None
    runtime_minutes: Optional[int] = None
    mpaa_rating: Optional[str] = None
    genres: Optional[str] = None
    overview: Optional[str] = None
    letterboxd_rating: Optional[float] = None
    letterboxd_watched: Optional[bool] = None
    # Release fields
    format: Optional[str] = None
    label: Optional[str] = None
    region: Optional[str] = None
    physical_release_date: Optional[str] = None
    edition: Optional[str] = None
    set_name: Optional[str] = None
    disc_count: Optional[int] = None
    aspect_ratio: Optional[str] = None
    upc: Optional[str] = None
    cover_url: Optional[str] = None
    cover_url_back: Optional[str] = None
    cover_url_slip: Optional[str] = None
    cover_url_slipback: Optional[str] = None
    library_cover_url: Optional[str] = None
    notes: Optional[str] = None
    films_included: Optional[list] = None


class ReleaseResponse(BaseModel):
    id: int
    # Movie fields
    title: str
    year: Optional[int]
    director: Optional[str]
    runtime_minutes: Optional[int]
    mpaa_rating: Optional[str]
    genres: Optional[str]
    tmdb_id: Optional[int]
    imdb_id: Optional[str]
    # Release fields
    upc: Optional[str]
    bluray_com_id: Optional[int]
    format: Optional[str]
    label: Optional[str]
    region: Optional[str]
    physical_release_date: Optional[str]
    edition: Optional[str]
    set_name: Optional[str]
    disc_count: Optional[int]
    aspect_ratio: Optional[str]
    cover_url: Optional[str]
    cover_url_back: Optional[str]
    cover_url_slip: Optional[str] = None
    cover_url_slipback: Optional[str] = None
    library_cover_url: Optional[str] = None
    notes: Optional[str]
    overview: Optional[str]
    letterboxd_rating: Optional[float]
    letterboxd_watched: bool = False
    films_included: Optional[list] = None

    model_config = {"from_attributes": True}


def _parse_films(raw: str | None) -> list:
    """Deserialise films_included from JSON string stored in DB."""
    if not raw:
        return []
    import json
    try:
        result = json.loads(raw)
        return result if isinstance(result, list) else []
    except Exception:
        return []


def _is_watched(m: Optional[Movie]) -> bool:
    return bool(m and (m.letterboxd_watched or m.letterboxd_rating))


def _release_to_response(r: PhysicalRelease) -> dict:
    m = r.movie
    return {
        "id": r.id,
        "title": m.title if m else "",
        "year": m.year if m else None,
        "director": m.director if m else None,
        "runtime_minutes": m.runtime_minutes if m else None,
        "mpaa_rating": m.mpaa_rating if m else None,
        "genres": m.genres if m else None,
        "tmdb_id": m.tmdb_id if m else None,
        "imdb_id": m.imdb_id if m else None,
        "upc": r.upc,
        "bluray_com_id": r.bluray_com_id,
        "format": r.format,
        "label": r.label,
        "region": r.region,
        "physical_release_date": r.physical_release_date,
        "edition": r.edition,
        "set_name": r.set_name,
        "disc_count": r.disc_count,
        "aspect_ratio": r.aspect_ratio,
        "cover_url": r.cover_url,
        "cover_url_back": r.cover_url_back,
        "cover_url_slip": r.cover_url_slip,
        "cover_url_slipback": r.cover_url_slipback,
        "library_cover_url": r.library_cover_url,
        "notes": r.notes,
        "overview": m.overview if m else None,
        "letterboxd_rating": m.letterboxd_rating if m else None,
        "letterboxd_watched": _is_watched(m),
        "films_included": _parse_films(r.films_included),
    }


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.post("/releases/lookup", summary="Look up metadata without saving")
async def lookup_release(req: LookupRequest):
    """Fetch enriched metadata for a disc. Useful before deciding to add it."""
    if not any([req.upc, req.title, req.bluray_com_id, req.tmdb_id]):
        raise HTTPException(400, "Provide at least one of: upc, title, bluray_com_id, tmdb_id")

    result = await enrich(
        upc=req.upc,
        title=req.title,
        year=req.year,
        label=req.label,
        bluray_com_id=req.bluray_com_id,
        bluray_com_url=req.bluray_com_url,
        tmdb_id=req.tmdb_id,
    )
    return result.to_dict()


@app.post("/releases", status_code=201, summary="Add a release to the library")
async def add_release(req: AddReleaseRequest):
    """Look up metadata and persist the release + movie to the database."""
    if not any([req.upc, req.title, req.bluray_com_id, req.tmdb_id]):
        raise HTTPException(400, "Provide at least one of: upc, title, bluray_com_id, tmdb_id")

    result = await enrich(
        upc=req.upc,
        title=req.title,
        year=req.year,
        label=req.label,
        bluray_com_id=req.bluray_com_id,
        bluray_com_url=req.bluray_com_url,
        tmdb_id=req.tmdb_id,
    )
    if req.set_name:
        result.set_name = req.set_name

    engine = await get_engine()
    async with await get_session(engine) as session:
        # Upsert Movie
        movie = None
        if result.tmdb_id:
            stmt = select(Movie).where(Movie.tmdb_id == result.tmdb_id)
            movie = (await session.execute(stmt)).scalar_one_or_none()

        if not movie:
            movie = Movie(
                title=result.title,
                year=result.year,
                director=result.director,
                runtime_minutes=result.runtime_minutes,
                mpaa_rating=result.mpaa_rating,
                tmdb_id=result.tmdb_id,
                imdb_id=result.imdb_id,
                overview=result.overview,
                genres=result.genres,
                letterboxd_rating=result.letterboxd_rating,
            )
            session.add(movie)
            await session.flush()
        else:
            movie.director = result.director or movie.director
            movie.runtime_minutes = result.runtime_minutes or movie.runtime_minutes
            movie.mpaa_rating = result.mpaa_rating or movie.mpaa_rating
            if result.letterboxd_rating is not None:
                movie.letterboxd_rating = result.letterboxd_rating

        # Upsert PhysicalRelease
        release = None
        if result.upc:
            stmt = select(PhysicalRelease).where(PhysicalRelease.upc == result.upc)
            release = (await session.execute(stmt)).scalar_one_or_none()
        if not release and result.bluray_com_id:
            stmt = select(PhysicalRelease).where(PhysicalRelease.bluray_com_id == result.bluray_com_id)
            release = (await session.execute(stmt)).scalar_one_or_none()

        if not release:
            release = PhysicalRelease(
                movie_id=movie.id,
                upc=result.upc or None,
                bluray_com_id=result.bluray_com_id,
                format=result.format,
                label=result.label,
                region=result.region,
                physical_release_date=result.physical_release_date,
                edition=result.edition,
                set_name=result.set_name or req.set_name,
                disc_count=result.disc_count,
                aspect_ratio=result.aspect_ratio,
                cover_url=result.cover_url,
                cover_url_back=result.cover_url_back,
                cover_url_slip=result.cover_url_slip or None,
                cover_url_slipback=result.cover_url_slipback or None,
                notes=req.notes,
                films_included=json.dumps(result.films_included) if result.films_included else None,
            )
            session.add(release)
        else:
            release.cover_url = result.cover_url or release.cover_url
            release.label = result.label or release.label
            if result.films_included:
                release.films_included = json.dumps(result.films_included)

        await session.commit()
        await session.refresh(release)
        await session.refresh(movie)
        release.movie = movie

    return _release_to_response(release)


@app.get("/releases", summary="List all releases")
async def list_releases(
    q: Optional[str] = Query(None, description="Search by title"),
    format: Optional[str] = Query(None),
    label: Optional[str] = Query(None),
    region: Optional[str] = Query(None),
):
    engine = await get_engine()
    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).options(joinedload(PhysicalRelease.movie))
        if format:
            stmt = stmt.where(PhysicalRelease.format.ilike(f"%{format}%"))
        if label:
            stmt = stmt.where(PhysicalRelease.label.ilike(f"%{label}%"))
        if region:
            stmt = stmt.where(PhysicalRelease.region.ilike(f"%{region}%"))
        releases = (await session.execute(stmt)).scalars().all()

    results = [_release_to_response(r) for r in releases]

    if q:
        q_lower = q.lower()
        def _matches(r: dict) -> bool:
            if q_lower in (r.get("title") or "").lower():
                return True
            for film in (r.get("films_included") or []):
                film_title = film.get("title", "") if isinstance(film, dict) else film
                if q_lower in film_title.lower():
                    return True
            return False
        results = [r for r in results if _matches(r)]

    return sorted(results, key=lambda r: r["title"])


@app.get("/releases/{release_id}", summary="Get a single release")
async def get_release(release_id: int):
    engine = await get_engine()
    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).where(
            PhysicalRelease.id == release_id
        ).options(joinedload(PhysicalRelease.movie))
        release = (await session.execute(stmt)).scalar_one_or_none()

    if not release:
        raise HTTPException(404, f"Release {release_id} not found")
    return _release_to_response(release)


@app.patch("/releases/{release_id}", summary="Update a release")
async def update_release(release_id: int, req: UpdateReleaseRequest):
    engine = await get_engine()
    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).where(
            PhysicalRelease.id == release_id
        ).options(joinedload(PhysicalRelease.movie))
        release = (await session.execute(stmt)).scalar_one_or_none()
        if not release:
            raise HTTPException(404, f"Release {release_id} not found")

        movie = release.movie
        movie_fields = {"title", "year", "director", "runtime_minutes", "mpaa_rating", "genres", "overview", "letterboxd_rating", "letterboxd_watched"}
        release_fields = {"format", "label", "region", "physical_release_date", "edition", "set_name", "disc_count", "aspect_ratio", "upc", "cover_url", "cover_url_back", "cover_url_slip", "cover_url_slipback", "library_cover_url", "notes"}

        for field, value in req.model_dump(exclude_none=True).items():
            if field == "letterboxd_watched":
                movie.letterboxd_watched = WATCHED_MANUAL if value else 0
            elif field in movie_fields:
                setattr(movie, field, value)
            elif field in release_fields:
                setattr(release, field, value)
            elif field == "films_included":
                release.films_included = json.dumps(value) if value else None

        await session.commit()
        await session.refresh(release)
        await session.refresh(movie)
        release.movie = movie

    return _release_to_response(release)


@app.delete("/releases/{release_id}", status_code=204, summary="Remove a release")
async def delete_release(release_id: int):
    engine = await get_engine()
    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).where(PhysicalRelease.id == release_id)
        release = (await session.execute(stmt)).scalar_one_or_none()
        if not release:
            raise HTTPException(404, f"Release {release_id} not found")
        await session.delete(release)
        await session.commit()


def _csv_safe(value) -> str:
    if value is None:
        return ""
    s = str(value)
    # Prevent spreadsheet formula injection from scraped text.
    if s and s[0] in "=+-@\t\r" and not _is_number(s):
        return "'" + s
    return s


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def _films_csv(raw: str | None) -> str:
    parts = []
    for f in _parse_films(raw):
        if isinstance(f, dict):
            title = f.get("title") or ""
            year = f.get("year")
            parts.append(f"{title} ({year})" if title and year else str(title))
        else:
            parts.append(str(f))
    return "; ".join(p for p in parts if p)


_EXPORT_COLUMNS = [
    ("Title",                 lambda r, m: m.title if m else ""),
    ("Year",                  lambda r, m: m.year if m else None),
    ("Director",              lambda r, m: m.director if m else None),
    ("Genres",                lambda r, m: m.genres if m else None),
    ("Runtime (min)",         lambda r, m: m.runtime_minutes if m else None),
    ("MPAA Rating",           lambda r, m: m.mpaa_rating if m else None),
    ("Letterboxd Rating",     lambda r, m: m.letterboxd_rating if m else None),
    ("Watched",               lambda r, m: "yes" if _is_watched(m) else "no"),
    ("Overview",              lambda r, m: m.overview if m else None),
    ("Format",                lambda r, m: r.format),
    ("Label",                 lambda r, m: r.label),
    ("Region",                lambda r, m: r.region),
    ("Edition",               lambda r, m: r.edition),
    ("Set",                   lambda r, m: r.set_name),
    ("Films Included",        lambda r, m: _films_csv(r.films_included)),
    ("Disc Count",            lambda r, m: r.disc_count),
    ("Aspect Ratio",          lambda r, m: r.aspect_ratio),
    ("Physical Release Date", lambda r, m: r.physical_release_date),
    ("Owned",                 lambda r, m: r.owned),
    ("Condition",             lambda r, m: r.condition),
    ("Notes",                 lambda r, m: r.notes),
    ("UPC",                   lambda r, m: r.upc),
    ("TMDB ID",               lambda r, m: m.tmdb_id if m else None),
    ("IMDb ID",               lambda r, m: m.imdb_id if m else None),
    ("Bluray.com ID",         lambda r, m: r.bluray_com_id),
    ("Cover URL",             lambda r, m: r.cover_url),
    ("Back Cover URL",        lambda r, m: r.cover_url_back),
    ("Slip Cover URL",        lambda r, m: r.cover_url_slip),
    ("Slip Back URL",         lambda r, m: r.cover_url_slipback),
    ("Library Cover URL",     lambda r, m: r.library_cover_url),
    ("Added",                 lambda r, m: r.created_at.strftime("%Y-%m-%d") if r.created_at else None),
]


@app.get("/export/csv", summary="Download all library metadata as CSV")
async def export_csv():
    engine = await get_engine()
    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).options(joinedload(PhysicalRelease.movie))
        releases = (await session.execute(stmt)).scalars().all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([name for name, _ in _EXPORT_COLUMNS])
    for r in sorted(releases, key=lambda x: ((x.movie.title or "").lower() if x.movie else "", x.id)):
        writer.writerow([_csv_safe(get(r, r.movie)) for _, get in _EXPORT_COLUMNS])

    filename = f"medialibrary-{datetime.now().strftime('%Y-%m-%d')}.csv"
    # BOM so Excel opens accented titles correctly.
    return StreamingResponse(
        iter(["﻿" + output.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/sync/letterboxd", summary="Sync Letterboxd ratings for all library movies")
async def sync_letterboxd(username: Optional[str] = Query(None)):
    """Fetch all ratings from a public Letterboxd profile and update matching movies.

    Uses LETTERBOXD_USERNAME from config if username query param is not provided.
    """
    from medialibrary.api.letterboxd import LetterboxdClient, _normalize
    from datetime import datetime

    lb_user = username or settings.letterboxd_username
    if not lb_user:
        raise HTTPException(400, "Provide ?username= or set LETTERBOXD_USERNAME in .env")

    lb_client = LetterboxdClient()
    try:
        ratings = await lb_client.get_all_ratings(lb_user)
    except Exception as e:
        raise HTTPException(502, f"Letterboxd fetch failed: {e}")

    index = lb_client.build_index(ratings)

    # The full Films grid includes watched-but-unrated films; Cloudflare sometimes
    # blocks its later pages, so a failure here shouldn't sink the rating sync.
    watched_error = None
    try:
        watched = await lb_client.get_watched_films(lb_user)
    except Exception as e:
        watched, watched_error = [], str(e)

    engine = await get_engine()
    async with await get_session(engine) as session:
        movies = (await session.execute(select(Movie))).scalars().all()
        matched = 0
        now = datetime.utcnow()
        for movie in movies:
            key = (_normalize(movie.title), movie.year)
            if key in index:
                movie.letterboxd_rating = index[key]
                movie.letterboxd_synced_at = now
                matched += 1
        watched_matched = _apply_watched(movies, watched, now,
                                         watched_complete=watched_error is None and bool(watched))
        if watched_error is None and watched:
            await store_letterboxd_films(session, watched)
        await session.commit()

    return {
        "letterboxd_username": lb_user,
        "ratings_fetched": len(ratings),
        "library_titles": len(movies),
        "matched": matched,
        "watched_fetched": len(watched),
        "watched_matched": watched_matched,
        "watched_error": watched_error,
    }


# letterboxd_watched values: 0 = not watched, 1 = from Letterboxd, 2 = set by hand.
WATCHED_SYNCED = 1
WATCHED_MANUAL = 2


def _apply_watched(movies, watched, now, ratings_complete: bool = True,
                   watched_complete: bool = False) -> int:
    """ratings_complete: the list carries every rating, so an unrated entry
    means "no rating" and clears any stale one.
    watched_complete: the list is the user's whole watched history, so a
    Letterboxd-sourced watched mark on a film missing from it is stale."""
    from medialibrary.api.letterboxd import LetterboxdClient
    matched = 0
    for movie in movies:
        f = LetterboxdClient.match_films(watched, movie.title or "", movie.year)
        if not f:
            if watched_complete and movie.letterboxd_watched == WATCHED_SYNCED:
                movie.letterboxd_watched = 0
            continue
        if movie.letterboxd_watched != WATCHED_MANUAL:
            movie.letterboxd_watched = WATCHED_SYNCED
        if f.rating is not None or ratings_complete:
            movie.letterboxd_rating = f.rating
        movie.letterboxd_synced_at = now
        matched += 1
    return matched


@app.post("/import/letterboxd", summary="Import watched films and ratings from a Letterboxd data export")
async def import_letterboxd(file: UploadFile = File(...)):
    """Accepts the export .zip (Settings → Data → Export your data) or its
    watched.csv / ratings.csv on their own."""
    import zipfile
    from medialibrary.api.letterboxd import WatchedFilm

    content = await file.read()
    csvs: dict[str, str] = {}
    if zipfile.is_zipfile(io.BytesIO(content)):
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            for name in zf.namelist():
                base = name.rsplit("/", 1)[-1].lower()
                if base in ("watched.csv", "ratings.csv") and "/" not in name.strip("/"):
                    csvs[base] = zf.read(name).decode("utf-8-sig", "replace")
    else:
        text = content.decode("utf-8-sig", "replace")
        header = text.split("\n", 1)[0].lower()
        csvs["ratings.csv" if "rating" in header else "watched.csv"] = text

    if not csvs:
        raise HTTPException(400, "No watched.csv or ratings.csv found — upload the Letterboxd export .zip")

    films: dict[tuple, WatchedFilm] = {}
    for base in ("watched.csv", "ratings.csv"):   # ratings last so they win
        for row in csv.DictReader(io.StringIO(csvs.get(base, ""))):
            name = (row.get("Name") or "").strip()
            if not name:
                continue
            year_s = (row.get("Year") or "").strip()
            year = int(year_s) if year_s.isdigit() else None
            rating = None
            try:
                rating = float(row["Rating"]) if row.get("Rating") else None
            except ValueError:
                pass
            prev = films.get((name, year))
            films[(name, year)] = WatchedFilm(
                title=name, year=year, slug="",
                rating=rating if rating is not None else (prev.rating if prev else None),
            )

    engine = await get_engine()
    async with await get_session(engine) as session:
        movies = (await session.execute(select(Movie))).scalars().all()
        matched = _apply_watched(movies, list(films.values()), datetime.utcnow(),
                                 ratings_complete="ratings.csv" in csvs,
                                 watched_complete="watched.csv" in csvs)
        if "watched.csv" in csvs:
            await store_letterboxd_films(session, list(films.values()))
        await session.commit()

    return {"films_in_export": len(films), "library_titles": len(movies), "matched": matched}


@app.post("/releases/{release_id}/refresh-letterboxd", summary="Refresh Letterboxd rating for one release")
async def refresh_letterboxd_rating(release_id: int):
    """Re-fetch the configured user's Letterboxd rating for this specific release.

    Uses the two-tier strategy (RSS feed + direct film page scrape) so it works
    for both recent and older ratings.
    """
    from medialibrary.api.letterboxd import LetterboxdClient

    lb_user = settings.letterboxd_username
    if not lb_user:
        raise HTTPException(400, "LETTERBOXD_USERNAME not set in .env")

    engine = await get_engine()
    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).where(
            PhysicalRelease.id == release_id
        ).options(joinedload(PhysicalRelease.movie))
        release = (await session.execute(stmt)).scalar_one_or_none()
        if not release:
            raise HTTPException(404, f"Release {release_id} not found")

        movie = release.movie
        lb_client = LetterboxdClient()
        rating = await lb_client.get_rating_for_film(
            lb_user,
            title=movie.title,
            year=movie.year,
            tmdb_id=movie.tmdb_id,
        )

        if rating is not None:
            movie.letterboxd_rating = rating
            await session.commit()
            await session.refresh(release)
            await session.refresh(movie)
            release.movie = movie

    return _release_to_response(release)


@app.get("/releases/{release_id}/trailer", summary="Get YouTube trailer video ID for a release")
async def get_trailer(release_id: int):
    """Fetch the official trailer YouTube video ID from TMDB for this release's movie."""
    engine = await get_engine()
    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).where(
            PhysicalRelease.id == release_id
        ).options(joinedload(PhysicalRelease.movie))
        release = (await session.execute(stmt)).scalar_one_or_none()
        if not release:
            raise HTTPException(404, f"Release {release_id} not found")
        movie = release.movie

    if not movie or not movie.tmdb_id:
        raise HTTPException(404, "No TMDB ID for this release — re-enrich first")

    if not settings.tmdb_api_key:
        raise HTTPException(503, "TMDB API key not configured")

    import httpx
    url = f"{settings.tmdb_base_url}/movie/{movie.tmdb_id}/videos"
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(url, params={"api_key": settings.tmdb_api_key, "language": "en-US"})
        r.raise_for_status()
        videos = r.json().get("results", [])

    # Prefer official English trailers; fall back to any trailer
    def score(v):
        return (v.get("site") == "YouTube") * 4 + (v.get("type") == "Trailer") * 2 + v.get("official", False) * 1

    youtube_trailers = [v for v in videos if v.get("site") == "YouTube" and v.get("type") == "Trailer"]
    if not youtube_trailers:
        raise HTTPException(404, "No trailer found on TMDB for this film")

    best = max(youtube_trailers, key=score)
    return {
        "video_id": best["key"],
        "name": best.get("name", ""),
        "title": movie.title,
        "year": movie.year,
    }


@app.post("/releases/{release_id}/re-enrich", summary="Re-run full enrichment pipeline for an existing release")
async def re_enrich_release(release_id: int):
    """Re-fetch all metadata (TMDB, Blu-ray.com, Letterboxd) and overwrite the record.

    Useful after enrichment bug-fixes so existing entries don't need to be
    deleted and re-scanned.
    """
    engine = await get_engine()
    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).where(
            PhysicalRelease.id == release_id
        ).options(joinedload(PhysicalRelease.movie))
        release = (await session.execute(stmt)).scalar_one_or_none()
        if not release:
            raise HTTPException(404, f"Release {release_id} not found")
        movie = release.movie

    result = await enrich(
        upc=release.upc or None,
        title=movie.title if movie else None,
        year=movie.year if movie else None,
        label=release.label or None,
        bluray_com_id=release.bluray_com_id or None,
        tmdb_id=movie.tmdb_id if movie else None,
    )

    async with await get_session(engine) as session:
        stmt = select(PhysicalRelease).where(
            PhysicalRelease.id == release_id
        ).options(joinedload(PhysicalRelease.movie))
        release = (await session.execute(stmt)).scalar_one_or_none()
        movie = release.movie

        # Update movie fields
        movie.title = result.title or movie.title
        movie.year = result.year or movie.year
        movie.director = result.director or movie.director
        movie.runtime_minutes = result.runtime_minutes or movie.runtime_minutes
        movie.mpaa_rating = result.mpaa_rating or movie.mpaa_rating
        movie.genres = result.genres or movie.genres
        movie.overview = result.overview or movie.overview
        if result.tmdb_id:
            movie.tmdb_id = result.tmdb_id
        if result.imdb_id:
            movie.imdb_id = result.imdb_id
        if result.letterboxd_rating is not None:
            movie.letterboxd_rating = result.letterboxd_rating

        # Update release fields
        release.format = result.format or release.format
        release.label = result.label or release.label
        release.region = result.region or release.region
        release.physical_release_date = result.physical_release_date or release.physical_release_date
        release.edition = result.edition or release.edition
        release.disc_count = result.disc_count or release.disc_count
        release.aspect_ratio = result.aspect_ratio or release.aspect_ratio
        if result.cover_url:
            release.cover_url = result.cover_url
        if result.cover_url_back:
            release.cover_url_back = result.cover_url_back
        if result.cover_url_slip:
            release.cover_url_slip = result.cover_url_slip
        if result.cover_url_slipback:
            release.cover_url_slipback = result.cover_url_slipback
        if result.bluray_com_id:
            release.bluray_com_id = result.bluray_com_id
        if result.films_included:
            release.films_included = json.dumps(result.films_included)

        await session.commit()
        await session.refresh(release)
        await session.refresh(movie)
        release.movie = movie

    return _release_to_response(release)


@app.get("/debug/tmdb-search", summary="Show raw TMDB search results for a query")
async def debug_tmdb_search(q: str = Query(...), year: Optional[int] = Query(None)):
    """Diagnostic: returns the raw TMDB candidate list and which result _pick_best selects."""
    from medialibrary.api.tmdb import TMDBClient, _pick_best, _norm
    tmdb = TMDBClient()
    results = await tmdb.search_movie(q, year)
    if not results and year:
        results = await tmdb.search_movie(q, None)
    best = _pick_best(results, q) if results else None
    return {
        "query": q,
        "year": year,
        "query_norm": _norm(q),
        "results": [
            {
                "id": r.get("id"),
                "title": r.get("title"),
                "title_norm": _norm(r.get("title", "")),
                "release_date": r.get("release_date", "")[:4],
                "popularity": r.get("popularity"),
                "exact_match": _norm(r.get("title", "")) == _norm(q),
            }
            for r in results[:10]
        ],
        "pick_best_id": best.get("id") if best else None,
        "pick_best_title": best.get("title") if best else None,
    }


@app.get("/debug/bluray-upc", summary="Show raw Blu-ray.com data for a UPC")
async def debug_bluray_upc(upc: str = Query(...)):
    """Diagnostic: shows exactly what our Blu-ray.com scraper returns for a UPC,
    including the raw films_included list before any TMDB enrichment."""
    from medialibrary.api.bluray import BlurayClient
    from medialibrary.metadata import _normalize_lookup_title
    client = BlurayClient()
    candidates = await client.search(upc)
    if not candidates:
        return {"upc": upc, "candidates": [], "detail": None}
    stub = candidates[0]
    detail = await client.get_release(stub["bluray_com_id"], stub.get("detail_url"))
    films = (detail or {}).get("films_included", [])
    return {
        "upc": upc,
        "stub": stub,
        "detail_title": (detail or {}).get("title"),
        "film_year": (detail or {}).get("film_year"),
        "films_included_raw": films,
        "films_included_normalized": [_normalize_lookup_title(f) for f in films],
    }


@app.get("/debug/bluray-id", summary="Show raw Blu-ray.com data for a release ID")
async def debug_bluray_id(id: int = Query(...), url: Optional[str] = Query(None)):
    """Diagnostic: fetches the Blu-ray.com detail page directly by ID (+ optional URL)
    and shows what the scraper extracts — title, films_included, year, etc."""
    from medialibrary.api.bluray import BlurayClient
    client = BlurayClient()
    detail = await client.get_release(id, url)
    if not detail:
        return {"bluray_com_id": id, "detail": None, "error": "404 or fetch failed"}
    return {
        "bluray_com_id": id,
        "url_used": url or f"https://www.blu-ray.com/movies/_/{id}/",
        "title": detail.get("title"),
        "film_year": detail.get("film_year"),
        "director": detail.get("director"),
        "label": detail.get("label"),
        "region": detail.get("region"),
        "format": detail.get("format"),
        "films_included": detail.get("films_included", []),
    }


@app.get("/debug/bluray-quicksearch", summary="Show raw quicksearch response for a barcode")
async def debug_bluray_quicksearch(upc: str = Query(...)):
    """Diagnostic: shows the raw HTML snippet from Blu-ray.com quicksearch and
    what _parse_search_results extracts from it."""
    import httpx
    from medialibrary.api.bluray import HEADERS, _parse_search_results
    qs_headers = {
        **HEADERS,
        "Referer": "https://www.blu-ray.com/",
        "X-Requested-With": "XMLHttpRequest",
    }
    params = {
        "quicksearch": "1",
        "quicksearch_keyword": upc,
        "section": "bluraymovies",
        "quicksearch_country": "ALL",
    }
    async with httpx.AsyncClient(headers=qs_headers, timeout=20, follow_redirects=True) as client:
        r = await client.get("https://www.blu-ray.com/search/", params=params)
    candidates = _parse_search_results(r.text)
    return {
        "upc": upc,
        "status_code": r.status_code,
        "final_url": str(r.url),
        "response_length": len(r.text),
        "response_snippet": r.text[:2000],
        "candidates_parsed": candidates,
    }


@app.get("/debug/tmdb-collection", summary="Show TMDB collection search results")
async def debug_tmdb_collection(q: str = Query(...)):
    """Diagnostic: tries all collection-search strategies for a disc title.
    Shows which variant (if any) resolves to a collection and its film list."""
    from medialibrary.api.tmdb import TMDBClient
    tmdb = TMDBClient()
    # Show raw collection search results for the query as-is
    raw_results = await tmdb.search_collection(q)
    raw_out = [{"id": c.get("id"), "name": c.get("name")} for c in raw_results[:5]]
    # Run the full multi-strategy finder
    parts = await tmdb.find_collection_for_title(q)
    return {
        "query": q,
        "raw_collection_search": raw_out,
        "find_collection_result": parts,
        "found": len(parts) >= 2,
    }


@app.get("/debug/enrich-trace", summary="Trace full enrichment pipeline step by step")
async def debug_enrich_trace(
    upc: Optional[str] = Query(None),
    bluray_com_id: Optional[int] = Query(None),
    bluray_com_url: Optional[str] = Query(None),
    title: Optional[str] = Query(None),
    year: Optional[int] = Query(None),
    tmdb_id: Optional[int] = Query(None),
):
    """Diagnostic: runs enrich() and returns the full result dict plus warnings.
    Useful for checking what each pipeline step actually produced."""
    from medialibrary.metadata import enrich
    if not any([upc, bluray_com_id, title, tmdb_id]):
        return {"error": "Provide at least one of: upc, bluray_com_id, title, tmdb_id"}
    result = await enrich(
        upc=upc,
        title=title,
        year=year,
        bluray_com_id=bluray_com_id,
        bluray_com_url=bluray_com_url,
        tmdb_id=tmdb_id,
    )
    d = result.to_dict()
    return {
        "title": d.get("title"),
        "year": d.get("year"),
        "director": d.get("director"),
        "genres": d.get("genres"),
        "overview": d.get("overview", "")[:200] if d.get("overview") else None,
        "tmdb_id": d.get("tmdb_id"),
        "upc": d.get("upc"),
        "bluray_com_id": d.get("bluray_com_id"),
        "format": d.get("format"),
        "label": d.get("label"),
        "region": d.get("region"),
        "films_included": d.get("films_included", []),
        "letterboxd_rating": d.get("letterboxd_rating"),
        "sources": d.get("sources", []),
        "warnings": d.get("warnings", []),
    }


@app.get("/bluray/search-covers", summary="Search blu-ray.com and return cover art options")
async def search_covers(
    title: str = Query(...),
    year: Optional[int] = Query(None),
):
    from medialibrary.api.bluray import BlurayClient
    client = BlurayClient()
    results = await client.search(title, year)
    if not results and year:
        results = await client.search(title)
    return [
        {
            "bluray_com_id": r["bluray_com_id"],
            "title": r["title"],
            "year": r.get("year"),
            "cover_url": r["cover_url"],
            "detail_url": r.get("detail_url", ""),
        }
        for r in results[:12]
    ]


@app.post("/import/csv", summary="Bulk import releases from a CSV file")
async def import_csv(file: UploadFile = File(...)):
    """Import multiple releases from a CSV file.

    Flexible column mapping — understands common header names from Google Sheets
    or the app's own export format. Skips rows that already exist (matched by
    title+year or UPC). Returns a summary with per-row errors.

    Required: a column containing the film title (title / film / movie / name).
    Optional: year, format, label, region, set / set_name, edition, notes,
              upc / barcode, tmdb_id, bluray_com_id, condition.
    """
    content = await file.read()
    try:
        text = content.decode("utf-8-sig")  # strip BOM if present
    except UnicodeDecodeError:
        text = content.decode("latin-1")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise HTTPException(400, "CSV has no headers")

    # Normalise header names to lowercase-stripped keys
    def _norm(h: str) -> str:
        return h.strip().lower().replace(" ", "_").replace("-", "_")

    # Map of normalised header → field name we care about
    _TITLE_KEYS   = {"title", "film", "movie", "name"}
    _YEAR_KEYS    = {"year"}
    _FORMAT_KEYS  = {"format", "disc_format"}
    _LABEL_KEYS   = {"label", "studio", "distributor", "publisher"}
    _REGION_KEYS  = {"region"}
    _SET_KEYS     = {"set", "set_name", "collection", "box_set"}
    _EDITION_KEYS = {"edition"}
    _NOTES_KEYS   = {"notes", "note", "comments"}
    _UPC_KEYS     = {"upc", "barcode", "ean"}
    _TMDB_KEYS    = {"tmdb_id", "tmdb"}
    _BLURAY_KEYS  = {"bluray_com_id", "bluray_id", "bluray.com_id"}
    _CONDITION_KEYS = {"condition"}

    def _pick(row: dict, keys: set) -> str:
        for k, v in row.items():
            if _norm(k) in keys and v and str(v).strip():
                return str(v).strip()
        return ""

    engine = await get_engine()

    imported = 0
    skipped  = 0
    failed   = 0
    errors: list[dict] = []

    rows = list(reader)
    for i, raw_row in enumerate(rows, start=2):  # row 2 = first data row
        title = _pick(raw_row, _TITLE_KEYS)
        if not title or title.startswith("="):
            skipped += 1
            continue

        year_str = _pick(raw_row, _YEAR_KEYS)
        try:
            year: Optional[int] = int(float(year_str)) if year_str else None
        except ValueError:
            year = None

        upc    = _pick(raw_row, _UPC_KEYS) or None
        label  = _pick(raw_row, _LABEL_KEYS) or None
        fmt    = _pick(raw_row, _FORMAT_KEYS) or None
        region = _pick(raw_row, _REGION_KEYS) or None
        set_nm = _pick(raw_row, _SET_KEYS) or None
        edition = _pick(raw_row, _EDITION_KEYS) or None
        notes  = _pick(raw_row, _NOTES_KEYS) or None
        condition = _pick(raw_row, _CONDITION_KEYS) or None

        tmdb_str = _pick(raw_row, _TMDB_KEYS)
        try:
            tmdb_id: Optional[int] = int(float(tmdb_str)) if tmdb_str else None
        except ValueError:
            tmdb_id = None

        bluray_str = _pick(raw_row, _BLURAY_KEYS)
        try:
            bluray_com_id: Optional[int] = int(float(bluray_str)) if bluray_str else None
        except ValueError:
            bluray_com_id = None

        try:
            result = await enrich(
                upc=upc,
                title=title,
                year=year,
                label=label,
                bluray_com_id=bluray_com_id,
                tmdb_id=tmdb_id,
            )
        except Exception as exc:
            failed += 1
            errors.append({"row": i, "title": title, "error": str(exc)})
            continue

        # Override enrich defaults with CSV-supplied values when present
        if fmt:
            result.format = fmt
        if set_nm:
            result.set_name = set_nm
        if edition:
            result.edition = edition

        try:
            async with await get_session(engine) as session:
                # Duplicate check: same title+year already in library
                dup_stmt = (
                    select(PhysicalRelease)
                    .join(PhysicalRelease.movie)
                    .where(Movie.title.ilike(result.title or title))
                )
                if year or result.year:
                    dup_stmt = dup_stmt.where(Movie.year == (result.year or year))
                dup = (await session.execute(dup_stmt)).scalar_one_or_none()
                if dup:
                    skipped += 1
                    continue

                # Upsert Movie
                movie = None
                if result.tmdb_id:
                    stmt = select(Movie).where(Movie.tmdb_id == result.tmdb_id)
                    movie = (await session.execute(stmt)).scalar_one_or_none()

                if not movie:
                    movie = Movie(
                        title=result.title or title,
                        year=result.year or year,
                        director=result.director,
                        runtime_minutes=result.runtime_minutes,
                        mpaa_rating=result.mpaa_rating,
                        tmdb_id=result.tmdb_id,
                        imdb_id=result.imdb_id,
                        overview=result.overview,
                        genres=result.genres,
                        letterboxd_rating=result.letterboxd_rating,
                    )
                    session.add(movie)
                    await session.flush()

                release = PhysicalRelease(
                    movie_id=movie.id,
                    upc=result.upc or upc,
                    bluray_com_id=result.bluray_com_id or bluray_com_id,
                    format=result.format,
                    label=result.label or label,
                    region=result.region or region,
                    physical_release_date=result.physical_release_date,
                    edition=result.edition,
                    set_name=result.set_name,
                    disc_count=result.disc_count,
                    aspect_ratio=result.aspect_ratio,
                    cover_url=result.cover_url,
                    cover_url_back=result.cover_url_back,
                    notes=notes,
                    condition=condition,
                )
                session.add(release)
                await session.commit()
                imported += 1

        except Exception as exc:
            failed += 1
            errors.append({"row": i, "title": title, "error": str(exc)})

    return {
        "total_rows": len(rows),
        "imported": imported,
        "skipped": skipped,
        "failed": failed,
        "errors": errors[:50],  # cap to avoid huge responses
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


# ── To Acquire ────────────────────────────────────────────────────────────────

class AcquireRequest(BaseModel):
    title: str
    year: Optional[int] = None
    director: Optional[str] = None
    purchase_link: Optional[str] = None
    format: Optional[str] = None
    label: Optional[str] = None
    notes: Optional[str] = None
    tmdb_id: Optional[int] = None
    cover_url: Optional[str] = None
    lookup_tmdb: bool = False     # fetch director/year from TMDB
    lookup_bluray: bool = False   # fill format/label/link/box art from Blu-ray.com


def _acquire_dict(item: AcquisitionItem) -> dict:
    return {
        "id": item.id, "title": item.title, "year": item.year,
        "director": item.director, "purchase_link": item.purchase_link,
        "format": item.format, "label": item.label, "tmdb_id": item.tmdb_id,
        "cover_url": item.cover_url, "bluray_com_id": item.bluray_com_id, "notes": item.notes,
    }


_PREFERRED_REGIONS = {"US", "A", "Free", "ABC", "AB"}


async def _bluray_best_release(title: str, year: Optional[int],
                               fmt: Optional[str] = None, label: Optional[str] = None) -> Optional[dict]:
    """The release to buy. Honors a format/label the user already chose;
    otherwise 4K UHD if one exists, else Blu-ray. Among the top results it
    prefers the chosen label, then a US / region-A disc."""
    from medialibrary.api.bluray import BlurayClient
    client = BlurayClient()
    formats = [fmt] if fmt in ("UHD", "Blu-Ray", "DVD") else ["UHD", "Blu-Ray"]
    want_label = (label or "").lower()
    for f in formats:
        try:
            results = await client.search(title, year, f)
            if not results and year:
                results = await client.search(title, fmt=f)
        except Exception:
            continue
        details = []
        for stub in results[:4 if want_label else 3]:
            try:
                d = await client.get_release(stub["bluray_com_id"], stub.get("detail_url"))
            except Exception:
                d = None
            if not d:
                continue
            d["detail_url"] = stub.get("detail_url") or d.get("url")
            details.append(d)
            label_ok = not want_label or want_label in (d.get("label") or "").lower()
            if label_ok and d.get("region") in _PREFERRED_REGIONS:
                return d
        if details:
            if want_label:
                labelled = [d for d in details if want_label in (d.get("label") or "").lower()]
                if labelled:
                    return labelled[0]
            return details[0]
    return None


async def _tmdb_poster_url(tmdb_id: Optional[int]) -> str:
    if not tmdb_id or not settings.tmdb_api_key:
        return ""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{settings.tmdb_base_url}/movie/{tmdb_id}",
                                 params={"api_key": settings.tmdb_api_key})
        path = r.json().get("poster_path") if r.status_code == 200 else None
    except httpx.HTTPError:
        path = None
    return f"{settings.tmdb_image_base}{path}" if path else ""


async def _fill_from_bluray(item: AcquisitionItem) -> bool:
    """Fill blank format/label/link/box art. Never overwrites what the user set."""
    found = await _bluray_best_release(item.title, item.year, item.format, item.label)
    if found:
        item.format = item.format or found.get("format") or None
        item.label = item.label or found.get("label") or None
        item.purchase_link = item.purchase_link or found.get("detail_url") or None
        item.cover_url = item.cover_url or found.get("cover_url") or None
        item.bluray_com_id = item.bluray_com_id or found.get("bluray_com_id")
    if not item.cover_url:
        item.cover_url = await _tmdb_poster_url(item.tmdb_id) or None
    return bool(found)


@app.get("/acquire", summary="List all items to acquire")
async def list_acquire():
    engine = await get_engine()
    async with await get_session(engine) as session:
        rows = (await session.execute(select(AcquisitionItem).order_by(AcquisitionItem.title))).scalars().all()
        return [_acquire_dict(r) for r in rows]


@app.post("/acquire", status_code=201, summary="Add an item to acquire")
async def add_acquire(req: AcquireRequest):
    director = req.director
    year = req.year
    tmdb_id = req.tmdb_id

    if req.lookup_tmdb and req.title:
        from medialibrary.api.tmdb import TMDBClient
        try:
            tmdb = TMDBClient()
            data = await tmdb.lookup(req.title, req.year)
            if data:
                director = director or data.get("director", "")
                year = year or data.get("year")
                tmdb_id = tmdb_id or data.get("tmdb_id")
        except Exception:
            pass

    item = AcquisitionItem(
        title=req.title, year=year, director=director,
        purchase_link=req.purchase_link, format=req.format,
        label=req.label, notes=req.notes, tmdb_id=tmdb_id, cover_url=req.cover_url,
    )
    if req.lookup_bluray:
        await _fill_from_bluray(item)

    engine = await get_engine()
    async with await get_session(engine) as session:
        session.add(item)
        await session.commit()
        await session.refresh(item)
        return _acquire_dict(item)


@app.post("/acquire/{item_id}/fill", summary="Fill an item's blank details from Blu-ray.com")
async def fill_acquire(item_id: int):
    engine = await get_engine()
    async with await get_session(engine) as session:
        item = await session.get(AcquisitionItem, item_id)
        if not item:
            raise HTTPException(404, "Item not found")
        found = await _fill_from_bluray(item)
        await session.commit()
        await session.refresh(item)
        return {**_acquire_dict(item), "found": found}


@app.patch("/acquire/{item_id}", summary="Update an acquisition item")
async def update_acquire(item_id: int, req: AcquireRequest):
    engine = await get_engine()
    async with await get_session(engine) as session:
        item = (await session.execute(select(AcquisitionItem).where(AcquisitionItem.id == item_id))).scalar_one_or_none()
        if not item:
            raise HTTPException(404, "Item not found")
        for field in ("title", "year", "director", "purchase_link", "format", "label", "notes", "cover_url"):
            val = getattr(req, field)
            if val is not None:
                setattr(item, field, val)
        await session.commit()
        await session.refresh(item)
        return _acquire_dict(item)


@app.delete("/acquire/{item_id}", status_code=204, summary="Remove an acquisition item")
async def delete_acquire(item_id: int):
    engine = await get_engine()
    async with await get_session(engine) as session:
        item = (await session.execute(select(AcquisitionItem).where(AcquisitionItem.id == item_id))).scalar_one_or_none()
        if item:
            await session.delete(item)
            await session.commit()


# ── Watchlist ─────────────────────────────────────────────────────────────────
# Two lists: "unseen" (never watched) and "revisit" (watched, never rated).

WATCHLISTS = ("unseen", "revisit")


class WatchlistOrderRequest(BaseModel):
    kind: str = "unseen"
    release_ids: list[int]


def _watchlist_kind(m: Optional[Movie]) -> Optional[str]:
    if not m or m.letterboxd_rating:
        return None
    return "revisit" if m.letterboxd_watched else "unseen"


async def _sync_watchlist(session) -> None:
    """Put each unrated disc on the right list; drop rated or deleted ones."""
    releases = (await session.execute(
        select(PhysicalRelease).options(joinedload(PhysicalRelease.movie))
    )).scalars().all()
    by_id = {r.id: r for r in releases}
    items = (await session.execute(select(WatchlistItem))).scalars().all()
    next_pos = {k: max((i.position for i in items if i.kind == k), default=-1) + 1 for k in WATCHLISTS}

    tracked = set()
    for item in items:
        r = by_id.get(item.release_id)
        kind = _watchlist_kind(r.movie) if r else None
        if kind is None:
            await session.delete(item)
            continue
        if item.kind != kind:
            # Status changed (e.g. just watched): move it, and forget any earlier removal.
            item.kind, item.removed, item.position = kind, 0, next_pos[kind]
            next_pos[kind] += 1
        tracked.add(item.release_id)

    for r in sorted(releases, key=lambda r: ((r.movie.title if r.movie else "") or "").lower()):
        kind = _watchlist_kind(r.movie)
        if r.id in tracked or kind is None:
            continue
        session.add(WatchlistItem(release_id=r.id, kind=kind, position=next_pos[kind]))
        next_pos[kind] += 1
    await session.commit()


async def _watchlist_response(session) -> dict:
    rows = (await session.execute(
        select(WatchlistItem, PhysicalRelease)
        .join(PhysicalRelease, PhysicalRelease.id == WatchlistItem.release_id)
        .where(WatchlistItem.removed == 0)
        .options(joinedload(PhysicalRelease.movie))
        .order_by(WatchlistItem.position, WatchlistItem.id)
    )).all()
    out = {k: [] for k in WATCHLISTS}
    for item, r in rows:
        out.setdefault(item.kind, []).append(_release_to_response(r))
    return out


@app.get("/watchlist", summary="Ordered watchlists: never seen, and watched but not rated")
async def get_watchlist():
    engine = await get_engine()
    async with await get_session(engine) as session:
        await _sync_watchlist(session)
        return await _watchlist_response(session)


@app.put("/watchlist/order", summary="Save one watchlist's order")
async def reorder_watchlist(req: WatchlistOrderRequest):
    if req.kind not in WATCHLISTS:
        raise HTTPException(400, f"kind must be one of {WATCHLISTS}")
    engine = await get_engine()
    async with await get_session(engine) as session:
        items = {
            i.release_id: i
            for i in (await session.execute(
                select(WatchlistItem).where(WatchlistItem.removed == 0, WatchlistItem.kind == req.kind)
            )).scalars().all()
        }
        pos = 0
        for rid in req.release_ids:
            if rid in items:
                items.pop(rid).position = pos
                pos += 1
        # Anything the client didn't send keeps its relative order at the end.
        for item in sorted(items.values(), key=lambda i: i.position):
            item.position = pos
            pos += 1
        await session.commit()
        return await _watchlist_response(session)


@app.post("/watchlist/{release_id}", summary="Restore a disc to its watchlist")
async def add_to_watchlist(release_id: int, top: bool = False):
    engine = await get_engine()
    async with await get_session(engine) as session:
        release = (await session.execute(
            select(PhysicalRelease).where(PhysicalRelease.id == release_id)
            .options(joinedload(PhysicalRelease.movie))
        )).scalar_one_or_none()
        if not release:
            raise HTTPException(404, f"Release {release_id} not found")
        kind = _watchlist_kind(release.movie)
        if kind is None:
            raise HTTPException(400, "Rated films aren't on either watchlist")
        items = (await session.execute(select(WatchlistItem).where(WatchlistItem.kind == kind))).scalars().all()
        positions = [i.position for i in items if not i.removed]
        pos = (min(positions, default=0) - 1) if top else (max(positions, default=-1) + 1)
        item = (await session.execute(
            select(WatchlistItem).where(WatchlistItem.release_id == release_id)
        )).scalar_one_or_none()
        if item:
            item.kind, item.removed, item.position = kind, 0, pos
        else:
            session.add(WatchlistItem(release_id=release_id, kind=kind, position=pos))
        await session.commit()
        return await _watchlist_response(session)


@app.delete("/watchlist/{release_id}", status_code=204, summary="Remove a disc from its watchlist")
async def remove_from_watchlist(release_id: int):
    engine = await get_engine()
    async with await get_session(engine) as session:
        release = (await session.execute(
            select(PhysicalRelease).where(PhysicalRelease.id == release_id)
            .options(joinedload(PhysicalRelease.movie))
        )).scalar_one_or_none()
        kind = _watchlist_kind(release.movie if release else None) or "unseen"
        item = (await session.execute(
            select(WatchlistItem).where(WatchlistItem.release_id == release_id)
        )).scalar_one_or_none()
        if item:
            item.removed = 1
        else:
            session.add(WatchlistItem(release_id=release_id, kind=kind, position=0, removed=1))
        await session.commit()


# ── Discover (reference-library recommendations) ──────────────────────────────

class DiscoverKeyRequest(BaseModel):
    key: str


async def _poster_paths(session, tmdb_ids: list[int]) -> dict[int, str]:
    """Poster paths for TMDB ids, fetched once and cached in tmdb_posters."""
    from medialibrary.database import TmdbPoster
    ids = [i for i in dict.fromkeys(tmdb_ids) if i]
    if not ids:
        return {}
    cached = {
        p.tmdb_id: p.poster_path
        for p in (await session.execute(select(TmdbPoster).where(TmdbPoster.tmdb_id.in_(ids)))).scalars().all()
    }
    missing = [i for i in ids if i not in cached]
    if missing and settings.tmdb_api_key:
        import asyncio
        import httpx
        sem = asyncio.Semaphore(8)

        async def one(client, tid):
            async with sem:
                try:
                    r = await client.get(f"{settings.tmdb_base_url}/movie/{tid}",
                                         params={"api_key": settings.tmdb_api_key})
                    return tid, (r.json().get("poster_path") or "") if r.status_code == 200 else None
                except httpx.HTTPError:
                    return tid, None

        async with httpx.AsyncClient(timeout=10) as client:
            for tid, path in await asyncio.gather(*(one(client, t) for t in missing)):
                if path is not None:   # don't cache transient failures
                    cached[tid] = path
                    session.add(TmdbPoster(tmdb_id=tid, poster_path=path))
        await session.commit()
    return {k: v for k, v in cached.items() if v}


@app.get("/discover", summary="Reference-library recommendations")
async def discover(tab: str = "blind", source: Optional[str] = None, limit: int = Query(60, le=300),
                   streaming: Optional[str] = Query(None, description="Only films on this service, e.g. Criterion Channel")):
    """tab=blind: films you haven't seen and don't own. tab=shelf: films you've
    watched but don't own. tab=hidden: films marked "Not interested".
    Every pick cites the reference entries behind it."""
    if tab not in ("blind", "shelf", "hidden"):
        raise HTTPException(400, "tab must be 'blind', 'shelf' or 'hidden'")
    from medialibrary.database import LetterboxdFilm
    engine = await get_engine()
    async with await get_session(engine) as session:
        await ensure_reference_loaded(session)
        picks, coverage = await build_picks(session)
        lb_count = len((await session.execute(select(LetterboxdFilm.id))).all())

        def in_tab(p, t):
            if t == "hidden":
                return p.hidden
            return not p.hidden and not p.owned and (p.watched if t == "shelf" else not p.watched)

        counts = {t: sum(in_tab(p, t) for p in picks) for t in ("blind", "shelf", "hidden")}
        chosen = [p for p in picks if in_tab(p, tab)
                  and (not source or any(e.source == source for e in p.film.entries))
                  and (not streaming or streaming in p.streaming)]
        from medialibrary.streaming import STREAMING_SERVICES, last_sync
        stream_info = await last_sync(session)
        chosen.sort(key=lambda p: (-p.score, p.film.title))
        chosen = chosen[:limit]
        posters = await _poster_paths(session, [p.film.tmdb_id for p in chosen])

    return {
        "tab": tab,
        "items": [serialize_pick(p, settings.tmdb_image_base, posters) for p in chosen],
        "counts": counts,
        "letterboxd_films": lb_count,
        "streaming_services": STREAMING_SERVICES,
        "streaming_synced_at": (stream_info or {}).get("at"),
        "sources": [
            {"key": k, "name": s.name, "short": s.short, "url": s.url, **coverage.get(k, {})}
            for k, s in REF_SOURCES.items() if coverage.get(k, {}).get("total")
        ],
    }


@app.post("/discover/hide", summary="Hide a recommendation")
async def discover_hide(req: DiscoverKeyRequest):
    from medialibrary.database import DiscoverHidden
    engine = await get_engine()
    async with await get_session(engine) as session:
        if not await session.get(DiscoverHidden, req.key):
            session.add(DiscoverHidden(key=req.key))
            await session.commit()
    return {"hidden": req.key}


@app.post("/discover/unhide", summary="Restore a hidden recommendation")
async def discover_unhide(req: DiscoverKeyRequest):
    from medialibrary.database import DiscoverHidden
    engine = await get_engine()
    async with await get_session(engine) as session:
        item = await session.get(DiscoverHidden, req.key)
        if item:
            await session.delete(item)
            await session.commit()
    return {"restored": req.key}


# ── Streaming availability (TMDB / JustWatch, US) ────────────────────────────

@app.on_event("startup")
async def _start_streaming_refresh():
    import asyncio
    from medialibrary.streaming import refresh_loop
    asyncio.get_running_loop().create_task(refresh_loop(get_engine, get_session))


@app.get("/streaming/status", summary="When streaming catalogs were last refreshed")
async def streaming_status():
    from sqlalchemy import func
    from medialibrary.database import StreamingTitle
    from medialibrary.streaming import STREAMING_SERVICES, last_sync
    engine = await get_engine()
    async with await get_session(engine) as session:
        counts = dict((await session.execute(
            select(StreamingTitle.service, func.count()).group_by(StreamingTitle.service)
        )).all())
        return {"services": STREAMING_SERVICES, "films": counts, "last_sync": await last_sync(session)}


@app.post("/streaming/sync", summary="Refresh streaming catalogs now")
async def streaming_sync():
    from medialibrary.streaming import sync_streaming
    engine = await get_engine()
    async with await get_session(engine) as session:
        return await sync_streaming(session)


# ── Games diary ──────────────────────────────────────────────────────────────

class GameRequest(BaseModel):
    title: Optional[str] = None
    years: Optional[list[int]] = None
    note: Optional[str] = None
    igdb_id: Optional[int] = None
    cover_url: Optional[str] = None
    release_year: Optional[int] = None
    finished: Optional[bool] = None
    finished_on: Optional[str] = None   # "YYYY" or "YYYY-MM"
    diary_year: Optional[int] = None    # which of the years it's shown under; null = the latest
    rating: Optional[int] = None        # 1-10 (half stars out of 5); null clears it
    up_next: Optional[bool] = None      # true queues it (at the end), false takes it off Up Next
    platform: Optional[str] = None
    steam_appid: Optional[int] = None   # when added from the Steam picker


class UpNextOrderRequest(BaseModel):
    ids: list[int]


class BackloggdImportRequest(BaseModel):
    username: Optional[str] = None


def _game_dict(g) -> dict:
    years = sorted({y.year for y in g.years})
    pinned = g.diary_year if g.diary_year in years else None
    return {"id": g.id, "title": g.title, "release_year": g.release_year, "igdb_id": g.igdb_id,
            "cover_url": g.cover_url, "note": g.note, "years": years,
            # A game appears once in the diary: under the year you pinned, otherwise its latest year.
            "diary_year": pinned or (years[-1] if years else None), "diary_year_pinned": pinned is not None,
            "finished": bool(g.finished), "finished_on": g.finished_on, "rating": g.rating,
            "up_next": g.up_next, "platform": g.platform,
            "steam_appid": int(g.source_id[6:]) if (g.source_id or "").startswith("steam:") else None}


async def _next_up_next(session) -> int:
    from sqlalchemy import func
    from medialibrary.database import Game
    return ((await session.execute(select(func.max(Game.up_next)))).scalar() or 0) + 1


def _clean_platform(value) -> Optional[str]:
    return (str(value or "").strip()[:100]) or None


def _clean_rating(value) -> Optional[int]:
    try:
        r = int(value)
    except (TypeError, ValueError):
        return None
    return r if 1 <= r <= 10 else None


def _clean_diary_year(value, years) -> Optional[int]:
    """Keep a pinned year only if it's one of the years played and not simply the latest (the default)."""
    years = sorted(years)
    return value if value in years and value != years[-1] else None


def _clean_finished_on(value) -> Optional[str]:
    """Accept "YYYY", "YYYY-MM" or a real "YYYY-MM-DD"."""
    from datetime import date as _date
    m = re.fullmatch(r"((?:19|20)\d{2})(?:-(0[1-9]|1[0-2])(?:-(\d{2}))?)?", (value or "").strip())
    if not m:
        return None
    if m.group(3):
        try:
            _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return m.group(0)


def _clean_years(years) -> list[int]:
    this_year = datetime.utcnow().year
    return sorted({int(y) for y in years or [] if 1970 <= int(y) <= this_year + 1})


async def _load_games(session):
    from sqlalchemy.orm import selectinload
    from medialibrary.database import Game
    return (await session.execute(select(Game).options(selectinload(Game.years)))).scalars().all()


@app.get("/games/status", summary="Whether game covers/search and the Backloggd import are set up")
async def games_status():
    from medialibrary.games import igdb_configured, steam_configured
    return {"igdb": igdb_configured(), "backloggd_username": settings.backloggd_username or None,
            "steam": steam_configured()}


@app.get("/games/search", summary="Search IGDB for a game (title, year, cover)")
async def games_search(q: str = Query(..., min_length=1)):
    from medialibrary.games import igdb_configured, search_igdb
    import httpx
    if not igdb_configured():
        raise HTTPException(400, "Add TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET to .env for game search and covers.")
    try:
        return await search_igdb(q)
    except httpx.HTTPStatusError as e:
        raise HTTPException(502, f"IGDB error ({e.response.status_code}) - check the Twitch client ID and secret.")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Couldn't reach IGDB: {e}")


@app.get("/games", summary="All games in the diary")
async def games_list():
    engine = await get_engine()
    async with await get_session(engine) as session:
        return [_game_dict(g) for g in await _load_games(session)]


@app.post("/games", status_code=201, summary="Add a game to the diary")
async def games_add(req: GameRequest):
    from medialibrary.database import Game, GameYear
    if not (req.title or "").strip():
        raise HTTPException(400, "Title is required")
    engine = await get_engine()
    async with await get_session(engine) as session:
        source_id = f"steam:{req.steam_appid}" if req.steam_appid else None
        if source_id:   # already have this Steam game: just queue it
            from sqlalchemy.orm import selectinload
            existing = (await session.execute(select(Game).where(Game.source_id == source_id)
                                              .options(selectinload(Game.years)))).scalars().first()
            if existing:
                if req.up_next and existing.up_next is None:
                    existing.up_next = await _next_up_next(session)
                await session.commit()
                return _game_dict(existing)
        game = Game(title=req.title.strip(), igdb_id=req.igdb_id, cover_url=req.cover_url,
                    release_year=req.release_year, note=(req.note or "").strip() or None,
                    source="steam" if source_id else "manual", source_id=source_id,
                    finished=1 if req.finished else 0,
                    finished_on=_clean_finished_on(req.finished_on) if req.finished else None,
                    rating=_clean_rating(req.rating), platform=_clean_platform(req.platform),
                    up_next=await _next_up_next(session) if req.up_next else None)
        years = _clean_years(req.years)
        game.years = [GameYear(year=y) for y in years]
        game.diary_year = _clean_diary_year(req.diary_year, years)
        session.add(game)
        await session.commit()
        await session.refresh(game, ["years"])
        return _game_dict(game)


@app.patch("/games/{game_id}", summary="Edit a game: years, note, title or cover")
async def games_edit(game_id: int, req: GameRequest):
    from sqlalchemy.orm import selectinload
    from medialibrary.database import Game, GameYear
    engine = await get_engine()
    async with await get_session(engine) as session:
        game = (await session.execute(
            select(Game).where(Game.id == game_id).options(selectinload(Game.years))
        )).scalar_one_or_none()
        if not game:
            raise HTTPException(404, "Game not found")
        data = req.model_dump(exclude_unset=True)
        if "years" in data:
            game.years = [GameYear(year=y) for y in _clean_years(data.pop("years"))]
        pin = data.pop("diary_year") if "diary_year" in data else game.diary_year
        game.diary_year = _clean_diary_year(pin, [y.year for y in game.years])
        if "rating" in data:
            game.rating = _clean_rating(data.pop("rating"))
        if "up_next" in data:
            if not data.pop("up_next"):
                game.up_next = None
            elif game.up_next is None:
                game.up_next = await _next_up_next(session)
        if "platform" in data:
            game.platform = _clean_platform(data.pop("platform"))
        if "note" in data:
            game.note = (data.pop("note") or "").strip() or None
        if "finished" in data:
            game.finished = 1 if data.pop("finished") else 0
            if not game.finished:
                game.finished_on = None
        if "finished_on" in data:
            value = data.pop("finished_on")
            game.finished_on = _clean_finished_on(value) if game.finished else None
        for k in ("title", "igdb_id", "cover_url", "release_year"):
            if k in data and data[k] is not None:
                setattr(game, k, data[k])
        await session.commit()
        await session.refresh(game, ["years"])
        return _game_dict(game)


@app.put("/games/up-next/order", summary="Reorder the Up Next queue")
async def games_up_next_order(req: UpNextOrderRequest):
    from medialibrary.database import Game
    engine = await get_engine()
    async with await get_session(engine) as session:
        queued = {g.id: g for g in (await session.execute(select(Game).where(Game.up_next.is_not(None)))).scalars()}
        order = [i for i in dict.fromkeys(req.ids) if i in queued]
        order += [g.id for g in sorted(queued.values(), key=lambda g: g.up_next) if g.id not in order]
        for pos, gid in enumerate(order, start=1):
            queued[gid].up_next = pos
        await session.commit()
    return {"ok": True}


@app.get("/games/steam", summary="Steam games you own but haven't played (or all, with all=true)")
async def games_steam(all: bool = False):
    import httpx
    from medialibrary.games import steam_configured, steam_owned_games
    from medialibrary.database import Game
    from medialibrary.reference import norm_title
    if not steam_configured():
        raise HTTPException(400, "Add STEAM_API_KEY and STEAM_ID to .env on the server and restart.")
    try:
        owned = await steam_owned_games()
    except httpx.HTTPStatusError as e:
        hint = " - check STEAM_API_KEY." if e.response.status_code in (401, 403) else ""
        raise HTTPException(502, f"Steam error ({e.response.status_code}){hint}")
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Couldn't reach Steam: {e}")
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    engine = await get_engine()
    async with await get_session(engine) as session:
        mine = (await session.execute(select(Game.source_id, Game.title))).all()
    have_ids = {sid for sid, _ in mine if sid}
    have_titles = {norm_title(t) for _, t in mine}
    games = []
    for g in owned:
        if not all and g["minutes"]:
            continue
        g["in_diary"] = f"steam:{g['appid']}" in have_ids or norm_title(g["title"]) in have_titles
        games.append(g)
    games.sort(key=lambda g: g["title"].lower())
    return {"owned": len(owned), "unplayed": sum(1 for g in owned if not g["minutes"]), "games": games}


@app.delete("/games/{game_id}", status_code=204, summary="Remove a game from the diary")
async def games_delete(game_id: int):
    from medialibrary.database import Game
    engine = await get_engine()
    async with await get_session(engine) as session:
        game = await session.get(Game, game_id)
        if game:
            await session.delete(game)
            await session.commit()


async def _merge_backloggd(lists: dict) -> dict:
    """Add Backloggd played/playing items to the diary; re-importing adds no duplicates."""
    from medialibrary.database import Game, GameYear
    from medialibrary.reference import norm_title
    this_year = datetime.utcnow().year
    engine = await get_engine()
    added = updated = dated = rated = queued = 0
    async with await get_session(engine) as session:
        all_games = await _load_games(session)
        by_slug = {g.source_id: g for g in all_games if g.source_id}
        # Title matching only for games not yet tied to a Backloggd entry, so two
        # different games with the same name (God of War 2005 / 2018) stay apart.
        by_title = {norm_title(g.title): g for g in all_games if not g.source_id}
        relinked: dict = {}   # older imports merged same-titled games into one entry
        new_by_title: dict = {}
        next_up = await _next_up_next(session)
        for name in ("played", "playing", "backlog"):
            for item in lists.get(name) or []:
                title = str(item.get("title") or "").strip()[:500]
                if not title:
                    continue
                slug = str(item.get("slug") or "").strip()[:300] or None
                cover = item.get("cover_url")
                cover = cover if isinstance(cover, str) and cover.startswith("https://images.igdb.com/") else None
                game = by_slug.get(slug) if slug else None
                if game is None:
                    game = by_title.pop(norm_title(title), None)
                    if game is not None and slug:
                        game.source_id = slug
                        by_slug[slug] = game
                        relinked[norm_title(title)] = game
                if game is None:
                    game = Game(title=title, cover_url=cover, source="backloggd", source_id=slug)
                    game.years = []
                    if name == "backlog":   # new from your Backloggd backlog: queue it in Up Next
                        game.up_next, next_up, queued = next_up, next_up + 1, queued + 1
                    session.add(game)
                    new_by_title.setdefault(norm_title(title), []).append(game)
                    if slug:
                        by_slug[slug] = game
                    else:
                        by_title[norm_title(title)] = game
                    added += 1
                else:
                    updated += 1
                    if not game.cover_url and cover:
                        game.cover_url = cover
                if name == "backlog":
                    continue   # not played yet: no years, dates or completion
                year = item.get("year")
                if isinstance(year, int) and 1970 <= year <= this_year + 1 and year not in {y.year for y in game.years}:
                    game.years.append(GameYear(year=year))
                # Backloggd's date on a played game is when it was wrapped up; use it as the
                # completed date unless one was already set here.
                when = _clean_finished_on(item.get("date") if isinstance(item.get("date"), str) else None)
                if name == "played" and when and not game.finished_on:
                    game.finished, game.finished_on = 1, when
                    dated += 1
                # Backloggd rating (1-10 half stars), unless you've rated it here already.
                stars = _clean_rating(item.get("rating"))
                if stars and not game.rating:
                    game.rating = stars
                    rated += 1
        # Split an old merged entry: years now owned by the newly separated
        # same-titled game come off the older entry (if it keeps at least one).
        for key, old in relinked.items():
            for twin in new_by_title.get(key, []):
                moved = {y.year for y in twin.years}
                keep = [y for y in old.years if y.year not in moved]
                if keep and len(keep) < len(old.years):
                    old.years = keep
        await session.commit()
        games = await _load_games(session)
    return {"played_found": len(lists.get("played") or []), "playing_found": len(lists.get("playing") or []),
            "backlog_found": len(lists.get("backlog") or []),
            "added": added, "already_had": updated, "completed_dates_added": dated,
            "ratings_added": rated, "queued_up_next": queued,
            "needs_a_year": sum(1 for g in games if not g.years and g.up_next is None)}


@app.post("/games/import/backloggd", summary="Import a public Backloggd profile by fetching it from the server")
async def games_import_backloggd(req: BackloggdImportRequest):
    import asyncio
    from medialibrary.games import fetch_backloggd
    username = (req.username or settings.backloggd_username or "").strip()
    if not username:
        raise HTTPException(400, "Give a Backloggd username (or set BACKLOGGD_USERNAME in .env).")
    try:
        lists = await asyncio.to_thread(fetch_backloggd, username)
    except Exception as e:
        raise HTTPException(502, f"Couldn't read Backloggd: {e}")
    if not lists.get("played") and not lists.get("playing"):
        raise HTTPException(502, "Found no games on the Backloggd pages. A copy was saved in "
                                 "data/backloggd_*_debug.html on the server.")
    return {"username": username, **await _merge_backloggd(lists)}


@app.post("/games/import/backloggd-file", summary="Import the file made by the Backloggd export script")
async def games_import_backloggd_file(file: UploadFile = File(...)):
    raw = await file.read()
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "That isn't the export file - it should be backloggd-export.json.")
    if not isinstance(data, dict) or not all(isinstance(data.get(k, []), list) for k in ("played", "playing", "backlog")):
        raise HTTPException(400, "That file doesn't look like a Backloggd export from the script.")
    if not data.get("played") and not data.get("playing") and not data.get("backlog"):
        raise HTTPException(400, "The export file has no games in it.")
    return {"username": data.get("username"), **await _merge_backloggd(data)}


# ── Ask the Library (Claude chat over the reference library) ──────────────────

class AskRequest(BaseModel):
    message: str
    conversation_id: Optional[str] = None


@app.get("/ask/status", summary="Whether the Ask chat has an API key")
async def ask_status():
    from medialibrary import assistant
    return {"configured": assistant.is_configured(), "model": assistant.MODEL}


@app.get("/ask", summary="Recent Ask conversations")
async def ask_list():
    from medialibrary.database import ChatConversation
    engine = await get_engine()
    async with await get_session(engine) as session:
        rows = (await session.execute(
            select(ChatConversation).order_by(ChatConversation.updated_at.desc()).limit(20)
        )).scalars().all()
        return [{"id": c.id, "title": c.title, "updated_at": c.updated_at} for c in rows]


@app.get("/ask/{conversation_id}", summary="One Ask conversation's transcript")
async def ask_get(conversation_id: str):
    from medialibrary.database import ChatConversation
    engine = await get_engine()
    async with await get_session(engine) as session:
        convo = await session.get(ChatConversation, conversation_id)
        if not convo:
            raise HTTPException(404, "Conversation not found")
        return {"id": convo.id, "title": convo.title, "turns": json.loads(convo.transcript)}


@app.post("/ask", summary="Ask a question; Claude answers from the library and reference sources")
async def ask_post(req: AskRequest):
    import anthropic
    from medialibrary import assistant
    if not assistant.is_configured():
        raise HTTPException(400, "Add ANTHROPIC_API_KEY to the .env file on the server, then restart it.")
    message = req.message.strip()
    if not message:
        raise HTTPException(400, "Empty question")
    engine = await get_engine()
    async with await get_session(engine) as session:
        try:
            return await assistant.ask(session, req.conversation_id, message[:4000])
        except anthropic.AuthenticationError:
            raise HTTPException(401, "The Anthropic API key was rejected - check ANTHROPIC_API_KEY in .env.")
        except anthropic.PermissionDeniedError as e:
            raise HTTPException(403, f"The API key can't use this model: {e.message}")
        except anthropic.RateLimitError:
            raise HTTPException(429, "Rate limited by the Anthropic API - wait a minute and try again.")
        except anthropic.BadRequestError as e:
            raise HTTPException(400, f"Request rejected: {e.message}")
        except anthropic.APIStatusError as e:
            raise HTTPException(502, f"Anthropic API error ({e.status_code}): {e.message}")
        except anthropic.APIConnectionError:
            raise HTTPException(502, "Couldn't reach the Anthropic API - check the server's internet connection.")


# ── Frontend (must be last) ───────────────────────────────────────────────────
_FRONTEND = Path(__file__).parent.parent / "frontend"

if _FRONTEND.exists():
    app.mount("/static", StaticFiles(directory=str(_FRONTEND)), name="static")

    # Always revalidate the pages, so home-screen shortcuts (which have no
    # reload button) pick up updates when reopened.
    _NO_CACHE = {"Cache-Control": "no-cache"}

    @app.get("/", include_in_schema=False)
    async def serve_ui():
        return FileResponse(str(_FRONTEND / "index.html"), headers=_NO_CACHE)

    @app.get("/scan", include_in_schema=False)
    async def serve_scan():
        return FileResponse(str(_FRONTEND / "scan.html"), headers=_NO_CACHE)

    # App icons for home screens and installed web apps, generated from
    # frontend/logo.png (which lives on the server, not in git).
    _ICON_SIZES = {180, 192, 512}
    _icon_cache: dict = {}

    @app.get("/icon-{size}.png", include_in_schema=False)
    async def serve_icon(size: int):
        from fastapi.responses import Response
        logo = _FRONTEND / "logo.png"
        if size not in _ICON_SIZES or not logo.exists():
            raise HTTPException(404)
        key = (size, logo.stat().st_mtime)
        if key not in _icon_cache:
            from PIL import Image
            src = Image.open(logo).convert("RGBA")
            src.thumbnail((size, size), Image.LANCZOS)
            icon = Image.new("RGBA", (size, size), (16, 16, 16, 255))   # app background #101010
            icon.alpha_composite(src, ((size - src.width) // 2, (size - src.height) // 2))
            buf = io.BytesIO()
            icon.convert("RGB").save(buf, "PNG")
            _icon_cache[key] = buf.getvalue()
        return Response(_icon_cache[key], media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def serve_manifest():
        from fastapi.responses import JSONResponse
        return JSONResponse({
            "name": "Media Library", "short_name": "Media Library",
            "start_url": "/", "scope": "/", "display": "standalone",
            "background_color": "#101010", "theme_color": "#101010",
            "icons": [{"src": f"/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png"} for n in (192, 512)],
        }, media_type="application/manifest+json")
