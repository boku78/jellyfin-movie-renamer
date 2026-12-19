#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
series_renamer.py
==================

Renames TV series folders according to the Jellyfin naming scheme, using
TheTVDB as the data source (Jellyfin's own preferred, most reliable
source for series identification).

    Series Name (Year) [tvdbid-XXXXXX]/
        Season 01/
            Series Name S01E01 - Episode Title.mkv
        Season 02/
            Series Name S02E01 - Episode Title.mkv

Reference: https://jellyfin.org/docs/general/server/media/shows

IMPORTANT: season folders always end up named "Season NN" (English,
zero-padded) - never a localized word like "Staffel" - because that is
the exact form Jellyfin's TV parser looks for. Existing folders named
"Staffel N", bare "SN", etc. are recognized and normalized into
"Season NN", but the word itself is never translated to German.

For movies, see the sibling script movie_renamer.py (uses OMDb/TMDB/
IMDB). Both scripts share their project directory, config.json, and
general infrastructure via renamer_common.py.

Project structure (fully self-contained, nothing in the home directory):

    movie_rename/
        series_renamer.py   this script
        movie_renamer.py     sibling script for movies
        renamer_common.py    shared infrastructure (required by both)
        README.md             detailed documentation
        .config/               API keys, configuration (config.json), and progress (state/series/)
        undo/                   undo logs, one bash script per run

Detailed documentation, API key setup, and examples are in README.md next
to this script. An overview of all options is available via:

    python3 series_renamer.py --help

IMPORTANT: By default the script runs in DRY-RUN mode - nothing is
changed, only what would happen is shown. Only '--apply' actually
performs the renames.

Required packages:
    pip install requests

Episode files get titled names (Series Name SxxEyy - Episode Title.ext),
fetched from TheTVDB in one call per show. Their subtitles are handled
too, whether sitting directly next to the episode or in a 'sub'/'subs'
subfolder inside the season folder. Multi-episode files ('S01E01-E02')
are detected but not renamed yet (skipped with a log line) - full
support is a planned follow-up.
"""

from __future__ import annotations

import argparse
import re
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
    JELLYFIN_FIXED_IMAGE_NAMES,
    JELLYFIN_FIXED_VIDEO_NAMES,
    SCRIPT_DIR,
    STATE_DIR,
    SUBTITLE_DIR_NAMES,
    SUBTITLE_EXTENSIONS,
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
    parse_subtitle_suffix,
    remove_kodi_leftover_dirs,
    remove_release_junk,
    sanitize_filename,
    state_file_for_directory,
)

__version__ = "1.2.1"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Files that are searched (in this order) for the TVDB API key if none
# was passed on the command line. Mirrors OMDB_KEY_FILES/TMDB_KEY_FILES
# in movie_renamer.py.
TVDB_KEY_FILES = [
    CONFIG_DIR / "tvdb_api_key",
    SCRIPT_DIR / "tvdb_api_key.txt",
    Path.home() / ".tvdb_api_key",
    Path.home() / ".config" / "movie_rename" / "tvdb_api_key",
    Path(".tvdb_api_key"),
]

# This script's config.json defaults are currently identical to the
# shared base (no series-only keys yet) - kept as its own dict (rather
# than using DEFAULT_CONFIG_BASE directly) so a future series-only key
# can be added here without touching renamer_common.py.
DEFAULT_CONFIG: dict = dict(DEFAULT_CONFIG_BASE)

# TheTVDB expects short ISO-639-2/B language codes ('deu', 'eng', ...),
# while the shared 'language' config value is a locale string like
# 'de-DE' (matching movie_renamer.py's TMDB usage). Unmapped codes fall
# back to English.
TVDB_LANGUAGE_MAP = {
    "de-DE": "deu", "de": "deu",
    "en-US": "eng", "en-GB": "eng", "en": "eng",
    "fr-FR": "fra", "fr": "fra",
    "es-ES": "spa", "es": "spa",
    "it-IT": "ita", "it": "ita",
    "nl-NL": "nld", "nl": "nld",
    "pt-PT": "por", "pt-BR": "por", "pt": "por",
    "ru-RU": "rus", "ru": "rus",
    "ja-JP": "jpn", "ja": "jpn",
    "pl-PL": "pol", "pl": "pol",
}


def resolve_tvdb_language(language: str) -> str:
    """Maps a locale-style language code (e.g. 'de-DE') to TheTVDB's short form."""
    if language in TVDB_LANGUAGE_MAP:
        return TVDB_LANGUAGE_MAP[language]
    base = language.split("-")[0].lower()
    return TVDB_LANGUAGE_MAP.get(base, "eng")


@dataclass
class SeriesCandidate:
    tvdb_id: str
    title: str
    year: Optional[str]
    kind: str = "series"


# ---------------------------------------------------------------------------
# TheTVDB API (v4) - login, search, translations
# ---------------------------------------------------------------------------

TVDB_API_BASE = "https://api4.thetvdb.com/v4"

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


def tvdb_login(api_key: str, timeout: float = 10.0) -> Optional[str]:
    """
    Exchanges a TheTVDB API key for a bearer token (valid ~1 month).
    Unlike OMDb/TMDB, TheTVDB v4 doesn't accept the key directly on
    every request - it must be exchanged for a token once per run.
    """
    try:
        resp = SESSION.post(
            f"{TVDB_API_BASE}/login", json={"apikey": api_key}, timeout=timeout
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] TheTVDB login failed: {exc}")
        return None

    token = data.get("data", {}).get("token")
    if not token:
        print("  [WARN] TheTVDB login response contained no token.")
        return None
    return token


def tvdb_search_series(
    query: str, token: str, year: Optional[str] = None, timeout: float = 10.0
) -> list[SeriesCandidate]:
    """Searches TheTVDB for series matching 'query' (optionally filtered by year)."""
    if not query:
        return []

    headers = {"Authorization": f"Bearer {token}"}
    params = {"query": query, "type": "series"}
    if year:
        params["year"] = year

    try:
        resp = SESSION.get(f"{TVDB_API_BASE}/search", headers=headers, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] TheTVDB search failed for '{query}': {exc}")
        return []

    candidates: list[SeriesCandidate] = []
    for entry in data.get("data", []):
        tvdb_id = entry.get("tvdb_id") or str(entry.get("id", "")).removeprefix("series-")
        if not tvdb_id or not str(tvdb_id).isdigit():
            continue
        name = entry.get("name") or entry.get("translations", {}).get("eng")
        if not name:
            continue
        entry_year = entry.get("year")
        candidates.append(
            SeriesCandidate(tvdb_id=str(tvdb_id), title=name, year=str(entry_year) if entry_year else None)
        )
    return candidates


def tvdb_lookup_by_id(tvdb_id: str, token: str, timeout: float = 10.0) -> Optional[SeriesCandidate]:
    """Looks up a series directly by its known TheTVDB ID."""
    headers = {"Authorization": f"Bearer {token}"}
    try:
        resp = SESSION.get(f"{TVDB_API_BASE}/series/{tvdb_id}", headers=headers, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] TheTVDB lookup for id {tvdb_id} failed: {exc}")
        return None

    entry = data.get("data", {})
    name = entry.get("name")
    if not name:
        return None
    first_aired = entry.get("firstAired", "") or ""
    year = first_aired[:4] if first_aired[:4].isdigit() else None
    return SeriesCandidate(tvdb_id=str(tvdb_id), title=name, year=year)


def tvdb_get_translation(
    tvdb_id: str, token: str, language: str, timeout: float = 10.0
) -> Optional[str]:
    """
    Fetches a localized series name via TheTVDB's translations endpoint.
    Returns None if no translation exists for 'language' (a 404 from
    TheTVDB, treated as "no translation" rather than an error).
    """
    headers = {"Authorization": f"Bearer {token}"}
    try:
        resp = SESSION.get(
            f"{TVDB_API_BASE}/series/{tvdb_id}/translations/{language}",
            headers=headers, timeout=timeout,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"    [WARN] Could not load translation for tvdb id {tvdb_id}: {exc}")
        return None

    name = data.get("data", {}).get("name")
    return name.strip() if isinstance(name, str) and name.strip() else None


def tvdb_series_episodes(
    tvdb_id: str, token: str, language: str = "eng", timeout: float = 10.0
) -> dict[int, dict[int, str]]:
    """
    Fetches every episode title for a series in one series of paginated
    calls (TheTVDB's default page size is 500, so most shows fit on a
    single page/request regardless of season count - much cheaper than
    fetching per season). Returns {season_number: {episode_number: title}}.

    Episodes with no name (yet) at all are left out; episodes missing a
    title in 'language' specifically still come through if TheTVDB falls
    back to another language server-side - if not, the caller ends up
    with no title for that episode and renames it titleless.
    """
    headers = {"Authorization": f"Bearer {token}"}
    result: dict[int, dict[int, str]] = {}
    page = 0

    while True:
        try:
            resp = SESSION.get(
                f"{TVDB_API_BASE}/series/{tvdb_id}/episodes/official/{language}",
                headers=headers, params={"page": page}, timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            print(f"    [WARN] Could not load episode list for tvdb id {tvdb_id}: {exc}")
            break

        for ep in data.get("data", {}).get("episodes", []):
            season_num = ep.get("seasonNumber")
            episode_num = ep.get("number")
            name = ep.get("name")
            if season_num is None or episode_num is None or not name:
                continue
            result.setdefault(season_num, {})[episode_num] = name.strip()

        if not data.get("links", {}).get("next"):
            break
        page += 1

    return result


def ask_manual_tvdb_id(token: str) -> Optional[SeriesCandidate]:
    """Interactively asks for a manually entered TheTVDB ID and loads its data."""
    while True:
        raw = input(
            "  No automatic matches. Please enter a TheTVDB series ID "
            "(numeric, empty = skip): "
        ).strip()
        if not raw:
            return None
        if not raw.isdigit():
            print("  [WARN] That doesn't look like a numeric TheTVDB ID.")
            continue
        candidate = tvdb_lookup_by_id(raw, token)
        if candidate is not None:
            year_str = candidate.year or "????"
            print(f"  -> Found: {candidate.title} ({year_str}) - tvdbid-{candidate.tvdb_id}")
            print(f"     New name would be: '{preview_series_canonical_name(candidate)}'")
            confirm = input("  Use it? [Y/n]: ").strip().lower()
            if confirm in ("", "y", "yes", "j", "ja"):
                return candidate
            # ask again if declined
        # ask again on error too (or abort via empty input)


def choose_series_candidate(
    dirname: str,
    candidates: list[SeriesCandidate],
    auto_yes: bool,
    token: str,
    selection_timeout: float = DEFAULT_SELECTION_TIMEOUT,
) -> Optional[SeriesCandidate]:
    """Lets the user (or automatically with --yes) pick a match. Mirrors choose_candidate() in movie_renamer.py."""
    if not candidates:
        print(f"  [WARN] No matches for '{dirname}' on TheTVDB.")
        if auto_yes:
            return None
        return ask_manual_tvdb_id(token)

    if auto_yes:
        return candidates[0]

    print(f"\n  Folder: {dirname}")
    for idx, cand in enumerate(candidates[:8], start=1):
        year_str = cand.year or "????"
        print(f"    [{idx}] {cand.title} ({year_str}) - [tvdb]")
        print(f"         -> '{preview_series_canonical_name(cand)}'")
    print("    [0] skip / search manually")
    print("    [m] enter TheTVDB ID manually")

    while True:
        choice = input_with_timeout(
            "  Choice (Enter = 1)", timeout=selection_timeout, default="1"
        ).strip()
        if choice == "":
            choice = "1"
        if choice.lower() == "m":
            manual_candidate = ask_manual_tvdb_id(token)
            if manual_candidate is not None:
                return manual_candidate
            continue
        if choice == "0":
            manual = input("  Alternative search query (empty = skip): ").strip()
            if not manual:
                return None
            new_candidates = tvdb_search_series(manual, token)
            return choose_series_candidate(
                manual, new_candidates, auto_yes=False, token=token,
                selection_timeout=selection_timeout,
            )
        if choice.isdigit() and 1 <= int(choice) <= len(candidates[:8]):
            return candidates[int(choice) - 1]
        print("  Invalid input.")


# ---------------------------------------------------------------------------
# Show-folder naming
# ---------------------------------------------------------------------------

def build_series_canonical_name(candidate: SeriesCandidate) -> str:
    title = sanitize_filename(candidate.title)
    if candidate.year:
        return f"{title} ({candidate.year}) [tvdbid-{candidate.tvdb_id}]"
    return f"{title} [tvdbid-{candidate.tvdb_id}]"


# Detects a folder name that already exactly matches the target scheme
# ('Title (Year) [tvdbid-XXXXXX]', or without a year). Same idempotency
# purpose as CANONICAL_DIRNAME_PATTERN in movie_renamer.py - skips a
# repeat (and potentially differing) search for an already-correct show
# folder.
SERIES_CANONICAL_DIRNAME_PATTERN = re.compile(
    r"^(?P<title>.+?)(?: \((?P<year>\d{4})\))? \[tvdbid-(?P<tvdb_id>\d+)\]$"
)


def parse_series_canonical_dirname(dirname: str) -> Optional[SeriesCandidate]:
    """Checks whether 'dirname' already matches the target scheme - see parse_canonical_dirname() in movie_renamer.py."""
    match = SERIES_CANONICAL_DIRNAME_PATTERN.match(dirname)
    if not match:
        return None
    return SeriesCandidate(
        tvdb_id=match.group("tvdb_id"),
        title=match.group("title"),
        year=match.group("year"),
    )


def is_series_conforming(
    show_dir: Path, kodi_cleanup: bool, release_junk_cleanup: bool
) -> bool:
    """
    Offline check (no API call): does this show folder already match
    the scheme? Show folder canonical, season folders named 'Season NN',
    every episode file starting with '<Title> SxxEyy', no 'sub' folders
    to unpack, nothing to clean up. Episode TITLES can't be verified
    offline, so an existing '- Title' part is accepted as is.
    """
    import contextlib
    import io

    parsed = parse_series_canonical_dirname(show_dir.name)
    if parsed is None:
        return False
    if has_cleanup_candidates(show_dir, kodi_cleanup, release_junk_cleanup):
        return False
    show_title = sanitize_filename(parsed.title)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            for season_dir, num in find_season_folders(show_dir):
                if season_dir.name != build_season_dirname(num):
                    return False
                renames, stems = plan_episode_renames(season_dir, show_title, num, {})
                for old_f, new_f in renames:
                    # compare on '<Title> SxxEyy' only (titles/suffixes may vary)
                    tag_prefix = re.match(r"^(.*? S\d{2,}E\d{2,})", new_f.stem)
                    want = tag_prefix.group(1) if tag_prefix else new_f.stem
                    if not (old_f.name == new_f.name or (
                        old_f.name.startswith(want)
                        and old_f.name[len(want):len(want) + 1] in (" ", ".", "")
                    )):
                        return False
                if plan_episode_sub_folder_moves(
                    season_dir, stems, num, reserved_names={n.name for _o, n in renames}
                ):
                    return False
    except OSError:
        return False
    return True


def preview_series_canonical_name(candidate: SeriesCandidate) -> str:
    return sanitize_filename(build_series_canonical_name(candidate))


# ---------------------------------------------------------------------------
# Season-folder normalization
# ---------------------------------------------------------------------------
# Jellyfin's TV parser looks for season folders literally named
# "Season NN" (English, zero-padded) - see
# https://jellyfin.org/docs/general/server/media/shows . Existing
# folders using other words ('Staffel', 'Saison', 'Temporada', bare
# 'S01', 'Specials') are recognized and normalized into that exact
# form; the word itself is never translated to German, since that would
# break Jellyfin's season detection.

_SEASON_WORD_PATTERN = re.compile(
    r"(?i)^(?:staffel|season|saison|temporada)[\s_.\-]*0*(\d{1,3})$"
)
_SEASON_BARE_PATTERN = re.compile(r"(?i)^s0*(\d{1,3})$")
_SEASON_SPECIALS_PATTERN = re.compile(r"(?i)^specials?$")


def normalize_season_dirname(name: str) -> Optional[int]:
    """
    Recognizes a season-shaped folder name and returns its season
    number, or None if 'name' isn't season-shaped at all (so genuine
    extras folders like 'Extras', 'Behind the Scenes', 'sub'/'subs' are
    left alone).
    """
    stripped = name.strip()
    if _SEASON_SPECIALS_PATTERN.match(stripped):
        return 0
    match = _SEASON_WORD_PATTERN.match(stripped) or _SEASON_BARE_PATTERN.match(stripped)
    if match:
        return int(match.group(1))
    return None


def build_season_dirname(season_number: int) -> str:
    return f"Season {season_number:02d}"


def find_season_folders(show_dir: Path) -> list[tuple[Path, int]]:
    """
    Finds every season-shaped subfolder directly inside 'show_dir' (per
    normalize_season_dirname()) and returns (folder, season_number)
    pairs, regardless of whether the folder's name is already correct.
    Folders that aren't season-shaped (Extras, sub/subs, ...) are left
    out entirely - they're never touched. Used both to plan season
    folder renames and to know which season number each folder's
    episodes belong to.
    """
    found: list[tuple[Path, int]] = []
    if not show_dir.is_dir():
        return found

    for entry in sorted(show_dir.iterdir()):
        if not entry.is_dir():
            continue
        season_number = normalize_season_dirname(entry.name)
        if season_number is None:
            continue
        found.append((entry, season_number))

    return found


# ---------------------------------------------------------------------------
# Episode-file naming
# ---------------------------------------------------------------------------
# Jellyfin expects episode files named "Series Name SxxEyy.ext" or
# "Series Name SxxEyy - Episode Title.ext" - unlike movies, episode
# files do NOT carry the [tvdbid-...] tag themselves, only the show's
# root folder does.

_EPISODE_SXXEXX_PATTERN = re.compile(r"(?i)s(\d{1,2})e(\d{1,3})")
# Requires a literal 'e' before the second episode number ('S01E01E02',
# 'S01E01-E02', 'S01E01.E02', ...). Deliberately does NOT match a bare
# second number without 'e' (e.g. 'S01E01-02') - that form is rare and
# indistinguishable from a release tag glued on with a dash, most
# commonly a resolution ('S01E01-1080p'), which must NOT be treated as
# multi-episode. Missing the rare bare form is the safer trade-off.
_EPISODE_MULTI_PATTERN = re.compile(r"(?i)s\d{1,2}e\d{1,3}[\s._-]*e\d{1,3}(?!\d)")
_EPISODE_BARE_PATTERN = re.compile(r"(?<![0-9])(\d{1,3})(?![0-9])(?!\s*[pi]\b)")


def is_multi_episode_filename(filename_stem: str) -> bool:
    """Detects a multi-episode file name ('S01E01E02', 'S01E01-E02', ...)."""
    return bool(_EPISODE_MULTI_PATTERN.search(filename_stem))


def extract_episode_number(filename_stem: str, expected_season: int) -> Optional[int]:
    """
    Extracts the episode number from a filename. If the filename embeds
    its own season number (SxxEyy) and it disagrees with
    'expected_season' (the season folder's number), the folder wins and
    a warning is printed - the folder placement is the more reliable
    signal. Falls back to a bare 1-3 digit number (e.g. '03.mkv') when
    no SxxEyy pattern is present. Returns None if no episode number
    could be determined at all.
    """
    match = _EPISODE_SXXEXX_PATTERN.search(filename_stem)
    if match:
        season_in_name = int(match.group(1))
        episode_number = int(match.group(2))
        if season_in_name != expected_season:
            print(
                f"    [WARN] '{filename_stem}': season in filename (S{season_in_name:02d}) "
                f"doesn't match the folder (Season {expected_season:02d}) - using the "
                "folder's season number."
            )
        return episode_number

    match = _EPISODE_BARE_PATTERN.search(filename_stem)
    if match:
        return int(match.group(1))

    return None


def build_episode_filename(
    show_title: str,
    season_number: int,
    episode_number: int,
    episode_title: Optional[str],
    suffix: str,
) -> str:
    base = sanitize_filename(show_title)
    tag = f"S{season_number:02d}E{episode_number:02d}"
    if episode_title:
        return f"{base} {tag} - {sanitize_filename(episode_title)}{suffix}"
    return f"{base} {tag}{suffix}"


def plan_episode_renames(
    season_dir: Path,
    show_title: str,
    season_number: int,
    episode_titles: dict[int, str],
) -> tuple[list[tuple[Path, Path]], dict[int, str]]:
    """
    Builds a list (old path -> new path) for video files directly
    inside 'season_dir', plus subtitle sidecar files that sit directly
    next to them (not in a 'sub'/'subs' subfolder - see
    plan_episode_sub_folder_moves() for that case). Mirrors
    plan_file_renames() in movie_renamer.py: Jellyfin's fixed extras
    names (trailer/sample/poster/...) are left untouched, and an
    already-correctly-named episode naturally produces an old==new
    pair (the caller decides whether to skip it, same idempotency
    pattern used everywhere else in this project).

    Multi-episode files are detected and skipped (with a log line)
    rather than mis-renamed - not supported yet. Episodes with no
    resolvable title in 'episode_titles' still get renamed, just
    without the '- Title' part. Subtitles that can't be matched to a
    known episode (via extract_episode_number() on their own filename)
    are left untouched, with a warning.

    Returns: (renames, episode_target_stems) - the second value maps
    episode_number -> the target filename WITHOUT extension, so
    plan_episode_sub_folder_moves() can give subtitles from a 'sub'/
    'subs' folder the exact same base name as their episode.
    """
    renames: list[tuple[Path, Path]] = []
    episode_target_stems: dict[int, str] = {}
    used_names: set[str] = set()

    if not season_dir.is_dir():
        return renames, episode_target_stems

    # First pass: video files - this also fills episode_target_stems,
    # which the second pass (and plan_episode_sub_folder_moves()) needs.
    for entry in sorted(season_dir.iterdir()):
        if entry.is_dir():
            continue

        suffix = entry.suffix
        stem = entry.stem

        if stem.lower() in JELLYFIN_FIXED_VIDEO_NAMES:
            continue
        if stem.lower() in JELLYFIN_FIXED_IMAGE_NAMES and suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        if suffix.lower() not in VIDEO_EXTENSIONS:
            continue  # subtitles and other sidecar files - handled in the second pass below

        if is_multi_episode_filename(stem):
            print(f"    [INFO] '{entry.name}' looks like a multi-episode file - "
                  "skipped (not supported yet).")
            continue

        episode_number = extract_episode_number(stem, season_number)
        if episode_number is None:
            print(f"    [WARN] Could not determine the episode number for '{entry.name}' - skipped.")
            continue

        episode_title = episode_titles.get(episode_number)
        base_stem = build_episode_filename(show_title, season_number, episode_number, episode_title, "")
        new_name = f"{base_stem}{suffix}"

        counter = 2
        while new_name.lower() in used_names:
            new_name = f"{base_stem} ({counter}){suffix}"
            counter += 1
        used_names.add(new_name.lower())
        episode_target_stems[episode_number] = Path(new_name).stem

        renames.append((entry, season_dir / new_name))

    # Second pass: subtitle files sitting directly in the season folder
    # (not inside a 'sub'/'subs' subfolder), matched to an episode by
    # the episode number embedded in their own filename.
    for entry in sorted(season_dir.iterdir()):
        if entry.is_dir():
            continue
        suffix = entry.suffix
        if suffix.lower() not in SUBTITLE_EXTENSIONS:
            continue

        episode_number = extract_episode_number(entry.stem, season_number)
        if episode_number is None or episode_number not in episode_target_stems:
            print(f"    [WARN] Could not match subtitle '{entry.name}' to an episode - left untouched.")
            continue

        lang_flags = parse_subtitle_suffix(entry.stem)
        base_stem = episode_target_stems[episode_number]
        new_name = f"{base_stem}{lang_flags}{suffix}"

        counter = 2
        while new_name.lower() in used_names:
            new_name = f"{base_stem}{lang_flags}.{counter}{suffix}"
            counter += 1
        used_names.add(new_name.lower())

        renames.append((entry, season_dir / new_name))

    return renames, episode_target_stems


def plan_episode_sub_folder_moves(
    season_dir: Path,
    episode_target_stems: dict[int, str],
    season_number: int,
    reserved_names: Optional[set[str]] = None,
) -> list[tuple[Path, Path, Path]]:
    """
    Looks for 'sub'/'subs'/etc. subfolders directly inside a season
    folder (see SUBTITLE_DIR_NAMES) and plans moving their subtitle
    files into the season folder - each file is first matched to a
    specific episode via extract_episode_number() on its own filename,
    then renamed using that episode's already-planned target stem (from
    plan_episode_renames()) plus a language/flag suffix, mirroring
    plan_sub_folder_moves() in movie_renamer.py. Subtitles that can't be
    matched to a known episode are left untouched, with a warning -
    safety first, same as everywhere else in this project.

    Returns: a list of (source file, target file, source subfolder).
    """
    moves: list[tuple[Path, Path, Path]] = []
    if not season_dir.is_dir():
        return moves

    used_names: set[str] = {p.name.lower() for p in season_dir.iterdir() if p.is_file()}
    if reserved_names:
        used_names |= {n.lower() for n in reserved_names}

    for sub_dir in sorted(season_dir.iterdir()):
        if not sub_dir.is_dir() or sub_dir.name.lower() not in SUBTITLE_DIR_NAMES:
            continue

        for entry in sorted(sub_dir.rglob("*")):
            if not entry.is_file():
                continue
            suffix = entry.suffix
            if suffix.lower() not in SUBTITLE_EXTENSIONS:
                continue

            episode_number = extract_episode_number(entry.stem, season_number)
            if episode_number is None or episode_number not in episode_target_stems:
                rel = entry.relative_to(season_dir)
                print(f"    [WARN] Could not match subtitle '{rel}' to an episode - left untouched.")
                continue

            lang_flags = parse_subtitle_suffix(entry.stem)
            base_stem = episode_target_stems[episode_number]
            new_name = f"{base_stem}{lang_flags}{suffix}"

            counter = 2
            while new_name.lower() in used_names:
                new_name = f"{base_stem}{lang_flags}.{counter}{suffix}"
                counter += 1
            used_names.add(new_name.lower())

            moves.append((entry, season_dir / new_name, sub_dir))

    return moves


# ---------------------------------------------------------------------------
# Processing a single show directory
# ---------------------------------------------------------------------------

def process_series_directory(
    show_dir: Path,
    apply: bool,
    auto_yes: bool,
    sleep_seconds: float,
    kodi_cleanup: bool,
    release_junk_cleanup: bool,
    german_title: bool,
    token: Optional[str],
    language: str = DEFAULT_LANGUAGE,
    selection_timeout: float = DEFAULT_SELECTION_TIMEOUT,
    episode_titles: bool = True,
    script: Optional[ShellScriptWriter] = None,
    undo: Optional[UndoLog] = None,
) -> tuple[str, str, str]:
    """
    Processes a single show folder: cleanup, show-folder renaming,
    season-folder normalization, and episode renaming (with titles from
    TheTVDB, unless 'episode_titles' is False). Mirrors
    process_directory() in movie_renamer.py step-for-step, with the
    same return contract.

    Returns: (status, new_name, tvdb_id) with status one of:
        'done'    - successfully renamed (or renameable, in dry-run)
        'skipped' - no match / skipped by the user, or no TVDB key
        'error'   - error (e.g. target folder already exists)
    """
    old_name = show_dir.name

    print(f"\n== Processing: '{old_name}' ==")

    if script is not None and script.enabled:
        script.blank()
        script.comment("=" * 60)
        script.comment(f"Series: {old_name}")
        script.comment("=" * 60)

    if kodi_cleanup:
        remove_kodi_leftover_dirs(show_dir, apply=apply, script=script, undo=undo)

    if release_junk_cleanup:
        remove_release_junk(show_dir, apply=apply, script=script, undo=undo)

    chosen = parse_series_canonical_dirname(old_name)
    if chosen is not None:
        print(f"  Folder name already matches the target scheme ([tvdbid-{chosen.tvdb_id}]) - skipping search.")
    else:
        if not token:
            print("  [ERROR] No TheTVDB session (missing/invalid --tvdb-key). Skipped.")
            return ("skipped", "", "")

        query, year = clean_query(old_name)
        print(f"  Search query: '{query}'" + (f" (year: {year})" if year else ""))

        candidates = tvdb_search_series(query, token, year)
        if year:
            candidates.sort(key=lambda c: 0 if c.year == year else 1)

        chosen = choose_series_candidate(
            old_name, candidates, auto_yes, token, selection_timeout=selection_timeout
        )
        time.sleep(sleep_seconds)

        if chosen is None:
            print(f"  -> skipped: {old_name}")
            if script is not None and script.enabled:
                script.comment("No match / skipped - no action taken.")
            return ("skipped", "", "")

        if german_title:
            tvdb_lang = resolve_tvdb_language(language)
            de_title = tvdb_get_translation(chosen.tvdb_id, token, tvdb_lang)
            time.sleep(sleep_seconds)
            if de_title:
                if de_title != chosen.title:
                    print(f"  Translated title found: '{de_title}' (original: '{chosen.title}')")
                chosen.title = de_title
            else:
                print(f"  No translation found, using the original title: '{chosen.title}'")

    new_dirname = sanitize_filename(build_series_canonical_name(chosen))
    new_dir_path = show_dir.parent / new_dirname
    episode_show_title = sanitize_filename(chosen.title)

    season_folders = find_season_folders(show_dir)
    season_renames = [
        (src, show_dir / build_season_dirname(num))
        for src, num in season_folders
        if src.name != build_season_dirname(num)
    ]

    # Episode titles: one call covers every season, so it's fetched once
    # here regardless of how many season folders there are. Works for
    # canonical-shortcut shows too (chosen.tvdb_id is already known from
    # the folder name itself - no extra lookup needed, unlike movies'
    # imdb/tmdb cross-referencing).
    episode_titles_by_season: dict[int, dict[int, str]] = {}
    if episode_titles and token:
        episode_titles_by_season = tvdb_series_episodes(
            chosen.tvdb_id, token, resolve_tvdb_language(language)
        )
        time.sleep(sleep_seconds)
    elif episode_titles and not token:
        print("  [INFO] No TheTVDB session - episodes will be renamed without titles.")

    # Plan episode (+ same-folder subtitle) renames per season folder,
    # then subtitles from a 'sub'/'subs' subfolder, if any - all while
    # the season folder still has its old name/path (it isn't renamed
    # until later).
    episode_renames_by_season: list[tuple[Path, int, list[tuple[Path, Path]]]] = []
    sub_moves_by_season: list[tuple[Path, list[tuple[Path, Path, Path]]]] = []
    for season_dir, season_number in season_folders:
        renames, episode_target_stems = plan_episode_renames(
            season_dir, episode_show_title, season_number,
            episode_titles_by_season.get(season_number, {}),
        )
        reserved = {new_f.name for _old_f, new_f in renames}
        sub_moves = plan_episode_sub_folder_moves(
            season_dir, episode_target_stems, season_number, reserved_names=reserved
        )
        if renames:
            episode_renames_by_season.append((season_dir, season_number, renames))
        if sub_moves:
            sub_moves_by_season.append((season_dir, sub_moves))

    # ---- Print preview ----
    print("\n  --- Preview ---")
    print(f"  Folder : '{old_name}'")
    print(f"        -> '{new_dirname}'")

    if season_renames:
        print("  Normalize season folders:")
        for src, dst in season_renames:
            print(f"    '{src.name}'  ->  '{dst.name}'")

    any_episode_changes = False
    for season_dir, season_number, renames in episode_renames_by_season:
        changed = [(o, n) for o, n in renames if o.name != n.name]
        if not changed:
            continue
        any_episode_changes = True
        print(f"  Rename episodes in '{season_dir.name}':")
        for old_f, new_f in changed:
            print(f"    '{old_f.name}'  ->  '{new_f.name}'")

    for season_dir, sub_moves in sub_moves_by_season:
        print(f"  Move subtitles out of subfolder in '{season_dir.name}':")
        for src, dst, sub_dir in sub_moves:
            rel_src = src.relative_to(season_dir)
            print(f"    '{rel_src}'  ->  '{dst.name}'")

    if not season_renames and not any_episode_changes and not sub_moves_by_season:
        print("  (no season folder or episode changes needed)")
    print("  ----------------")

    if script is not None and script.enabled:
        script.comment(f"Target: {new_dirname}")
        for season_dir, sub_moves in sub_moves_by_season:
            for src, dst, sub_dir in sub_moves:
                script.mv(src, dst)
            for sub_dir in sorted({s for _, _, s in sub_moves}):
                script.rmdir_if_empty(sub_dir)
        for season_dir, season_number, renames in episode_renames_by_season:
            for old_f, new_f in renames:
                if old_f.name != new_f.name:
                    script.mv(old_f, new_f)
        for src, dst in season_renames:
            script.mv(src, dst)
        if new_dirname != old_name:
            script.mv(show_dir, new_dir_path)

    if not apply:
        print("  [DRY-RUN] No changes made.")
        return ("done", new_dirname, chosen.tvdb_id)

    if new_dir_path.exists() and new_dir_path != show_dir:
        print(f"  [ERROR] Target folder already exists: '{new_dir_path}'. Skipped.")
        return ("error", new_dirname, chosen.tvdb_id)

    if undo is not None and undo.enabled:
        undo.note_item(old_name, new_dirname)

    # a) move subtitles out of 'sub'/'subs' folders first
    for season_dir, sub_moves in sub_moves_by_season:
        for src, dst, _sub_dir in sub_moves:
            try:
                src.rename(dst)
                print(f"  -> moved: '{src.name}'  =>  '{dst.name}'")
                if undo is not None:
                    undo.record_move(src, dst)
            except OSError as exc:
                print(f"  [ERROR] Could not move '{src.name}': {exc}")

        # then remove the now-empty sub folder(s)
        for sub_dir in sorted({s for _, _, s in sub_moves}):
            try:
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

    # b) rename episode files (each season folder still has its old path)
    for season_dir, season_number, renames in episode_renames_by_season:
        for old_f, new_f in renames:
            if old_f.name == new_f.name:
                continue
            try:
                old_f.rename(new_f)
                if undo is not None:
                    undo.record_move(old_f, new_f)
            except OSError as exc:
                print(f"  [ERROR] Could not rename '{old_f.name}': {exc}")

    # c) then rename season folders
    for src, dst in season_renames:
        try:
            src.rename(dst)
            print(f"  -> season folder renamed: '{src.name}'  =>  '{dst.name}'")
            if undo is not None:
                undo.record_move(src, dst)
        except OSError as exc:
            print(f"  [ERROR] Could not rename '{src.name}': {exc}")

    # d) finally rename the show folder itself
    if new_dirname != old_name:
        try:
            show_dir.rename(new_dir_path)
            print(f"  -> renamed: '{old_name}'  =>  '{new_dirname}'")
            if undo is not None:
                undo.record_move(show_dir, new_dir_path)
        except OSError as exc:
            print(f"  [ERROR] Could not rename folder: {exc}")
            return ("error", new_dirname, chosen.tvdb_id)
    else:
        print("  -> folder name was already correct.")

    return ("done", new_dirname, chosen.tvdb_id)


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
        prog="series_renamer.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Renames TV series folders according to the Jellyfin naming scheme.\n"
            "Series data is looked up via TheTVDB.\n"
            "\n"
            "Result:\n"
            "    Series Name (Year) [tvdbid-XXXXXX]/\n"
            "        Season 01/\n"
            "        Season 02/\n"
            "\n"
            "Renames the show's root folder, normalizes season folder names\n"
            "('Staffel N'/'SN'/etc. -> 'Season NN', Jellyfin's required English form),\n"
            "and renames episode files with titles fetched from TheTVDB.\n"
            "\n"
            "For movies, see the sibling script movie_renamer.py.\n"
            "\n"
            "Without --apply nothing happens: only a preview of what would happen is shown."
        ),
        epilog=(
            "EXAMPLES\n"
            "  series_renamer.py -d /mnt/nas/series\n"
            "        Preview of the next 10 folders, without changing anything.\n"
            "\n"
            "  series_renamer.py -d /mnt/nas/series --apply\n"
            "        Actually rename the next 10 folders (with an undo log).\n"
            "\n"
            "  series_renamer.py -d /mnt/nas/series --status\n"
            "        Just show how many folders are done vs. still open.\n"
            "\n"
            "API KEY (required, free)\n"
            "  TheTVDB: https://thetvdb.com/api-information\n"
            "\n"
            "  echo 'YOUR_TVDB_KEY' > .config/tvdb_api_key\n"
            "  chmod 600 .config/tvdb_api_key\n"
            "\n"
            "GLOBAL CONFIGURATION\n"
            "  Default values can be set permanently in .config/config.json (shared\n"
            "  with movie_renamer.py): 'language', 'batch_size', 'selection_timeout',\n"
            "  'delete_kodi_leftovers', 'delete_release_junk'.\n"
            "  The file is created automatically with default values on first run.\n"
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
        help="Directory containing the show folders (default: current directory).",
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
            f"auto-generated under {STATE_DIR / 'series'}/ - see -d/--directory)."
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
            "Delete scene/P2P-release junk directly inside a show folder: "
            "'proof'/'sample'/'screens'/'screenshots' folders and any '.nfo' files. "
            f"Default: {'yes' if default_delete_release_junk else 'no'}, from "
            "config.json ('delete_release_junk': true/yes) or the built-in "
            "default (off, for safety). Deleted files/folders cannot be restored. "
            "Use --no-delete-release-junk to explicitly disable it."
        ),
    )
    grp_rename.add_argument(
        "--no-german-title", action="store_true",
        help="Use the original title instead of preferring the translated title.",
    )
    grp_rename.add_argument(
        "--no-episode-titles", action="store_true",
        help=(
            "Rename episodes as 'Series SxxEyy.ext' only, without fetching titles "
            "from TheTVDB (skips the episode-list API call entirely)."
        ),
    )
    grp_rename.add_argument(
        "--sleep", type=float, default=0.5, metavar="SEC",
        help="Pause between API requests in seconds (default: 0.5).",
    )
    grp_rename.add_argument(
        "--language", type=str, default=default_language, metavar="LANGCODE",
        help=(
            f"Language code for TheTVDB queries, e.g. 'de-DE' or 'en-US' "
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

    # ---------------- API key ----------------
    grp_api = parser.add_argument_group(
        "API key",
        "If not specified, this is searched automatically: .config/tvdb_api_key "
        "in the project directory, tvdb_api_key.txt next to the script, the "
        "TVDB_API_KEY environment variable, and ~/.tvdb_api_key.",
    )
    grp_api.add_argument(
        "--tvdb-key", type=str, default=None, metavar="KEY",
        help="Provide the TheTVDB API key directly.",
    )
    grp_api.add_argument(
        "--tvdb-key-file", type=Path, default=None, metavar="FILE",
        help="File the TheTVDB key is read from.",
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
        state_file = state_file_for_directory(base_dir, namespace="series")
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

    # Every run checks ALL folders (offline) against the target scheme;
    # only non-conforming ones are processed (see is_series_conforming).
    conforming = 0

    def is_pending(d: Path) -> bool:
        nonlocal conforming
        if args.ignore_state:
            return True
        if is_series_conforming(d, args.delete_kodi_leftovers, args.delete_release_junk):
            conforming += 1
            return False
        if args.skip_failed and state.is_skipped(d.name):
            return False
        return True

    pending = [d for d in subdirs if is_pending(d)]
    done_count, skipped_count = state.stats()

    print(f"Directory        : {base_dir}")
    print(f"Language (TVDB)  : {args.language}")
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

    batch = pending if args.limit <= 0 else pending[: args.limit]

    tvdb_key = load_api_key(
        args.tvdb_key, "TVDB_API_KEY", TVDB_KEY_FILES, args.tvdb_key_file, label="TheTVDB"
    )
    token: Optional[str] = None
    if not tvdb_key:
        print("  [INFO] No TheTVDB key found - series matching will be skipped for "
              "any folder not already in the target format.")
    else:
        token = tvdb_login(tvdb_key)
        if not token:
            print("  [WARN] Could not log in to TheTVDB - series matching will be "
                  "skipped for any folder not already in the target format.")

    run_number = state.next_run_number()
    started_stamp = time.strftime("%Y-%m-%d_%H-%M-%S")

    undo_path: Optional[Path] = None
    if args.apply and not args.no_undo_log:
        undo_path = args.undo_dir / f"undo_run-{run_number:04d}_{started_stamp}.sh"
    undo = UndoLog(undo_path, run_number, generated_by="series_renamer.py", item_label="Series")

    script = ShellScriptWriter(args.script_out, generated_by="series_renamer.py")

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
        print("!! uncertain matches (e.g. shows with the same name, remakes, reboots).")
        print("!! This can lead to WRONG matches! Be sure to check the result")
        print("!! afterwards, or use a dry run (without --apply) beforehand to review it.")
        print("!!")
        print(f"!! The batch size still applies: {len(batch)} of {len(pending)} open folders.")
        print("!" * 70)

    processed = 0
    results = {"done": 0, "skipped": 0, "error": 0}

    try:
        for show_dir in batch:
            old_name = show_dir.name
            status, new_name, tvdb_id = process_series_directory(
                show_dir,
                apply=args.apply,
                auto_yes=auto_yes,
                sleep_seconds=args.sleep,
                kodi_cleanup=args.delete_kodi_leftovers,
                release_junk_cleanup=args.delete_release_junk,
                german_title=not args.no_german_title,
                token=token,
                language=args.language,
                selection_timeout=args.selection_timeout,
                episode_titles=not args.no_episode_titles,
                script=script,
                undo=undo,
            )
            processed += 1
            results[status] = results.get(status, 0) + 1

            if args.apply:
                if status == "done":
                    state.mark_done(old_name, new_name, run_number, tvdb_id)
                elif status == "skipped":
                    state.mark_skipped(old_name, "no match / skipped", run_number)
                state.save()

    except KeyboardInterrupt:
        print("\n\nAborted by user.")
    finally:
        if args.apply:
            state.save()
        script.write()
        written = undo.write()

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
