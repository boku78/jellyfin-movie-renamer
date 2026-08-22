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

Project structure (fully self-contained, nothing in the home directory):

    movie_rename/
        movie_renamer.py    this script
        README.md           detailed documentation
        .config/            API keys, configuration (config.json), and progress (state.json)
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
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests

__version__ = "1.7.0"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".mpg", ".mpeg",
    ".ts", ".m2ts", ".vob", ".webm", ".flv",
}

# Subtitle file extensions (for processing the 'sub' subfolder)
SUBTITLE_EXTENSIONS = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt", ".sup", ".smi"}

# Subfolders whose contents should be moved into the main folder.
# Names are compared case-insensitively.
SUBTITLE_DIR_NAMES = {"sub", "subs", "subtitle", "subtitles", "untertitel"}

# Language detection based on the subtitle filename -> ISO-639-1 code,
# which Jellyfin understands as a suffix (e.g. 'Movie (2019).de.srt').
SUBTITLE_LANGUAGE_HINTS = {
    "de": "de", "ger": "de", "deu": "de", "german": "de", "deutsch": "de",
    "en": "en", "eng": "en", "english": "en", "englisch": "en",
    "fr": "fr", "fre": "fr", "fra": "fr", "french": "fr", "franz": "fr",
    "es": "es", "spa": "es", "spanish": "es", "spanisch": "es",
    "it": "it", "ita": "it", "italian": "it", "italienisch": "it",
    "nl": "nl", "dut": "nl", "nld": "nl", "dutch": "nl",
    "pt": "pt", "por": "pt", "portuguese": "pt",
    "ru": "ru", "rus": "ru", "russian": "ru",
    "ja": "ja", "jpn": "ja", "japanese": "ja",
    "tr": "tr", "tur": "tr", "turkish": "tr",
    "pl": "pl", "pol": "pl", "polish": "pl",
}

# Additional Jellyfin flags picked up from subtitle filenames
SUBTITLE_FLAG_HINTS = {
    "forced": "forced", "foreign": "forced",
    "sdh": "sdh", "cc": "cc", "hi": "sdh",
    "default": "default",
}

# ---------------------------------------------------------------------------
# Directory structure
# ---------------------------------------------------------------------------
# All of the script's data lives in the project directory next to
# movie_renamer.py:
#
#     movie_rename/
#     |-- movie_renamer.py
#     |-- README.md
#     |-- .config/          API keys, configuration, and progress
#     |   |-- omdb_api_key
#     |   |-- tmdb_api_key
#     |   |-- config.json   global settings (language, batch size, ...)
#     |   \-- state.json
#     \-- undo/             undo logs, one bash script per run
#
# This keeps the project self-contained and lets it be moved or backed up
# without leaving configuration behind in the home directory.

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = SCRIPT_DIR / ".config"
UNDO_DIR = SCRIPT_DIR / "undo"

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

# State files: remember which folders have already been processed, so a
# repeated run continues where it last left off. Each base directory
# gets its own file under STATE_DIR (see state_file_for_directory()), so
# progress from different libraries never mixes in a single shared file.
STATE_DIR = CONFIG_DIR / "state"

# Location of the old (pre-1.6.0) single shared state file, kept only so
# existing progress can be migrated into the new per-directory files -
# see migrate_legacy_state().
LEGACY_STATE_FILE = CONFIG_DIR / "state.json"

# Directory where the undo logs (bash scripts) are stored.
DEFAULT_UNDO_DIR = UNDO_DIR

# Global configuration file (see load_config()).
DEFAULT_CONFIG_FILE = CONFIG_DIR / "config.json"

# Number of folders processed per run at most.
DEFAULT_BATCH_SIZE = 10

# Language code for TMDB queries (returns the title directly in this
# language on a match, see tmdb_search()/tmdb_lookup_by_imdb_id()).
DEFAULT_LANGUAGE = "de-DE"

# Time in seconds to wait for input during match selection before
# automatically using option 1 (best match).
# 0 (or less) disables the timer and waits indefinitely.
DEFAULT_SELECTION_TIMEOUT = 8.0

# Whether old Kodi/XBMC leftover folders (extrathumbs, extrafanart, ...)
# may be deleted. Deliberately OFF by default (safe default) - deleted
# folders cannot be restored, not even via the undo log. Must be
# explicitly set to true/yes in config.json (or enabled via CLI flag)
# for deletion to actually happen.
DEFAULT_DELETE_KODI_LEFTOVERS = False

# Whether scene-release junk (proof/sample/screens folders, .nfo files)
# may be deleted. Same reasoning as DEFAULT_DELETE_KODI_LEFTOVERS:
# deliberately OFF by default, since deleted files/folders cannot be
# restored - not even via the undo log.
DEFAULT_DELETE_RELEASE_JUNK = False

# Values from DEFAULT_CONFIG go 1:1 into a newly created config.json and
# serve as a fallback for missing/invalid entries in it.
DEFAULT_CONFIG: dict = {
    "language": DEFAULT_LANGUAGE,
    "batch_size": DEFAULT_BATCH_SIZE,
    "selection_timeout": DEFAULT_SELECTION_TIMEOUT,
    "delete_kodi_leftovers": DEFAULT_DELETE_KODI_LEFTOVERS,
    "delete_release_junk": DEFAULT_DELETE_RELEASE_JUNK,
}

# Files with these exact names (without extension) are recognized by
# Jellyfin via a fixed name and should NOT be renamed.
# Important: the image/metadata names only apply to non-video files - a
# file 'movie.avi' is a movie and should indeed be renamed, while
# 'movie.jpg' is the poster and must stay.
JELLYFIN_FIXED_IMAGE_NAMES = {
    "poster", "folder", "cover", "default", "movie",
    "backdrop", "fanart", "background", "art", "banner", "logo",
    "clearlogo", "landscape", "thumb", "theme", "disc", "cdart",
    "discart", "clearart",
}

# These names are also valid as videos (extras) and are always left untouched.
JELLYFIN_FIXED_VIDEO_NAMES = {"trailer", "sample"}

# Forbidden characters per Jellyfin docs
FORBIDDEN_CHARS = r'<>:"/\|?*'

# Old subfolders typically created by Kodi/XBMC scrapers (e.g. the
# "Local Information" / TMDb scraper) that are redundant or disruptive
# for Jellyfin. Names are compared case-insensitively.
KODI_LEFTOVER_DIR_NAMES = {
    "extrathumbs",
    "extrafanart",
    "extraart",
    ".actors",
    "actors",
    ".thumbs",
    "metadata",
    ".metadata",
    "@eadir",       # Synology NAS thumbnail cache
}

# Common scene/P2P-release junk directly inside a movie folder: 'proof'
# and 'screens'/'screenshots' hold screenshot collections proving
# release quality, 'sample' holds a small preview clip - none of it is
# needed by Jellyfin. Names are compared case-insensitively. '.nfo'
# files (release info text) are handled separately, by extension, in
# remove_release_junk().
RELEASE_JUNK_DIR_NAMES = {"proof", "sample", "screens", "screenshots"}

# Scene/release tags removed while cleaning up the folder name
NOISE_PATTERN = re.compile(
    r"""(?ix)
    \b(
        720p|1080p|2160p|4k|uhd|hdr|
        bluray|blu-ray|brrip|bdrip|webrip|web-dl|webdl|hdtv|dvdrip|dvdscr|
        x264|x265|h264|h265|hevc|avc|xvid|divx|
        aac|ac3|dts|dd5\.1|5\.1|7\.1|
        german|deutsch|english|multi|dl|subbed|dubbed|
        repack|proper|extended|uncut|remastered|
        yify|rarbg|evo|amiable
    )\b
    """
)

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
# Load API keys from file / environment variable
# ---------------------------------------------------------------------------

def load_api_key(
    cli_value: Optional[str],
    env_var: str,
    key_files: list[Path],
    explicit_file: Optional[Path] = None,
    label: str = "API",
) -> Optional[str]:
    """
    Determines an API key in the following order:
      1) passed directly on the command line (--omdb-key / --tmdb-key)
      2) from an explicitly specified file (--omdb-key-file / --tmdb-key-file)
      3) from the environment variable (OMDB_API_KEY / TMDB_API_KEY)
      4) from one of the default files (see OMDB_KEY_FILES / TMDB_KEY_FILES)

    The first non-empty line that isn't a comment ('#') is used from the
    files. Lines of the form 'KEY=value' are also supported, so e.g. a
    shared .env file can be used.
    """
    if cli_value:
        return cli_value.strip()

    candidate_files = list(key_files)
    if explicit_file is not None:
        # An explicitly specified file takes precedence over the default paths.
        candidate_files = [explicit_file] + candidate_files

    env_value = os.environ.get(env_var)
    if env_value and env_value.strip():
        print(f"  [INFO] {label} key loaded from environment variable {env_var}.")
        return env_value.strip()

    for path in candidate_files:
        try:
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                # Optionally support 'OMDB_API_KEY=abc123'
                if "=" in line:
                    name, _, value = line.partition("=")
                    if name.strip().upper() in (env_var, "API_KEY", "KEY"):
                        line = value.strip()
                    elif name.strip().upper().endswith("_API_KEY"):
                        continue  # a different key in the same file -> skip
                line = line.strip().strip('"').strip("'")
                if line:
                    print(f"  [INFO] {label} key loaded from: {path}")
                    return line
        except OSError as exc:
            print(f"  [WARN] Could not read key file '{path}': {exc}")

    if explicit_file is not None and not explicit_file.is_file():
        print(f"  [WARN] Specified key file does not exist: {explicit_file}")

    return None


# ---------------------------------------------------------------------------
# Global configuration (language, batch size, ...)
# ---------------------------------------------------------------------------

def config_bool(value, default: bool = False) -> bool:
    """
    Tolerantly interprets a config.json value as a bool: True as well as
    the strings 'true'/'yes' (case-insensitive) count as enabled, False
    as well as 'false'/'no' as disabled. Anything else (missing value,
    unknown string, ...) returns 'default'.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "yes"):
            return True
        if normalized in ("false", "no"):
            return False
    return default


def load_config(path: Path) -> dict:
    """
    Loads the global configuration from 'path' (JSON) and fills in
    missing entries with the defaults from DEFAULT_CONFIG.

    If the file doesn't exist yet, it is created with the default
    values so it can easily be found and adjusted by hand (e.g.
    'language', 'batch_size', or 'selection_timeout'). If a script
    update introduces new keys that are missing from an already
    existing file, they are automatically added (existing values are
    left untouched) - so config.json always stays complete without
    having to be maintained by hand.

    Command-line arguments still take precedence over the configuration
    file.
    """
    config = dict(DEFAULT_CONFIG)

    if not path.is_file():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            print(f"  [INFO] New configuration file created: {path}")
        except OSError as exc:
            print(f"  [WARN] Could not create configuration file '{path}': {exc}")
        return config

    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  [WARN] Configuration file '{path}' unreadable ({exc}). Using defaults.")
        return config

    if not isinstance(loaded, dict):
        return config

    config.update(loaded)

    missing_keys = [key for key in DEFAULT_CONFIG if key not in loaded]
    if missing_keys:
        try:
            path.write_text(
                json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            print(f"  [INFO] Configuration file updated with new defaults: {', '.join(missing_keys)}")
        except OSError as exc:
            print(f"  [WARN] Could not update configuration file '{path}': {exc}")

    return config


# ---------------------------------------------------------------------------
# State store: remember already-processed folders
# ---------------------------------------------------------------------------

def state_file_for_directory(directory: Path) -> Path:
    """
    Computes the default state file for a given movie directory. Each
    directory gets its own file under STATE_DIR, named after its last
    path segment plus a short hash of its full resolved path - the hash
    keeps the name unique (and filesystem-safe) even for two different
    directories that happen to share the same final segment, e.g.
    '/mnt/nas1/movies' and '/mnt/nas2/movies'.
    """
    resolved = directory.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", resolved.name).strip("_") or "root"
    return STATE_DIR / f"{safe_name}-{digest}.json"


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


class StateStore:
    """
    Remembers which movie folders in ONE base directory have already been
    processed, and counts the runs for that directory. This lets the
    script be worked through in multiple passes (e.g. 10 folders at a
    time), continuing exactly where it left off on the next call.

    Each base directory gets its own state file (see
    state_file_for_directory()), so progress from different libraries
    never mixes in a single shared file. Stored as JSON:
        {
          "directory": "/mnt/nas/movies",
          "run_counter": 3,
          "done":    {"Old folder name": {...}},
          "skipped": {"Other folder":    {...}}
        }

    'done' = successfully renamed, won't be touched again.
    'skipped' = no match / skipped; retried by default on every run
    (permanently skip with --skip-failed).
    """

    def __init__(self, path: Path, library: Path) -> None:
        self.path = path
        self.library = str(library.resolve())
        self.data: dict = {
            "directory": self.library, "run_counter": 0, "done": {}, "skipped": {},
        }
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
                self.data.setdefault("done", {})
                self.data.setdefault("skipped", {})
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[WARN] State file '{self.path}' unreadable ({exc}).")
            print("       Continuing with an empty state.")

    def next_run_number(self) -> int:
        """Increments the run counter and returns the new number."""
        self.data["run_counter"] = int(self.data.get("run_counter", 0)) + 1
        return self.data["run_counter"]

    def is_done(self, dirname: str) -> bool:
        return dirname in self.data.get("done", {})

    def is_skipped(self, dirname: str) -> bool:
        return dirname in self.data.get("skipped", {})

    def mark_done(self, old_name: str, new_name: str, run: int, imdb_id: str = "") -> None:
        entry = {
            "new_name": new_name,
            "imdb_id": imdb_id,
            "run": run,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        done = self.data.setdefault("done", {})
        done[old_name] = entry
        # IMPORTANT: also record it under the NEW name. After renaming,
        # the folder shows up under the new name on the next run and
        # would otherwise be processed again.
        if new_name and new_name != old_name:
            done[new_name] = dict(entry, renamed_from=old_name)
        # Clean up if the folder was previously marked as skipped.
        self.data.get("skipped", {}).pop(old_name, None)
        self.data.get("skipped", {}).pop(new_name, None)

    def mark_skipped(self, old_name: str, reason: str, run: int) -> None:
        self.data.setdefault("skipped", {})[old_name] = {
            "reason": reason,
            "run": run,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def stats(self) -> tuple[int, int]:
        # Don't double-count alias entries (under the new folder name).
        done = self.data.get("done", {})
        unique_done = sum(1 for v in done.values() if "renamed_from" not in v)
        return unique_done, len(self.data.get("skipped", {}))

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError as exc:
            print(f"[ERROR] Could not write state file: {exc}")

    def reset_library(self) -> None:
        """Forgets the progress for the current base directory."""
        self.data["done"] = {}
        self.data["skipped"] = {}


# ---------------------------------------------------------------------------
# Undo log: bash script that reverts ALL changes
# ---------------------------------------------------------------------------

class UndoLog:
    """
    Logs every change actually performed and writes a bash script from
    it that can undo the entire run.

    The undo commands are emitted in REVERSE order: since renaming
    touches the files first and then the folder, undoing it must rename
    the folder back first and then the files - otherwise the file paths
    would point nowhere.

    Deleted Kodi leftover folders CANNOT be restored; the script notes
    them as a comment so it stays traceable what was removed.
    """

    def __init__(self, path: Optional[Path], run_number: int) -> None:
        self.path = path
        self.run_number = run_number
        self.started = time.strftime("%Y-%m-%d %H:%M:%S")
        self.entries: list[str] = []       # undo commands (get reversed)
        self.notes: list[str] = []         # non-reversible actions
        self.movie_count = 0

    @property
    def enabled(self) -> bool:
        return self.path is not None

    @staticmethod
    def q(value: Path | str) -> str:
        return shlex.quote(str(value))

    def note_movie(self, old_name: str, new_name: str) -> None:
        if self.enabled:
            self.movie_count += 1
            self.entries.append(f"# --- {old_name}  =>  {new_name} ---")

    def record_move(self, src: Path, dst: Path) -> None:
        """Records a move/rename so it can be undone."""
        if self.enabled:
            self.entries.append(f"mv -n -- {self.q(dst)} {self.q(src)}")

    def record_rmdir(self, path: Path) -> None:
        """A removed (empty) folder can simply be recreated."""
        if self.enabled:
            self.entries.append(f"mkdir -p -- {self.q(path)}")

    def record_deleted_path(self, path: Path) -> None:
        """Deleted files/folders with content cannot be restored."""
        if self.enabled:
            self.notes.append(str(path))

    def write(self) -> Optional[Path]:
        if not self.enabled or self.path is None:
            return None
        if not self.entries and not self.notes:
            return None

        header = [
            "#!/usr/bin/env bash",
            "#",
            "# UNDO LOG - generated by movie_renamer.py",
            "#",
            f"# Run number  : {self.run_number}",
            f"# Started     : {self.started}",
            f"# Finished    : {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"# Movies      : {self.movie_count}",
            "#",
            "# This script undoes ALL changes from the run named above.",
            "# Run it with:",
            f"#     bash {self.path.name}",
            "#",
            "# Note: the commands are in reverse order relative to the run,",
            "# so folders are renamed back before their files.",
            "#",
        ]

        if self.notes:
            header.append("# WARNING - the following folders were DELETED and cannot")
            header.append("# be restored:")
            for n in self.notes:
                header.append(f"#   {n}")
            header.append("#")

        header.extend(["", "set -euo pipefail", ""])

        # Undo runs backwards through the recorded actions.
        body = list(reversed(self.entries))

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("\n".join(header + body) + "\n", encoding="utf-8")
            self.path.chmod(0o755)
            return self.path
        except OSError as exc:
            print(f"[ERROR] Could not write undo log: {exc}")
            return None


# ---------------------------------------------------------------------------
# Bash script output (--script-out option)
# ---------------------------------------------------------------------------

class ShellScriptWriter:
    """
    Collects all planned filesystem operations as bash commands and
    writes them to an executable .sh file at the end. This lets the
    changes be reviewed at leisure before running them, and adjusted if
    needed.
    """

    def __init__(self, path: Optional[Path]) -> None:
        self.path = path
        self.lines: list[str] = []
        if self.path is not None:
            self.lines.extend([
                "#!/usr/bin/env bash",
                "#",
                "# Automatically generated by movie_renamer.py",
                f"# Created on: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                "#",
                "# Review before running! Run with: bash this_script.sh",
                "",
                "set -euo pipefail",
                "",
            ])

    @property
    def enabled(self) -> bool:
        return self.path is not None

    @staticmethod
    def q(value: Path | str) -> str:
        """Shell-safe quoting of a path/string."""
        return shlex.quote(str(value))

    def comment(self, text: str) -> None:
        if self.enabled:
            self.lines.append(f"# {text}")

    def blank(self) -> None:
        if self.enabled:
            self.lines.append("")

    def mv(self, src: Path, dst: Path) -> None:
        if self.enabled:
            self.lines.append(f"mv -n -- {self.q(src)} {self.q(dst)}")

    def rm_dir(self, path: Path) -> None:
        if self.enabled:
            self.lines.append(f"rm -rf -- {self.q(path)}")

    def rm_file(self, path: Path) -> None:
        if self.enabled:
            self.lines.append(f"rm -f -- {self.q(path)}")

    def rmdir_if_empty(self, path: Path) -> None:
        if self.enabled:
            self.lines.append(f"rmdir --ignore-fail-on-non-empty -- {self.q(path)}")

    def write(self) -> None:
        if not self.enabled or self.path is None:
            return
        try:
            self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
            self.path.chmod(0o755)
            print(f"\nBash script written: {self.path}")
            print(f"Review and run with:  bash {self.path}")
        except OSError as exc:
            print(f"\n[ERROR] Could not write bash script: {exc}")


# ---------------------------------------------------------------------------
# Helper functions: cleaning up names
# ---------------------------------------------------------------------------

YEAR_PATTERN = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")


def find_release_year(dirname: str) -> tuple[Optional[str], Optional[int]]:
    """
    Determines the release year and the position from which the rest of
    the folder name can be cut off.

    Important: some movies are THEMSELVES named after a year ('1917',
    '1984', '2001: A Space Odyssey'). A number right at the start of the
    folder name is therefore part of the title and must not be treated
    as the release year - otherwise nothing would be left as a search
    term.

    Rules:
      - Numbers at position 0 are treated as part of the title.
      - Of the remaining candidates, the LAST one wins (release names
        typically have the year right after the title, but titles like
        'Blade Runner 2049 (2017)' would otherwise get the wrong year).
      - If there's only one match and it's at the start, no year is
        detected and nothing is cut off.

    Returns: (year, cut position) - both None if no year was detected.
    """
    matches = list(YEAR_PATTERN.finditer(dirname))
    if not matches:
        return None, None

    usable = [mt for mt in matches if mt.start() > 0]
    if not usable:
        # The only year number is at the start -> belongs to the title
        return None, None

    chosen = usable[-1]
    return chosen.group(1), chosen.start()


def extract_year(name: str) -> Optional[str]:
    """Looks for the release year in the name (see find_release_year)."""
    year, _pos = find_release_year(name)
    return year


def clean_query(dirname: str) -> tuple[str, Optional[str]]:
    """
    Turns a typical release folder name into a clean search query and
    also returns the detected year (if any).

    Examples:
        'The.Matrix.1999.German.1080p.BluRay.x264-GROUP'
        -> ('The Matrix', '1999')
        '1917.2019.German.1080p.BluRay'
        -> ('1917', '2019')
        '2001.Odyssee.im.Weltraum.1968.German'
        -> ('2001 Odyssee im Weltraum', '1968')
        '1984'
        -> ('1984', None)
    """
    year, cut_pos = find_release_year(dirname)

    # Cut off everything from the year onward (that's usually where the
    # release-tag clutter begins)
    name = dirname[:cut_pos] if cut_pos is not None else dirname

    # Replace dots/underscores between words with spaces
    name = re.sub(r"[._]+", " ", name)

    # Remove known release/quality tags
    name = NOISE_PATTERN.sub(" ", name)

    # Remove content in square/round brackets (e.g. an existing [imdbid-...])
    name = re.sub(r"[\[\(].*?[\]\)]", " ", name)

    # Collapse repeated whitespace and trim. This also removes orphaned
    # brackets that result from cutting off mid-bracket (e.g.
    # '1917 (2019)' -> '1917 (').
    name = re.sub(r"\s+", " ", name).strip(" -_([{")

    # Safety net: if cleaning leaves nothing, prefer the (only roughly
    # cleaned up) original name as the query rather than guaranteeing no
    # results with an empty search query.
    if not name:
        name = re.sub(r"[._]+", " ", dirname)
        name = re.sub(r"\s+", " ", name).strip(" -_")

    return name, year


def sanitize_filename(name: str) -> str:
    """Removes/replaces characters that cause problems per the Jellyfin docs."""
    for ch in FORBIDDEN_CHARS:
        name = name.replace(ch, "")
    name = unicodedata.normalize("NFC", name)
    return name.strip()


def remove_kodi_leftover_dirs(
    movie_dir: Path,
    apply: bool,
    script: Optional["ShellScriptWriter"] = None,
    undo: Optional["UndoLog"] = None,
) -> list[Path]:
    """
    Removes old Kodi/XBMC leftover folders (see KODI_LEFTOVER_DIR_NAMES)
    directly inside a movie folder. Returns the list of (planned/removed)
    folders. In dry-run mode nothing is deleted, only shown.
    """
    removed: list[Path] = []
    if not movie_dir.is_dir():
        return removed

    for entry in sorted(movie_dir.iterdir()):
        if entry.is_dir() and entry.name.lower() in KODI_LEFTOVER_DIR_NAMES:
            removed.append(entry)
            print(f"    Kodi leftover folder found: '{entry.name}/'"
                  + ("" if apply else "  [DRY-RUN, will not be deleted]"))
            if script is not None and script.enabled:
                script.comment(f"Remove Kodi leftover folder: {entry.name}/")
                script.rm_dir(entry)
            if apply:
                try:
                    shutil.rmtree(entry)
                    print(f"      -> deleted: '{entry.name}/'")
                    if undo is not None:
                        undo.record_deleted_path(entry)
                except OSError as exc:
                    print(f"      [ERROR] Could not delete '{entry.name}/': {exc}")

    return removed


def remove_release_junk(
    movie_dir: Path,
    apply: bool,
    script: Optional["ShellScriptWriter"] = None,
    undo: Optional["UndoLog"] = None,
) -> list[Path]:
    """
    Removes common scene/P2P-release junk directly inside a movie
    folder: 'proof'/'sample'/'screens'/'screenshots' subfolders (see
    RELEASE_JUNK_DIR_NAMES) and any '.nfo' files. Returns the list of
    (planned/removed) paths. In dry-run mode nothing is deleted, only
    shown.
    """
    removed: list[Path] = []
    if not movie_dir.is_dir():
        return removed

    for entry in sorted(movie_dir.iterdir()):
        is_junk_dir = entry.is_dir() and entry.name.lower() in RELEASE_JUNK_DIR_NAMES
        is_nfo_file = entry.is_file() and entry.suffix.lower() == ".nfo"
        if not (is_junk_dir or is_nfo_file):
            continue

        removed.append(entry)
        display_name = f"{entry.name}/" if is_junk_dir else entry.name
        kind = "folder" if is_junk_dir else "file"
        print(f"    Release junk {kind} found: '{display_name}'"
              + ("" if apply else "  [DRY-RUN, will not be deleted]"))
        if script is not None and script.enabled:
            script.comment(f"Remove release junk: {display_name}")
            script.rm_dir(entry) if is_junk_dir else script.rm_file(entry)
        if apply:
            try:
                shutil.rmtree(entry) if is_junk_dir else entry.unlink()
                print(f"      -> deleted: '{display_name}'")
                if undo is not None:
                    undo.record_deleted_path(entry)
            except OSError as exc:
                print(f"      [ERROR] Could not delete '{display_name}': {exc}")

    return removed


def parse_subtitle_suffix(filename_stem: str) -> str:
    """
    Determines the Jellyfin suffixes for language and flags from a
    subtitle filename, e.g.:
        'Movie.German.forced'  -> '.de.forced'
        '2_German'             -> '.de'
        'English SDH'          -> '.en.sdh'
        'something'            -> ''  (nothing detected)

    The order is always '.<language>' followed by the detected flags, so
    Jellyfin assigns the tracks correctly.
    """
    # Split the filename into individual tokens (dot, underscore, hyphen, space)
    tokens = [t for t in re.split(r"[._\-\s]+", filename_stem.lower()) if t]

    language: Optional[str] = None
    flags: list[str] = []

    for token in tokens:
        if language is None and token in SUBTITLE_LANGUAGE_HINTS:
            language = SUBTITLE_LANGUAGE_HINTS[token]
            continue
        flag = SUBTITLE_FLAG_HINTS.get(token)
        if flag and flag not in flags:
            flags.append(flag)

    parts: list[str] = []
    if language:
        parts.append(language)
    parts.extend(flags)

    return ("." + ".".join(parts)) if parts else ""


def plan_sub_folder_moves(
    movie_dir: Path, new_dirname: str, reserved_names: Optional[set[str]] = None
) -> list[tuple[Path, Path, Path]]:
    """
    Looks for subfolders like 'sub'/'subs'/'subtitles' in the movie
    folder and plans to move their content into the movie's main folder
    - the files get the movie's name plus (if detectable) a language and
    flag suffix, as expected by Jellyfin for external subtitles:

        sub/German.srt  ->  Movie (2019) [imdbid-tt123].de.srt
        sub/2_Eng.srt   ->  Movie (2019) [imdbid-tt123].en.srt

    'reserved_names' contains target names already taken by other
    planned renames, so there are no collisions.

    Returns: a list of (source file, target file, source subfolder).
    """
    moves: list[tuple[Path, Path, Path]] = []
    if not movie_dir.is_dir():
        return moves

    base = sanitize_filename(new_dirname)
    used_names: set[str] = {p.name.lower() for p in movie_dir.iterdir() if p.is_file()}
    if reserved_names:
        used_names |= {n.lower() for n in reserved_names}

    for sub_dir in sorted(movie_dir.iterdir()):
        if not sub_dir.is_dir() or sub_dir.name.lower() not in SUBTITLE_DIR_NAMES:
            continue

        # Also consider nested files in the sub folder
        for entry in sorted(sub_dir.rglob("*")):
            if not entry.is_file():
                continue

            suffix = entry.suffix
            lang_flags = ""
            if suffix.lower() in SUBTITLE_EXTENSIONS:
                lang_flags = parse_subtitle_suffix(entry.stem)

            new_name = f"{base}{lang_flags}{suffix}"

            # Avoid name collisions (e.g. multiple subtitles for the same language)
            counter = 2
            while new_name.lower() in used_names:
                new_name = f"{base}{lang_flags}.{counter}{suffix}"
                counter += 1
            used_names.add(new_name.lower())

            moves.append((entry, movie_dir / new_name, sub_dir))

    return moves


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

def input_with_timeout(prompt: str, timeout: float, default: str) -> str:
    """
    Like input(), but shows a running countdown ('prompt' plus remaining
    seconds) and aborts after 'timeout' seconds without input - 'default'
    is then returned.

    'timeout' <= 0 disables the countdown (waits indefinitely, like a
    regular input()). If stdin isn't a real console (e.g. pipe/redirect
    during automated runs), a time limit likewise makes no sense and is
    ignored.

    Works cross-platform: via msvcrt on Windows, otherwise via select()
    on sys.stdin.
    """
    if timeout <= 0 or not sys.stdin.isatty():
        print(f"{prompt}: ", end="", flush=True)
        try:
            return input()
        except EOFError:
            return default

    reader = _read_line_timeout_windows if os.name == "nt" else _read_line_timeout_posix
    answer = reader(prompt, timeout)

    if answer is None:
        print(f"\r  [TIMEOUT] No input within {timeout:.0f}s - using '{default}'.{' ' * 20}")
        return default
    return answer


def _read_line_timeout_posix(prompt: str, timeout: float) -> Optional[str]:
    import select
    end_time = time.monotonic() + timeout
    while True:
        remaining = end_time - time.monotonic()
        if remaining <= 0:
            return None
        secs_left = max(1, round(remaining))
        print(f"\r{prompt} (auto in {secs_left:>2}s): ", end="", flush=True)
        ready, _, _ = select.select([sys.stdin], [], [], min(1.0, remaining))
        if ready:
            print()
            return sys.stdin.readline().rstrip("\n")
    return None


def _read_line_timeout_windows(prompt: str, timeout: float) -> Optional[str]:
    import msvcrt
    end_time = time.monotonic() + timeout
    buffer = ""
    last_drawn_secs: Optional[int] = None
    while True:
        remaining = end_time - time.monotonic()
        if remaining <= 0:
            return None
        secs_left = max(1, round(remaining))
        if secs_left != last_drawn_secs:
            print(f"\r{prompt} (auto in {secs_left:>2}s): {buffer}", end="", flush=True)
            last_drawn_secs = secs_left
        if msvcrt.kbhit():
            ch = msvcrt.getwche()
            if ch in ("\r", "\n"):
                print()
                return buffer
            if ch == "\x08":  # Backspace
                buffer = buffer[:-1]
                continue
            buffer += ch
        else:
            time.sleep(0.05)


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
        undo.note_movie(old_name, new_dirname)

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
    default_batch_size = config.get("batch_size", DEFAULT_BATCH_SIZE)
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
            "  Default values can be set permanently in .config/config.json:\n"
            "  'language' (TMDB language code), 'batch_size' (folders per run),\n"
            "  'selection_timeout' (seconds until option 1 is auto-selected),\n"
            "  'delete_kodi_leftovers' (true/yes to delete old Kodi leftover folders),\n"
            "  and 'delete_release_junk' (true/yes to delete proof/sample/screens\n"
            "  folders and .nfo files) - both default: off - false/no.\n"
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


def ensure_project_dirs() -> None:
    """
    Creates the project subdirectories '.config', '.config/state', and
    'undo' if they don't exist yet. This way the script works right
    after unpacking, without the structure having to be created by hand.
    """
    for directory in (CONFIG_DIR, STATE_DIR, UNDO_DIR):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"[WARN] Could not create '{directory}': {exc}")


def main() -> None:
    ensure_project_dirs()
    config = load_config(DEFAULT_CONFIG_FILE)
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
    def is_pending(d: Path) -> bool:
        if args.ignore_state:
            return True
        if state.is_done(d.name):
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
    print(f"Already done     : {done_count}")
    if skipped_count:
        hint = "will be retried" if not args.skip_failed else "will be skipped"
        print(f"Previously skipped: {skipped_count} ({hint})")
    print(f"Still open       : {len(pending)}")

    if args.status:
        print(f"\nState file: {args.state_file}")
        print(f"Runs so far: {state.data.get('run_counter', 0)}")
        return

    if not pending:
        print("\nAll done - nothing left to do.")
        print("Use '--reset-state' to start over.")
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
    undo = UndoLog(undo_path, run_number)

    script = ShellScriptWriter(args.script_out)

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
