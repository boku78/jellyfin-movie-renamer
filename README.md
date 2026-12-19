# movie_renamer.py & series_renamer.py

Two sibling command-line scripts that rename a media library to the [Jellyfin naming scheme](https://jellyfin.org/docs/general/server/media/movies): **[movie_renamer.py](#movie_renamerpy)** for movies (OMDb/TMDB/IMDB) and **[series_renamer.py](#series_renamerpy)** for TV series (TheTVDB). They share one project directory, one `config.json`, and the same general behavior - dry-run by default, batch processing with persistent per-directory progress, undo logs, optional junk cleanup.

> **Nothing happens by default.** Without `--apply` either script runs as a pure dry run and only shows what would happen.

---

## Support

Like the scripts? I'd appreciate a coffee:

<a href="https://www.buymeacoffee.com/boku78" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-blue.png" alt="Buy Me a Coffee" style="height: 60px !important;width: 217px !important;" ></a>

---

## Contents

- [Installation](#installation)
- [Global configuration](#global-configuration)
- [Setting up API keys](#setting-up-api-keys)
- [Batch processing and progress](#batch-processing-and-progress)
- [Undo – reverting changes](#undo--reverting-changes)
- [Mounting a NAS via CIFS (WSL/Ubuntu)](#mounting-a-nas-via-cifs-wslubuntu)
- [Troubleshooting](#troubleshooting)
- [movie_renamer.py](#movie_renamerpy)
- [series_renamer.py](#series_renamerpy)

---

## Installation

Requires Python 3.9 or newer.

```bash
pip install requests
chmod +x movie_renamer.py series_renamer.py
```

Syntax check after transferring the files (recommended if copied via copy & paste):

```bash
python3 -m py_compile renamer_common.py movie_renamer.py series_renamer.py && echo "Files are OK"
```

### Project structure

All data lives in the project directory - nothing is stored in the home directory. This lets the project be moved, copied, or backed up without leaving configuration behind.

```
movie_rename/
├── movie_renamer.py       movie script
├── series_renamer.py      TV series script
├── renamer_common.py      shared infrastructure (required by both scripts)
├── README.md               this file
├── .config/                API keys, configuration, and progress
│   ├── omdb_api_key
│   ├── tmdb_api_key
│   ├── tvdb_api_key
│   ├── config.json         global settings, shared by both scripts
│   └── state/               one progress file per directory
│       ├── movies-3f9a2b1c4d5e.json         (movie_renamer.py)
│       └── series/
│           └── shows-81291a3725c7.json      (series_renamer.py)
└── undo/                    undo logs, one bash script per run (both scripts share this folder)
    ├── undo_run-0001_2026-05-14_20-31-07.sh
    └── undo_run-0002_2026-05-14_21-07-33.sh
```

`renamer_common.py` must sit next to both scripts - they import shared code from it and won't run without it. `.config/` and `undo/` are created automatically on first run.

> **Tip:** if you keep the project under Git, make sure `*_api_key` and `.config/state/` are in `.gitignore` - they hold API keys in plain text and local progress data. `.config/config.json` itself is safe to version (no secrets in it). This repo's own `.gitignore` is already set up this way.

---

## Global configuration

On first run, either script creates the shared `.config/config.json` with default values (both scripts read the same file, and each fills in only the keys it needs - unrecognized keys are left untouched):

```json
{
  "language": "de-DE",
  "batch_size": 10,
  "selection_timeout": 8,
  "delete_kodi_leftovers": false,
  "delete_release_junk": false
}
```

| Key | Meaning | Corresponding CLI option |
|---|---|---|
| `language` | Query/display language for movie or series metadata. Defaults to German (`de-DE`); change it here to switch the metadata language for both scripts | `--language` |
| `batch_size` | Folders processed per run by default | `-n`, `--limit` |
| `selection_timeout` | Seconds to wait for input during match selection before automatically using option 1 (`0` = wait indefinitely) | `--selection-timeout` |
| `delete_kodi_leftovers` | Whether old Kodi/XBMC leftover folders may be deleted (`true`/`"yes"` to enable; default: off, since it's not reversible) | `--delete-kodi-leftovers` |
| `delete_release_junk` | Whether scene/P2P-release junk (`proof`/`sample`/`screens`/`screenshots` folders, `.nfo` files) may be deleted (`true`/`"yes"` to enable; default: off, since it's not reversible) | `--delete-release-junk` |

The file can be edited directly to permanently set different defaults. Command-line arguments always take precedence over `config.json`.

```bash
# Permanently switch to original (English) titles for both scripts
sed -i 's/"de-DE"/"en-US"/' .config/config.json

# Override once for a single run, without changing config.json
python3 movie_renamer.py -d /mnt/nas/movies --language en-US -n 25
```

> For movies, `language` only controls the TMDB query. The separate preference for German titles on OMDb/IMDB matches (see [German titles](#german-titles)) runs independently of it and is disabled with `--no-german-title`. For series, `language` controls TheTVDB queries directly (mapped internally to TheTVDB's short language codes), and the same `--no-german-title` flag disables the translated-title lookup.

---

## Setting up API keys

All keys are free. OMDb/TMDB are considerably more reliable than scraping the IMDB website, which increasingly blocks automated access; TheTVDB is required for `series_renamer.py` (there's no keyless fallback for series matching, only the already-correct-folder shortcut works without it).

| Service | Used by | Get a key | Benefit |
|---|---|---|---|
| **OMDb** | movie_renamer.py | <https://www.omdbapi.com/apikey.aspx> | First search source, very fast |
| **TMDB** | movie_renamer.py | <https://www.themoviedb.org/settings/api> | Second source, returns German titles directly |
| **TheTVDB** | series_renamer.py | <https://thetvdb.com/api-information> | Series/episode data - Jellyfin's own preferred source for shows |

```bash
cd movie_rename
echo 'YOUR_OMDB_KEY' > .config/omdb_api_key
echo 'YOUR_TMDB_KEY' > .config/tmdb_api_key
echo 'YOUR_TVDB_KEY' > .config/tvdb_api_key
chmod 600 .config/*_api_key
```

> **OMDb note:** the key is exactly 8 characters long and must be **activated** via the link in the confirmation email. Without activation the API permanently responds with `401 Unauthorized`.

> **TheTVDB note:** unlike OMDb/TMDB, TheTVDB doesn't accept the key directly on every request - `series_renamer.py` exchanges it for a temporary bearer token once at the start of each run (`tvdb_login()`). If the key is wrong or the exchange fails, the script logs a warning and falls back to only handling folders that already match the target naming scheme.

Test whether the OMDb key works:

```bash
curl -s "https://www.omdbapi.com/?i=tt0133093&apikey=$(cat .config/omdb_api_key)"
```

### Search order for key sources

Same order for all three keys (`--omdb-key`/`--tmdb-key`/`--tvdb-key` and their `*-key-file` counterparts):

1. Command line (e.g. `--tvdb-key`)
2. Explicit file (e.g. `--tvdb-key-file`)
3. **`.config/<name>_api_key`** in the project directory
4. `<name>_api_key.txt` next to the script
5. Environment variable (e.g. `TVDB_API_KEY`)
6. `~/.<name>_api_key` (fallback)
7. `~/.config/movie_rename/<name>_api_key`
8. `./.​<name>_api_key`

Key files may contain comment lines (`#`) and `KEY=value` lines, so a shared `.env` file can also be used.

---

## Batch processing and progress

> **Full check on every run:** each run first checks *all* folders offline (no API calls) against the target scheme - folder name, file names, season folders/episode tags, `sub` folders and (if enabled) junk. Only folders that don't conform are processed and counted against the batch size; conforming ones are never touched again, even without a state file. `--ignore-state` forces processing of every folder.

By default, **10 folders** are processed per run (configurable via `batch_size` in [`.config/config.json`](#global-configuration) or `-n`/`--limit`). Progress is saved after every single item, so it's crash- and interrupt-safe.

```
Run 1:  12 open  →  10 processed  →  "Still open: 2 folders"
Run 2:  2 open   →  2 processed
Run 3:  "All done – nothing left to do."
```

Finished items are recorded under both the old **and** new folder name, so they don't show up again after being renamed. Skipped folders (no match) are retried by default on every run - permanently left out with `--skip-failed`.

**No progress is saved in a dry run**, so a preview can be repeated as often as needed.

### One state file per directory (and per script)

Each directory passed via `-d`/`--directory` gets its **own** state file under `.config/state/`, named after its last path segment plus a short hash of the full path (e.g. `movies-3f9a2b1c4d5e.json`) - so different libraries never share progress or interfere with each other. `series_renamer.py` keeps its state files in a `series/` subfolder (`.config/state/series/...`), so even pointing both scripts at the *same* directory can never mix up their progress. Override the location for a single run with `--state-file`.

> **Upgrading `movie_renamer.py` from an older version:** versions before 1.6.0 kept a single shared `.config/state.json` with one entry per directory. The first run against a given directory after upgrading automatically migrates that directory's existing `done`/`skipped` entries into its new per-directory file (`[INFO] Migrated existing progress from legacy state.json to: ...`); nothing needs to be done by hand. `series_renamer.py` is new and has no legacy format to migrate from.

---

## Undo – reverting changes

Every run with `--apply` writes a bash script with a run number and timestamp (both scripts share the `undo/` folder; the log header names which script generated it):

```
undo/undo_run-0003_2026-05-14_21-07-33.sh
```

Head of the log:

```bash
# UNDO LOG - generated by movie_renamer.py
#
# Run number  : 3
# Started     : 2026-05-14 21:07:33
# Finished    : 2026-05-14 21:09:02
# Movies      : 10
```

Revert an entire run:

```bash
bash undo/undo_run-0003_2026-05-14_21-07-33.sh
```

The commands are in **reverse order**: since renaming touches files first and folders last, undoing it must reverse that - folders (and, for series, season folders) get renamed back before their contents. Moved subtitles move back into their `sub` folder, which is recreated for that purpose.

**Only exception:** deleted Kodi leftover folders and deleted scene/P2P-release junk cannot be restored. They're listed as a comment in the log header, so it stays traceable what was removed.

### Alternative: pre-generated script instead of immediate execution

With `--script-out`, all actions are written into a bash script instead of being executed. This lets every single command be reviewed beforehand and adjusted if needed:

```bash
python3 movie_renamer.py -d /mnt/nas/movies --script-out plan.sh
less plan.sh          # review
bash plan.sh          # run
```

---

## Mounting a NAS via CIFS (WSL/Ubuntu)

```bash
sudo apt install cifs-utils
sudo mkdir -p /mnt/nas/movies

sudo tee /etc/nas-credentials > /dev/null <<'EOF'
username=YOUR_NAS_USER
password=YOUR_PASSWORD
domain=WORKGROUP
EOF
sudo chmod 600 /etc/nas-credentials

sudo mount -t cifs //NAS-IP/Movies /mnt/nas/movies \
  -o credentials=/etc/nas-credentials,vers=3.0,iocharset=utf8,\
uid=$(id -u),gid=$(id -g),file_mode=0777,dir_mode=0777
```

Permanently in `/etc/fstab`:

```
//NAS-IP/Movies /mnt/nas/movies cifs credentials=/etc/nas-credentials,vers=3.0,iocharset=utf8,uid=1000,gid=1000,file_mode=0777,dir_mode=0777,_netdev,x-systemd.automount 0 0
```

**Important options:**

- `iocharset=utf8` – without this there are problems with accented/special characters in titles
- `uid`/`gid` – otherwise everything belongs to `root` and the script isn't allowed to rename
- `file_mode`/`dir_mode` – CIFS doesn't have real Unix permissions

The characters removed by both scripts (`< > : " / \ | ? *`) are exactly the ones SMB shares don't allow either - so this lines up nicely.

---

## Troubleshooting

### `SyntaxError: unterminated string literal`

A file got corrupted while being transferred (typical with copy & paste into `nano`/`vim` with auto-indent). Re-transfer the file(s) and check them:

```bash
python3 -m py_compile renamer_common.py movie_renamer.py series_renamer.py && echo OK
```

Set `:set paste` before pasting into `vim`, or better, download the files directly and copy them into WSL:

```bash
cp /mnt/c/Users/YOUR_USER/Downloads/*.py ~/movie_rename/
```

### `ModuleNotFoundError: No module named 'renamer_common'`

`renamer_common.py` isn't next to the script you ran, or you copied `movie_renamer.py`/`series_renamer.py` out on their own. Both scripts need `renamer_common.py` in the same directory.

### `401 Unauthorized` from OMDb

The key isn't activated (check the confirmation email) or is incomplete - it must be exactly 8 characters:

```bash
wc -c .config/omdb_api_key    # should give 8 or 9
cat -A .config/omdb_api_key   # ^M at the end = Windows line ending
```

The script keeps running regardless and falls back to TMDB.

### `series_renamer.py` says "No TheTVDB session"

Either no key was found, or the login exchange failed (wrong key, or a network/TheTVDB outage). Check `.config/tvdb_api_key` exists and contains just the key, and try `--tvdb-key` directly to rule out a file-lookup issue. Without a session, only folders already matching the target scheme (`Title (Year) [tvdbid-XXXXXX]`) are still processed.

### No matches despite the title existing

Common with mixed-language folder names (e.g. `A.Quiet.Place.Tag.Eins`). OMDb knows almost only original titles - a TMDB key with `language=de-DE` helps a lot here. Alternatively enter the ID manually when the script asks for it, or choose `[m]` in the match list.

### `Device or resource busy` while renaming

Jellyfin or another client is currently accessing the file. The script reports the error but doesn't abort - just rerun it later.

### Renaming only the case fails

CIFS shares are case-insensitive like Windows. If that happens, an intermediate step via a temporary name helps.

---

## movie_renamer.py

Renames movie folders and files. Movie data is looked up via **OMDb**, **TMDB**, and **IMDB** (in that order); German titles are preferred by default (configurable).

> **Plex/Kodi:** the base format `Title (Year)` scrapes just fine in Plex and Kodi too. The additional `[imdbid-ttXXXXXXX]` tag is **Jellyfin-specific**, though - Plex expects `{imdb-ttXXXXXXX}` instead (curly braces), and Kodi doesn't use a filename tag for this at all, relying on a `.nfo` file instead. So this script is only partially, or not directly, suited for Plex or Kodi.

```
Before                                    After
──────────────────────────────────────    ─────────────────────────────────────────────────
Blade.Runner.Directors.Cut.1982.German/   Blade Runner (1982) [imdbid-tt0083658]/
├── Blade.Runner.Directors.Cut.1982.mkv   ├── Blade Runner (1982) [imdbid-tt0083658] - Directors Cut.mkv
├── sub/                                  ├── Blade Runner (1982) [imdbid-tt0083658].de.srt
│   ├── German.srt                        ├── Blade Runner (1982) [imdbid-tt0083658].en.srt
│   └── English.srt                       └── poster.jpg
├── extrathumbs/
└── poster.jpg
```

### Quick start

```bash
# 1. Preview the first 10 folders – changes nothing
python3 movie_renamer.py -d /mnt/nas/movies

# 2. If the preview looks right: actually rename
python3 movie_renamer.py -d /mnt/nas/movies --apply

# 3. Repeat the same command until everything is done
python3 movie_renamer.py -d /mnt/nas/movies --apply

# In between: how far along am I?
python3 movie_renamer.py -d /mnt/nas/movies --status
```

A full option overview with examples is available via:

```bash
python3 movie_renamer.py --help
```

### Features

#### Title search

If a folder name already matches the target scheme exactly (`Title (Year) [imdbid-ttXXXXXXX]`), it's used directly - **with no repeated search at all**. This saves API calls and prevents an already-correct folder from accidentally being renamed to a different movie by a differing search (e.g. for ambiguous titles). File and subtitle handling still run normally, so e.g. any remaining `sub` subfolders get cleaned up even in already correctly named folders.

Otherwise, the folder name is cleaned of release tags (`1080p`, `BluRay`, `x264`, group names, ...) and the release year is extracted. It's then searched via OMDb → TMDB → IMDB; the first source with matches wins. If a source finds nothing with the year filter, it automatically searches again without the year.

Movies that are **themselves named after a year** (`1917`, `1984`, `2001: A Space Odyssey`) are handled correctly: a number at the start of the folder name is treated as part of the title, not as the release year.

If no source finds anything, the **IMDb ID can be entered manually** (`tt1234567`). OMDb → TMDB → IMDB are queried in order for that too.

During match selection, a countdown shows the remaining time; if there's no input, **option 1** (best match) is automatically used once it runs out. Default: 8 seconds, configurable via `selection_timeout` in [`config.json`](#global-configuration) or `--selection-timeout` (`0` = wait indefinitely).

#### German titles

TMDB matches are queried directly with the configured language code (default `language=de-DE`, see [Global configuration](#global-configuration) or `--language`) and return the title in that language with no extra effort. For OMDb and IMDB matches, the IMDB title page is additionally fetched with a German `Accept-Language` header. If there's no German title, the original title is used.

Can be disabled with `--no-german-title`.

#### Cuts (Multiple Versions)

If the folder or file name contains a cut, it's appended as a label to the **video file** per the Jellyfin *Multiple Versions* section - the folder name stays clean:

```
Alien (1979) [imdbid-tt0078748]/
├── Alien (1979) [imdbid-tt0078748] - Directors Cut - 2160p.mkv
├── Alien (1979) [imdbid-tt0078748] - Theatrical Cut - 1080p.mkv
└── Alien (1979) [imdbid-tt0078748].de.srt
```

Detected among others: Directors Cut (also `Director's Cut`, `DC`, `DirCut`), Extended Cut, Special/Ultimate/Collectors/Limited/Anniversary Edition, Unrated, Theatrical Cut, Final Cut, Redux, Remastered, Restored, Uncut, Open Matte, IMAX, Fan Edit, as well as the German terms Kinofassung, Langfassung, and ungeschnitten. Case and separators don't matter.

The resolution is only added if there are multiple video files in the same folder - Jellyfin sorts labels ending in `p`/`i` in descending order, so the highest resolution is preselected.

The list can be extended in the script under `EDITION_PATTERNS`; the order there decides in case of ambiguity.

#### Silent run (`--fully-automatic`)

For unattended runs (e.g. via cron), `--fully-automatic` **never** waits for input - for every folder, the first search match is used immediately and automatically (equivalent to `--yes`, but without even showing the match list). A clearly visible warning block appears on startup. (`series_renamer.py` has the identical flag and behavior.)

> ⚠️ **This can lead to incorrect matches**, especially for ambiguous titles (remakes, series with similar names, generic titles like `1917` or `1984`). Before using it in production, first run a dry run (without `--apply`) to check what the script would do.

The batch size (`-n`/`--limit` or `batch_size` from `config.json`) still applies **unchanged** - even in a silent run, only the configured number of folders is processed per call.

```bash
# Definitely dry-run first to check what would happen:
python3 movie_renamer.py -d /mnt/nas/movies --fully-automatic

# Only then apply unattended, e.g. via cron:
python3 movie_renamer.py -d /mnt/nas/movies --apply --fully-automatic -n 20
```

#### Subtitles from `sub` folders

Subfolders named `sub`, `subs`, `subtitle`, `subtitles`, or `untertitel` are resolved: the files move into the movie folder and get the movie's name plus a detected language and flag suffix.

```
sub/2_German.srt      →  Movie (2019) [imdbid-tt123].de.srt
sub/eng.sdh.srt       →  Movie (2019) [imdbid-tt123].en.sdh.srt
sub/German.forced.srt →  Movie (2019) [imdbid-tt123].de.forced.srt
```

Detected languages: de, en, fr, es, it, nl, pt, ru, ja, tr, pl, as well as the flags `forced`, `sdh`, `cc`, and `default`. Name collisions get numbered, and the empty folder is removed afterward.

#### Removing old Kodi leftovers / scene-release junk

Folders from old Kodi/XBMC installations (`extrathumbs`, `extrafanart`, `.actors`, `.thumbs`, `metadata`, `@eaDir`, ...) and common scene/P2P-release junk (`proof`, `sample`, `screens`, `screenshots` folders, `.nfo` files) can optionally be deleted. **Off by default** (safe default) - enable via `config.json` or `--delete-kodi-leftovers`/`--delete-release-junk`. Shared with `series_renamer.py`, see [Global configuration](#global-configuration) for the config keys.

> ⚠️ Deleted files/folders are **not recoverable** - not even via the undo log. Run a dry run first to check what would be affected.

#### Left untouched

Files with fixed Jellyfin names: `poster`, `folder`, `cover`, `backdrop`, `fanart`, `banner`, `logo`, `landscape`, `thumb`, `theme`, `disc`, `clearart`, among others, as well as `trailer` and `sample`. Extras subfolders (`trailers/`, `behind the scenes/`, ...) are also left unchanged.

Exception: `movie.jpg` stays as the poster, `movie.avi` gets renamed as a video file.

### All options

#### Basics

| Option | Meaning |
|---|---|
| `-d`, `--directory PATH` | Directory containing the movie folders (default: current directory) |
| `--apply` | Actually make the changes. Without this flag: dry run |
| `--yes` | Always automatically take the best match, no follow-up questions |
| `--fully-automatic` | Silent run: never wait for input (implies `--yes`), with a clear warning on startup – see [Silent run](#silent-run---fully-automatic) |
| `--status` | Just show the progress and exit |
| `--version` | Show the version |
| `-h`, `--help` | Help with all options and examples |

#### Batch processing and progress

| Option | Meaning |
|---|---|
| `-n`, `--limit COUNT` | Folders per run (default: `batch_size` from `config.json`, otherwise 10; `0` = all) |
| `--state-file FILE` | File for the progress state (default: one auto-generated file per directory under `.config/state/`) |
| `--reset-state` | Discard the progress for this directory |
| `--ignore-state` | Ignore the progress for one run, without deleting it |
| `--skip-failed` | Don't retry previously unsuccessful folders |

#### Renaming behavior

| Option | Meaning |
|---|---|
| `--delete-kodi-leftovers` / `--no-delete-kodi-leftovers` | Delete or don't delete Kodi leftover folders (default: `delete_kodi_leftovers` from `config.json`, otherwise off) |
| `--delete-release-junk` / `--no-delete-release-junk` | Delete or don't delete scene/P2P-release junk (proof/sample/screens folders, `.nfo` files) (default: `delete_release_junk` from `config.json`, otherwise off) |
| `--no-german-title` | Use the original title instead of the German title |
| `--sleep SEC` | Pause between API requests (default: 0.5) |
| `--language LANGCODE` | Language code for TMDB queries (default: `language` from `config.json`, otherwise `de-DE`) |
| `--selection-timeout SEC` | Wait time during match selection, after which option 1 is used automatically (default: `selection_timeout` from `config.json`, otherwise 8; `0` = unlimited) |

#### API keys

| Option | Meaning |
|---|---|
| `--omdb-key KEY` | Provide the OMDb key directly |
| `--omdb-key-file FILE` | File containing the OMDb key |
| `--tmdb-key KEY` | Provide the TMDB key directly |
| `--tmdb-key-file FILE` | File containing the TMDB key |

#### Logs and undo

| Option | Meaning |
|---|---|
| `--undo-dir PATH` | Where undo logs are stored (default: `undo/`) |
| `--no-undo-log` | Don't write an undo log (not recommended) |
| `--script-out FILE` | Save planned actions as a bash script |

---

## series_renamer.py

Renames TV series folders and their episode files. Series data is looked up via **TheTVDB** - Jellyfin's own preferred, most reliable source for series identification.

```
Before                          After
─────────────────────────────   ──────────────────────────────────────────────────────
Scrubs.2001.German.DL.1080p/    Scrubs (2001) [tvdbid-76156]/
├── Staffel 1/                  ├── Season 01/
│   ├── S01E01.mkv              │   ├── Scrubs S01E01 - Mein erster Tag.mkv
│   └── S01E01.German.srt       │   └── Scrubs S01E01 - Mein erster Tag.de.srt
└── S02/                        └── Season 02/
    └── 03.mkv                      └── Scrubs S02E03 - Mein Ticket nach Reno.mkv
```

> **Season folders stay English on purpose.** Jellyfin's TV parser specifically looks for folders literally named `Season NN` (zero-padded) - a German `Staffel NN` would break season detection. Existing `Staffel N`/`Saison N`/`Temporada N`/bare `SN`/`Specials` folders are recognized and normalized *into* `Season NN`, but the word itself is never translated to German, even though everything else (titles, episode titles) is happy to be German via `language`.
>
> **Why `[tvdbid-...]` instead of `[imdbid-...]`:** Jellyfin also accepts a `[tvdbid-XXXXXX]` tag on the show folder, and since TheTVDB is this script's data source, using its native ID avoids a pointless extra cross-reference lookup - and TheTVDB is the source Jellyfin itself recommends for series.

### Quick start

```bash
# 1. Preview the first 10 folders – changes nothing
python3 series_renamer.py -d /mnt/nas/series

# 2. If the preview looks right: actually rename
python3 series_renamer.py -d /mnt/nas/series --apply

# 3. Repeat the same command until everything is done
python3 series_renamer.py -d /mnt/nas/series --apply

# In between: how far along am I?
python3 series_renamer.py -d /mnt/nas/series --status
```

A full option overview with examples is available via:

```bash
python3 series_renamer.py --help
```

### Features

#### Show search and season normalization

Like `movie_renamer.py`, a show folder already matching the target scheme (`Title (Year) [tvdbid-XXXXXX]`) is used directly with **no repeated search**. Otherwise the folder name is cleaned up the same way (release tags stripped, year extracted) and searched on TheTVDB; matches with a year matching the folder are preferred. If nothing is found, a **TheTVDB ID can be entered manually**.

Season subfolders are recognized in various forms - `Staffel 1`, `Saison 1`, `Temporada 1`, bare `S1`/`S01`, `Specials`/`Season 00` - and normalized to Jellyfin's required `Season NN` form. Folders that aren't season-shaped (`Extras`, `sub`/`subs`, ...) are left alone.

#### Translated titles

TheTVDB's translations endpoint is queried for the show name in the configured `language` (mapped to TheTVDB's short language codes, e.g. `de-DE` → `deu`). If there's no translation, the original title is used. Disable with `--no-german-title`.

#### Episode renaming and titles

Episode files are renamed to `Series Name SxxEyy - Episode Title.ext`. All episode titles for a show are fetched in a **single API call** (regardless of season count), so this stays cheap even for long-running series.

The episode number is read from an `SxxEyy` pattern in the filename, or - if the filename has no season/episode pattern at all - from a bare 1-3 digit number (`03.mkv`), trusting the season folder's number over any conflicting season digits found in the filename itself (with a warning if they disagree). Unlike movie files, episode files do **not** carry the `[tvdbid-...]` tag themselves - only the show's root folder does.

Episodes with no resolvable title are still renamed, just without the `- Title` part. Skip the title lookup entirely with `--no-episode-titles`.

> **Not supported yet:** multi-episode files (`S01E01-E02`) are detected and skipped (with a log line) rather than mis-renamed, and shows with episodes directly in the show root (no season subfolder at all) aren't handled.

#### Subtitles

Both common layouts are handled: subtitle files sitting directly next to their episode in the season folder, and subtitle files inside a `sub`/`subs` subfolder *within* a season folder. Either way, each subtitle is matched to a specific episode by the episode number in its own filename, then renamed to that episode's target name plus the usual language/flag suffix (`.de.srt`, `.en.sdh.srt`, ...). Subtitles that can't be matched to a known episode are left untouched, with a warning.

#### Removing old Kodi leftovers / scene-release junk

Same feature, same config keys and CLI flags as `movie_renamer.py` - see [there](#removing-old-kodi-leftovers--scene-release-junk) and [Global configuration](#global-configuration). Applied to the show's root folder only (not per-season/per-episode).

#### Silent run (`--fully-automatic`)

Identical to `movie_renamer.py`'s [Silent run](#silent-run---fully-automatic) - never waits for input, shows the same warning block, still respects the batch size.

### All options

#### Basics

| Option | Meaning |
|---|---|
| `-d`, `--directory PATH` | Directory containing the show folders (default: current directory) |
| `--apply` | Actually make the changes. Without this flag: dry run |
| `--yes` | Always automatically take the best match, no follow-up questions |
| `--fully-automatic` | Silent run: never wait for input (implies `--yes`), with a clear warning on startup |
| `--status` | Just show the progress and exit |
| `--version` | Show the version |
| `-h`, `--help` | Help with all options and examples |

#### Batch processing and progress

| Option | Meaning |
|---|---|
| `-n`, `--limit COUNT` | Folders per run (default: `batch_size` from `config.json`, otherwise 10; `0` = all) |
| `--state-file FILE` | File for the progress state (default: one auto-generated file per directory under `.config/state/series/`) |
| `--reset-state` | Discard the progress for this directory |
| `--ignore-state` | Ignore the progress for one run, without deleting it |
| `--skip-failed` | Don't retry previously unsuccessful folders |

#### Renaming behavior

| Option | Meaning |
|---|---|
| `--delete-kodi-leftovers` / `--no-delete-kodi-leftovers` | Delete or don't delete Kodi leftover folders (default: `delete_kodi_leftovers` from `config.json`, otherwise off) |
| `--delete-release-junk` / `--no-delete-release-junk` | Delete or don't delete scene/P2P-release junk (default: `delete_release_junk` from `config.json`, otherwise off) |
| `--no-german-title` | Use the original title instead of the translated title |
| `--no-episode-titles` | Rename episodes as `Series SxxEyy.ext` only, without fetching titles from TheTVDB |
| `--sleep SEC` | Pause between API requests (default: 0.5) |
| `--language LANGCODE` | Language code for TheTVDB queries (default: `language` from `config.json`, otherwise `de-DE`) |
| `--selection-timeout SEC` | Wait time during match selection, after which option 1 is used automatically (default: `selection_timeout` from `config.json`, otherwise 8; `0` = unlimited) |

#### API key

| Option | Meaning |
|---|---|
| `--tvdb-key KEY` | Provide the TheTVDB key directly |
| `--tvdb-key-file FILE` | File containing the TheTVDB key |

#### Logs and undo

| Option | Meaning |
|---|---|
| `--undo-dir PATH` | Where undo logs are stored (default: `undo/`) |
| `--no-undo-log` | Don't write an undo log (not recommended) |
| `--script-out FILE` | Save planned actions as a bash script |

---

## License and liability

The scripts modify files and folders. Despite the dry-run default, preview, and undo log: **make a backup before the first `--apply`**, or test on a copy first.
