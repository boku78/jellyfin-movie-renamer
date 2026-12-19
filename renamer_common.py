#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
renamer_common.py
==================

Shared infrastructure for movie_renamer.py and series_renamer.py:
project directory layout, API-key loading, config.json loading (self-
healing), per-directory progress state, undo-log and bash-script
generation, filename sanitizing, subtitle handling, the countdown
input prompt, and optional Kodi/scene-release junk cleanup.

Not meant to be run directly - it has no __main__ entry point.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import time
import unicodedata
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Project directory layout (shared by both scripts)
# ---------------------------------------------------------------------------
# All data lives in the project directory next to the scripts:
#
#     movie_rename/
#     |-- movie_renamer.py
#     |-- series_renamer.py
#     |-- renamer_common.py
#     |-- README.md
#     |-- .config/          API keys, configuration, and progress
#     |   |-- omdb_api_key
#     |   |-- tmdb_api_key
#     |   |-- tvdb_api_key
#     |   |-- config.json   global settings, shared by both scripts
#     |   \-- state/        one progress file per directory (see below)
#     \-- undo/              undo logs, one bash script per run
#
# This keeps the project self-contained and lets it be moved or backed up
# without leaving configuration behind in the home directory.

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = SCRIPT_DIR / ".config"
UNDO_DIR = SCRIPT_DIR / "undo"
DEFAULT_UNDO_DIR = UNDO_DIR

# State files: remember which folders have already been processed, so a
# repeated run continues where it last left off. Each base directory
# gets its own file under STATE_DIR (see state_file_for_directory()), so
# progress from different libraries never mixes in a single shared file.
STATE_DIR = CONFIG_DIR / "state"

# Global configuration file (see load_config()). Shared by both scripts -
# each script passes its own default dict when loading, and unknown keys
# (e.g. movie-only or series-only settings) are preserved untouched.
DEFAULT_CONFIG_FILE = CONFIG_DIR / "config.json"


def ensure_project_dirs() -> None:
    """
    Creates the shared project subdirectories ('.config', '.config/state',
    'undo') if they don't exist yet. This way each script works right
    after unpacking, without the structure having to be created by hand.
    """
    for directory in (CONFIG_DIR, STATE_DIR, UNDO_DIR):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"[WARN] Could not create '{directory}': {exc}")


# ---------------------------------------------------------------------------
# Shared config defaults
# ---------------------------------------------------------------------------
# Number of folders processed per run at most.
DEFAULT_BATCH_SIZE = 10

# Default query/display language for movie- or series-database lookups.
# Kept German by default on purpose (movie_renamer.py's TMDB queries and
# series_renamer.py's TheTVDB queries both read this the same way);
# change it in config.json to switch the metadata language.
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

# Base set of config.json keys shared by both scripts. Each script copies
# this into its own DEFAULT_CONFIG dict and adds any keys of its own on
# top before calling load_config() - load_config()'s self-healing logic
# already tolerates and preserves keys it doesn't recognize, so both
# scripts can safely share one config.json file.
DEFAULT_CONFIG_BASE: dict = {
    "language": DEFAULT_LANGUAGE,
    "batch_size": DEFAULT_BATCH_SIZE,
    "selection_timeout": DEFAULT_SELECTION_TIMEOUT,
    "delete_kodi_leftovers": DEFAULT_DELETE_KODI_LEFTOVERS,
    "delete_release_junk": DEFAULT_DELETE_RELEASE_JUNK,
}


# ---------------------------------------------------------------------------
# Filename/extension constants shared by both scripts
# ---------------------------------------------------------------------------
VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".mpg", ".mpeg",
    ".ts", ".m2ts", ".vob", ".webm", ".flv",
}

# Files with these exact names (without extension) are recognized by
# Jellyfin via a fixed name and should NOT be renamed.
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

# Common scene/P2P-release junk directly inside a movie or show folder:
# 'proof' and 'screens'/'screenshots' hold screenshot collections proving
# release quality, 'sample' holds a small preview clip - none of it is
# needed by Jellyfin. Names are compared case-insensitively. '.nfo'
# files (release info text) are handled separately, by extension, in
# remove_release_junk().
RELEASE_JUNK_DIR_NAMES = {"proof", "sample", "screens", "screenshots"}


def sanitize_filename(name: str) -> str:
    """Removes/replaces characters that cause problems per the Jellyfin docs."""
    for ch in FORBIDDEN_CHARS:
        name = name.replace(ch, "")
    name = unicodedata.normalize("NFC", name)
    return name.strip()


# ---------------------------------------------------------------------------
# Cleaning up release-style folder names (movies and shows alike)
# ---------------------------------------------------------------------------

YEAR_PATTERN = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")

# Scene/release tags removed while cleaning up a folder name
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


def find_release_year(dirname: str) -> tuple[Optional[str], Optional[int]]:
    """
    Determines the release year and the position from which the rest of
    the folder name can be cut off.

    Important: some titles are THEMSELVES named after a year ('1917',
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
        'Breaking.Bad.S01.German.DL.1080p.BluRay'
        -> ('Breaking Bad', None)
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
      1) passed directly on the command line
      2) from an explicitly specified file
      3) from the environment variable
      4) from one of the default files (key_files)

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


def load_config(path: Path, default_config: dict) -> dict:
    """
    Loads the global configuration from 'path' (JSON) and fills in
    missing entries with the defaults from 'default_config'.

    If the file doesn't exist yet, it is created with the default
    values so it can easily be found and adjusted by hand. If a script
    update introduces new keys that are missing from an already
    existing file, they are automatically added (existing values are
    left untouched) - so config.json always stays complete without
    having to be maintained by hand. Keys already present in the file
    that aren't in 'default_config' (e.g. belonging to the *other*
    script, since both share one config.json) are preserved as-is.

    Command-line arguments still take precedence over the configuration
    file.
    """
    config = dict(default_config)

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

    config = dict(loaded)
    for key, value in default_config.items():
        config.setdefault(key, value)

    missing_keys = [key for key in default_config if key not in loaded]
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

def state_file_for_directory(directory: Path, namespace: str = "") -> Path:
    """
    Computes the default state file for a given media directory. Each
    directory gets its own file under STATE_DIR (optionally within a
    'namespace' subfolder, e.g. "series" for series_renamer.py, so movie
    and series progress can never collide even if both scripts are ever
    pointed at the same directory), named after its last path segment
    plus a short hash of its full resolved path - the hash keeps the
    name unique (and filesystem-safe) even for two different directories
    that happen to share the same final segment, e.g. '/mnt/nas1/movies'
    and '/mnt/nas2/movies'.
    """
    resolved = directory.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", resolved.name).strip("_") or "root"
    base = STATE_DIR / namespace if namespace else STATE_DIR
    return base / f"{safe_name}-{digest}.json"


class StateStore:
    """
    Remembers which folders in ONE base directory have already been
    processed, and counts the runs for that directory. This lets a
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

    def mark_done(self, old_name: str, new_name: str, run: int, item_id: str = "") -> None:
        entry = {
            "new_name": new_name,
            "id": item_id,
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

    Deleted leftover folders/files CANNOT be restored; the script notes
    them as a comment so it stays traceable what was removed.
    """

    def __init__(
        self,
        path: Optional[Path],
        run_number: int,
        generated_by: str = "the script",
        item_label: str = "Items",
    ) -> None:
        self.path = path
        self.run_number = run_number
        self.generated_by = generated_by
        self.item_label = item_label
        self.started = time.strftime("%Y-%m-%d %H:%M:%S")
        self.entries: list[str] = []       # undo commands (get reversed)
        self.notes: list[str] = []         # non-reversible actions
        self.item_count = 0

    @property
    def enabled(self) -> bool:
        return self.path is not None

    @staticmethod
    def q(value: Path | str) -> str:
        return shlex.quote(str(value))

    def note_item(self, old_name: str, new_name: str) -> None:
        if self.enabled:
            self.item_count += 1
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
            f"# UNDO LOG - generated by {self.generated_by}",
            "#",
            f"# Run number  : {self.run_number}",
            f"# Started     : {self.started}",
            f"# Finished    : {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"# {self.item_label:<12}: {self.item_count}",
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

    def __init__(self, path: Optional[Path], generated_by: str = "the script") -> None:
        self.path = path
        self.lines: list[str] = []
        if self.path is not None:
            self.lines.extend([
                "#!/usr/bin/env bash",
                "#",
                f"# Automatically generated by {generated_by}",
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
# Optional junk cleanup (Kodi leftovers, scene/P2P-release junk)
# ---------------------------------------------------------------------------

def remove_kodi_leftover_dirs(
    target_dir: Path,
    apply: bool,
    script: Optional["ShellScriptWriter"] = None,
    undo: Optional["UndoLog"] = None,
) -> list[Path]:
    """
    Removes old Kodi/XBMC leftover folders (see KODI_LEFTOVER_DIR_NAMES)
    directly inside a folder (a movie folder or a show's root folder).
    Returns the list of (planned/removed) folders. In dry-run mode
    nothing is deleted, only shown.
    """
    removed: list[Path] = []
    if not target_dir.is_dir():
        return removed

    for entry in sorted(target_dir.iterdir()):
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
    target_dir: Path,
    apply: bool,
    script: Optional["ShellScriptWriter"] = None,
    undo: Optional["UndoLog"] = None,
) -> list[Path]:
    """
    Removes common scene/P2P-release junk directly inside a folder (a
    movie folder or a show's root folder): 'proof'/'sample'/'screens'/
    'screenshots' subfolders (see RELEASE_JUNK_DIR_NAMES) and any '.nfo'
    files. Returns the list of (planned/removed) paths. In dry-run mode
    nothing is deleted, only shown.
    """
    removed: list[Path] = []
    if not target_dir.is_dir():
        return removed

    for entry in sorted(target_dir.iterdir()):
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


def has_cleanup_candidates(
    target_dir: Path, kodi_cleanup: bool, release_junk_cleanup: bool
) -> bool:
    """
    Read-only check: does 'target_dir' contain anything that
    remove_kodi_leftover_dirs() / remove_release_junk() would delete?
    Used by the per-run conformity check, so it never prints or deletes.
    """
    try:
        entries = list(target_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        name = entry.name.lower()
        if kodi_cleanup and entry.is_dir() and name in KODI_LEFTOVER_DIR_NAMES:
            return True
        if release_junk_cleanup and (
            (entry.is_dir() and name in RELEASE_JUNK_DIR_NAMES)
            or (entry.is_file() and entry.suffix.lower() == ".nfo")
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Subtitle handling
# ---------------------------------------------------------------------------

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
    Looks for subfolders like 'sub'/'subs'/'subtitles' directly in
    'movie_dir' and plans to move their content into that folder - the
    files get 'new_dirname' plus (if detectable) a language and flag
    suffix, as expected by Jellyfin for external subtitles:

        sub/German.srt  ->  Movie (2019) [imdbid-tt123].de.srt
        sub/2_Eng.srt   ->  Movie (2019) [imdbid-tt123].en.srt

    Used by movie_renamer.py for a movie's own folder. series_renamer.py
    uses its own per-episode subtitle matching instead (season folders
    need each subtitle mapped to a specific episode, not just the
    folder's own name), so this function is movie-shaped on purpose.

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
# Interactive selection: countdown input prompt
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
