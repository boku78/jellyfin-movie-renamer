# movie_renamer.py

Benennt Filmordner und -dateien nach dem [Jellyfin-Namensschema](https://jellyfin.org/docs/general/server/media/movies) um. Die Filmdaten werden bei **OMDb**, **TMDB** und **IMDB** gesucht (in dieser Reihenfolge), deutsche Titel werden bevorzugt.

> **Plex/Kodi:** Die Basis `Titel (Jahr)` scrapen auch Plex und Kodi problemlos. Das zusätzliche `[imdbid-ttXXXXXXX]`-Tag ist aber **Jellyfin-spezifisch** – Plex erwartet stattdessen `{imdb-ttXXXXXXX}` (geschweifte Klammern), Kodi nutzt dafür gar kein Dateinamens-Tag, sondern eine `.nfo`-Datei. Für Plex oder Kodi ist dieses Skript also nur bedingt bzw. gar nicht direkt geeignet.

```
Vorher                                    Nachher
──────────────────────────────────────    ─────────────────────────────────────────────────
Blade.Runner.Directors.Cut.1982.German/   Blade Runner (1982) [imdbid-tt0083658]/
├── Blade.Runner.Directors.Cut.1982.mkv   ├── Blade Runner (1982) [imdbid-tt0083658] - Directors Cut.mkv
├── sub/                                  ├── Blade Runner (1982) [imdbid-tt0083658].de.srt
│   ├── German.srt                        ├── Blade Runner (1982) [imdbid-tt0083658].en.srt
│   └── English.srt                       └── poster.jpg
├── extrathumbs/
└── poster.jpg
```

> **Standardmäßig passiert nichts.** Ohne `--apply` läuft das Skript als reiner Dry-Run und zeigt nur an, was geschehen würde.

---

## Unterstützung

Gefällt dir das Skript? Über einen Kaffee freue ich mich:

<a href="https://www.buymeacoffee.com/boku78" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-blue.png" alt="Buy Me a Coffee" style="height: 60px !important;width: 217px !important;" ></a>

---

## Inhalt

- [Installation](#installation)
- [Schnellstart](#schnellstart)
- [Globale Konfiguration](#globale-konfiguration)
- [API-Keys einrichten](#api-keys-einrichten)
- [Funktionsumfang](#funktionsumfang)
- [Alle Optionen](#alle-optionen)
- [Stapelverarbeitung und Fortschritt](#stapelverarbeitung-und-fortschritt)
- [Undo – Änderungen rückgängig machen](#undo--änderungen-rückgängig-machen)
- [NAS per CIFS einbinden (WSL/Ubuntu)](#nas-per-cifs-einbinden-wslubuntu)
- [Fehlerbehebung](#fehlerbehebung)

---

## Installation

Benötigt Python 3.9 oder neuer.

```bash
pip install requests
chmod +x movie_renamer.py
```

Syntaxprüfung nach dem Übertragen der Datei (empfohlen, falls per Copy & Paste kopiert wurde):

```bash
python3 -m py_compile movie_renamer.py && echo "Datei ist in Ordnung"
```

### Projektstruktur

Alle Daten liegen im Projektverzeichnis – nichts wird im Home-Verzeichnis abgelegt. Das Projekt lässt sich damit verschieben, kopieren oder sichern, ohne dass Konfiguration zurückbleibt.

```
movie_rename/
├── movie_renamer.py      Das Skript
├── README.md             Diese Datei
├── .config/              API-Keys, Konfiguration und Fortschritt
│   ├── omdb_api_key
│   ├── tmdb_api_key
│   ├── config.json       globale Einstellungen (Sprache, Stapelgröße, ...)
│   └── state.json
└── undo/                 Undo-Protokolle, ein Bash-Skript pro Lauf
    ├── undo_lauf-0001_2026-05-14_20-31-07.sh
    └── undo_lauf-0002_2026-05-14_21-07-33.sh
```

`.config/` und `undo/` werden beim ersten Start automatisch angelegt.

> **Tipp:** Wer das Projekt in Git verwaltet, sollte `.config/` in `.gitignore` aufnehmen – dort liegen die API-Keys im Klartext.

---

## Schnellstart

```bash
# 1. Vorschau der ersten 10 Ordner – verändert nichts
python3 movie_renamer.py -d /mnt/nas/filme

# 2. Wenn die Vorschau passt: wirklich umbenennen
python3 movie_renamer.py -d /mnt/nas/filme --apply

# 3. Denselben Befehl wiederholen, bis alles erledigt ist
python3 movie_renamer.py -d /mnt/nas/filme --apply

# Zwischendurch: Wie weit bin ich?
python3 movie_renamer.py -d /mnt/nas/filme --status
```

Eine vollständige Optionsübersicht mit Beispielen liefert:

```bash
python3 movie_renamer.py --help
```

---

## Globale Konfiguration

Beim ersten Start legt das Skript `.config/config.json` mit Standardwerten an:

```json
{
  "language": "de-DE",
  "batch_size": 10,
  "selection_timeout": 8,
  "delete_kodi_leftovers": false
}
```

| Schlüssel | Bedeutung | Entspricht CLI-Option |
|---|---|---|
| `language` | Sprachcode für TMDB-Abfragen (liefert bei Treffer direkt den Titel in dieser Sprache) | `--language` |
| `batch_size` | Ordner, die pro Aufruf standardmäßig bearbeitet werden | `-n`, `--limit` |
| `selection_timeout` | Sekunden, die bei der Treffer-Auswahl auf eine Eingabe gewartet wird, bevor automatisch Option 1 verwendet wird (`0` = unbegrenzt warten) | `--selection-timeout` |
| `delete_kodi_leftovers` | Ob alte Kodi/XBMC-Restordner gelöscht werden dürfen (`true`/`"yes"` zum Aktivieren; Standard: aus, da nicht wiederherstellbar) | `--delete-kodi-leftovers` |

Die Datei kann direkt bearbeitet werden, um dauerhaft andere Standardwerte zu setzen. Kommandozeilenargumente haben immer Vorrang vor `config.json`.

```bash
# Dauerhaft auf Originaltitel (Englisch) umstellen
sed -i 's/"de-DE"/"en-US"/' .config/config.json

# Einmalig für einen Lauf überschreiben, ohne config.json zu ändern
python3 movie_renamer.py -d /mnt/nas/filme --language en-US -n 25
```

> `language` steuert nur die TMDB-Abfrage. Die separate Bevorzugung deutscher Titel bei OMDb-/IMDB-Treffern (siehe [Deutsche Titel](#deutsche-titel)) läuft unabhängig davon und wird mit `--no-german-title` abgeschaltet.

---

## API-Keys einrichten

Beide Keys sind kostenlos und deutlich zuverlässiger als das Auslesen der IMDB-Webseite, die automatisierte Zugriffe zunehmend blockiert.

| Dienst | Key holen | Nutzen |
|---|---|---|
| **OMDb** | <https://www.omdbapi.com/apikey.aspx> | Erste Suchquelle, sehr schnell |
| **TMDB** | <https://www.themoviedb.org/settings/api> | Zweite Quelle, liefert direkt deutsche Titel |

```bash
cd movie_rename
echo 'DEIN_OMDB_KEY' > .config/omdb_api_key
echo 'DEIN_TMDB_KEY' > .config/tmdb_api_key
chmod 600 .config/*_api_key
```

> **OMDb-Hinweis:** Der Key ist genau 8 Zeichen lang und muss über den Link in der Bestätigungsmail **aktiviert** werden. Ohne Aktivierung antwortet die API dauerhaft mit `401 Unauthorized`.

Test, ob ein Key funktioniert:

```bash
curl -s "https://www.omdbapi.com/?i=tt0133093&apikey=$(cat .config/omdb_api_key)"
```

### Suchreihenfolge der Key-Quellen

1. Kommandozeile (`--omdb-key` / `--tmdb-key`)
2. Explizite Datei (`--omdb-key-file` / `--tmdb-key-file`)
3. **`.config/omdb_api_key` bzw. `.config/tmdb_api_key`** im Projektverzeichnis
4. `omdb_api_key.txt` / `tmdb_api_key.txt` neben dem Skript
5. Umgebungsvariable (`OMDB_API_KEY` / `TMDB_API_KEY`)
6. `~/.omdb_api_key` bzw. `~/.tmdb_api_key` (Rückfallebene)
7. `~/.config/movie_rename/omdb_api_key` bzw. `tmdb_api_key`
8. `./.omdb_api_key` / `./.tmdb_api_key`

Key-Dateien dürfen Kommentarzeilen (`#`) und `KEY=wert`-Zeilen enthalten, sodass auch eine gemeinsame `.env`-Datei nutzbar ist.

---

## Funktionsumfang

### Titelsuche

Entspricht ein Ordnername bereits exakt dem Ziel-Schema (`Titel (Jahr) [imdbid-ttXXXXXXX]`), wird er direkt übernommen – **ganz ohne erneute Suche**. Das spart API-Anfragen und verhindert, dass ein bereits korrekter Ordner durch eine abweichende Suche (z. B. bei mehrdeutigen Titeln) versehentlich auf einen anderen Film umbenannt wird. Datei- und Untertitel-Handling laufen trotzdem normal weiter, damit z. B. noch vorhandene `sub`-Unterordner auch in bereits korrekt benannten Ordnern aufgeräumt werden.

Andernfalls wird der Ordnername von Release-Tags bereinigt (`1080p`, `BluRay`, `x264`, Gruppennamen …) und das Erscheinungsjahr extrahiert. Gesucht wird dann bei OMDb → TMDB → IMDB; die erste Quelle mit Treffern gewinnt. Findet eine Quelle mit Jahresfilter nichts, sucht sie automatisch noch einmal ohne Jahr.

Filme, die **selbst wie eine Jahreszahl heißen** (`1917`, `1984`, `2001: Odyssee im Weltraum`), werden korrekt behandelt: Eine Zahl am Anfang des Ordnernamens gilt als Titelbestandteil, nicht als Erscheinungsjahr.

Findet keine Quelle etwas, kann die **IMDb-ID manuell eingegeben** werden (`tt1234567`). Auch dabei wird OMDb → TMDB → IMDB der Reihe nach befragt.

Bei der Treffer-Auswahl zeigt ein Countdown die verbleibende Zeit an; erfolgt keine Eingabe, wird nach Ablauf automatisch **Option 1** (bester Treffer) übernommen. Standard: 8 Sekunden, einstellbar über `selection_timeout` in [`config.json`](#globale-konfiguration) bzw. `--selection-timeout` (`0` = unbegrenzt warten).

### Deutsche Titel

TMDB-Treffer werden direkt mit dem konfigurierten Sprachcode (Standard `language=de-DE`, siehe [Globale Konfiguration](#globale-konfiguration) bzw. `--language`) abgefragt und liefern den Titel in dieser Sprache ohne Zusatzaufwand. Bei OMDb- und IMDB-Treffern wird zusätzlich die IMDB-Titelseite mit deutschem `Accept-Language`-Header nachgeladen. Gibt es keinen deutschen Titel, wird der Originaltitel verwendet.

Abschaltbar mit `--no-german-title`.

### Schnittfassungen (Multiple Versions)

Enthält der Ordner- oder Dateiname eine Schnittfassung, wird sie laut Jellyfin-Abschnitt *Multiple Versions* als Label an die **Videodatei** angehängt – der Ordnername bleibt sauber:

```
Alien (1979) [imdbid-tt0078748]/
├── Alien (1979) [imdbid-tt0078748] - Directors Cut - 2160p.mkv
├── Alien (1979) [imdbid-tt0078748] - Theatrical Cut - 1080p.mkv
└── Alien (1979) [imdbid-tt0078748].de.srt
```

Erkannt werden unter anderem: Directors Cut (auch `Director's Cut`, `DC`, `DirCut`), Extended Cut, Special / Ultimate / Collectors / Limited / Anniversary Edition, Unrated, Theatrical Cut, Final Cut, Redux, Remastered, Restored, Uncut, Open Matte, IMAX, Fan Edit sowie Kinofassung, Langfassung und ungeschnitten. Groß-/Kleinschreibung und Trennzeichen spielen keine Rolle.

Die Auflösung wird nur ergänzt, wenn mehrere Videodateien im selben Ordner liegen – Jellyfin sortiert Labels mit `p`/`i` am Ende absteigend, sodass die höchste Auflösung vorausgewählt ist.

Die Liste lässt sich im Skript unter `EDITION_PATTERNS` erweitern; die Reihenfolge dort entscheidet bei Mehrdeutigkeit.

### Silent-Run (`--fully-automatic`)

Für unbeaufsichtigte Läufe (z. B. per Cron) wartet `--fully-automatic` **nie** auf Eingaben – bei jedem Ordner wird sofort automatisch der erste Suchtreffer übernommen (entspricht `--yes`, aber ohne dass die Trefferliste überhaupt angezeigt wird). Beim Start erscheint dazu ein deutlich sichtbarer Warnblock.

> ⚠️ **Das kann zu falschen Zuordnungen führen**, insbesondere bei mehrdeutigen Titeln (Remakes, Serien mit ähnlichem Namen, generische Titel wie `1917` oder `1984`). Vor dem produktiven Einsatz erst per Dry-Run (ohne `--apply`) kontrollieren, was das Skript tun würde.

Die Stapelgröße (`-n`/`--limit` bzw. `batch_size` aus `config.json`) gilt dabei **unverändert weiter** – auch im Silent-Run wird pro Aufruf nur die konfigurierte Anzahl Ordner verarbeitet.

```bash
# Vorher unbedingt per Dry-Run pruefen, was passieren wuerde:
python3 movie_renamer.py -d /mnt/nas/filme --fully-automatic

# Erst danach unbeaufsichtigt anwenden, z.B. per Cron:
python3 movie_renamer.py -d /mnt/nas/filme --apply --fully-automatic -n 20
```

### Untertitel aus `sub`-Ordnern

Unterordner namens `sub`, `subs`, `subtitle`, `subtitles` oder `untertitel` werden aufgelöst: Die Dateien wandern in den Filmordner und bekommen den Filmnamen samt erkanntem Sprach- und Flag-Suffix.

```
sub/2_German.srt      →  Film (2019) [imdbid-tt123].de.srt
sub/eng.sdh.srt       →  Film (2019) [imdbid-tt123].en.sdh.srt
sub/German.forced.srt →  Film (2019) [imdbid-tt123].de.forced.srt
```

Erkannt werden die Sprachen de, en, fr, es, it, nl, pt, ru, ja, tr, pl sowie die Flags `forced`, `sdh`, `cc` und `default`. Namenskollisionen werden durchnummeriert, der leere Ordner danach entfernt.

### Kodi-Altlasten entfernen

Optional können Ordner aus alten Kodi/XBMC-Installationen gelöscht werden: `extrathumbs`, `extrafanart`, `extraart`, `.actors`, `actors`, `.thumbs`, `metadata`, `.metadata`, `@eaDir` (Synology-Cache).

**Standardmäßig ausgeschaltet** (sicherer Default). Aktivierbar über `"delete_kodi_leftovers": true` (oder `"yes"`) in [`config.json`](#globale-konfiguration) bzw. `--delete-kodi-leftovers`; mit `--no-delete-kodi-leftovers` lässt sich das wieder gezielt für einen einzelnen Lauf abschalten. Erweiterbar über `KODI_LEFTOVER_DIR_NAMES` im Skript.

> ⚠️ Gelöschte Ordner sind **nicht wiederherstellbar** – auch nicht über das Undo-Protokoll. Erst mit einem Dry-Run (ohne `--apply`) prüfen, welche Ordner betroffen wären.

### Unangetastet bleiben

Dateien mit festen Jellyfin-Namen: `poster`, `folder`, `cover`, `backdrop`, `fanart`, `banner`, `logo`, `landscape`, `thumb`, `theme`, `disc`, `clearart` u. a. sowie `trailer` und `sample`. Extras-Unterordner (`trailers/`, `behind the scenes/` …) werden ebenfalls nicht verändert.

Ausnahme: `movie.jpg` bleibt als Poster erhalten, `movie.avi` wird als Videodatei umbenannt.

---

## Alle Optionen

### Grundlegendes

| Option | Bedeutung |
|---|---|
| `-d`, `--directory PFAD` | Verzeichnis mit den Filmordnern (Standard: aktuelles Verzeichnis) |
| `--apply` | Änderungen wirklich durchführen. Ohne diesen Schalter: Dry-Run |
| `--yes` | Immer den besten Treffer automatisch übernehmen, keine Rückfragen |
| `--fully-automatic` | Silent-Run: nie auf Eingaben warten (impliziert `--yes`), mit deutlicher Warnung beim Start – siehe [Silent-Run](#silent-run---fully-automatic) |
| `--status` | Nur den Fortschritt anzeigen und beenden |
| `--version` | Version anzeigen |
| `-h`, `--help` | Hilfe mit allen Optionen und Beispielen |

### Stapelverarbeitung und Fortschritt

| Option | Bedeutung |
|---|---|
| `-n`, `--limit ANZAHL` | Ordner pro Aufruf (Standard: `batch_size` aus `config.json`, sonst 10; `0` = alle) |
| `--state-file DATEI` | Datei für den Fortschritt (Standard: `.config/state.json`) |
| `--reset-state` | Fortschritt für dieses Verzeichnis verwerfen |
| `--ignore-state` | Fortschritt für einen Lauf ignorieren, ohne ihn zu löschen |
| `--skip-failed` | Zuvor erfolglose Ordner nicht erneut versuchen |

### Verhalten beim Umbenennen

| Option | Bedeutung |
|---|---|
| `--delete-kodi-leftovers` / `--no-delete-kodi-leftovers` | Kodi-Restordner löschen bzw. nicht löschen (Standard: `delete_kodi_leftovers` aus `config.json`, sonst aus) |
| `--no-german-title` | Originaltitel statt deutschem Titel verwenden |
| `--sleep SEK` | Pause zwischen API-Anfragen (Standard: 0.5) |
| `--language SPRACHCODE` | Sprachcode für TMDB-Abfragen (Standard: `language` aus `config.json`, sonst `de-DE`) |
| `--selection-timeout SEK` | Wartezeit bei der Treffer-Auswahl, danach Option 1 automatisch (Standard: `selection_timeout` aus `config.json`, sonst 8; `0` = unbegrenzt) |

### API-Keys

| Option | Bedeutung |
|---|---|
| `--omdb-key KEY` | OMDb-Key direkt angeben |
| `--omdb-key-file DATEI` | Datei mit dem OMDb-Key |
| `--tmdb-key KEY` | TMDB-Key direkt angeben |
| `--tmdb-key-file DATEI` | Datei mit dem TMDB-Key |

### Protokolle und Undo

| Option | Bedeutung |
|---|---|
| `--undo-dir PFAD` | Ablage der Undo-Protokolle (Standard: `undo/`) |
| `--no-undo-log` | Kein Undo-Protokoll schreiben (nicht empfohlen) |
| `--script-out DATEI` | Geplante Aktionen als Bash-Skript speichern |

---

## Stapelverarbeitung und Fortschritt

Pro Aufruf werden standardmäßig **10 Ordner** bearbeitet (einstellbar über `batch_size` in [`.config/config.json`](#globale-konfiguration) oder `-n`/`--limit`). Der Fortschritt landet in `.config/state.json` – nach jedem einzelnen Film gespeichert, also absturz- und abbruchsicher.

```
Lauf 1:  12 offen  →  10 bearbeitet  →  "Noch offen: 2 Ordner"
Lauf 2:  2 offen   →  2 bearbeitet
Lauf 3:  "Alles erledigt – nichts mehr zu tun."
```

Erledigte Filme werden unter altem **und** neuem Ordnernamen vermerkt, damit sie nach dem Umbenennen nicht erneut auftauchen. Übersprungene Ordner (kein Treffer) werden standardmäßig bei jedem Lauf neu versucht – mit `--skip-failed` dauerhaft ausgelassen.

Im **Dry-Run wird kein Fortschritt gespeichert**, sodass eine Vorschau beliebig oft wiederholbar ist.

Der Fortschritt wird pro Basisverzeichnis getrennt geführt; mehrere Bibliotheken stören sich also nicht gegenseitig.

---

## Undo – Änderungen rückgängig machen

Jeder Lauf mit `--apply` schreibt ein Bash-Skript mit Lauf-Nummer und Zeitstempel:

```
undo/undo_lauf-0003_2026-05-14_21-07-33.sh
```

Kopf des Protokolls:

```bash
# UNDO-Protokoll - erzeugt von movie_renamer.py
#
# Lauf-Nummer : 3
# Gestartet   : 2026-05-14 21:07:33
# Beendet     : 2026-05-14 21:09:02
# Filme       : 10
```

Kompletten Lauf zurückdrehen:

```bash
bash undo/undo_lauf-0003_2026-05-14_21-07-33.sh
```

Die Befehle stehen in **umgekehrter Reihenfolge**: Da beim Umbenennen erst die Dateien und dann der Ordner angefasst werden, muss rückwärts zuerst der Ordner zurückbenannt werden – sonst zeigen alle Dateipfade ins Leere. Verschobene Untertitel wandern in ihren `sub`-Ordner zurück, der dafür neu angelegt wird.

**Einzige Ausnahme:** Gelöschte Kodi-Restordner lassen sich nicht wiederherstellen. Sie werden im Protokollkopf als Kommentar aufgeführt, damit nachvollziehbar bleibt, was entfernt wurde.

### Alternative: Vorab-Skript statt Sofortausführung

Mit `--script-out` werden alle Aktionen in ein Bash-Skript geschrieben, statt sie auszuführen. So lässt sich jeder einzelne Befehl vorher prüfen und bei Bedarf anpassen:

```bash
python3 movie_renamer.py -d /mnt/nas/filme --script-out plan.sh
less plan.sh          # prüfen
bash plan.sh          # ausführen
```

---

## NAS per CIFS einbinden (WSL/Ubuntu)

```bash
sudo apt install cifs-utils
sudo mkdir -p /mnt/nas/filme

sudo tee /etc/nas-credentials > /dev/null <<'EOF'
username=DEIN_NAS_USER
password=DEIN_PASSWORT
domain=WORKGROUP
EOF
sudo chmod 600 /etc/nas-credentials

sudo mount -t cifs //NAS-IP/Filme /mnt/nas/filme \
  -o credentials=/etc/nas-credentials,vers=3.0,iocharset=utf8,\
uid=$(id -u),gid=$(id -g),file_mode=0777,dir_mode=0777
```

Dauerhaft in `/etc/fstab`:

```
//NAS-IP/Filme /mnt/nas/filme cifs credentials=/etc/nas-credentials,vers=3.0,iocharset=utf8,uid=1000,gid=1000,file_mode=0777,dir_mode=0777,_netdev,x-systemd.automount 0 0
```

**Wichtige Optionen:**

- `iocharset=utf8` – ohne dies gibt es Probleme mit Umlauten in Filmtiteln
- `uid`/`gid` – sonst gehört alles `root` und das Skript darf nicht umbenennen
- `file_mode`/`dir_mode` – CIFS kennt keine echten Unix-Rechte

Die vom Skript entfernten Zeichen (`< > : " / \ | ? *`) sind genau jene, die auch SMB-Freigaben nicht erlauben – das passt also zusammen.

---

## Fehlerbehebung

### `SyntaxError: unterminated string literal`

Die Datei wurde beim Kopieren beschädigt (typisch bei Copy & Paste in `nano`/`vim` mit Auto-Indent). Datei neu übertragen und prüfen:

```bash
python3 -m py_compile movie_renamer.py && echo OK
```

Beim Einfügen in `vim` vorher `:set paste` setzen, oder besser die Datei direkt herunterladen und nach WSL kopieren:

```bash
cp /mnt/c/Users/DEIN_USER/Downloads/movie_renamer.py ~/movie_rename/
```

### `401 Unauthorized` bei OMDb

Key ist nicht aktiviert (Bestätigungsmail prüfen) oder unvollständig – er muss genau 8 Zeichen haben:

```bash
wc -c .config/omdb_api_key    # sollte 8 oder 9 ergeben
cat -A .config/omdb_api_key   # ^M am Ende = Windows-Zeilenende
```

Das Skript läuft trotzdem weiter und weicht auf TMDB aus.

### Keine Treffer trotz vorhandenem Film

Häufig bei gemischtsprachigen Ordnernamen (z. B. `A.Quiet.Place.Tag.Eins`). OMDb kennt fast nur Originaltitel – ein TMDB-Key mit `language=de-DE` hilft hier deutlich. Alternativ die IMDb-ID manuell eingeben, wenn das Skript danach fragt, oder in der Trefferliste `[m]` wählen.

### `Device or resource busy` beim Umbenennen

Jellyfin oder ein anderer Client greift gerade auf die Datei zu. Das Skript meldet den Fehler, bricht aber nicht ab – den Lauf einfach später wiederholen.

### Umbenennung nur der Groß-/Kleinschreibung schlägt fehl

CIFS-Freigaben sind case-insensitiv wie Windows. Falls das auftritt, hilft ein Zwischenschritt über einen temporären Namen.

---

## Lizenz und Haftung

Das Skript verändert Dateien und Ordner. Trotz Dry-Run-Standard, Vorschau und Undo-Protokoll gilt: **Vor dem ersten `--apply` ein Backup anlegen** oder zunächst an einer Kopie testen.
