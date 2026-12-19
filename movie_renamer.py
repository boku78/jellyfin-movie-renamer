#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
movie_renamer.py
================

Renames movie folders and files according to the Jellyfin naming scheme.
Movie data comes from OMDb, TMDB, or IMDB (in that order).

    Movie Name (Year) [imdbid-ttXXXXXXX]/
        Movie Name (Year) [imdbid-ttXXXXXXX].mkv
        Movie Name (Year) [imdbid-ttXXXXXXX].de.srt

Reference: https://jellyfin.org/docs/general/server/media/movies

For TV series, see the sibling script series_renamer.py (uses TheTVDB
instead of OMDb/TMDB/IMDB). Both scripts share their project directory,
config.json, and general infrastructure via renamer_common.py.

Project structure (fully self-contained, nothing in the home directory):

    movie_rename/
        movie_renamer.py    this script
        series_renamer.py   sibling script for TV series
        renamer_common.py   shared infrastructure (required by both)
        README.md           detailed documentation
        .config/            API keys, configuration (config.json), and progress (state/)
        undo/                undo logs, one bash script per run

Detailed documentation, API key setup, and examples are in README.md next
to this script. An overview of all options is available via:

    python3 movie_renamer.py --help

IMPORTANT: By default the script runs in DRY-RUN mode - nothing is
changed, only what would happen is shown. Only '--apply' actually
performs the renames.

Required packages:
    pip install requests
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests

from renamer_common import (
    CONFIG_DIR,
    DEFAULT_CONFIG_BASE,
    DEFAULT_CONFIG_FILE,
    DEFAULT_DELETE_KODI_LEFTOVERS,
    DEFAULT_DELETE_RELEASE_JUNK,
    DEFAULT_LANGUAGE,
    DEFAULT_SELECTION_TIMEOUT,
    DEFAULT_UNDO_DIR,
    FORBIDDEN_CHARS,
    JELLYFIN_FIXED_IMAGE_NAMES,
    JELLYFIN_FIXED_VIDEO_NAMES,
    SCRIPT_DIR,
    STATE_DIR,
    VIDEO_EXTENSIONS,
    ShellScriptWriter,
    StateStore,
    UndoLog,
    clean_query,
    config_bool,
    ensure_project_dirs,
    has_cleanup_candidates,
    input_with_timeout,
    load_api_key,
    load_config,
    plan_sub_folder_moves,
    remove_kodi_leftover_dirs,
    remove_release_junk,
    sanitize_filename,
    state_file_for_directory,
)

__version__ = "1.8.0"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Files that are searched (in this order) for API keys if none were
# passed on the command line. The project directory takes precedence;
# the paths in the home directory remain as a fallback so existing
# installations keep working.
OMDB_KEY_FILES = [
    CONFIG_DIR / "omdb_api_key",
    SCRIPT_DIR / "omdb_api_key.txt",
    Path.home() / ".omdb_api_key",
    Path.home() / ".config" / "movie_rename" / "omdb_api_key",
    Path(".omdb_api_key"),
]

TMDB_KEY_FILES = [
    CONFIG_DIR / "tmdb_api_key",
    SCRIPT_DIR / "tmdb_api_key.txt",
    Path.home() / ".tmdb_api_key",
    Path.home() / ".config" / "movie_rename" / "tmdb_api_key",
    Path(".tmdb_api_key"),
]

# Location of the old (pre-1.6.0) single shared state file, kept only so
# existing progress can be migrated into the new per-directory files -
# see migrate_legacy_state().
LEGACY_STATE_FILE = CONFIG_DIR / "state.json"

# This script's config.json defaults are currently identical to the
# shared base (no movie-only keys yet) - kept as its own dict (rather
# than using DEFAULT_CONFIG_BASE directly) so a future movie-only key
# can be added here without touching renamer_common.py.
DEFAULT_CONFIG: dict = dict(DEFAULT_CONFIG_BASE)

# ---------------------------------------------------------------------------
# Detecting cuts / editions (Jellyfin "Multiple Versions")
# ---------------------------------------------------------------------------
# Per the Jellyfin docs, the filename must start CHARACTER-FOR-CHARACTER
# with the folder name, followed by ' - ' and a free-form label:
#     Movie (2021) [imdbid-tt123] - Directors Cut.mkv
# Only then does Jellyfin group the files as versions of the SAME movie
# instead of treating them as separate movies.
#
# Order matters: more specific patterns come before more general ones
# (e.g. 'Ultimate Directors Cut' before 'Directors Cut').
EDITION_PATTERNS: list[tuple[str, str]] = [
    (r"ultimate\W*director'?s?\W*cut",       "Ultimate Directors Cut"),
    (r"final\W*director'?s?\W*cut",          "Final Directors Cut"),
    (r"director'?s?\W*cut|dc\b|dircut",      "Directors Cut"),
    (r"extended\W*director'?s?\W*cut",       "Extended Directors Cut"),
    (r"ultimate\W*(edition|cut)",            "Ultimate Edition"),
    (r"special\W*(edition|cut)|se\b",        "Special Edition"),
    (r"collector'?s?\W*(edition|cut)",       "Collectors Edition"),
    (r"anniversary\W*edition",               "Anniversary Edition"),
    (r"limited\W*edition",                   "Limited Edition"),
    (r"unrated\W*(edition|cut|version)?",    "Unrated"),
    (r"theatrical\W*(edition|cut|version)?", "Theatrical Cut"),
    (r"extended\W*(edition|cut|version)?|ext\b", "Extended Cut"),
    (r"final\W*cut",                         "Final Cut"),
    (r"international\W*(edition|cut|version)?", "International Cut"),
    (r"alternate\W*(ending|cut|version)",    "Alternate Cut"),
    (r"redux",                               "Redux"),
    (r"remastered|remaster",                 "Remastered"),
    (r"restored|restaurier\w*",              "Restored"),
    (r"uncut|ungeschnitten",                 "Uncut"),
    (r"open\W*matte",                        "Open Matte"),
    (r"imax",                                "IMAX"),
    (r"kinofassung",                         "Kinofassung"),
    (r"langfassung",                         "Langfassung"),
    (r"fan\W*edit",                          "Fan Edit"),
]

EDITION_REGEXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"(?i)(?<![a-z0-9]){pat}(?![a-z0-9])"), label)
    for pat, label in EDITION_PATTERNS
]

# Resolution labels: Jellyfin sorts versions ending in 'p' or 'i' in
# descending order of resolution - hence useful as a label.
RESOLUTION_REGEX = re.compile(r"(?i)(?<![a-z0-9])(2160p|1080p|1080i|720p|576p|480p|4k|uhd)(?![a-z0-9])")

RESOLUTION_CANONICAL = {
    "4k": "2160p",
    "uhd": "2160p",
}


@dataclass
class ImdbCandidate:
    imdb_id: str
    title: str
    year: Optional[str]
    kind: str  # e.g. "feature", "tvMovie", ...
    source: str = "imdb"  # "omdb", "tmdb", or "imdb" - shows where the match came from
    tmdb_id: Optional[str] = None  # only set when source == "tmdb", until imdb_id is resolved


# ---------------------------------------------------------------------------
# Legacy state migration (pre-1.6.0 single shared state.json)
# ---------------------------------------------------------------------------

def migrate_legacy_state(new_path: Path, directory: Path) -> None:
    """
    One-time migration: before version 1.6.0 all directories shared a
    single '.config/state.json' file with a 'libraries' entry per
    directory. If the new per-directory file doesn't exist yet but the
    old shared file has an entry for this exact directory, copy its
    'done'/'skipped' data into the new file, so existing progress isn't
    lost when upgrading. The run counter starts fresh, since each
    directory now counts its runs independently.
    """
    if new_path.is_file() or not LEGACY_STATE_FILE.is_file():
        return
    try:
        legacy_data = json.loads(LEGACY_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(legacy_data, dict):
        return

    entry = legacy_data.get("libraries", {}).get(str(directory.resolve()))
    if not entry:
        return

    migrated = {
        "directory": str(directory.resolve()),
        "run_counter": 0,
        "done": entry.get("done", {}),
        "skipped": entry.get("skipped", {}),
    }
    try:
        new_path.parent.mkdir(parents=True, exist_ok=True)
        new_path.write_text(
            json.dumps(migrated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"  [INFO] Migrated existing progress from legacy state.json to: {new_path}")
    except OSError as exc:
        print(f"  [WARN] Could not migrate legacy state to '{new_path}': {exc}")


# ---------------------------------------------------------------------------
# IMDB search (unofficial IMDB suggestion API, same as autocomplete)
# ---------------------------------------------------------------------------

SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
)


def imdb_search(query: str, timeout: float = 10.0) -> list[ImdbCandidate]:
    """Queries the IMDB suggestion API and returns a list of candidates."""
    if not query:
        return []

    first = query.strip()[0].lower()
    bucket = first if first.isalnum() else "x"
    safe_query = requests.utils.quote(query)
    url = f"https://v2.sg.media-imdb.com/suggestion/{bucket}/{safe_query}.json"

    try:
        resp = SESSION.get(url, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] IMDB search failed for '{query}': {exc}")
        return []

    candidates: list[ImdbCandidate] = []
    for entry in data.get("d", []):
        imdb_id = entry.get("id", "")
        # Only real title IDs (tt...), not people (nm...) etc.
        if not imdb_id.startswith("tt"):
            continue
        candidates.append(
            ImdbCandidate(
                imdb_id=imdb_id,
                title=entry.get("l", "?"),
                year=str(entry.get("y")) if entry.get("y") else None,
                kind=entry.get("q", "unknown"),
                source="imdb",
            )
        )
    return candidates


def omdb_search(
    query: str, api_key: str, year: Optional[str] = None, timeout: float = 10.0
) -> list[ImdbCandidate]:
    """Title search via the official OMDb API (https://www.omdbapi.com)."""
    if not query:
        return []

    params = {"s": query, "type": "movie", "apikey": api_key}
    if year:
        params["y"] = year

    try:
        resp = SESSION.get("https://www.omdbapi.com/", params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] OMDb search failed for '{query}': {exc}")
        return []

    if data.get("Response") != "True":
        # "Movie not found" etc. isn't an error, just no match.
        return []

    candidates: list[ImdbCandidate] = []
    for entry in data.get("Search", []):
        imdb_id = entry.get("imdbID", "")
        if not imdb_id.startswith("tt"):
            continue
        year_raw = entry.get("Year", "")
        year_match = re.search(r"\d{4}", year_raw)
        candidates.append(
            ImdbCandidate(
                imdb_id=imdb_id,
                title=entry.get("Title", "?"),
                year=year_match.group(0) if year_match else None,
                kind=entry.get("Type", "movie"),
                source="omdb",
            )
        )
    return candidates


def tmdb_search(
    query: str,
    api_key: str,
    year: Optional[str] = None,
    timeout: float = 10.0,
    language: str = DEFAULT_LANGUAGE,
) -> list[ImdbCandidate]:
    """
    Title search via the TMDB API (https://www.themoviedb.org). Since
    the query is made with the desired language code (see 'language',
    default/config.json: 'de-DE'), TMDB - if available - already
    delivers the display title in that language directly, without
    needing to additionally scrape the IMDB page.

    The returned candidates initially have NO imdb_id (empty string),
    only a tmdb_id - the imdb_id is only loaded after selection via
    tmdb_resolve_imdb_id(), to save API calls.
    """
    if not query:
        return []

    params = {"api_key": api_key, "query": query, "language": language}
    if year:
        params["year"] = year

    try:
        resp = SESSION.get(
            "https://api.themoviedb.org/3/search/movie", params=params, timeout=timeout
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] TMDB search failed for '{query}': {exc}")
        return []

    candidates: list[ImdbCandidate] = []
    for entry in data.get("results", []):
        title = entry.get("title") or entry.get("original_title")
        if not title:
            continue
        release_date = entry.get("release_date", "") or ""
        candidates.append(
            ImdbCandidate(
                imdb_id="",  # only resolved on selection
                title=title,
                year=release_date[:4] if release_date[:4].isdigit() else None,
                kind="movie",
                source="tmdb",
                tmdb_id=str(entry.get("id")),
            )
        )
    return candidates


def tmdb_resolve_imdb_id(tmdb_id: str, api_key: str, timeout: float = 10.0) -> Optional[str]:
    """Resolves a TMDB movie ID to the corresponding IMDb ID (external_ids)."""
    try:
        resp = SESSION.get(
            f"https://api.themoviedb.org/3/movie/{tmdb_id}/external_ids",
            params={"api_key": api_key},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] Could not resolve IMDb ID for TMDB ID {tmdb_id}: {exc}")
        return None

    imdb_id = data.get("imdb_id")
    return imdb_id if imdb_id and imdb_id.startswith("tt") else None


def tmdb_lookup_by_imdb_id(
    imdb_id: str,
    api_key: str,
    timeout: float = 10.0,
    language: str = DEFAULT_LANGUAGE,
) -> Optional[ImdbCandidate]:
    """
    Looks up a movie directly via a known IMDb ID using TMDB's 'find'
    endpoint. Useful for manual ID entry as a robust alternative to
    scraping the IMDB page.
    """
    try:
        resp = SESSION.get(
            f"https://api.themoviedb.org/3/find/{imdb_id}",
            params={"api_key": api_key, "external_source": "imdb_id", "language": language},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] TMDB lookup for {imdb_id} failed: {exc}")
        return None

    results = data.get("movie_results", [])
    if not results:
        return None

    entry = results[0]
    title = entry.get("title") or entry.get("original_title")
    if not title:
        return None
    release_date = entry.get("release_date", "") or ""
    year = release_date[:4] if release_date[:4].isdigit() else None

    return ImdbCandidate(
        imdb_id=imdb_id, title=title, year=year, kind="movie",
        source="tmdb", tmdb_id=str(entry.get("id")),
    )


def gather_candidates(
    query: str,
    year: Optional[str],
    omdb_key: Optional[str],
    tmdb_key: Optional[str],
    language: str = DEFAULT_LANGUAGE,
) -> list[ImdbCandidate]:
    """
    Queries multiple sources one after another and uses the first one
    that returns results - order: OMDb -> TMDB -> IMDB suggestion API.

    Each source is first queried with a year filter; if that yields
    nothing, it's searched again without a year. This helps with
    incorrectly detected years (e.g. 'Blade Runner 2049') and movies
    whose year in the database differs from the release name.
    """
    if not query:
        return []

    # (label, search function, key, extra keyword arguments)
    sources: list[tuple[str, object, Optional[str], dict]] = [
        ("OMDb", omdb_search, omdb_key, {}),
        ("TMDB", tmdb_search, tmdb_key, {"language": language}),
    ]

    for label, search_fn, key, extra_kwargs in sources:
        if not key:
            continue
        for use_year in ([year, None] if year else [None]):
            results = search_fn(query, key, use_year, **extra_kwargs)  # type: ignore[operator]
            if results:
                hint = "" if use_year else " without year filter"
                print(f"  ({len(results)} matches via {label}{hint})")
                return results

    results = imdb_search(query)
    if results:
        print(f"  ({len(results)} matches via IMDB search)")
    return results


def get_german_title(imdb_id: str, timeout: float = 10.0) -> Optional[str]:
    """
    Fetches the IMDB title page with a German Accept-Language header and
    tries to extract the (German) display title from the embedded
    JSON-LD metadata. IMDB usually returns the German release title
    instead of the original title, provided a German AKA exists.

    Returns None if no (differing) German title could be determined, so
    the caller can fall back to the original title.
    """
    url = f"https://www.imdb.com/title/{imdb_id}/"
    headers = {
        "Accept-Language": "de-DE,de;q=0.9",
    }
    try:
        resp = SESSION.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"    [WARN] Could not load German title for {imdb_id}: {exc}")
        return None

    match = re.search(
        r'<script type="application/ld\+json">(.*?)</script>',
        resp.text,
        re.DOTALL,
    )
    if not match:
        return None

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None

    title = data.get("name")
    return title.strip() if isinstance(title, str) and title.strip() else None


def fetch_imdb_by_id(
    imdb_id: str,
    timeout: float = 10.0,
    omdb_key: Optional[str] = None,
    tmdb_key: Optional[str] = None,
    language: str = DEFAULT_LANGUAGE,
) -> Optional[ImdbCandidate]:
    """
    Loads title/year for a manually entered IMDb ID.

    Order (first successful source wins):
      1) OMDb API, if --omdb-key was passed.
      2) TMDB API ('find' endpoint), if --tmdb-key was passed - returns
         the German title directly if a translation exists.
      3) Fallback: the IMDB title page is fetched and title/year are
         extracted from the embedded JSON-LD metadata. If that also
         fails, the page's <title> tag is used as a last resort.

    Both APIs are significantly more reliable than parsing the IMDB HTML
    page, since IMDB increasingly blocks automated requests.
    """
    imdb_id = imdb_id.strip().lower()
    if not re.fullmatch(r"tt\d{6,}", imdb_id):
        print(f"  [WARN] '{imdb_id}' is not a valid IMDb ID (format: tt1234567).")
        return None

    if omdb_key:
        candidate = omdb_lookup_by_id(imdb_id, omdb_key, timeout=timeout)
        if candidate is not None:
            return candidate
        print("  [WARN] OMDb lookup returned no result, trying next source ...")

    if tmdb_key:
        candidate = tmdb_lookup_by_imdb_id(imdb_id, tmdb_key, timeout=timeout, language=language)
        if candidate is not None:
            return candidate
        print("  [WARN] TMDB lookup returned no result, trying the IMDB page as a fallback ...")

    url = f"https://www.imdb.com/title/{imdb_id}/"
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://www.imdb.com/",
    }
    try:
        resp = SESSION.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"  [WARN] Could not load title info for {imdb_id}: {exc}")
        return None

    html = resp.text

    # Look for JSON-LD; the <script> tag can carry extra attributes
    # (e.g. nonce="..."), hence a lenient regex instead of an exact match.
    match = re.search(
        r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
        html,
        re.DOTALL,
    )
    if match:
        try:
            data = json.loads(match.group(1))
            title = data.get("name")
            if title:
                date_published = data.get("datePublished", "") or ""
                year = date_published[:4] if date_published[:4].isdigit() else None
                kind = data.get("@type", "unknown")
                return ImdbCandidate(
                    imdb_id=imdb_id, title=title.strip(), year=year, kind=str(kind)
                )
        except json.JSONDecodeError:
            pass

    # Fallback: <title>Movie Title (Year) - IMDb</title>
    title_match = re.search(r"<title>(.*?)</title>", html, re.DOTALL)
    if title_match:
        raw_title = title_match.group(1).strip()
        raw_title = re.sub(r"\s*-\s*IMDb\s*$", "", raw_title)
        year_match = re.search(r"\((\d{4})\)\s*$", raw_title)
        year = year_match.group(1) if year_match else None
        clean_title = re.sub(r"\s*\(\d{4}\)\s*$", "", raw_title).strip()
        if clean_title and clean_title.lower() not in ("imdb", "just a moment..."):
            return ImdbCandidate(imdb_id=imdb_id, title=clean_title, year=year, kind="unknown")

    snippet = re.sub(r"\s+", " ", html)[:200]
    print(f"  [WARN] Could not find metadata for {imdb_id} on the page.")
    print(f"         (HTTP {resp.status_code}, page start: '{snippet}...')")
    print(
        "         Tip: IMDB increasingly blocks automated requests. "
        "Pass '--omdb-key YOUR_KEY' (free at https://www.omdbapi.com/apikey.aspx) "
        "to use the official OMDb API instead."
    )
    return None


def omdb_lookup_by_id(
    imdb_id: str, api_key: str, timeout: float = 10.0
) -> Optional[ImdbCandidate]:
    """Looks up title/year for an IMDb ID via the official OMDb API."""
    try:
        resp = SESSION.get(
            "https://www.omdbapi.com/",
            params={"i": imdb_id, "apikey": api_key},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] OMDb request for {imdb_id} failed: {exc}")
        return None

    if data.get("Response") != "True":
        print(f"  [WARN] OMDb: {data.get('Error', 'Unknown error')} (ID: {imdb_id})")
        return None

    title = data.get("Title")
    if not title:
        return None
    year_raw = data.get("Year", "")
    year_match = re.search(r"\d{4}", year_raw)
    year = year_match.group(0) if year_match else None
    kind = data.get("Type", "unknown")

    return ImdbCandidate(imdb_id=imdb_id, title=title, year=year, kind=kind, source="omdb")


def ask_manual_imdb_id(
    omdb_key: Optional[str] = None,
    tmdb_key: Optional[str] = None,
    language: str = DEFAULT_LANGUAGE,
) -> Optional[ImdbCandidate]:
    """Interactively asks for a manually entered IMDb ID and loads its data."""
    while True:
        raw = input(
            "  No automatic matches. Please enter an IMDb ID "
            "(e.g. tt1234567, empty = skip): "
        ).strip()
        if not raw:
            return None
        candidate = fetch_imdb_by_id(raw, omdb_key=omdb_key, tmdb_key=tmdb_key, language=language)
        if candidate is not None:
            year_str = candidate.year or "????"
            print(f"  -> Found: {candidate.title} ({year_str}) - {candidate.imdb_id}")
            print(f"     New name would be: '{preview_canonical_name(candidate)}'")
            confirm = input("  Use it? [Y/n]: ").strip().lower()
            if confirm in ("", "y", "yes", "j", "ja"):
                return candidate
            # ask for another ID again if declined
        # also ask for another ID again on error (or abort via empty input)


# ---------------------------------------------------------------------------
# Interactive selection
# ---------------------------------------------------------------------------

def choose_candidate(
    dirname: str,
    candidates: list[ImdbCandidate],
    auto_yes: bool,
    omdb_key: Optional[str] = None,
    tmdb_key: Optional[str] = None,
    language: str = DEFAULT_LANGUAGE,
    selection_timeout: float = DEFAULT_SELECTION_TIMEOUT,
) -> Optional[ImdbCandidate]:
    """Lets the user (or automatically with --yes) pick a match."""
    if not candidates:
        print(f"  [WARN] No matches for '{dirname}' (OMDb/TMDB/IMDB).")
        if auto_yes:
            # No interactive prompt in automatic mode.
            return None
        return ask_manual_imdb_id(omdb_key=omdb_key, tmdb_key=tmdb_key, language=language)

    if auto_yes:
        return candidates[0]

    print(f"\n  Folder: {dirname}")
    for idx, cand in enumerate(candidates[:8], start=1):
        year_str = cand.year or "????"
        print(f"    [{idx}] {cand.title} ({year_str}) - {cand.kind} - [{cand.source}]")
        # Preview: this is what the folder/file name would look like
        print(f"         -> '{preview_canonical_name(cand)}'")
    print("    [0] skip / search manually")
    print("    [m] enter IMDb ID manually")

    while True:
        choice = input_with_timeout(
            "  Choice (Enter = 1)", timeout=selection_timeout, default="1"
        ).strip()
        if choice == "":
            choice = "1"
        if choice.lower() == "m":
            manual_candidate = ask_manual_imdb_id(
                omdb_key=omdb_key, tmdb_key=tmdb_key, language=language
            )
            if manual_candidate is not None:
                return manual_candidate
            continue
        if choice == "0":
            manual = input("  Alternative search query (empty = skip): ").strip()
            if not manual:
                return None
            new_candidates = gather_candidates(manual, None, omdb_key, tmdb_key, language=language)
            return choose_candidate(
                manual, new_candidates, auto_yes=False,
                omdb_key=omdb_key, tmdb_key=tmdb_key, language=language,
                selection_timeout=selection_timeout,
            )
        if choice.isdigit() and 1 <= int(choice) <= len(candidates[:8]):
            return candidates[int(choice) - 1]
        print("  Invalid input.")


# ---------------------------------------------------------------------------
# Renaming logic
# ---------------------------------------------------------------------------

def build_canonical_name(candidate: ImdbCandidate) -> str:
    title = sanitize_filename(candidate.title)
    if candidate.year:
        return f"{title} ({candidate.year}) [imdbid-{candidate.imdb_id}]"
    return f"{title} [imdbid-{candidate.imdb_id}]"


# Detects a folder name that already exactly matches the target scheme
# produced by build_canonical_name() ('Title (Year) [imdbid-ttXXXXXXX]',
# or without a year). Deliberately strict (case-sensitive, exact format)
# - only folders that look exactly like what the script itself would
# generate.
CANONICAL_DIRNAME_PATTERN = re.compile(
    r"^(?P<title>.+?)(?: \((?P<year>\d{4})\))? \[imdbid-(?P<imdb_id>tt\d{6,})\]$"
)


def parse_canonical_dirname(dirname: str) -> Optional[ImdbCandidate]:
    """
    Checks whether 'dirname' already exactly matches the target naming
    scheme, and if so returns a matching ImdbCandidate - with no API
    call at all.

    This lets folders that are already correctly named (e.g. imported
    from another source, or no longer recorded in the state after a
    progress reset) be detected and excluded from a repeat search. A
    repeat search wouldn't just be unnecessary but also risky: if it
    returns a different match on the next run than it did last time
    (e.g. for ambiguous titles), an already-correct folder could
    otherwise be renamed to the wrong movie by mistake.
    """
    match = CANONICAL_DIRNAME_PATTERN.match(dirname)
    if not match:
        return None
    return ImdbCandidate(
        imdb_id=match.group("imdb_id"),
        title=match.group("title"),
        year=match.group("year"),
        kind="unknown",
        source="local",
    )


def is_conforming(movie_dir: Path, kodi_cleanup: bool, release_junk_cleanup: bool) -> bool:
    """
    Offline check (no API call, no output): does this movie folder
    already match the target scheme completely? That means the folder
    name is canonical, no file would be renamed, no subtitle would be
    moved out of a 'sub' folder, and nothing is left to clean up.
    Run on every folder at every start, so only the non-conforming ones
    get processed.
    """
    if parse_canonical_dirname(movie_dir.name) is None:
        return False
    if has_cleanup_candidates(movie_dir, kodi_cleanup, release_junk_cleanup):
        return False
    try:
        renames = plan_file_renames(movie_dir, movie_dir.name, movie_dir.name)
        if any(o.name != n.name for o, n in renames):
            return False
        if plan_sub_folder_moves(movie_dir, movie_dir.name, {n.name for _o, n in renames}):
            return False
    except OSError:
        return False
    return True


def preview_canonical_name(candidate: ImdbCandidate) -> str:
    """
    Produces a preview of the folder/file name for a candidate. For TMDB
    matches, the IMDb ID isn't resolved yet at this point - a
    placeholder is shown instead.
    """
    if candidate.imdb_id:
        return sanitize_filename(build_canonical_name(candidate))

    title = sanitize_filename(candidate.title)
    year_part = f" ({candidate.year})" if candidate.year else ""
    return f"{title}{year_part} [imdbid-<to be resolved>]"


def detect_edition(text: str) -> Optional[str]:
    """
    Detects a cut/edition ('Directors Cut', 'Extended Cut', 'Special
    Edition', ...) in a folder or file name and returns the canonical
    label that Jellyfin appends as the version label. None if nothing
    was detected.

    Examples:
        'Movie.Directors.Cut.2019.German'  -> 'Directors Cut'
        'Movie (2019) EXTENDED'            -> 'Extended Cut'
        'Movie_Special_Edition'            -> 'Special Edition'
    """
    if not text:
        return None
    for regex, label in EDITION_REGEXES:
        if regex.search(text):
            return label
    return None


def detect_resolution(text: str) -> Optional[str]:
    """
    Detects a resolution tag ('1080p', '2160p', '4K', ...) and returns
    it normalized. Jellyfin sorts version labels ending in 'p'/'i' in
    descending order of resolution.
    """
    if not text:
        return None
    match = RESOLUTION_REGEX.search(text)
    if not match:
        return None
    value = match.group(1).lower()
    return RESOLUTION_CANONICAL.get(value, value)


def build_version_label(
    file_stem: str, folder_name: str, include_resolution: bool
) -> Optional[str]:
    """
    Builds the version label for a video file per the Jellyfin scheme.

    The edition is looked for in the file name first (more specific),
    then in the folder name - so a file 'Movie.Directors.Cut.mkv' in a
    folder without a suffix still gets its label, and conversely all
    files in a folder 'Movie Directors Cut (2019)' inherit its cut.

    The resolution is only appended if needed to disambiguate (multiple
    video files in the folder) - otherwise it needlessly bloats the name.

    Returns: e.g. 'Directors Cut', '2160p', 'Directors Cut - 2160p', or
    None if no label is needed/detectable.
    """
    edition = detect_edition(file_stem) or detect_edition(folder_name)

    resolution = detect_resolution(file_stem) if include_resolution else None
    if include_resolution and not resolution:
        resolution = detect_resolution(folder_name)

    parts = [p for p in (edition, resolution) if p]
    return " - ".join(parts) if parts else None


def plan_file_renames(
    movie_dir: Path, old_dirname: str, new_dirname: str
) -> list[tuple[Path, Path]]:
    """
    Builds a list (old path -> new path) for all files directly in the
    movie folder (not recursively into extras subfolders like
    'trailers/', 'behind the scenes/' etc. - these keep their own logic
    per the Jellyfin scheme and are left untouched).

    Video files additionally get a version label if a cut was detected
    ('Directors Cut', 'Extended Cut', ...):

        Movie (2021) [imdbid-tt123] - Directors Cut.mkv

    Important: the file name must start character-for-character with the
    folder name - only then does Jellyfin group the files as versions of
    the same movie, instead of treating them as separate movies.
    """
    renames: list[tuple[Path, Path]] = []
    old_stem_lower = old_dirname.lower()
    base = sanitize_filename(new_dirname)

    # Collect video files upfront: the resolution is only useful as an
    # extra distinguishing feature when there are multiple cuts in the
    # same folder.
    video_files = [
        p for p in sorted(movie_dir.iterdir())
        if p.is_file()
        and p.suffix.lower() in VIDEO_EXTENSIONS
        and p.stem.lower() not in JELLYFIN_FIXED_VIDEO_NAMES
    ]
    multiple_versions = len(video_files) > 1
    used_names: set[str] = set()

    for entry in sorted(movie_dir.iterdir()):
        if entry.is_dir():
            continue  # leave extras subfolders (trailers, backdrops, ...) untouched

        suffix = entry.suffix
        stem = entry.stem  # filename without the last extension (e.g. "Movie.en" for "Movie.en.srt")

        # Extras recognized by Jellyfin via a fixed name (trailer.mp4, sample.mkv)
        if stem.lower() in JELLYFIN_FIXED_VIDEO_NAMES:
            continue

        # Image/metadata names (poster.jpg, cover.png, theme.mp3, movie.jpg ...)
        # only skip if it's NOT a video file.
        if stem.lower() in JELLYFIN_FIXED_IMAGE_NAMES and suffix.lower() not in VIDEO_EXTENSIONS:
            continue

        if suffix.lower() in VIDEO_EXTENSIONS:
            # --- Video file: append a version label per the Jellyfin scheme if applicable ---
            label = build_version_label(
                stem, old_dirname, include_resolution=multiple_versions
            )

            # Multi-part files ('-cd1', '.part2', ...) keep their suffix,
            # otherwise Jellyfin can no longer reassemble them.
            part_match = re.search(
                r"(?i)[\s._-]*((?:cd|dvd|part|pt|disc|disk)[\s._-]?\d+|[\s._-]cd[a-d])$", stem
            )

            if part_match:
                part_suffix = part_match.group(1).strip(" ._-")
                if label:
                    new_name = f"{base} - {sanitize_filename(label)}-{part_suffix}{suffix}"
                else:
                    new_name = f"{base}-{part_suffix}{suffix}"
            elif label:
                new_name = f"{base} - {sanitize_filename(label)}{suffix}"
            else:
                new_name = f"{base}{suffix}"

            # Fallback for identical target names: use the old file name as
            # a label, so nothing gets overwritten and grouping is preserved.
            if new_name.lower() in used_names:
                fallback = sanitize_filename(stem).strip()
                if fallback and fallback.lower() != base.lower():
                    new_name = f"{base} - {fallback}{suffix}"
                counter = 2
                while new_name.lower() in used_names:
                    new_name = f"{base} - {label or 'Version'} {counter}{suffix}"
                    counter += 1

            used_names.add(new_name.lower())
            renames.append((entry, movie_dir / new_name))
            continue

        # --- Non-video files (subtitles, .nfo, ...) ---
        # If the file name starts with the old folder name, replace that
        # prefix with the new canonical name and carry over the rest
        # (language/flag suffixes) unchanged.
        if stem.lower().startswith(old_stem_lower):
            rest = stem[len(old_dirname):]  # e.g. ".de.forced"
            new_name = base + rest + suffix
            used_names.add(new_name.lower())
            renames.append((entry, movie_dir / new_name))
        # all other files (e.g. a custom .nfo with a different name, cover
        # variants) are deliberately left untouched, to avoid overwriting
        # anything incorrectly.

    return renames


def process_directory(
    movie_dir: Path,
    apply: bool,
    auto_yes: bool,
    sleep_seconds: float,
    kodi_cleanup: bool,
    release_junk_cleanup: bool,
    german_title: bool,
    omdb_key: Optional[str] = None,
    tmdb_key: Optional[str] = None,
    language: str = DEFAULT_LANGUAGE,
    selection_timeout: float = DEFAULT_SELECTION_TIMEOUT,
    script: Optional[ShellScriptWriter] = None,
    undo: Optional[UndoLog] = None,
) -> tuple[str, str, str]:
    """
    Processes a single movie folder.

    Returns: (status, new_name, imdb_id) with status one of:
        'done'    - successfully renamed (or renameable, in dry-run)
        'skipped' - no match / skipped by the user
        'error'   - error (e.g. target folder already exists)
    """
    old_name = movie_dir.name

    print(f"\n== Processing: '{old_name}' ==")

    if script is not None and script.enabled:
        script.blank()
        script.comment("=" * 60)
        script.comment(f"Movie: {old_name}")
        script.comment("=" * 60)

    # 1) Remove old Kodi/XBMC leftover folders (extrathumbs, extrafanart, ...)
    if kodi_cleanup:
        remove_kodi_leftover_dirs(movie_dir, apply=apply, script=script, undo=undo)

    # 1b) Remove scene/P2P-release junk (proof/sample/screens folders, .nfo files)
    if release_junk_cleanup:
        remove_release_junk(movie_dir, apply=apply, script=script, undo=undo)

    # Folders that already exactly match the target scheme are used
    # directly - with no (repeated, potentially differing) search at
    # all. File and subtitle handling still run normally, so e.g. any
    # remaining 'sub' subfolders get cleaned up even in already
    # correctly named folders.
    chosen = parse_canonical_dirname(old_name)
    if chosen is not None:
        print(f"  Folder name already matches the target scheme ([imdbid-{chosen.imdb_id}]) - skipping search.")
    else:
        query, year = clean_query(old_name)
        print(f"  Search query: '{query}'" + (f" (year: {year})" if year else ""))

        # Order: OMDb -> TMDB -> IMDB suggestion API (the first source
        # with matches wins), only then a manual IMDb ID entry if needed.
        candidates = gather_candidates(query, year, omdb_key, tmdb_key, language=language)

        # If a year was detected in the folder name, sort matches with a
        # matching year to the front (better match quality for remakes etc.).
        if year:
            candidates.sort(key=lambda c: 0 if c.year == year else 1)

        chosen = choose_candidate(
            old_name, candidates, auto_yes,
            omdb_key=omdb_key, tmdb_key=tmdb_key, language=language,
            selection_timeout=selection_timeout,
        )
        time.sleep(sleep_seconds)  # small pause to be gentle on the APIs

        if chosen is None:
            print(f"  -> skipped: {old_name}")
            if script is not None and script.enabled:
                script.comment("No match / skipped - no action taken.")
            return ("skipped", "", "")

        # TMDB matches initially have no imdb_id - only resolve it now,
        # since Jellyfin requires the IMDb ID in the folder name.
        if chosen.source == "tmdb" and not chosen.imdb_id:
            if not chosen.tmdb_id or not tmdb_key:
                print("  [ERROR] TMDB match with no resolvable IMDb ID. Skipped.")
                return ("skipped", "", "")
            resolved_id = tmdb_resolve_imdb_id(chosen.tmdb_id, tmdb_key)
            time.sleep(sleep_seconds)
            if not resolved_id:
                print("  [ERROR] Could not find an IMDb ID for the TMDB match. Skipped.")
                return ("skipped", "", "")
            chosen.imdb_id = resolved_id

        # 2) Prefer the German title, if available. TMDB matches were
        # already queried with the configured language code and usually
        # already return the title in German if a translation exists -
        # no additional lookup needed here.
        #
        # For all other sources (OMDb, IMDB suggestion), the German
        # title is preferably loaded via the TMDB API (provided a TMDB
        # key is available). Directly scraping the IMDB page
        # (get_german_title) is now only a last-resort fallback without
        # a TMDB key, since IMDB now reliably blocks automated requests
        # (status 202 with no content instead of the expected page).
        if german_title and chosen.source != "tmdb":
            de_title: Optional[str] = None
            if tmdb_key:
                tmdb_hit = tmdb_lookup_by_imdb_id(chosen.imdb_id, tmdb_key, language=DEFAULT_LANGUAGE)
                time.sleep(sleep_seconds)
                if tmdb_hit and tmdb_hit.title:
                    de_title = tmdb_hit.title
            if not de_title:
                de_title = get_german_title(chosen.imdb_id)
                time.sleep(sleep_seconds)
            if de_title:
                if de_title != chosen.title:
                    print(f"  German title found: '{de_title}' (original: '{chosen.title}')")
                chosen.title = de_title
            else:
                print(f"  No German title found, using the original title: '{chosen.title}'")

    new_dirname = sanitize_filename(build_canonical_name(chosen))
    new_dir_path = movie_dir.parent / new_dirname

    # 3) Rename files in the main folder
    file_renames = plan_file_renames(movie_dir, old_name, new_dirname)

    # 4) Move subtitles out of 'sub' subfolders into the main folder.
    #    The target names planned in (3) are reserved, so there are no
    #    name collisions.
    reserved = {new_f.name for _old_f, new_f in file_renames}
    sub_moves = plan_sub_folder_moves(movie_dir, new_dirname, reserved_names=reserved)

    # ---- Print preview ----
    print("\n  --- Preview ---")
    print(f"  Folder : '{old_name}'")
    print(f"        -> '{new_dirname}'")

    if sub_moves:
        print("  Move subtitles out of subfolder:")
        for src, dst, sub_dir in sub_moves:
            rel_src = src.relative_to(movie_dir)
            print(f"    '{rel_src}'  ->  '{dst.name}'")

    if file_renames:
        print("  Rename files:")
        for old_f, new_f in file_renames:
            if old_f.name == new_f.name:
                print(f"    '{old_f.name}'  (unchanged)")
            else:
                print(f"    '{old_f.name}'  ->  '{new_f.name}'")

    if not sub_moves and not file_renames:
        print("  (no file changes needed)")
    print("  ----------------")

    # ---- Bash script output ----
    if script is not None and script.enabled:
        script.comment(f"Target: {new_dirname}")
        for src, dst, sub_dir in sub_moves:
            script.mv(src, dst)
        # remove empty sub folders after moving
        for sub_dir in sorted({s for _, _, s in sub_moves}):
            script.rmdir_if_empty(sub_dir)
        for old_f, new_f in file_renames:
            if old_f.name != new_f.name:
                script.mv(old_f, new_f)
        if new_dirname != old_name:
            script.mv(movie_dir, new_dir_path)

    if not apply:
        print("  [DRY-RUN] No changes made.")
        return ("done", new_dirname, chosen.imdb_id)

    if new_dir_path.exists() and new_dir_path != movie_dir:
        print(f"  [ERROR] Target folder already exists: '{new_dir_path}'. Skipped.")
        return ("error", new_dirname, chosen.imdb_id)

    # ---- Execution ----
    # Every successful action is recorded in the undo log, so the entire
    # run can be reverted via the bash script.
    if undo is not None and undo.enabled:
        undo.note_item(old_name, new_dirname)

    # a) Move subtitles out of the sub folder
    for src, dst, _sub_dir in sub_moves:
        try:
            shutil.move(str(src), str(dst))
            print(f"  -> moved: '{src.name}'  =>  '{dst.name}'")
            if undo is not None:
                undo.record_move(src, dst)
        except (OSError, shutil.Error) as exc:
            print(f"  [ERROR] Could not move '{src.name}': {exc}")

    # b) then remove empty sub folders
    for sub_dir in sorted({s for _, _, s in sub_moves}):
        try:
            # the rglob structure can leave nested empty folders behind
            for nested in sorted(sub_dir.rglob("*"), reverse=True):
                if nested.is_dir() and not any(nested.iterdir()):
                    nested.rmdir()
            if not any(sub_dir.iterdir()):
                sub_dir.rmdir()
                print(f"  -> empty subfolder removed: '{sub_dir.name}/'")
                if undo is not None:
                    undo.record_rmdir(sub_dir)
            else:
                print(f"  [INFO] '{sub_dir.name}/' not empty, left as is.")
        except OSError as exc:
            print(f"  [WARN] Could not remove '{sub_dir.name}/': {exc}")

    # c) rename files in the main folder (still under the old folder path)
    for old_f, new_f in file_renames:
        if old_f.name == new_f.name:
            continue
        try:
            target = movie_dir / new_f.name
            old_f.rename(target)
            if undo is not None:
                undo.record_move(old_f, target)
        except OSError as exc:
            print(f"  [ERROR] Could not rename '{old_f.name}': {exc}")

    # d) finally rename the movie folder itself
    if new_dirname != old_name:
        try:
            movie_dir.rename(new_dir_path)
            print(f"  -> renamed: '{old_name}'  =>  '{new_dirname}'")
            if undo is not None:
                undo.record_move(movie_dir, new_dir_path)
        except OSError as exc:
            print(f"  [ERROR] Could not rename folder: {exc}")
            return ("error", new_dirname, chosen.imdb_id)
    else:
        print("  -> folder name was already correct.")

    return ("done", new_dirname, chosen.imdb_id)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(config: dict) -> argparse.Namespace:
    default_batch_size = config.get("batch_size", DEFAULT_CONFIG["batch_size"])
    default_language = config.get("language", DEFAULT_LANGUAGE)
    default_selection_timeout = config.get("selection_timeout", DEFAULT_SELECTION_TIMEOUT)
    default_delete_kodi_leftovers = config_bool(
        config.get("delete_kodi_leftovers"), DEFAULT_DELETE_KODI_LEFTOVERS
    )
    default_delete_release_junk = config_bool(
        config.get("delete_release_junk"), DEFAULT_DELETE_RELEASE_JUNK
    )

    parser = argparse.ArgumentParser(
        prog="movie_renamer.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Renames movie folders and files according to the Jellyfin naming scheme.\n"
            "Movie data is looked up via OMDb, TMDB, and IMDB (in that order).\n"
            "\n"
            "Result:\n"
            "    Movie Name (Year) [imdbid-ttXXXXXXX]/\n"
            "        Movie Name (Year) [imdbid-ttXXXXXXX].mkv\n"
            "        Movie Name (Year) [imdbid-ttXXXXXXX] - Directors Cut.mkv\n"
            "        Movie Name (Year) [imdbid-ttXXXXXXX].de.srt\n"
            "\n"
            "For TV series, see the sibling script series_renamer.py.\n"
            "\n"
            "Without --apply nothing happens: only a preview of what would happen is shown."
        ),
        epilog=(
            "EXAMPLES\n"
            "  movie_renamer.py -d /mnt/nas/movies\n"
            "        Preview of the next 10 folders, without changing anything.\n"
            "\n"
            "  movie_renamer.py -d /mnt/nas/movies --apply\n"
            "        Actually rename the next 10 folders (with an undo log).\n"
            "\n"
            "  movie_renamer.py -d /mnt/nas/movies --apply -n 50\n"
            "        Process 50 folders in one pass (0 = all).\n"
            "\n"
            "  movie_renamer.py -d /mnt/nas/movies --status\n"
            "        Just show how many folders are done vs. still open.\n"
            "\n"
            "  movie_renamer.py -d /mnt/nas/movies --script-out plan.sh\n"
            "        Save all planned actions as a bash script instead of running them.\n"
            "\n"
            "  bash undo/undo_run-0003_*.sh\n"
            "        Undo an entire run.\n"
            "\n"
            "API KEYS (recommended, free)\n"
            "  OMDb: https://www.omdbapi.com/apikey.aspx\n"
            "  TMDB: https://www.themoviedb.org/settings/api\n"
            "\n"
            "  echo 'YOUR_OMDB_KEY' > .config/omdb_api_key\n"
            "  echo 'YOUR_TMDB_KEY' > .config/tmdb_api_key\n"
            "  chmod 600 .config/*_api_key\n"
            "\n"
            "GLOBAL CONFIGURATION\n"
            "  Default values can be set permanently in .config/config.json (shared\n"
            "  with series_renamer.py): 'language' (TMDB language code), 'batch_size'\n"
            "  (folders per run), 'selection_timeout' (seconds until option 1 is\n"
            "  auto-selected), 'delete_kodi_leftovers' (true/yes to delete old Kodi\n"
            "  leftover folders), and 'delete_release_junk' (true/yes to delete\n"
            "  proof/sample/screens folders and .nfo files) - both default: off - false/no.\n"
            "  The file is created automatically with default values on first run.\n"
            "  Command-line arguments (--language, -n/--limit, --selection-timeout,\n"
            "  --delete-kodi-leftovers, --delete-release-junk) take precedence.\n"
            "\n"
            "Detailed documentation: see README.md next to this script.\n"
        ),
    )

    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}",
        help="Show the version and exit.",
    )

    # ---------------- Basics ----------------
    grp_basic = parser.add_argument_group("Basics")
    grp_basic.add_argument(
        "-d", "--directory", type=Path, default=Path.cwd(), metavar="PATH",
        help="Directory containing the movie folders (default: current directory).",
    )
    grp_basic.add_argument(
        "--apply", action="store_true",
        help="Actually make the changes. WITHOUT this flag: pure dry run.",
    )
    grp_basic.add_argument(
        "--yes", action="store_true",
        help="Always automatically take the best match, no follow-up questions (careful!).",
    )
    grp_basic.add_argument(
        "--fully-automatic", action="store_true",
        help=(
            "Silent run: never wait for user input, always automatically use the best "
            "match (implies --yes). WARNING: can lead to incorrect matches - a clear "
            "warning is shown on startup. The batch size (-n/--limit or batch_size "
            "from config.json) still applies unchanged."
        ),
    )
    grp_basic.add_argument(
        "--status", action="store_true",
        help="Just show the current progress and exit.",
    )

    # ---------------- Batch processing ----------------
    grp_batch = parser.add_argument_group(
        "Batch processing and progress",
        "The script remembers which folders are done and continues there on the "
        "next call. Progress is only saved with --apply.",
    )
    grp_batch.add_argument(
        "-n", "--limit", type=int, default=default_batch_size, metavar="COUNT",
        help=(
            f"Folders per run (default: {default_batch_size}, from config.json "
            "or the built-in default; 0 = all at once)."
        ),
    )
    grp_batch.add_argument(
        "--state-file", type=Path, default=None, metavar="FILE",
        help=(
            "File for the progress state (default: one file per directory, "
            f"auto-generated under {STATE_DIR}/ - see -d/--directory)."
        ),
    )
    grp_batch.add_argument(
        "--reset-state", action="store_true",
        help="Discard the progress for this directory and start over.",
    )
    grp_batch.add_argument(
        "--ignore-state", action="store_true",
        help="Ignore the progress for this one run, without deleting it.",
    )
    grp_batch.add_argument(
        "--skip-failed", action="store_true",
        help="Don't retry previously unsuccessful folders (default: retry).",
    )

    # ---------------- Renaming behavior ----------------
    grp_rename = parser.add_argument_group("Renaming behavior")
    grp_rename.add_argument(
        "--delete-kodi-leftovers",
        action=argparse.BooleanOptionalAction, default=default_delete_kodi_leftovers,
        help=(
            "Delete old Kodi/XBMC folders (extrathumbs, extrafanart, ...). "
            f"Default: {'yes' if default_delete_kodi_leftovers else 'no'}, from "
            "config.json ('delete_kodi_leftovers': true/yes) or the built-in "
            "default (off, for safety). Deleted folders cannot be restored. "
            "Use --no-delete-kodi-leftovers to explicitly disable it."
        ),
    )
    grp_rename.add_argument(
        "--delete-release-junk",
        action=argparse.BooleanOptionalAction, default=default_delete_release_junk,
        help=(
            "Delete scene/P2P-release junk directly inside a movie folder: "
            "'proof'/'sample'/'screens'/'screenshots' folders and any '.nfo' files. "
            f"Default: {'yes' if default_delete_release_junk else 'no'}, from "
            "config.json ('delete_release_junk': true/yes) or the built-in "
            "default (off, for safety). Deleted files/folders cannot be restored. "
            "Use --no-delete-release-junk to explicitly disable it."
        ),
    )
    grp_rename.add_argument(
        "--no-german-title", action="store_true",
        help="Use the original title instead of preferring the German title.",
    )
    grp_rename.add_argument(
        "--sleep", type=float, default=0.5, metavar="SEC",
        help="Pause between API requests in seconds (default: 0.5).",
    )
    grp_rename.add_argument(
        "--language", type=str, default=default_language, metavar="LANGCODE",
        help=(
            f"Language code for TMDB queries, e.g. 'de-DE' or 'en-US' "
            f"(default: {default_language}, from config.json or the built-in default)."
        ),
    )
    grp_rename.add_argument(
        "--selection-timeout", type=float, default=default_selection_timeout, metavar="SEC",
        help=(
            "Time to wait for input during match selection, after which option 1 is "
            f"automatically used (default: {default_selection_timeout:.0f}, from config.json "
            "or the built-in default; 0 = wait indefinitely)."
        ),
    )

    # ---------------- API keys ----------------
    grp_api = parser.add_argument_group(
        "API keys",
        "If not specified, these are searched automatically: .config/<name>_api_key "
        "in the project directory, <name>_api_key.txt next to the script, the "
        "OMDB_API_KEY/TMDB_API_KEY environment variable, and ~/.<name>_api_key.",
    )
    grp_api.add_argument(
        "--omdb-key", type=str, default=None, metavar="KEY",
        help="Provide the OMDb API key directly.",
    )
    grp_api.add_argument(
        "--omdb-key-file", type=Path, default=None, metavar="FILE",
        help="File the OMDb key is read from.",
    )
    grp_api.add_argument(
        "--tmdb-key", type=str, default=None, metavar="KEY",
        help="Provide the TMDB API key (v3 auth) directly.",
    )
    grp_api.add_argument(
        "--tmdb-key-file", type=Path, default=None, metavar="FILE",
        help="File the TMDB key is read from.",
    )

    # ---------------- Logs ----------------
    grp_log = parser.add_argument_group("Logs and undo")
    grp_log.add_argument(
        "--undo-dir", type=Path, default=DEFAULT_UNDO_DIR, metavar="PATH",
        help=(
            "Where undo logs are stored. Each run produces a bash script with a "
            f"run number and timestamp (default: {DEFAULT_UNDO_DIR})."
        ),
    )
    grp_log.add_argument(
        "--no-undo-log", action="store_true",
        help="Don't write an undo log (not recommended).",
    )
    grp_log.add_argument(
        "--script-out", type=Path, default=None, metavar="FILE",
        help=(
            "Save all planned actions as an executable bash script. "
            "Can be combined with or without --apply."
        ),
    )

    return parser.parse_args()


def main() -> None:
    ensure_project_dirs()
    config = load_config(DEFAULT_CONFIG_FILE, DEFAULT_CONFIG)
    args = parse_args(config)
    base_dir: Path = args.directory.resolve()

    if not base_dir.is_dir():
        print(f"[ERROR] '{base_dir}' is not a valid directory.")
        sys.exit(1)

    state_file = args.state_file
    if state_file is None:
        state_file = state_file_for_directory(base_dir)
        migrate_legacy_state(state_file, base_dir)
    args.state_file = state_file

    state = StateStore(state_file, base_dir)

    if args.reset_state:
        state.reset_library()
        state.save()
        print(f"Progress for '{base_dir}' has been reset.")
        if not args.status:
            print("Starting over now.\n")

    subdirs = sorted(p for p in base_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not subdirs:
        print(f"No subdirectories found in '{base_dir}'.")
        return

    # ---- Determine open folders ----
    # Every run checks ALL folders (offline, cheap) against the target
    # scheme; only those that don't conform are processed. The state
    # file is no longer used to hide folders, only to remember skips.
    conforming = 0

    def is_pending(d: Path) -> bool:
        nonlocal conforming
        if args.ignore_state:
            return True
        if is_conforming(d, args.delete_kodi_leftovers, args.delete_release_junk):
            conforming += 1
            return False
        if args.skip_failed and state.is_skipped(d.name):
            return False
        return True

    pending = [d for d in subdirs if is_pending(d)]
    done_count, skipped_count = state.stats()

    # ---- Status display ----
    print(f"Directory        : {base_dir}")
    print(f"Language (TMDB)  : {args.language}")
    timeout_info = (
        f"{args.selection_timeout:.0f}s" if args.selection_timeout > 0 else "off (unlimited)"
    )
    print(f"Selection timeout: {timeout_info}")
    print(f"Total folders    : {len(subdirs)}")
    print(f"Already conforming: {conforming}")
    if skipped_count:
        hint = "will be retried" if not args.skip_failed else "will be skipped"
        print(f"Previously skipped: {skipped_count} ({hint})")
    print(f"Still open       : {len(pending)}")

    if args.status:
        print(f"\nState file: {args.state_file}")
        print(f"Runs so far: {state.data.get('run_counter', 0)}")
        return

    if not pending:
        print("\nAll folders conform to the scheme - nothing left to do.")
        return

    # ---- Limit to the batch size ----
    batch = pending if args.limit <= 0 else pending[: args.limit]

    # ---- Determine API keys ----
    omdb_key = load_api_key(
        args.omdb_key, "OMDB_API_KEY", OMDB_KEY_FILES, args.omdb_key_file, label="OMDb"
    )
    tmdb_key = load_api_key(
        args.tmdb_key, "TMDB_API_KEY", TMDB_KEY_FILES, args.tmdb_key_file, label="TMDB"
    )
    if not omdb_key:
        print("  [INFO] No OMDb key found - OMDb will be skipped.")
    if not tmdb_key:
        print("  [INFO] No TMDB key found - TMDB will be skipped.")

    # ---- Assign a run number, prepare the undo log ----
    run_number = state.next_run_number()
    started_stamp = time.strftime("%Y-%m-%d_%H-%M-%S")

    undo_path: Optional[Path] = None
    if args.apply and not args.no_undo_log:
        undo_path = args.undo_dir / f"undo_run-{run_number:04d}_{started_stamp}.sh"
    undo = UndoLog(undo_path, run_number, generated_by="movie_renamer.py", item_label="Movies")

    script = ShellScriptWriter(args.script_out, generated_by="movie_renamer.py")

    auto_yes = args.yes or args.fully_automatic

    print(f"\nRun number       : {run_number}")
    print(f"Start time       : {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Mode             : {'APPLY (--apply)' if args.apply else 'DRY-RUN (nothing will change)'}")
    print(f"This run         : {len(batch)} of {len(pending)} open folders")
    if script.enabled:
        print(f"Bash script      : {args.script_out}")
    if undo.enabled:
        print(f"Undo log         : {undo_path}")

    if args.fully_automatic:
        print("\n" + "!" * 70)
        print("!! WARNING: --fully-automatic active (silent run)")
        print("!!")
        print("!! It will NEVER wait for user input - for every folder, the first")
        print("!! search match is used automatically, even for ambiguous or")
        print("!! uncertain matches (e.g. movies with the same name, remakes, series).")
        print("!! This can lead to WRONG matches! Be sure to check the result")
        print("!! afterwards, or use a dry run (without --apply) beforehand to review it.")
        print("!!")
        print(f"!! The batch size still applies: {len(batch)} of {len(pending)} open folders.")
        print("!" * 70)

    processed = 0
    results = {"done": 0, "skipped": 0, "error": 0}

    try:
        for movie_dir in batch:
            old_name = movie_dir.name
            status, new_name, imdb_id = process_directory(
                movie_dir,
                apply=args.apply,
                auto_yes=auto_yes,
                sleep_seconds=args.sleep,
                kodi_cleanup=args.delete_kodi_leftovers,
                release_junk_cleanup=args.delete_release_junk,
                german_title=not args.no_german_title,
                omdb_key=omdb_key,
                tmdb_key=tmdb_key,
                language=args.language,
                selection_timeout=args.selection_timeout,
                script=script,
                undo=undo,
            )
            processed += 1
            results[status] = results.get(status, 0) + 1

            # Only remember progress permanently on real changes - in a
            # dry run the next run should show the same folders again.
            if args.apply:
                if status == "done":
                    state.mark_done(old_name, new_name, run_number, imdb_id)
                elif status == "skipped":
                    state.mark_skipped(old_name, "no match / skipped", run_number)
                # 'error' is deliberately NOT recorded, so it's retried.
                state.save()  # save after every movie (crash/interrupt safe)

    except KeyboardInterrupt:
        print("\n\nAborted by user.")
    finally:
        if args.apply:
            state.save()
        script.write()
        written = undo.write()

        # ---- Final report ----
        print("\n" + "=" * 60)
        print(f"Run {run_number} finished at {time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"  Processed : {processed}")
        print(f"  Renamed   : {results.get('done', 0)}")
        print(f"  Skipped   : {results.get('skipped', 0)}")
        if results.get("error"):
            print(f"  Errors    : {results['error']}")

        rest = len(pending) - processed
        if rest > 0:
            print(f"\nStill open: {rest} folders.")
            print("Just run the same command again to continue.")
        elif args.apply:
            print("\nAll folders processed.")

        if written:
            print(f"\nUndo log: {written}")
            print(f"Undo this run with:  bash {written}")

        if not args.apply:
            print("\nNote: this was a dry run - nothing was changed")
            print("and no progress was saved. Use '--apply' to actually rename.")


if __name__ == "__main__":
    main()
