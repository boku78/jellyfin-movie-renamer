"""
Offline end-to-end tests: run the real scripts as subprocesses against a
temporary library. Only folders that are already in the target scheme are
used, so no API (OMDb/TMDB/TheTVDB) is ever needed.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MOVIE = "Good Movie (2000) [imdbid-tt1234567]"
SHOW = "Show (2010) [tvdbid-1]"


def snapshot(base: Path) -> list[str]:
    return sorted(str(p.relative_to(base)) for p in base.rglob("*"))


class E2E(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.lib = self.tmp / "lib"
        self.lib.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def run_script(self, script, *args):
        cmd = [
            sys.executable, str(ROOT / script), "-d", str(self.lib),
            "--state-file", str(self.tmp / "state.json"),
            "--undo-dir", str(self.tmp / "undo"), "-n", "0", *args,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=ROOT)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return res.stdout

    # ---- movies ----
    def make_messy_movie(self):
        d = self.lib / MOVIE
        (d / "sub").mkdir(parents=True)
        (d / "Movie.2000.mkv").touch()
        (d / "release.nfo").touch()
        (d / "sub" / "German.srt").touch()
        return d

    def movie_args(self, *extra):
        return ("--no-german-title", "--delete-release-junk", *extra)

    def test_movie_dry_run_changes_nothing(self):
        self.make_messy_movie()
        before = snapshot(self.lib)
        out = self.run_script("movie_renamer.py", *self.movie_args())
        self.assertEqual(before, snapshot(self.lib))
        self.assertIn("Still open       : 1", out)

    def test_movie_apply_fixes_only_nonconforming_and_is_idempotent(self):
        d = self.make_messy_movie()
        good = self.lib / "Other Movie (1999) [imdbid-tt7654321]"
        good.mkdir()
        (good / "Other Movie (1999) [imdbid-tt7654321].mkv").touch()
        good_before = snapshot(good)

        out = self.run_script("movie_renamer.py", *self.movie_args("--apply"))
        self.assertIn("Already conforming: 1", out)
        self.assertEqual(
            sorted(p.name for p in d.iterdir()),
            sorted([f"{MOVIE}.mkv", f"{MOVIE}.de.srt"]),
        )
        self.assertEqual(good_before, snapshot(good))
        self.assertTrue(list((self.tmp / "undo").glob("undo_run-*.sh")))

        # second run: everything conforms, nothing is touched
        after = snapshot(self.lib)
        out = self.run_script("movie_renamer.py", *self.movie_args("--apply"))
        self.assertIn("nothing left to do", out)
        self.assertEqual(after, snapshot(self.lib))

    def test_movie_manual_change_is_detected_on_next_run(self):
        self.make_messy_movie()
        self.run_script("movie_renamer.py", *self.movie_args("--apply"))
        (self.lib / MOVIE / "stray.nfo").touch()  # appears after the first run
        out = self.run_script("movie_renamer.py", *self.movie_args("--apply"))
        self.assertIn("Still open       : 1", out)
        self.assertFalse((self.lib / MOVIE / "stray.nfo").exists())

    # ---- series ----
    def make_messy_show(self):
        season = self.lib / SHOW / "Season 1"
        season.mkdir(parents=True)
        (season / "Show.S01E01.mkv").touch()
        (season / "Show.S01E02.mkv").touch()
        return season

    def test_series_apply_and_idempotent(self):
        self.make_messy_show()
        args = ("--no-german-title", "--no-episode-titles")
        out = self.run_script("series_renamer.py", *args)  # dry run
        self.assertIn("Still open       : 1", out)
        self.assertTrue((self.lib / SHOW / "Season 1").is_dir())

        self.run_script("series_renamer.py", *args, "--apply")
        season = self.lib / SHOW / "Season 01"
        self.assertEqual(
            sorted(p.name for p in season.iterdir()),
            ["Show S01E01.mkv", "Show S01E02.mkv"],
        )

        after = snapshot(self.lib)
        out = self.run_script("series_renamer.py", *args, "--apply")
        self.assertIn("nothing left to do", out)
        self.assertEqual(after, snapshot(self.lib))


if __name__ == "__main__":
    unittest.main()
