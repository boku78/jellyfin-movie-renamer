#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
movie_renamer.py
================

Benennt Filmordner und -dateien nach dem Jellyfin-Namensschema um. Die
Filmdaten kommen aus OMDb, TMDB oder IMDB (in dieser Reihenfolge).

    Movie Name (Jahr) [imdbid-ttXXXXXXX]/
        Movie Name (Jahr) [imdbid-ttXXXXXXX].mkv
        Movie Name (Jahr) [imdbid-ttXXXXXXX].de.srt

Referenz: https://jellyfin.org/docs/general/server/media/movies

Projektstruktur (alles in sich geschlossen, nichts im Home-Verzeichnis):

    movie_rename/
        movie_renamer.py    dieses Skript
        README.md           ausführliche Dokumentation
        .config/            API-Keys, Konfiguration (config.json) und Fortschritt (state.json)
        undo/               Undo-Protokolle, ein Bash-Skript pro Lauf

Ausführliche Dokumentation, Einrichtung der API-Keys und Beispiele stehen in
der README.md neben diesem Skript. Eine Übersicht aller Optionen liefert:

    python3 movie_renamer.py --help

WICHTIG: Standardmäßig läuft das Skript im DRY-RUN Modus - es wird nichts
verändert, nur angezeigt, was passieren würde. Erst '--apply' führt die
Umbenennungen wirklich durch.

Benötigte Pakete:
    pip install requests
"""

from __future__ import annotations

import argparse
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

__version__ = "1.5.0"

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".mpg", ".mpeg",
    ".ts", ".m2ts", ".vob", ".webm", ".flv",
}

# Untertitel-Dateiendungen (für die Verarbeitung des 'sub'-Unterordners)
SUBTITLE_EXTENSIONS = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt", ".sup", ".smi"}

# Unterordner, deren Inhalt in den Hauptordner verschoben werden soll.
# Namen werden case-insensitive verglichen.
SUBTITLE_DIR_NAMES = {"sub", "subs", "subtitle", "subtitles", "untertitel"}

# Erkennung der Sprache anhand des Untertitel-Dateinamens -> ISO-639-1-Code,
# den Jellyfin als Suffix versteht (z.B. 'Film (2019).de.srt').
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

# Zusätzliche Jellyfin-Flags, die aus Untertitel-Dateinamen übernommen werden
SUBTITLE_FLAG_HINTS = {
    "forced": "forced", "foreign": "forced",
    "sdh": "sdh", "cc": "cc", "hi": "sdh",
    "default": "default",
}

# ---------------------------------------------------------------------------
# Verzeichnisstruktur
# ---------------------------------------------------------------------------
# Alle Daten des Skripts liegen im Projektverzeichnis neben movie_renamer.py:
#
#     movie_rename/
#     |-- movie_renamer.py
#     |-- README.md
#     |-- .config/          API-Keys, Konfiguration und Fortschritt
#     |   |-- omdb_api_key
#     |   |-- tmdb_api_key
#     |   |-- config.json   globale Einstellungen (Sprache, Stapelgroesse, ...)
#     |   \-- state.json
#     \-- undo/             Undo-Protokolle, ein Bash-Skript pro Lauf
#
# Damit ist das Projekt in sich geschlossen und laesst sich verschieben oder
# sichern, ohne dass Konfiguration im Home-Verzeichnis zurueckbleibt.

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = SCRIPT_DIR / ".config"
UNDO_DIR = SCRIPT_DIR / "undo"

# Dateien, in denen (in dieser Reihenfolge) nach API-Keys gesucht wird,
# falls diese nicht per Kommandozeile uebergeben wurden. Das Projekt-
# verzeichnis hat Vorrang; die Pfade im Home-Verzeichnis bleiben als
# Rueckfallebene erhalten, damit bestehende Installationen weiter laufen.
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

# Zustandsdatei: merkt sich, welche Ordner bereits verarbeitet wurden,
# damit ein erneuter Aufruf dort weitermacht, wo zuletzt aufgehoert wurde.
DEFAULT_STATE_FILE = CONFIG_DIR / "state.json"

# Verzeichnis, in dem die Undo-Protokolle (Bash-Skripte) abgelegt werden.
DEFAULT_UNDO_DIR = UNDO_DIR

# Globale Konfigurationsdatei (siehe load_config()).
DEFAULT_CONFIG_FILE = CONFIG_DIR / "config.json"

# Anzahl der Ordner, die pro Aufruf maximal bearbeitet werden.
DEFAULT_BATCH_SIZE = 10

# Sprachcode für TMDB-Abfragen (liefert bei Treffer direkt den Titel in
# dieser Sprache, siehe tmdb_search()/tmdb_lookup_by_imdb_id()).
DEFAULT_LANGUAGE = "de-DE"

# Zeit in Sekunden, die bei der Treffer-Auswahl auf eine Eingabe gewartet
# wird, bevor automatisch Option 1 (bester Treffer) verwendet wird.
# 0 (oder kleiner) schaltet den Timer aus und wartet unbegrenzt.
DEFAULT_SELECTION_TIMEOUT = 8.0

# Ob alte Kodi/XBMC-Restordner (extrathumbs, extrafanart, ...) gelöscht
# werden dürfen. Bewusst standardmäßig AUS (sicherer Default) - gelöschte
# Ordner sind nicht wiederherstellbar, auch nicht über das Undo-Protokoll.
# Muss explizit in config.json auf true/yes gesetzt (oder per CLI-Flag
# aktiviert) werden, damit tatsächlich gelöscht wird.
DEFAULT_DELETE_KODI_LEFTOVERS = False

# Werte aus DEFAULT_CONFIG landen 1:1 in einer neu angelegten config.json
# und dienen als Rückfallebene für fehlende/ungültige Einträge darin.
DEFAULT_CONFIG: dict = {
    "language": DEFAULT_LANGUAGE,
    "batch_size": DEFAULT_BATCH_SIZE,
    "selection_timeout": DEFAULT_SELECTION_TIMEOUT,
    "delete_kodi_leftovers": DEFAULT_DELETE_KODI_LEFTOVERS,
}

# Dateien mit diesen exakten Namen (ohne Endung) werden von Jellyfin per
# festem Namen erkannt und sollten NICHT umbenannt werden.
# Wichtig: Die Bild-/Metadaten-Namen gelten nur für Nicht-Video-Dateien -
# eine Datei 'movie.avi' ist ein Film und soll sehr wohl umbenannt werden,
# während 'movie.jpg' das Poster ist und bleiben muss.
JELLYFIN_FIXED_IMAGE_NAMES = {
    "poster", "folder", "cover", "default", "movie",
    "backdrop", "fanart", "background", "art", "banner", "logo",
    "clearlogo", "landscape", "thumb", "theme", "disc", "cdart",
    "discart", "clearart",
}

# Diese Namen sind auch als Video gültig (Extras) und bleiben immer unangetastet.
JELLYFIN_FIXED_VIDEO_NAMES = {"trailer", "sample"}

# Verbotene Zeichen laut Jellyfin-Doku
FORBIDDEN_CHARS = r'<>:"/\|?*'

# Alte Unterordner, die typischerweise von Kodi/XBMC-Scrapern (z.B. dem
# "Local Information" / TMDb-Scraper) angelegt wurden und für Jellyfin
# überflüssig bzw. störend sind. Namen werden case-insensitive verglichen.
KODI_LEFTOVER_DIR_NAMES = {
    "extrathumbs",
    "extrafanart",
    "extraart",
    ".actors",
    "actors",
    ".thumbs",
    "metadata",
    ".metadata",
    "@eadir",       # Synology NAS Thumbnail-Cache
}

# Scene-/Release-Tags, die beim Bereinigen des Ordnernamens entfernt werden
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
# Erkennung von Schnittfassungen / Editionen (Jellyfin "Multiple Versions")
# ---------------------------------------------------------------------------
# Laut Jellyfin-Doku muss der Dateiname ZEICHENGENAU mit dem Ordnernamen
# beginnen, gefolgt von ' - ' und einem frei wählbaren Label:
#     Movie (2021) [imdbid-tt123] - Directors Cut.mkv
# Nur so werden die Dateien als Versionen DESSELBEN Films gruppiert statt
# als eigenständige Filme behandelt.
#
# Reihenfolge ist wichtig: spezifischere Muster stehen vor allgemeineren
# (z.B. 'Ultimate Directors Cut' vor 'Directors Cut').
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

# Auflösungs-Labels: Jellyfin sortiert Versionen, die auf 'p' oder 'i' enden,
# absteigend nach Auflösung - deshalb als Label brauchbar.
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
    kind: str  # z.B. "feature", "tvMovie", ...
    source: str = "imdb"  # "omdb", "tmdb" oder "imdb" - zeigt, woher der Treffer stammt
    tmdb_id: Optional[str] = None  # nur bei source == "tmdb" gesetzt, bis imdb_id aufgelöst ist


# ---------------------------------------------------------------------------
# API-Keys aus Datei / Umgebungsvariable laden
# ---------------------------------------------------------------------------

def load_api_key(
    cli_value: Optional[str],
    env_var: str,
    key_files: list[Path],
    explicit_file: Optional[Path] = None,
    label: str = "API",
) -> Optional[str]:
    """
    Ermittelt einen API-Key in folgender Reihenfolge:
      1) direkt per Kommandozeile übergeben (--omdb-key / --tmdb-key)
      2) aus einer explizit angegebenen Datei (--omdb-key-file / --tmdb-key-file)
      3) aus der Umgebungsvariable (OMDB_API_KEY / TMDB_API_KEY)
      4) aus einer der Standard-Dateien (siehe OMDB_KEY_FILES / TMDB_KEY_FILES)

    In den Dateien wird die erste nicht-leere Zeile verwendet, die kein
    Kommentar ('#') ist. Zeilen der Form 'KEY=wert' werden ebenfalls
    unterstützt, damit z.B. eine gemeinsame .env-Datei genutzt werden kann.
    """
    if cli_value:
        return cli_value.strip()

    candidate_files = list(key_files)
    if explicit_file is not None:
        # Explizit angegebene Datei hat Vorrang vor den Standardpfaden.
        candidate_files = [explicit_file] + candidate_files

    env_value = os.environ.get(env_var)
    if env_value and env_value.strip():
        print(f"  [INFO] {label}-Key aus Umgebungsvariable {env_var} geladen.")
        return env_value.strip()

    for path in candidate_files:
        try:
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                # Optional 'OMDB_API_KEY=abc123' unterstützen
                if "=" in line:
                    name, _, value = line.partition("=")
                    if name.strip().upper() in (env_var, "API_KEY", "KEY"):
                        line = value.strip()
                    elif name.strip().upper().endswith("_API_KEY"):
                        continue  # anderer Key in derselben Datei -> überspringen
                line = line.strip().strip('"').strip("'")
                if line:
                    print(f"  [INFO] {label}-Key geladen aus: {path}")
                    return line
        except OSError as exc:
            print(f"  [WARN] Konnte Key-Datei '{path}' nicht lesen: {exc}")

    if explicit_file is not None and not explicit_file.is_file():
        print(f"  [WARN] Angegebene Key-Datei existiert nicht: {explicit_file}")

    return None


# ---------------------------------------------------------------------------
# Globale Konfiguration (Sprache, Stapelgröße, ...)
# ---------------------------------------------------------------------------

def config_bool(value, default: bool = False) -> bool:
    """
    Interpretiert einen config.json-Wert tolerant als Bool: True sowie die
    Strings 'true'/'yes' (Gross-/Kleinschreibung egal) gelten als aktiviert,
    False sowie 'false'/'no' als deaktiviert. Alles andere (fehlender Wert,
    unbekannter String, ...) liefert 'default'.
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
    Lädt die globale Konfiguration aus 'path' (JSON) und ergänzt fehlende
    Einträge mit den Standardwerten aus DEFAULT_CONFIG.

    Existiert die Datei noch nicht, wird sie mit den Standardwerten neu
    angelegt, damit sie sich leicht auffindbar von Hand anpassen lässt
    (z.B. 'language', 'batch_size' oder 'selection_timeout'). Kommen durch
    ein Skript-Update neue Schlüssel hinzu, die in einer bereits
    bestehenden Datei fehlen, werden sie automatisch ergänzt (bestehende
    Werte bleiben dabei unangetastet) - so bleibt config.json immer
    vollständig, ohne sie von Hand nachpflegen zu müssen.

    Kommandozeilenargumente haben weiterhin Vorrang vor der
    Konfigurationsdatei.
    """
    config = dict(DEFAULT_CONFIG)

    if not path.is_file():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            print(f"  [INFO] Neue Konfigurationsdatei angelegt: {path}")
        except OSError as exc:
            print(f"  [WARN] Konnte Konfigurationsdatei '{path}' nicht anlegen: {exc}")
        return config

    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  [WARN] Konfigurationsdatei '{path}' nicht lesbar ({exc}). Verwende Standardwerte.")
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
            print(f"  [INFO] Konfigurationsdatei um neue Standardwerte ergänzt: {', '.join(missing_keys)}")
        except OSError as exc:
            print(f"  [WARN] Konnte Konfigurationsdatei '{path}' nicht aktualisieren: {exc}")

    return config


# ---------------------------------------------------------------------------
# Zustandsspeicher: bereits verarbeitete Ordner merken
# ---------------------------------------------------------------------------

class StateStore:
    """
    Merkt sich pro Basisverzeichnis, welche Filmordner bereits verarbeitet
    wurden, und zählt die Läufe durch. Dadurch kann das Skript in mehreren
    Durchgängen (z.B. je 10 Ordner) abgearbeitet werden und macht beim
    nächsten Aufruf genau dort weiter, wo es aufgehört hat.

    Gespeichert wird als JSON:
        {
          "run_counter": 3,
          "libraries": {
            "/mnt/nas/filme": {
              "done":    {"Alter Ordnername": {...}},
              "skipped": {"Anderer Ordner":   {...}}
            }
          }
        }

    'done' = erfolgreich umbenannt, wird nicht erneut angefasst.
    'skipped' = kein Treffer / übersprungen; wird standardmäßig bei jedem
    Lauf erneut versucht (mit --skip-failed dauerhaft überspringen).
    """

    def __init__(self, path: Path, library: Path) -> None:
        self.path = path
        self.library = str(library)
        self.data: dict = {"run_counter": 0, "libraries": {}}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.setdefault("run_counter", 0)
                self.data.update(loaded)
                self.data.setdefault("libraries", {})
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[WARN] Zustandsdatei '{self.path}' nicht lesbar ({exc}).")
            print("       Es wird mit leerem Zustand fortgefahren.")

    @property
    def _lib(self) -> dict:
        libs = self.data.setdefault("libraries", {})
        return libs.setdefault(self.library, {"done": {}, "skipped": {}})

    def next_run_number(self) -> int:
        """Erhöht den Laufzähler und liefert die neue Nummer."""
        self.data["run_counter"] = int(self.data.get("run_counter", 0)) + 1
        return self.data["run_counter"]

    def is_done(self, dirname: str) -> bool:
        return dirname in self._lib.get("done", {})

    def is_skipped(self, dirname: str) -> bool:
        return dirname in self._lib.get("skipped", {})

    def mark_done(self, old_name: str, new_name: str, run: int, imdb_id: str = "") -> None:
        entry = {
            "new_name": new_name,
            "imdb_id": imdb_id,
            "run": run,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        done = self._lib.setdefault("done", {})
        done[old_name] = entry
        # WICHTIG: Auch unter dem NEUEN Namen eintragen. Nach dem Umbenennen
        # taucht der Ordner beim nächsten Lauf unter dem neuen Namen auf und
        # würde sonst erneut verarbeitet werden.
        if new_name and new_name != old_name:
            done[new_name] = dict(entry, renamed_from=old_name)
        # Falls der Ordner früher als übersprungen markiert war, aufräumen.
        self._lib.get("skipped", {}).pop(old_name, None)
        self._lib.get("skipped", {}).pop(new_name, None)

    def mark_skipped(self, old_name: str, reason: str, run: int) -> None:
        self._lib.setdefault("skipped", {})[old_name] = {
            "reason": reason,
            "run": run,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def stats(self) -> tuple[int, int]:
        # Alias-Einträge (unter dem neuen Ordnernamen) nicht doppelt zählen.
        done = self._lib.get("done", {})
        unique_done = sum(1 for v in done.values() if "renamed_from" not in v)
        return unique_done, len(self._lib.get("skipped", {}))

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError as exc:
            print(f"[FEHLER] Konnte Zustandsdatei nicht schreiben: {exc}")

    def reset_library(self) -> None:
        """Vergisst den Fortschritt für das aktuelle Basisverzeichnis."""
        self.data.setdefault("libraries", {})[self.library] = {"done": {}, "skipped": {}}


# ---------------------------------------------------------------------------
# Undo-Protokoll: Bash-Skript, das ALLE Änderungen rückgängig macht
# ---------------------------------------------------------------------------

class UndoLog:
    """
    Protokolliert jede tatsächlich durchgeführte Änderung und schreibt daraus
    ein Bash-Skript, mit dem sich der komplette Lauf rückgängig machen lässt.

    Die Undo-Befehle werden in UMGEKEHRTER Reihenfolge ausgegeben: Da beim
    Umbenennen erst die Dateien und dann der Ordner angefasst werden, muss
    beim Zurücksetzen erst der Ordner und dann die Dateien zurückbenannt
    werden - sonst zeigen die Dateipfade ins Leere.

    Gelöschte Kodi-Restordner können NICHT wiederhergestellt werden; das
    Skript vermerkt sie als Kommentar, damit nachvollziehbar bleibt, was
    entfernt wurde.
    """

    def __init__(self, path: Optional[Path], run_number: int) -> None:
        self.path = path
        self.run_number = run_number
        self.started = time.strftime("%Y-%m-%d %H:%M:%S")
        self.entries: list[str] = []       # Undo-Befehle (werden umgedreht)
        self.notes: list[str] = []         # nicht umkehrbare Aktionen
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
        """Merkt sich eine Verschiebung/Umbenennung, um sie umkehren zu können."""
        if self.enabled:
            self.entries.append(f"mv -n -- {self.q(dst)} {self.q(src)}")

    def record_rmdir(self, path: Path) -> None:
        """Ein entfernter (leerer) Ordner kann einfach neu angelegt werden."""
        if self.enabled:
            self.entries.append(f"mkdir -p -- {self.q(path)}")

    def record_deleted_dir(self, path: Path) -> None:
        """Gelöschte Ordner mit Inhalt sind nicht wiederherstellbar."""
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
            "# UNDO-Protokoll - erzeugt von movie_renamer.py",
            "#",
            f"# Lauf-Nummer : {self.run_number}",
            f"# Gestartet   : {self.started}",
            f"# Beendet     : {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"# Filme       : {self.movie_count}",
            "#",
            "# Dieses Skript macht ALLE Aenderungen des oben genannten Laufs",
            "# rueckgaengig. Ausfuehren mit:",
            f"#     bash {self.path.name}",
            "#",
            "# Hinweis: Die Befehle stehen in umgekehrter Reihenfolge zum Lauf,",
            "# damit Ordner vor ihren Dateien zurueckbenannt werden.",
            "#",
        ]

        if self.notes:
            header.append("# ACHTUNG - folgende Ordner wurden GELOESCHT und koennen")
            header.append("# NICHT wiederhergestellt werden:")
            for n in self.notes:
                header.append(f"#   {n}")
            header.append("#")

        header.extend(["", "set -euo pipefail", ""])

        # Undo laeuft rueckwaerts durch die aufgezeichneten Aktionen.
        body = list(reversed(self.entries))

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("\n".join(header + body) + "\n", encoding="utf-8")
            self.path.chmod(0o755)
            return self.path
        except OSError as exc:
            print(f"[FEHLER] Konnte Undo-Protokoll nicht schreiben: {exc}")
            return None


# ---------------------------------------------------------------------------
# Bash-Skript-Ausgabe (Option --script-out)
# ---------------------------------------------------------------------------

class ShellScriptWriter:
    """
    Sammelt alle geplanten Dateisystem-Operationen als Bash-Befehle und
    schreibt sie am Ende in eine ausführbare .sh-Datei. So lassen sich die
    Änderungen vor dem Ausführen in Ruhe prüfen und bei Bedarf anpassen.
    """

    def __init__(self, path: Optional[Path]) -> None:
        self.path = path
        self.lines: list[str] = []
        if self.path is not None:
            self.lines.extend([
                "#!/usr/bin/env bash",
                "#",
                "# Automatisch erzeugt von movie_renamer.py",
                f"# Erstellt am: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                "#",
                "# Vor dem Ausfuehren pruefen! Ausfuehren mit: bash dieses_skript.sh",
                "",
                "set -euo pipefail",
                "",
            ])

    @property
    def enabled(self) -> bool:
        return self.path is not None

    @staticmethod
    def q(value: Path | str) -> str:
        """Shell-sicheres Quoting eines Pfades/Strings."""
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

    def rmdir_if_empty(self, path: Path) -> None:
        if self.enabled:
            self.lines.append(f"rmdir --ignore-fail-on-non-empty -- {self.q(path)}")

    def write(self) -> None:
        if not self.enabled or self.path is None:
            return
        try:
            self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
            self.path.chmod(0o755)
            print(f"\nBash-Skript geschrieben: {self.path}")
            print(f"Prüfen und ausführen mit:  bash {self.path}")
        except OSError as exc:
            print(f"\n[FEHLER] Konnte Bash-Skript nicht schreiben: {exc}")


# ---------------------------------------------------------------------------
# Hilfsfunktionen: Namen bereinigen
# ---------------------------------------------------------------------------

YEAR_PATTERN = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")


def find_release_year(dirname: str) -> tuple[Optional[str], Optional[int]]:
    """
    Ermittelt das Erscheinungsjahr und die Position, ab der der Rest des
    Ordnernamens abgeschnitten werden kann.

    Wichtig: Manche Filme heißen SELBST wie eine Jahreszahl ('1917', '1984',
    '2001: Odyssee im Weltraum'). Eine Zahl ganz am Anfang des Ordnernamens
    ist deshalb Teil des Titels und darf nicht als Erscheinungsjahr gelten -
    sonst bliebe als Suchbegriff nichts übrig.

    Regeln:
      - Zahlen an Position 0 werden als Titelbestandteil behandelt.
      - Von den übrigen Kandidaten gewinnt der LETZTE (Release-Namen haben
        das Jahr typischerweise direkt hinter dem Titel, aber Titel wie
        'Blade Runner 2049 (2017)' hätten sonst das falsche Jahr).
      - Gibt es nur einen Treffer und der steht am Anfang, wird kein Jahr
        erkannt und nichts abgeschnitten.

    Rückgabe: (jahr, schnittposition) - beide None, wenn kein Jahr erkannt.
    """
    matches = list(YEAR_PATTERN.finditer(dirname))
    if not matches:
        return None, None

    usable = [mt for mt in matches if mt.start() > 0]
    if not usable:
        # Einzige Jahreszahl steht am Anfang -> gehört zum Titel
        return None, None

    chosen = usable[-1]
    return chosen.group(1), chosen.start()


def extract_year(name: str) -> Optional[str]:
    """Sucht das Erscheinungsjahr im Namen (siehe find_release_year)."""
    year, _pos = find_release_year(name)
    return year


def clean_query(dirname: str) -> tuple[str, Optional[str]]:
    """
    Wandelt einen typischen Release-Ordnernamen in eine saubere Such-Query
    um und liefert zusätzlich das erkannte Jahr (falls vorhanden).

    Beispiele:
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

    # Alles ab dem Jahr abschneiden (dahinter beginnt meist der Release-Tag-Wust)
    name = dirname[:cut_pos] if cut_pos is not None else dirname

    # Punkte/Unterstriche zwischen Wörtern durch Leerzeichen ersetzen
    name = re.sub(r"[._]+", " ", name)

    # Bekannte Release-/Qualitäts-Tags entfernen
    name = NOISE_PATTERN.sub(" ", name)

    # Inhalte in eckigen/runden Klammern entfernen (z.B. vorhandene [imdbid-...])
    name = re.sub(r"[\[\(].*?[\]\)]", " ", name)

    # Mehrfache Leerzeichen zusammenfassen und trimmen. Dabei auch
    # verwaiste Klammern entfernen, die entstehen, wenn mitten in einer
    # Klammer abgeschnitten wurde (z.B. '1917 (2019)' -> '1917 (').
    name = re.sub(r"\s+", " ", name).strip(" -_([{")

    # Sicherheitsnetz: Sollte durch das Bereinigen nichts übrig bleiben,
    # lieber den (nur grob aufbereiteten) Originalnamen als Query nutzen,
    # als mit einer leeren Suchanfrage garantiert nichts zu finden.
    if not name:
        name = re.sub(r"[._]+", " ", dirname)
        name = re.sub(r"\s+", " ", name).strip(" -_")

    return name, year


def sanitize_filename(name: str) -> str:
    """Entfernt/ersetzt Zeichen, die laut Jellyfin-Doku Probleme verursachen."""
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
    Entfernt alte Kodi/XBMC-Restordner (siehe KODI_LEFTOVER_DIR_NAMES) direkt
    innerhalb eines Filmordners. Liefert die Liste der (geplanten/entfernten)
    Ordner zurück. Im Dry-Run-Modus wird nichts gelöscht, nur angezeigt.
    """
    removed: list[Path] = []
    if not movie_dir.is_dir():
        return removed

    for entry in sorted(movie_dir.iterdir()):
        if entry.is_dir() and entry.name.lower() in KODI_LEFTOVER_DIR_NAMES:
            removed.append(entry)
            print(f"    Kodi-Restordner gefunden: '{entry.name}/'"
                  + ("" if apply else "  [DRY-RUN, wird nicht gelöscht]"))
            if script is not None and script.enabled:
                script.comment(f"Kodi-Restordner entfernen: {entry.name}/")
                script.rm_dir(entry)
            if apply:
                try:
                    shutil.rmtree(entry)
                    print(f"      -> gelöscht: '{entry.name}/'")
                    if undo is not None:
                        undo.record_deleted_dir(entry)
                except OSError as exc:
                    print(f"      [FEHLER] Konnte '{entry.name}/' nicht löschen: {exc}")

    return removed


def parse_subtitle_suffix(filename_stem: str) -> str:
    """
    Ermittelt aus einem Untertitel-Dateinamen die Jellyfin-Suffixe für
    Sprache und Flags, z.B.:
        'Film.German.forced'  -> '.de.forced'
        '2_German'            -> '.de'
        'English SDH'         -> '.en.sdh'
        'irgendwas'           -> ''  (keine Erkennung)

    Die Reihenfolge ist immer '.<sprache>' gefolgt von den erkannten Flags,
    damit Jellyfin die Tracks korrekt zuordnet.
    """
    # Dateinamen in einzelne Tokens zerlegen (Punkt, Unterstrich, Bindestrich, Leerzeichen)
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
    Sucht Unterordner wie 'sub'/'subs'/'subtitles' im Filmordner und plant,
    deren Inhalt in den Hauptordner des Films zu verschieben - dabei erhalten
    die Dateien den Namen des Films plus (falls erkennbar) einen Sprach- und
    Flag-Suffix, wie von Jellyfin für externe Untertitel erwartet:

        sub/German.srt  ->  Film (2019) [imdbid-tt123].de.srt
        sub/2_Eng.srt   ->  Film (2019) [imdbid-tt123].en.srt

    'reserved_names' enthält Zielnamen, die bereits von anderen geplanten
    Umbenennungen belegt sind, damit es keine Kollisionen gibt.

    Rückgabe: Liste von (Quelldatei, Zieldatei, Quell-Unterordner).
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

        # Auch verschachtelte Dateien im sub-Ordner berücksichtigen
        for entry in sorted(sub_dir.rglob("*")):
            if not entry.is_file():
                continue

            suffix = entry.suffix
            lang_flags = ""
            if suffix.lower() in SUBTITLE_EXTENSIONS:
                lang_flags = parse_subtitle_suffix(entry.stem)

            new_name = f"{base}{lang_flags}{suffix}"

            # Namenskollisionen vermeiden (z.B. mehrere Untertitel derselben Sprache)
            counter = 2
            while new_name.lower() in used_names:
                new_name = f"{base}{lang_flags}.{counter}{suffix}"
                counter += 1
            used_names.add(new_name.lower())

            moves.append((entry, movie_dir / new_name, sub_dir))

    return moves


# ---------------------------------------------------------------------------
# IMDB-Suche (inoffizielle Suggestion-API von IMDB, gleiche wie Autovervollständigung)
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
    """Fragt die IMDB-Suggestion-API ab und liefert eine Liste von Kandidaten."""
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
        print(f"  [WARN] IMDB-Suche fehlgeschlagen für '{query}': {exc}")
        return []

    candidates: list[ImdbCandidate] = []
    for entry in data.get("d", []):
        imdb_id = entry.get("id", "")
        # Nur echte Titel-IDs (tt...), keine Personen (nm...) o.ä.
        if not imdb_id.startswith("tt"):
            continue
        candidates.append(
            ImdbCandidate(
                imdb_id=imdb_id,
                title=entry.get("l", "?"),
                year=str(entry.get("y")) if entry.get("y") else None,
                kind=entry.get("q", "unbekannt"),
                source="imdb",
            )
        )
    return candidates


def omdb_search(
    query: str, api_key: str, year: Optional[str] = None, timeout: float = 10.0
) -> list[ImdbCandidate]:
    """Titelsuche über die offizielle OMDb API (https://www.omdbapi.com)."""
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
        print(f"  [WARN] OMDb-Suche fehlgeschlagen für '{query}': {exc}")
        return []

    if data.get("Response") != "True":
        # "Movie not found" o.ä. ist kein Fehler, sondern einfach kein Treffer.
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
    Titelsuche über die TMDB API (https://www.themoviedb.org). Da mit dem
    gewünschten Sprachcode (siehe 'language', Standard/config.json: 'de-DE')
    abgefragt wird, liefert TMDB - sofern vorhanden - bereits den
    Anzeigetitel in dieser Sprache direkt mit, ohne dass zusätzlich die
    IMDB-Seite gescraped werden muss.

    Die zurückgegebenen Kandidaten haben zunächst KEINE imdb_id (leerer
    String), sondern nur eine tmdb_id - die imdb_id wird erst nach Auswahl
    per tmdb_resolve_imdb_id() nachgeladen, um API-Anfragen zu sparen.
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
        print(f"  [WARN] TMDB-Suche fehlgeschlagen für '{query}': {exc}")
        return []

    candidates: list[ImdbCandidate] = []
    for entry in data.get("results", []):
        title = entry.get("title") or entry.get("original_title")
        if not title:
            continue
        release_date = entry.get("release_date", "") or ""
        candidates.append(
            ImdbCandidate(
                imdb_id="",  # wird erst bei Auswahl aufgelöst
                title=title,
                year=release_date[:4] if release_date[:4].isdigit() else None,
                kind="movie",
                source="tmdb",
                tmdb_id=str(entry.get("id")),
            )
        )
    return candidates


def tmdb_resolve_imdb_id(tmdb_id: str, api_key: str, timeout: float = 10.0) -> Optional[str]:
    """Löst eine TMDB-Film-ID in die zugehörige IMDb-ID auf (external_ids)."""
    try:
        resp = SESSION.get(
            f"https://api.themoviedb.org/3/movie/{tmdb_id}/external_ids",
            params={"api_key": api_key},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] Konnte IMDb-ID für TMDB-ID {tmdb_id} nicht auflösen: {exc}")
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
    Sucht einen Film direkt über eine bekannte IMDb-ID via TMDBs 'find'-
    Endpoint. Nützlich bei der manuellen ID-Eingabe als robuste Alternative
    zum Scrapen der IMDB-Seite.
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
        print(f"  [WARN] TMDB-Lookup für {imdb_id} fehlgeschlagen: {exc}")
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
    Sucht nacheinander bei mehreren Quellen und nimmt die erste, die
    Ergebnisse liefert - Reihenfolge: OMDb -> TMDB -> IMDB-Suggestion-API.

    Jede Quelle wird zuerst mit Jahresfilter befragt; bleibt das ergebnislos,
    wird ohne Jahr erneut gesucht. Das hilft bei falsch erkannten Jahren
    (z.B. 'Blade Runner 2049') und bei Filmen, deren Jahresangabe in der
    Datenbank vom Release-Namen abweicht.
    """
    if not query:
        return []

    # (Beschriftung, Suchfunktion, Key, zusätzliche Keyword-Argumente)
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
                hint = "" if use_year else " ohne Jahresfilter"
                print(f"  ({len(results)} Treffer über {label}{hint})")
                return results

    results = imdb_search(query)
    if results:
        print(f"  ({len(results)} Treffer über IMDB-Suche)")
    return results


def get_german_title(imdb_id: str, timeout: float = 10.0) -> Optional[str]:
    """
    Ruft die IMDB-Titelseite mit deutschem Accept-Language-Header ab und
    versucht, den (deutschen) Anzeigetitel aus den eingebetteten JSON-LD-
    Metadaten zu extrahieren. IMDB liefert dabei - sofern eine deutsche AKA
    existiert - meist den deutschen Verleihtitel statt des Originaltitels.

    Gibt None zurück, wenn kein (abweichender) deutscher Titel ermittelt
    werden konnte, sodass der Aufrufer auf den Originaltitel zurückfallen kann.
    """
    url = f"https://www.imdb.com/title/{imdb_id}/"
    headers = {
        "Accept-Language": "de-DE,de;q=0.9",
    }
    try:
        resp = SESSION.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"    [WARN] Konnte deutschen Titel für {imdb_id} nicht laden: {exc}")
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
    Lädt Titel/Jahr zu einer manuell eingegebenen IMDb-ID.

    Reihenfolge (erste erfolgreiche Quelle gewinnt):
      1) OMDb API, falls --omdb-key übergeben wurde.
      2) TMDB API ('find'-Endpoint), falls --tmdb-key übergeben wurde -
         liefert bei vorhandener Übersetzung direkt den deutschen Titel.
      3) Fallback: IMDB-Titelseite wird abgerufen und versucht, Titel/Jahr
         aus den eingebetteten JSON-LD-Metadaten zu lesen. Schlägt auch das
         fehl, wird notdürftig der <title>-Tag der Seite ausgewertet.

    Beide APIs sind deutlich zuverlässiger als das Parsen der IMDB-HTML-
    Seite, da IMDB automatisierte Anfragen zunehmend blockt.
    """
    imdb_id = imdb_id.strip().lower()
    if not re.fullmatch(r"tt\d{6,}", imdb_id):
        print(f"  [WARN] '{imdb_id}' ist keine gültige IMDb-ID (Format: tt1234567).")
        return None

    if omdb_key:
        candidate = omdb_lookup_by_id(imdb_id, omdb_key, timeout=timeout)
        if candidate is not None:
            return candidate
        print("  [WARN] OMDb-Lookup ohne Ergebnis, versuche nächste Quelle ...")

    if tmdb_key:
        candidate = tmdb_lookup_by_imdb_id(imdb_id, tmdb_key, timeout=timeout, language=language)
        if candidate is not None:
            return candidate
        print("  [WARN] TMDB-Lookup ohne Ergebnis, versuche IMDB-Seite als Fallback ...")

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
        print(f"  [WARN] Konnte Titel-Infos zu {imdb_id} nicht laden: {exc}")
        return None

    html = resp.text

    # JSON-LD suchen; das <script>-Tag kann weitere Attribute enthalten
    # (z.B. nonce="..."), daher tolerantes Regex statt exaktem Match.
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
                kind = data.get("@type", "unbekannt")
                return ImdbCandidate(
                    imdb_id=imdb_id, title=title.strip(), year=year, kind=str(kind)
                )
        except json.JSONDecodeError:
            pass

    # Fallback: <title>Filmtitel (Jahr) - IMDb</title>
    title_match = re.search(r"<title>(.*?)</title>", html, re.DOTALL)
    if title_match:
        raw_title = title_match.group(1).strip()
        raw_title = re.sub(r"\s*-\s*IMDb\s*$", "", raw_title)
        year_match = re.search(r"\((\d{4})\)\s*$", raw_title)
        year = year_match.group(1) if year_match else None
        clean_title = re.sub(r"\s*\(\d{4}\)\s*$", "", raw_title).strip()
        if clean_title and clean_title.lower() not in ("imdb", "just a moment..."):
            return ImdbCandidate(imdb_id=imdb_id, title=clean_title, year=year, kind="unbekannt")

    snippet = re.sub(r"\s+", " ", html)[:200]
    print(f"  [WARN] Konnte keine Metadaten für {imdb_id} auf der Seite finden.")
    print(f"         (HTTP {resp.status_code}, Seitenanfang: '{snippet}...')")
    print(
        "         Tipp: IMDB blockt zunehmend automatisierte Anfragen. "
        "Mit '--omdb-key DEIN_KEY' (kostenlos auf https://www.omdbapi.com/apikey.aspx) "
        "wird stattdessen die offizielle OMDb API genutzt."
    )
    return None


def omdb_lookup_by_id(
    imdb_id: str, api_key: str, timeout: float = 10.0
) -> Optional[ImdbCandidate]:
    """Fragt Titel/Jahr zu einer IMDb-ID über die offizielle OMDb API ab."""
    try:
        resp = SESSION.get(
            "https://www.omdbapi.com/",
            params={"i": imdb_id, "apikey": api_key},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"  [WARN] OMDb-Anfrage für {imdb_id} fehlgeschlagen: {exc}")
        return None

    if data.get("Response") != "True":
        print(f"  [WARN] OMDb: {data.get('Error', 'Unbekannter Fehler')} (ID: {imdb_id})")
        return None

    title = data.get("Title")
    if not title:
        return None
    year_raw = data.get("Year", "")
    year_match = re.search(r"\d{4}", year_raw)
    year = year_match.group(0) if year_match else None
    kind = data.get("Type", "unbekannt")

    return ImdbCandidate(imdb_id=imdb_id, title=title, year=year, kind=kind, source="omdb")


def ask_manual_imdb_id(
    omdb_key: Optional[str] = None,
    tmdb_key: Optional[str] = None,
    language: str = DEFAULT_LANGUAGE,
) -> Optional[ImdbCandidate]:
    """Fragt interaktiv nach einer manuell einzugebenden IMDb-ID und lädt deren Daten."""
    while True:
        raw = input(
            "  Keine automatischen Treffer. Bitte IMDb-ID eingeben "
            "(z.B. tt1234567, leer = überspringen): "
        ).strip()
        if not raw:
            return None
        candidate = fetch_imdb_by_id(raw, omdb_key=omdb_key, tmdb_key=tmdb_key, language=language)
        if candidate is not None:
            year_str = candidate.year or "????"
            print(f"  -> Gefunden: {candidate.title} ({year_str}) - {candidate.imdb_id}")
            print(f"     Neuer Name wäre: '{preview_canonical_name(candidate)}'")
            confirm = input("  Übernehmen? [J/n]: ").strip().lower()
            if confirm in ("", "j", "ja", "y", "yes"):
                return candidate
            # bei Ablehnung erneut nach einer ID fragen
        # bei Fehler ebenfalls erneut nach einer ID fragen (oder abbrechen via leere Eingabe)


# ---------------------------------------------------------------------------
# Interaktive Auswahl
# ---------------------------------------------------------------------------

def input_with_timeout(prompt: str, timeout: float, default: str) -> str:
    """
    Wie input(), zeigt dabei aber einen ablaufenden Countdown an ('prompt'
    plus verbleibende Sekunden) und bricht nach 'timeout' Sekunden ohne
    Eingabe ab - dann wird 'default' zurückgegeben.

    'timeout' <= 0 schaltet den Countdown ab (unbegrenztes Warten wie bei
    normalem input()). Ist stdin keine echte Konsole (z.B. Pipe/Umleitung
    bei automatisierten Läufen), macht ein Zeitlimit ebenfalls keinen Sinn
    und wird ignoriert.

    Funktioniert plattformunabhängig: unter Windows über msvcrt, sonst über
    select() auf sys.stdin.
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
        print(f"\r  [TIMEOUT] Keine Eingabe innerhalb von {timeout:.0f}s - verwende '{default}'.{' ' * 20}")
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
        print(f"\r{prompt} (automatisch in {secs_left:>2}s): ", end="", flush=True)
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
            print(f"\r{prompt} (automatisch in {secs_left:>2}s): {buffer}", end="", flush=True)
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
    """Lässt den Nutzer (oder automatisch bei --yes) einen Treffer auswählen."""
    if not candidates:
        print(f"  [WARN] Keine Treffer für '{dirname}' (OMDb/TMDB/IMDB).")
        if auto_yes:
            # Im automatischen Modus keine interaktive Rückfrage.
            return None
        return ask_manual_imdb_id(omdb_key=omdb_key, tmdb_key=tmdb_key, language=language)

    if auto_yes:
        return candidates[0]

    print(f"\n  Ordner: {dirname}")
    for idx, cand in enumerate(candidates[:8], start=1):
        year_str = cand.year or "????"
        print(f"    [{idx}] {cand.title} ({year_str}) - {cand.kind} - [{cand.source}]")
        # Vorschau: so würde der Ordner-/Dateiname aussehen
        print(f"         -> '{preview_canonical_name(cand)}'")
    print("    [0] überspringen / manuell suchen")
    print("    [m] IMDb-ID manuell eingeben")

    while True:
        choice = input_with_timeout(
            "  Auswahl (Enter = 1)", timeout=selection_timeout, default="1"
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
            manual = input("  Alternative Suchanfrage (leer = überspringen): ").strip()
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
        print("  Ungültige Eingabe.")


# ---------------------------------------------------------------------------
# Umbenennungslogik
# ---------------------------------------------------------------------------

def build_canonical_name(candidate: ImdbCandidate) -> str:
    title = sanitize_filename(candidate.title)
    if candidate.year:
        return f"{title} ({candidate.year}) [imdbid-{candidate.imdb_id}]"
    return f"{title} [imdbid-{candidate.imdb_id}]"


# Erkennt einen Ordnernamen, der bereits exakt dem von build_canonical_name()
# erzeugten Ziel-Schema entspricht ('Titel (Jahr) [imdbid-ttXXXXXXX]' bzw.
# ohne Jahr). Bewusst streng (case-sensitive, exaktes Format) - nur Ordner,
# die exakt so aussehen, wie das Skript sie selbst erzeugen würde.
CANONICAL_DIRNAME_PATTERN = re.compile(
    r"^(?P<title>.+?)(?: \((?P<year>\d{4})\))? \[imdbid-(?P<imdb_id>tt\d{6,})\]$"
)


def parse_canonical_dirname(dirname: str) -> Optional[ImdbCandidate]:
    """
    Prüft, ob 'dirname' bereits exakt dem Ziel-Namensschema entspricht, und
    liefert dafür - ganz ohne API-Anfrage - einen passenden ImdbCandidate.

    Damit lassen sich Ordner, die schon korrekt benannt sind (z.B. aus einer
    anderen Quelle importiert oder nach einem Reset des Fortschritts nicht
    mehr im State vermerkt), erkennen und von einer erneuten Suche
    ausnehmen. Eine erneute Suche wäre nicht nur unnötig, sondern auch
    riskant: Liefert sie beim nächsten Lauf einen anderen Treffer als beim
    letzten Mal (z.B. bei mehrdeutigen Titeln), könnte ein bereits
    korrekter Ordner sonst fälschlich auf einen anderen Film umbenannt
    werden.
    """
    match = CANONICAL_DIRNAME_PATTERN.match(dirname)
    if not match:
        return None
    return ImdbCandidate(
        imdb_id=match.group("imdb_id"),
        title=match.group("title"),
        year=match.group("year"),
        kind="unbekannt",
        source="lokal",
    )


def preview_canonical_name(candidate: ImdbCandidate) -> str:
    """
    Erzeugt eine Vorschau des Ordner-/Dateinamens für einen Kandidaten.
    Bei TMDB-Treffern ist die IMDb-ID zu diesem Zeitpunkt noch nicht
    aufgelöst - dann wird ein Platzhalter angezeigt.
    """
    if candidate.imdb_id:
        return sanitize_filename(build_canonical_name(candidate))

    title = sanitize_filename(candidate.title)
    year_part = f" ({candidate.year})" if candidate.year else ""
    return f"{title}{year_part} [imdbid-<wird aufgelöst>]"


def detect_edition(text: str) -> Optional[str]:
    """
    Erkennt eine Schnittfassung/Edition ('Directors Cut', 'Extended Cut',
    'Special Edition', ...) in einem Ordner- oder Dateinamen und liefert
    das kanonische Label zurück, das Jellyfin als Versionsbezeichnung
    angehängt bekommt. None, wenn nichts erkannt wurde.

    Beispiele:
        'Film.Directors.Cut.2019.German'  -> 'Directors Cut'
        'Film (2019) EXTENDED'            -> 'Extended Cut'
        'Film_Special_Edition'            -> 'Special Edition'
    """
    if not text:
        return None
    for regex, label in EDITION_REGEXES:
        if regex.search(text):
            return label
    return None


def detect_resolution(text: str) -> Optional[str]:
    """
    Erkennt ein Auflösungs-Tag ('1080p', '2160p', '4K', ...) und liefert es
    normalisiert zurück. Jellyfin sortiert Versionslabels, die auf 'p'/'i'
    enden, absteigend nach Auflösung.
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
    Baut das Versions-Label für eine Videodatei nach Jellyfin-Schema.

    Die Edition wird zuerst im Dateinamen gesucht (spezifischer), dann im
    Ordnernamen - so bekommt eine Datei 'Film.Directors.Cut.mkv' in einem
    Ordner ohne Zusatz trotzdem ihr Label, und umgekehrt erben alle Dateien
    in einem Ordner 'Film Directors Cut (2019)' dessen Fassung.

    Die Auflösung wird nur angehängt, wenn sie zur Unterscheidung nötig ist
    (mehrere Videodateien im Ordner) - sonst bläht sie den Namen unnötig auf.

    Rückgabe: z.B. 'Directors Cut', '2160p', 'Directors Cut - 2160p'
    oder None, wenn kein Label nötig/erkennbar ist.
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
    Erstellt eine Liste (alter Pfad -> neuer Pfad) für alle Dateien direkt
    im Filmordner (nicht rekursiv in Extras-Unterordnern wie 'trailers/',
    'behind the scenes/' etc. - diese behalten laut Jellyfin-Schema ihre
    eigene Logik und werden unangetastet gelassen).

    Videodateien erhalten zusätzlich ein Versions-Label, wenn eine
    Schnittfassung erkannt wurde ('Directors Cut', 'Extended Cut', ...):

        Movie (2021) [imdbid-tt123] - Directors Cut.mkv

    Wichtig: Der Dateiname muss zeichengenau mit dem Ordnernamen beginnen -
    nur dann gruppiert Jellyfin die Dateien als Versionen desselben Films,
    statt sie als eigenständige Filme zu behandeln.
    """
    renames: list[tuple[Path, Path]] = []
    old_stem_lower = old_dirname.lower()
    base = sanitize_filename(new_dirname)

    # Videodateien vorab sammeln: nur bei mehreren Fassungen im selben Ordner
    # ist die Auflösung als zusätzliches Unterscheidungsmerkmal sinnvoll.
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
            continue  # Extras-Unterordner (trailers, backdrops, ...) unangetastet lassen

        suffix = entry.suffix
        stem = entry.stem  # Dateiname ohne letzte Endung (z.B. "Film.en" bei "Film.en.srt")

        # Von Jellyfin per festem Namen erkannte Extras (trailer.mp4, sample.mkv)
        if stem.lower() in JELLYFIN_FIXED_VIDEO_NAMES:
            continue

        # Bild-/Metadaten-Namen (poster.jpg, cover.png, theme.mp3, movie.jpg ...)
        # nur überspringen, wenn es KEINE Videodatei ist.
        if stem.lower() in JELLYFIN_FIXED_IMAGE_NAMES and suffix.lower() not in VIDEO_EXTENSIONS:
            continue

        if suffix.lower() in VIDEO_EXTENSIONS:
            # --- Videodatei: ggf. Versions-Label nach Jellyfin-Schema anhängen ---
            label = build_version_label(
                stem, old_dirname, include_resolution=multiple_versions
            )

            # Mehrteilige Dateien ('-cd1', '.part2', ...) behalten ihr Suffix,
            # da Jellyfin sie sonst nicht mehr zusammensetzen kann.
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

            # Notlösung bei gleichen Zielnamen: alten Dateinamen als Label nutzen,
            # damit nichts überschrieben wird und die Gruppierung erhalten bleibt.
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

        # --- Nicht-Videodateien (Untertitel, .nfo, ...) ---
        # Beginnt der Dateiname mit dem alten Ordnernamen, den Präfix durch den
        # neuen kanonischen Namen ersetzen und den Rest (Sprach-/Flag-Suffixe)
        # unverändert übernehmen.
        if stem.lower().startswith(old_stem_lower):
            rest = stem[len(old_dirname):]  # z.B. ".de.forced"
            new_name = base + rest + suffix
            used_names.add(new_name.lower())
            renames.append((entry, movie_dir / new_name))
        # alle anderen Dateien (z.B. eigene .nfo mit anderem Namen, Cover-Varianten)
        # werden bewusst nicht angefasst, um nichts Falsches zu überschreiben.

    return renames


def process_directory(
    movie_dir: Path,
    apply: bool,
    auto_yes: bool,
    sleep_seconds: float,
    kodi_cleanup: bool,
    german_title: bool,
    omdb_key: Optional[str] = None,
    tmdb_key: Optional[str] = None,
    language: str = DEFAULT_LANGUAGE,
    selection_timeout: float = DEFAULT_SELECTION_TIMEOUT,
    script: Optional[ShellScriptWriter] = None,
    undo: Optional[UndoLog] = None,
) -> tuple[str, str, str]:
    """
    Verarbeitet einen einzelnen Filmordner.

    Rückgabe: (status, neuer_name, imdb_id) mit status aus:
        'done'    - erfolgreich umbenannt (bzw. im Dry-Run: umbenennbar)
        'skipped' - kein Treffer / vom Nutzer übersprungen
        'error'   - Fehler (z.B. Zielordner existiert bereits)
    """
    old_name = movie_dir.name

    print(f"\n== Verarbeite: '{old_name}' ==")

    if script is not None and script.enabled:
        script.blank()
        script.comment("=" * 60)
        script.comment(f"Film: {old_name}")
        script.comment("=" * 60)

    # 1) Alte Kodi/XBMC-Restordner entfernen (extrathumbs, extrafanart, ...)
    if kodi_cleanup:
        remove_kodi_leftover_dirs(movie_dir, apply=apply, script=script, undo=undo)

    # Ordner, die bereits exakt dem Ziel-Schema entsprechen, werden direkt
    # übernommen - ganz ohne (erneute, ggf. abweichende) Suche. Datei- und
    # Untertitel-Handling laufen trotzdem normal weiter, damit z.B. noch
    # vorhandene 'sub'-Unterordner auch in bereits korrekt benannten Ordnern
    # aufgeräumt werden.
    chosen = parse_canonical_dirname(old_name)
    if chosen is not None:
        print(f"  Ordnername entspricht bereits dem Ziel-Schema ([imdbid-{chosen.imdb_id}]) - überspringe Suche.")
    else:
        query, year = clean_query(old_name)
        print(f"  Such-Query: '{query}'" + (f" (Jahr: {year})" if year else ""))

        # Reihenfolge: OMDb -> TMDB -> IMDB-Suggestion-API (erste Quelle mit
        # Treffern gewinnt), erst danach ggf. manuelle IMDb-ID-Eingabe.
        candidates = gather_candidates(query, year, omdb_key, tmdb_key, language=language)

        # Falls ein Jahr im Ordnernamen erkannt wurde, Treffer mit passendem
        # Jahr nach vorne sortieren (bessere Trefferqualität bei Remakes etc.).
        if year:
            candidates.sort(key=lambda c: 0 if c.year == year else 1)

        chosen = choose_candidate(
            old_name, candidates, auto_yes,
            omdb_key=omdb_key, tmdb_key=tmdb_key, language=language,
            selection_timeout=selection_timeout,
        )
        time.sleep(sleep_seconds)  # kleine Pause, um die APIs zu schonen

        if chosen is None:
            print(f"  -> übersprungen: {old_name}")
            if script is not None and script.enabled:
                script.comment("Kein Treffer / übersprungen - keine Aktion.")
            return ("skipped", "", "")

        # TMDB-Treffer haben zunächst keine imdb_id - erst jetzt auflösen, da
        # für Jellyfin zwingend die IMDb-ID im Ordnernamen benötigt wird.
        if chosen.source == "tmdb" and not chosen.imdb_id:
            if not chosen.tmdb_id or not tmdb_key:
                print("  [FEHLER] TMDB-Treffer ohne auflösbare IMDb-ID. Übersprungen.")
                return ("skipped", "", "")
            resolved_id = tmdb_resolve_imdb_id(chosen.tmdb_id, tmdb_key)
            time.sleep(sleep_seconds)
            if not resolved_id:
                print("  [FEHLER] Konnte keine IMDb-ID zum TMDB-Treffer finden. Übersprungen.")
                return ("skipped", "", "")
            chosen.imdb_id = resolved_id

        # 2) Deutschen Titel bevorzugen, falls vorhanden. TMDB-Treffer wurden
        # bereits mit dem konfigurierten Sprachcode abgefragt und liefern den
        # Titel bei vorhandener Übersetzung meist schon auf Deutsch - hier
        # daher keine zusätzliche Abfrage nötig.
        #
        # Bei allen anderen Quellen (OMDb, IMDB-Suggestion) wird der deutsche
        # Titel bevorzugt über die TMDB-API nachgeladen (sofern ein TMDB-Key
        # vorhanden ist). Das direkte Scrapen der IMDB-Seite (get_german_title)
        # dient nur noch als letzter Rückfall ohne TMDB-Key, da IMDB
        # automatisierte Anfragen mittlerweile zuverlässig blockiert
        # (Status 202 ohne Inhalt statt der erwarteten Seite).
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
                    print(f"  Deutscher Titel gefunden: '{de_title}' (Original: '{chosen.title}')")
                chosen.title = de_title
            else:
                print(f"  Kein deutscher Titel gefunden, verwende Originaltitel: '{chosen.title}'")

    new_dirname = sanitize_filename(build_canonical_name(chosen))
    new_dir_path = movie_dir.parent / new_dirname

    # 3) Dateien im Hauptordner umbenennen
    file_renames = plan_file_renames(movie_dir, old_name, new_dirname)

    # 4) Untertitel aus 'sub'-Unterordnern in den Hauptordner verschieben.
    #    Die geplanten Zielnamen aus (3) werden reserviert, damit es keine
    #    Namenskollisionen gibt.
    reserved = {new_f.name for _old_f, new_f in file_renames}
    sub_moves = plan_sub_folder_moves(movie_dir, new_dirname, reserved_names=reserved)

    # ---- Vorschau ausgeben ----
    print("\n  --- Vorschau ---")
    print(f"  Ordner : '{old_name}'")
    print(f"        -> '{new_dirname}'")

    if sub_moves:
        print("  Untertitel aus Unterordner verschieben:")
        for src, dst, sub_dir in sub_moves:
            rel_src = src.relative_to(movie_dir)
            print(f"    '{rel_src}'  ->  '{dst.name}'")

    if file_renames:
        print("  Dateien umbenennen:")
        for old_f, new_f in file_renames:
            if old_f.name == new_f.name:
                print(f"    '{old_f.name}'  (unverändert)")
            else:
                print(f"    '{old_f.name}'  ->  '{new_f.name}'")

    if not sub_moves and not file_renames:
        print("  (keine Dateiänderungen nötig)")
    print("  ----------------")

    # ---- Bash-Skript-Ausgabe ----
    if script is not None and script.enabled:
        script.comment(f"Ziel: {new_dirname}")
        for src, dst, sub_dir in sub_moves:
            script.mv(src, dst)
        # leere sub-Ordner nach dem Verschieben entfernen
        for sub_dir in sorted({s for _, _, s in sub_moves}):
            script.rmdir_if_empty(sub_dir)
        for old_f, new_f in file_renames:
            if old_f.name != new_f.name:
                script.mv(old_f, new_f)
        if new_dirname != old_name:
            script.mv(movie_dir, new_dir_path)

    if not apply:
        print("  [DRY-RUN] Keine Änderungen vorgenommen.")
        return ("done", new_dirname, chosen.imdb_id)

    if new_dir_path.exists() and new_dir_path != movie_dir:
        print(f"  [FEHLER] Zielordner existiert bereits: '{new_dir_path}'. Übersprungen.")
        return ("error", new_dirname, chosen.imdb_id)

    # ---- Ausführung ----
    # Jede erfolgreiche Aktion wird im Undo-Protokoll vermerkt, damit sich
    # der komplette Lauf per Bash-Skript zurückdrehen lässt.
    if undo is not None and undo.enabled:
        undo.note_movie(old_name, new_dirname)

    # a) Untertitel aus dem sub-Ordner verschieben
    for src, dst, _sub_dir in sub_moves:
        try:
            shutil.move(str(src), str(dst))
            print(f"  -> verschoben: '{src.name}'  =>  '{dst.name}'")
            if undo is not None:
                undo.record_move(src, dst)
        except (OSError, shutil.Error) as exc:
            print(f"  [FEHLER] Konnte '{src.name}' nicht verschieben: {exc}")

    # b) danach leere sub-Ordner entfernen
    for sub_dir in sorted({s for _, _, s in sub_moves}):
        try:
            # rglob-Struktur kann verschachtelte leere Ordner hinterlassen
            for nested in sorted(sub_dir.rglob("*"), reverse=True):
                if nested.is_dir() and not any(nested.iterdir()):
                    nested.rmdir()
            if not any(sub_dir.iterdir()):
                sub_dir.rmdir()
                print(f"  -> leerer Unterordner entfernt: '{sub_dir.name}/'")
                if undo is not None:
                    undo.record_rmdir(sub_dir)
            else:
                print(f"  [INFO] '{sub_dir.name}/' nicht leer, bleibt bestehen.")
        except OSError as exc:
            print(f"  [WARN] Konnte '{sub_dir.name}/' nicht entfernen: {exc}")

    # c) Dateien im Hauptordner umbenennen (noch im alten Ordnerpfad)
    for old_f, new_f in file_renames:
        if old_f.name == new_f.name:
            continue
        try:
            target = movie_dir / new_f.name
            old_f.rename(target)
            if undo is not None:
                undo.record_move(old_f, target)
        except OSError as exc:
            print(f"  [FEHLER] Konnte '{old_f.name}' nicht umbenennen: {exc}")

    # d) zuletzt den Filmordner selbst umbenennen
    if new_dirname != old_name:
        try:
            movie_dir.rename(new_dir_path)
            print(f"  -> umbenannt: '{old_name}'  =>  '{new_dirname}'")
            if undo is not None:
                undo.record_move(movie_dir, new_dir_path)
        except OSError as exc:
            print(f"  [FEHLER] Konnte Ordner nicht umbenennen: {exc}")
            return ("error", new_dirname, chosen.imdb_id)
    else:
        print("  -> Ordnername war bereits korrekt.")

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

    parser = argparse.ArgumentParser(
        prog="movie_renamer.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Benennt Filmordner und -dateien nach dem Jellyfin-Namensschema um.\n"
            "Filmdaten werden bei OMDb, TMDB und IMDB gesucht (in dieser Reihenfolge).\n"
            "\n"
            "Ergebnis:\n"
            "    Movie Name (Jahr) [imdbid-ttXXXXXXX]/\n"
            "        Movie Name (Jahr) [imdbid-ttXXXXXXX].mkv\n"
            "        Movie Name (Jahr) [imdbid-ttXXXXXXX] - Directors Cut.mkv\n"
            "        Movie Name (Jahr) [imdbid-ttXXXXXXX].de.srt\n"
            "\n"
            "Ohne --apply passiert NICHTS: Es wird nur angezeigt, was geschehen wuerde."
        ),
        epilog=(
            "BEISPIELE\n"
            "  movie_renamer.py -d /mnt/nas/filme\n"
            "        Vorschau der naechsten 10 Ordner, ohne etwas zu veraendern.\n"
            "\n"
            "  movie_renamer.py -d /mnt/nas/filme --apply\n"
            "        Die naechsten 10 Ordner wirklich umbenennen (mit Undo-Protokoll).\n"
            "\n"
            "  movie_renamer.py -d /mnt/nas/filme --apply -n 50\n"
            "        50 Ordner in einem Durchgang bearbeiten (0 = alle).\n"
            "\n"
            "  movie_renamer.py -d /mnt/nas/filme --status\n"
            "        Nur anzeigen, wie viele Ordner erledigt bzw. offen sind.\n"
            "\n"
            "  movie_renamer.py -d /mnt/nas/filme --script-out plan.sh\n"
            "        Alle geplanten Aktionen als Bash-Skript speichern statt ausfuehren.\n"
            "\n"
            "  bash undo/undo_lauf-0003_*.sh\n"
            "        Einen kompletten Lauf rueckgaengig machen.\n"
            "\n"
            "API-KEYS (empfohlen, kostenlos)\n"
            "  OMDb: https://www.omdbapi.com/apikey.aspx\n"
            "  TMDB: https://www.themoviedb.org/settings/api\n"
            "\n"
            "  echo 'DEIN_OMDB_KEY' > .config/omdb_api_key\n"
            "  echo 'DEIN_TMDB_KEY' > .config/tmdb_api_key\n"
            "  chmod 600 .config/*_api_key\n"
            "\n"
            "GLOBALE KONFIGURATION\n"
            "  In .config/config.json lassen sich Standardwerte dauerhaft setzen:\n"
            "  'language' (TMDB-Sprachcode), 'batch_size' (Ordner pro Lauf),\n"
            "  'selection_timeout' (Sekunden bis zur automatischen Auswahl von Option 1)\n"
            "  und 'delete_kodi_leftovers' (true/yes zum Loeschen alter Kodi-Restordner,\n"
            "  Standard: aus - false/no).\n"
            "  Die Datei wird beim ersten Start automatisch mit Standardwerten angelegt.\n"
            "  Kommandozeilenargumente (--language, -n/--limit, --selection-timeout,\n"
            "  --delete-kodi-leftovers) haben Vorrang.\n"
            "\n"
            "Ausfuehrliche Dokumentation: siehe README.md neben diesem Skript.\n"
        ),
    )

    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}",
        help="Version anzeigen und beenden.",
    )

    # ---------------- Grundlegendes ----------------
    grp_basic = parser.add_argument_group("Grundlegendes")
    grp_basic.add_argument(
        "-d", "--directory", type=Path, default=Path.cwd(), metavar="PFAD",
        help="Verzeichnis mit den Filmordnern (Standard: aktuelles Verzeichnis).",
    )
    grp_basic.add_argument(
        "--apply", action="store_true",
        help="Aenderungen wirklich durchfuehren. OHNE diesen Schalter: reiner Dry-Run.",
    )
    grp_basic.add_argument(
        "--yes", action="store_true",
        help="Immer den besten Treffer automatisch uebernehmen, keine Rueckfragen (Vorsicht!).",
    )
    grp_basic.add_argument(
        "--fully-automatic", action="store_true",
        help=(
            "Silent-Run: nie auf Benutzereingaben warten, immer automatisch den besten "
            "Treffer verwenden (impliziert --yes). ACHTUNG: kann zu falschen Zuordnungen "
            "fuehren - beim Start erscheint ein deutlicher Warnhinweis. Die Stapelgroesse "
            "(-n/--limit bzw. batch_size aus config.json) gilt unveraendert weiter."
        ),
    )
    grp_basic.add_argument(
        "--status", action="store_true",
        help="Nur den aktuellen Fortschritt anzeigen und beenden.",
    )

    # ---------------- Stapelverarbeitung ----------------
    grp_batch = parser.add_argument_group(
        "Stapelverarbeitung und Fortschritt",
        "Das Skript merkt sich, welche Ordner erledigt sind, und macht beim "
        "naechsten Aufruf dort weiter. Fortschritt wird nur mit --apply gespeichert.",
    )
    grp_batch.add_argument(
        "-n", "--limit", type=int, default=default_batch_size, metavar="ANZAHL",
        help=(
            f"Ordner pro Aufruf (Standard: {default_batch_size}, aus config.json "
            "bzw. eingebauter Vorgabe; 0 = alle auf einmal)."
        ),
    )
    grp_batch.add_argument(
        "--state-file", type=Path, default=DEFAULT_STATE_FILE, metavar="DATEI",
        help=f"Datei fuer den Fortschritt (Standard: {DEFAULT_STATE_FILE}).",
    )
    grp_batch.add_argument(
        "--reset-state", action="store_true",
        help="Fortschritt fuer dieses Verzeichnis verwerfen und von vorn beginnen.",
    )
    grp_batch.add_argument(
        "--ignore-state", action="store_true",
        help="Fortschritt fuer diesen einen Lauf ignorieren, ohne ihn zu loeschen.",
    )
    grp_batch.add_argument(
        "--skip-failed", action="store_true",
        help="Zuvor erfolglose Ordner nicht erneut versuchen (Standard: erneut versuchen).",
    )

    # ---------------- Umbenennung ----------------
    grp_rename = parser.add_argument_group("Verhalten beim Umbenennen")
    grp_rename.add_argument(
        "--delete-kodi-leftovers",
        action=argparse.BooleanOptionalAction, default=default_delete_kodi_leftovers,
        help=(
            "Alte Kodi/XBMC-Ordner (extrathumbs, extrafanart, ...) loeschen. "
            f"Standard: {'ja' if default_delete_kodi_leftovers else 'nein'}, aus "
            "config.json ('delete_kodi_leftovers': true/yes) bzw. eingebauter Vorgabe "
            "(sicherheitshalber AUS). Gelöschte Ordner sind nicht wiederherstellbar. "
            "Mit --no-delete-kodi-leftovers explizit deaktivieren."
        ),
    )
    grp_rename.add_argument(
        "--no-german-title", action="store_true",
        help="Originaltitel verwenden statt den deutschen Titel zu bevorzugen.",
    )
    grp_rename.add_argument(
        "--sleep", type=float, default=0.5, metavar="SEK",
        help="Pause zwischen den API-Anfragen in Sekunden (Standard: 0.5).",
    )
    grp_rename.add_argument(
        "--language", type=str, default=default_language, metavar="SPRACHCODE",
        help=(
            f"Sprachcode für TMDB-Abfragen, z.B. 'de-DE' oder 'en-US' "
            f"(Standard: {default_language}, aus config.json bzw. eingebauter Vorgabe)."
        ),
    )
    grp_rename.add_argument(
        "--selection-timeout", type=float, default=default_selection_timeout, metavar="SEK",
        help=(
            "Wartezeit auf eine Eingabe bei der Treffer-Auswahl, danach wird automatisch "
            f"Option 1 verwendet (Standard: {default_selection_timeout:.0f}, aus config.json "
            "bzw. eingebauter Vorgabe; 0 = unbegrenzt warten)."
        ),
    )

    # ---------------- API-Keys ----------------
    grp_api = parser.add_argument_group(
        "API-Keys",
        "Ohne Angabe wird automatisch gesucht in: .config/<name>_api_key im "
        "Projektverzeichnis, <name>_api_key.txt neben dem Skript, der "
        "Umgebungsvariable OMDB_API_KEY/TMDB_API_KEY sowie ~/.<name>_api_key.",
    )
    grp_api.add_argument(
        "--omdb-key", type=str, default=None, metavar="KEY",
        help="OMDb API-Key direkt angeben.",
    )
    grp_api.add_argument(
        "--omdb-key-file", type=Path, default=None, metavar="DATEI",
        help="Datei, aus der der OMDb-Key gelesen wird.",
    )
    grp_api.add_argument(
        "--tmdb-key", type=str, default=None, metavar="KEY",
        help="TMDB API-Key (v3 auth) direkt angeben.",
    )
    grp_api.add_argument(
        "--tmdb-key-file", type=Path, default=None, metavar="DATEI",
        help="Datei, aus der der TMDB-Key gelesen wird.",
    )

    # ---------------- Protokolle ----------------
    grp_log = parser.add_argument_group("Protokolle und Undo")
    grp_log.add_argument(
        "--undo-dir", type=Path, default=DEFAULT_UNDO_DIR, metavar="PFAD",
        help=(
            "Ablage der Undo-Protokolle. Pro Lauf entsteht ein Bash-Skript mit "
            f"Lauf-Nummer und Zeitstempel (Standard: {DEFAULT_UNDO_DIR})."
        ),
    )
    grp_log.add_argument(
        "--no-undo-log", action="store_true",
        help="Kein Undo-Protokoll schreiben (nicht empfohlen).",
    )
    grp_log.add_argument(
        "--script-out", type=Path, default=None, metavar="DATEI",
        help=(
            "Alle geplanten Aktionen als ausfuehrbares Bash-Skript speichern. "
            "Mit oder ohne --apply kombinierbar."
        ),
    )

    return parser.parse_args()


def ensure_project_dirs() -> None:
    """
    Legt die Projektunterverzeichnisse '.config' und 'undo' an, falls sie
    noch fehlen. So funktioniert das Skript direkt nach dem Auspacken, ohne
    dass die Struktur von Hand erzeugt werden muss.
    """
    for directory in (CONFIG_DIR, UNDO_DIR):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"[WARN] Konnte '{directory}' nicht anlegen: {exc}")


def main() -> None:
    ensure_project_dirs()
    config = load_config(DEFAULT_CONFIG_FILE)
    args = parse_args(config)
    base_dir: Path = args.directory.resolve()

    if not base_dir.is_dir():
        print(f"[FEHLER] '{base_dir}' ist kein gültiges Verzeichnis.")
        sys.exit(1)

    state = StateStore(args.state_file, base_dir)

    if args.reset_state:
        state.reset_library()
        state.save()
        print(f"Fortschritt für '{base_dir}' zurückgesetzt.")
        if not args.status:
            print("Starte nun von vorn.\n")

    subdirs = sorted(p for p in base_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not subdirs:
        print(f"Keine Unterverzeichnisse in '{base_dir}' gefunden.")
        return

    # ---- Offene Ordner ermitteln ----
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

    # ---- Statusanzeige ----
    print(f"Verzeichnis      : {base_dir}")
    print(f"Sprache (TMDB)   : {args.language}")
    timeout_info = (
        f"{args.selection_timeout:.0f}s" if args.selection_timeout > 0 else "aus (unbegrenzt)"
    )
    print(f"Auswahl-Timeout  : {timeout_info}")
    print(f"Ordner insgesamt : {len(subdirs)}")
    print(f"Bereits erledigt : {done_count}")
    if skipped_count:
        hinweis = "werden erneut versucht" if not args.skip_failed else "werden übersprungen"
        print(f"Früher übersprungen: {skipped_count} ({hinweis})")
    print(f"Noch offen       : {len(pending)}")

    if args.status:
        print(f"\nZustandsdatei: {args.state_file}")
        print(f"Bisherige Läufe: {state.data.get('run_counter', 0)}")
        return

    if not pending:
        print("\nAlles erledigt - nichts mehr zu tun.")
        print("Mit '--reset-state' kann von vorn begonnen werden.")
        return

    # ---- Auf Stapelgröße begrenzen ----
    batch = pending if args.limit <= 0 else pending[: args.limit]

    # ---- API-Keys ermitteln ----
    omdb_key = load_api_key(
        args.omdb_key, "OMDB_API_KEY", OMDB_KEY_FILES, args.omdb_key_file, label="OMDb"
    )
    tmdb_key = load_api_key(
        args.tmdb_key, "TMDB_API_KEY", TMDB_KEY_FILES, args.tmdb_key_file, label="TMDB"
    )
    if not omdb_key:
        print("  [INFO] Kein OMDb-Key gefunden - OMDb wird übersprungen.")
    if not tmdb_key:
        print("  [INFO] Kein TMDB-Key gefunden - TMDB wird übersprungen.")

    # ---- Lauf-Nummer vergeben, Undo-Protokoll vorbereiten ----
    run_number = state.next_run_number()
    started_stamp = time.strftime("%Y-%m-%d_%H-%M-%S")

    undo_path: Optional[Path] = None
    if args.apply and not args.no_undo_log:
        undo_path = args.undo_dir / f"undo_lauf-{run_number:04d}_{started_stamp}.sh"
    undo = UndoLog(undo_path, run_number)

    script = ShellScriptWriter(args.script_out)

    auto_yes = args.yes or args.fully_automatic

    print(f"\nLauf-Nummer      : {run_number}")
    print(f"Startzeit        : {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Modus            : {'ANWENDEN (--apply)' if args.apply else 'DRY-RUN (nichts wird verändert)'}")
    print(f"In diesem Lauf   : {len(batch)} von {len(pending)} offenen Ordnern")
    if script.enabled:
        print(f"Bash-Skript      : {args.script_out}")
    if undo.enabled:
        print(f"Undo-Protokoll   : {undo_path}")

    if args.fully_automatic:
        print("\n" + "!" * 70)
        print("!! WARNUNG: --fully-automatic aktiv (Silent-Run)")
        print("!!")
        print("!! Es wird NIE auf Benutzereingaben gewartet - bei jedem Ordner wird")
        print("!! automatisch der erste Suchtreffer uebernommen, auch bei mehrdeutigen")
        print("!! oder unsicheren Treffern (z.B. gleichnamige Filme/Remakes/Serien).")
        print("!! Das kann zu FALSCHEN Zuordnungen fuehren! Pruefe das Ergebnis danach")
        print("!! unbedingt, oder nutze vorher einen Dry-Run (ohne --apply) zur Kontrolle.")
        print("!!")
        print(f"!! Die Stapelgroesse gilt weiterhin: {len(batch)} von {len(pending)} offenen Ordnern.")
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

            # Fortschritt nur bei echten Änderungen dauerhaft merken - im
            # Dry-Run soll der nächste Lauf dieselben Ordner erneut zeigen.
            if args.apply:
                if status == "done":
                    state.mark_done(old_name, new_name, run_number, imdb_id)
                elif status == "skipped":
                    state.mark_skipped(old_name, "kein Treffer / übersprungen", run_number)
                # 'error' wird bewusst NICHT gemerkt, damit es erneut versucht wird.
                state.save()  # nach jedem Film sichern (Abbruch-/Absturzsicher)

    except KeyboardInterrupt:
        print("\n\nAbgebrochen durch Nutzer.")
    finally:
        if args.apply:
            state.save()
        script.write()
        written = undo.write()

        # ---- Abschlussbericht ----
        print("\n" + "=" * 60)
        print(f"Lauf {run_number} beendet um {time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"  Bearbeitet   : {processed}")
        print(f"  Umbenannt    : {results.get('done', 0)}")
        print(f"  Übersprungen : {results.get('skipped', 0)}")
        if results.get("error"):
            print(f"  Fehler       : {results['error']}")

        rest = len(pending) - processed
        if rest > 0:
            print(f"\nNoch offen: {rest} Ordner.")
            print("Einfach denselben Befehl erneut aufrufen, um weiterzumachen.")
        elif args.apply:
            print("\nAlle Ordner abgearbeitet.")

        if written:
            print(f"\nUndo-Protokoll: {written}")
            print(f"Diesen Lauf rückgängig machen mit:  bash {written}")

        if not args.apply:
            print("\nHinweis: Dies war ein Dry-Run - es wurde nichts verändert")
            print("und kein Fortschritt gespeichert. Mit '--apply' wirklich umbenennen.")


if __name__ == "__main__":
    main()
