# movie_renamer.py

Renames movie folders and files according to the [Jellyfin naming scheme](https://jellyfin.org/docs/general/server/media/movies). Movie data is looked up via **OMDb**, **TMDB**, and **IMDB** (in that order); German titles are preferred by default (configurable).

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

> **Nothing happens by default.** Without `--apply` the script runs as a pure dry run and only shows what would happen.

---

## Support

Like the script? I'd appreciate a coffee:

<a href="https://www.buymeacoffee.com/boku78" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-blue.png" alt="Buy Me a Coffee" style="height: 60px !important;width: 217px !important;" ></a>

---

## Contents

- [Installation](#installation)
- [Quick start](#quick-start)
- [Global configuration](#global-configuration)
- [Setting up API keys](#setting-up-api-keys)
- [Features](#features)
- [All options](#all-options)
- [Batch processing and progress](#batch-processing-and-progress)
- [Undo – reverting changes](#undo--reverting-changes)
- [Mounting a NAS via CIFS (WSL/Ubuntu)](#mounting-a-nas-via-cifs-wslubuntu)
- [Troubleshooting](#troubleshooting)

---

## Installation

Requires Python 3.9 or newer.

```bash
pip install requests
chmod +x movie_renamer.py
```

Syntax check after transferring the file (recommended if it was copied via copy & paste):

```bash
python3 -m py_compile movie_renamer.py && echo "File is OK"
```

### Project structure

All data lives in the project directory - nothing is stored in the home directory. This lets the project be moved, copied, or backed up without leaving configuration behind.

```
movie_rename/
├── movie_renamer.py      the script
├── README.md              this file
├── .config/               API keys, configuration, and progress
│   ├── omdb_api_key
│   ├── tmdb_api_key
│   ├── config.json        global settings (language, batch size, ...)
│   └── state/             one progress file per movie directory
│       ├── movies-3f9a2b1c4d5e.json
│       └── archive-81291a3725c7.json
└── undo/                  undo logs, one bash script per run
    ├── undo_run-0001_2026-05-14_20-31-07.sh
    └── undo_run-0002_2026-05-14_21-07-33.sh
```

`.config/` and `undo/` are created automatically on first run.

> **Tip:** if you keep the project under Git, add `.config/` to `.gitignore` - it holds the API keys in plain text.

---

## Quick start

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

---

## Global configuration

On first run the script creates `.config/config.json` with default values:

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
| `language` | Language code for TMDB queries (returns the title directly in this language on a match). Defaults to German (`de-DE`); change it here to switch the movie-data language | `--language` |
| `batch_size` | Folders processed per run by default | `-n`, `--limit` |
| `selection_timeout` | Seconds to wait for input during match selection before automatically using option 1 (`0` = wait indefinitely) | `--selection-timeout` |
| `delete_kodi_leftovers` | Whether old Kodi/XBMC leftover folders may be deleted (`true`/`"yes"` to enable; default: off, since it's not reversible) | `--delete-kodi-leftovers` |
| `delete_release_junk` | Whether scene/P2P-release junk (`proof`/`sample`/`screens`/`screenshots` folders, `.nfo` files) may be deleted (`true`/`"yes"` to enable; default: off, since it's not reversible) | `--delete-release-junk` |

The file can be edited directly to permanently set different defaults. Command-line arguments always take precedence over `config.json`.

```bash
# Permanently switch to original (English) titles
sed -i 's/"de-DE"/"en-US"/' .config/config.json

# Override once for a single run, without changing config.json
python3 movie_renamer.py -d /mnt/nas/movies --language en-US -n 25
```

> `language` only controls the TMDB query. The separate preference for German titles on OMDb/IMDB matches (see [German titles](#german-titles)) runs independently of it and is disabled with `--no-german-title`.

---

## Setting up API keys

Both keys are free and considerably more reliable than scraping the IMDB website, which increasingly blocks automated access.

| Service | Get a key | Benefit |
|---|---|---|
| **OMDb** | <https://www.omdbapi.com/apikey.aspx> | First search source, very fast |
| **TMDB** | <https://www.themoviedb.org/settings/api> | Second source, returns German titles directly |

```bash
cd movie_rename
echo 'YOUR_OMDB_KEY' > .config/omdb_api_key
echo 'YOUR_TMDB_KEY' > .config/tmdb_api_key
chmod 600 .config/*_api_key
```

> **OMDb note:** the key is exactly 8 characters long and must be **activated** via the link in the confirmation email. Without activation the API permanently responds with `401 Unauthorized`.

Test whether a key works:

```bash
curl -s "https://www.omdbapi.com/?i=tt0133093&apikey=$(cat .config/omdb_api_key)"
```

### Search order for key sources

1. Command line (`--omdb-key` / `--tmdb-key`)
2. Explicit file (`--omdb-key-file` / `--tmdb-key-file`)
3. **`.config/omdb_api_key` or `.config/tmdb_api_key`** in the project directory
4. `omdb_api_key.txt` / `tmdb_api_key.txt` next to the script
5. Environment variable (`OMDB_API_KEY` / `TMDB_API_KEY`)
6. `~/.omdb_api_key` or `~/.tmdb_api_key` (fallback)
7. `~/.config/movie_rename/omdb_api_key` or `tmdb_api_key`
8. `./.omdb_api_key` / `./.tmdb_api_key`

Key files may contain comment lines (`#`) and `KEY=value` lines, so a shared `.env` file can also be used.

---

## Features

### Title search

If a folder name already matches the target scheme exactly (`Title (Year) [imdbid-ttXXXXXXX]`), it's used directly - **with no repeated search at all**. This saves API calls and prevents an already-correct folder from accidentally being renamed to a different movie by a differing search (e.g. for ambiguous titles). File and subtitle handling still run normally, so e.g. any remaining `sub` subfolders get cleaned up even in already correctly named folders.

Otherwise, the folder name is cleaned of release tags (`1080p`, `BluRay`, `x264`, group names, ...) and the release year is extracted. It's then searched via OMDb → TMDB → IMDB; the first source with matches wins. If a source finds nothing with the year filter, it automatically searches again without the year.

Movies that are **themselves named after a year** (`1917`, `1984`, `2001: A Space Odyssey`) are handled correctly: a number at the start of the folder name is treated as part of the title, not as the release year.

If no source finds anything, the **IMDb ID can be entered manually** (`tt1234567`). OMDb → TMDB → IMDB are queried in order for that too.

During match selection, a countdown shows the remaining time; if there's no input, **option 1** (best match) is automatically used once it runs out. Default: 8 seconds, configurable via `selection_timeout` in [`config.json`](#global-configuration) or `--selection-timeout` (`0` = wait indefinitely).

### German titles

TMDB matches are queried directly with the configured language code (default `language=de-DE`, see [Global configuration](#global-configuration) or `--language`) and return the title in that language with no extra effort. For OMDb and IMDB matches, the IMDB title page is additionally fetched with a German `Accept-Language` header. If there's no German title, the original title is used.

Can be disabled with `--no-german-title`.

### Cuts (Multiple Versions)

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

### Silent run (`--fully-automatic`)

For unattended runs (e.g. via cron), `--fully-automatic` **never** waits for input - for every folder, the first search match is used immediately and automatically (equivalent to `--yes`, but without even showing the match list). A clearly visible warning block appears on startup.

> ⚠️ **This can lead to incorrect matches**, especially for ambiguous titles (remakes, series with similar names, generic titles like `1917` or `1984`). Before using it in production, first run a dry run (without `--apply`) to check what the script would do.

The batch size (`-n`/`--limit` or `batch_size` from `config.json`) still applies **unchanged** - even in a silent run, only the configured number of folders is processed per call.

```bash
# Definitely dry-run first to check what would happen:
python3 movie_renamer.py -d /mnt/nas/movies --fully-automatic

# Only then apply unattended, e.g. via cron:
python3 movie_renamer.py -d /mnt/nas/movies --apply --fully-automatic -n 20
```

### Subtitles from `sub` folders

Subfolders named `sub`, `subs`, `subtitle`, `subtitles`, or `untertitel` are resolved: the files move into the movie folder and get the movie's name plus a detected language and flag suffix.

```
sub/2_German.srt      →  Movie (2019) [imdbid-tt123].de.srt
sub/eng.sdh.srt       →  Movie (2019) [imdbid-tt123].en.sdh.srt
sub/German.forced.srt →  Movie (2019) [imdbid-tt123].de.forced.srt
```

Detected languages: de, en, fr, es, it, nl, pt, ru, ja, tr, pl, as well as the flags `forced`, `sdh`, `cc`, and `default`. Name collisions get numbered, and the empty folder is removed afterward.

### Removing old Kodi leftovers

Folders from old Kodi/XBMC installations can optionally be deleted: `extrathumbs`, `extrafanart`, `extraart`, `.actors`, `actors`, `.thumbs`, `metadata`, `.metadata`, `@eaDir` (Synology cache).

**Off by default** (safe default). Enable it via `"delete_kodi_leftovers": true` (or `"yes"`) in [`config.json`](#global-configuration) or `--delete-kodi-leftovers`; use `--no-delete-kodi-leftovers` to explicitly turn it back off for a single run. Extendable via `KODI_LEFTOVER_DIR_NAMES` in the script.

> ⚠️ Deleted folders are **not recoverable** - not even via the undo log. Run a dry run (without `--apply`) first to check which folders would be affected.

### Removing scene/P2P-release junk

Folders directly inside a movie folder can optionally be deleted: `proof`, `sample`, `screens`, `screenshots` (case-insensitive), plus any `.nfo` file.

**Off by default** (safe default). Enable it via `"delete_release_junk": true` (or `"yes"`) in [`config.json`](#global-configuration) or `--delete-release-junk`; use `--no-delete-release-junk` to explicitly turn it back off for a single run. Extendable via `RELEASE_JUNK_DIR_NAMES` in the script.

> ⚠️ Deleted files/folders are **not recoverable** - not even via the undo log. Run a dry run (without `--apply`) first to check what would be affected.

### Left untouched

Files with fixed Jellyfin names: `poster`, `folder`, `cover`, `backdrop`, `fanart`, `banner`, `logo`, `landscape`, `thumb`, `theme`, `disc`, `clearart`, among others, as well as `trailer` and `sample`. Extras subfolders (`trailers/`, `behind the scenes/`, ...) are also left unchanged.

Exception: `movie.jpg` stays as the poster, `movie.avi` gets renamed as a video file.

---

## All options

### Basics

| Option | Meaning |
|---|---|
| `-d`, `--directory PATH` | Directory containing the movie folders (default: current directory) |
| `--apply` | Actually make the changes. Without this flag: dry run |
| `--yes` | Always automatically take the best match, no follow-up questions |
| `--fully-automatic` | Silent run: never wait for input (implies `--yes`), with a clear warning on startup – see [Silent run](#silent-run---fully-automatic) |
| `--status` | Just show the progress and exit |
| `--version` | Show the version |
| `-h`, `--help` | Help with all options and examples |

### Batch processing and progress

| Option | Meaning |
|---|---|
| `-n`, `--limit COUNT` | Folders per run (default: `batch_size` from `config.json`, otherwise 10; `0` = all) |
| `--state-file FILE` | File for the progress state (default: one auto-generated file per directory under `.config/state/`) |
| `--reset-state` | Discard the progress for this directory |
| `--ignore-state` | Ignore the progress for one run, without deleting it |
| `--skip-failed` | Don't retry previously unsuccessful folders |

### Renaming behavior

| Option | Meaning |
|---|---|
| `--delete-kodi-leftovers` / `--no-delete-kodi-leftovers` | Delete or don't delete Kodi leftover folders (default: `delete_kodi_leftovers` from `config.json`, otherwise off) |
| `--delete-release-junk` / `--no-delete-release-junk` | Delete or don't delete scene/P2P-release junk (proof/sample/screens folders, `.nfo` files) (default: `delete_release_junk` from `config.json`, otherwise off) |
| `--no-german-title` | Use the original title instead of the German title |
| `--sleep SEC` | Pause between API requests (default: 0.5) |
| `--language LANGCODE` | Language code for TMDB queries (default: `language` from `config.json`, otherwise `de-DE`) |
| `--selection-timeout SEC` | Wait time during match selection, after which option 1 is used automatically (default: `selection_timeout` from `config.json`, otherwise 8; `0` = unlimited) |

### API keys

| Option | Meaning |
|---|---|
| `--omdb-key KEY` | Provide the OMDb key directly |
| `--omdb-key-file FILE` | File containing the OMDb key |
| `--tmdb-key KEY` | Provide the TMDB key directly |
| `--tmdb-key-file FILE` | File containing the TMDB key |

### Logs and undo

| Option | Meaning |
|---|---|
| `--undo-dir PATH` | Where undo logs are stored (default: `undo/`) |
| `--no-undo-log` | Don't write an undo log (not recommended) |
| `--script-out FILE` | Save planned actions as a bash script |

---

## Batch processing and progress

By default, **10 folders** are processed per run (configurable via `batch_size` in [`.config/config.json`](#global-configuration) or `-n`/`--limit`). Progress is saved after every single movie, so it's crash- and interrupt-safe.

```
Run 1:  12 open  →  10 processed  →  "Still open: 2 folders"
Run 2:  2 open   →  2 processed
Run 3:  "All done – nothing left to do."
```

Finished movies are recorded under both the old **and** new folder name, so they don't show up again after being renamed. Skipped folders (no match) are retried by default on every run - permanently left out with `--skip-failed`.

**No progress is saved in a dry run**, so a preview can be repeated as often as needed.

### One state file per directory

Each directory passed via `-d`/`--directory` gets its **own** state file under `.config/state/`, named after its last path segment plus a short hash of the full path (e.g. `movies-3f9a2b1c4d5e.json`) - so different libraries never share progress or interfere with each other. Override the location for a single run with `--state-file`.

> **Upgrading from an older version:** versions before 1.6.0 kept a single shared `.config/state.json` with one entry per directory. The first run against a given directory after upgrading automatically migrates that directory's existing `done`/`skipped` entries into its new per-directory file (`[INFO] Migrated existing progress from legacy state.json to: ...`); nothing needs to be done by hand.

---

## Undo – reverting changes

Every run with `--apply` writes a bash script with a run number and timestamp:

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

The commands are in **reverse order**: since renaming touches the files first and then the folder, undoing it must rename the folder back first and then the files - otherwise all the file paths would point nowhere. Moved subtitles move back into their `sub` folder, which is recreated for that purpose.

**Only exception:** deleted Kodi leftover folders cannot be restored. They're listed as a comment in the log header, so it stays traceable what was removed.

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

- `iocharset=utf8` – without this there are problems with accented/special characters in movie titles
- `uid`/`gid` – otherwise everything belongs to `root` and the script isn't allowed to rename
- `file_mode`/`dir_mode` – CIFS doesn't have real Unix permissions

The characters removed by the script (`< > : " / \ | ? *`) are exactly the ones SMB shares don't allow either - so this lines up nicely.

---

## Troubleshooting

### `SyntaxError: unterminated string literal`

The file got corrupted while being transferred (typical with copy & paste into `nano`/`vim` with auto-indent). Re-transfer the file and check it:

```bash
python3 -m py_compile movie_renamer.py && echo OK
```

Set `:set paste` before pasting into `vim`, or better, download the file directly and copy it into WSL:

```bash
cp /mnt/c/Users/YOUR_USER/Downloads/movie_renamer.py ~/movie_rename/
```

### `401 Unauthorized` from OMDb

The key isn't activated (check the confirmation email) or is incomplete - it must be exactly 8 characters:

```bash
wc -c .config/omdb_api_key    # should give 8 or 9
cat -A .config/omdb_api_key   # ^M at the end = Windows line ending
```

The script keeps running regardless and falls back to TMDB.

### No matches despite the movie existing

Common with mixed-language folder names (e.g. `A.Quiet.Place.Tag.Eins`). OMDb knows almost only original titles - a TMDB key with `language=de-DE` helps a lot here. Alternatively enter the IMDb ID manually when the script asks for it, or choose `[m]` in the match list.

### `Device or resource busy` while renaming

Jellyfin or another client is currently accessing the file. The script reports the error but doesn't abort - just rerun it later.

### Renaming only the case fails

CIFS shares are case-insensitive like Windows. If that happens, an intermediate step via a temporary name helps.

---

## License and liability

The script modifies files and folders. Despite the dry-run default, preview, and undo log: **make a backup before the first `--apply`**, or test on a copy first.
