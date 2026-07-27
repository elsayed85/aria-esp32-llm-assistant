"""Text helpers, the music library, and tag reading.

Reads the real `music/` directory (skipping when it is empty) plus a synthetic library
built in a temp dir, so search and matching are covered without depending on which songs
happen to be present.
"""
import tempfile
import unittest
from pathlib import Path

from server import textutil
from server.music.library import MUSIC_EXTS, MusicLibrary, Track
from server.music.tags import TagReader


class TextHelpers(unittest.TestCase):
    """`norm` folds for matching; `pretty` makes a filename readable."""

    def test_norm_strips_punctuation_and_lowercases(self):
        self.assertEqual(textutil.norm("Amr Diab - Al Leila!"), "amr diab al leila")
        self.assertEqual(textutil.norm("  hip_hop  "), "hip hop")

    def test_norm_handles_empty_and_none(self):
        self.assertEqual(textutil.norm(""), "")
        self.assertEqual(textutil.norm(None), "")

    def test_norm_collapses_runs_of_separators(self):
        self.assertEqual(textutil.norm("a---b___c"), "a b c")

    def test_pretty_turns_separators_into_spaces(self):
        self.assertEqual(textutil.pretty("Amr_Diab-Al_Leila"), "Amr Diab Al Leila")

    def test_pretty_preserves_case(self):
        self.assertEqual(textutil.pretty("Hello_World"), "Hello World")

    def test_pretty_handles_empty_and_none(self):
        self.assertEqual(textutil.pretty(""), "")
        self.assertEqual(textutil.pretty(None), "")


class Scoring(unittest.TestCase):
    """Match scoring is deliberately coarse — spoken titles arrive misheard and partial."""

    BLOB = "al leila"

    def test_tiers_are_ordered_exact_prefix_substring_miss(self):
        exact = MusicLibrary.score("al leila", self.BLOB)
        prefix = MusicLibrary.score("al", self.BLOB)
        substr = MusicLibrary.score("leila", self.BLOB)
        miss = MusicLibrary.score("zzz", self.BLOB)
        self.assertEqual(miss, 0)
        self.assertGreater(exact, prefix)
        self.assertGreater(prefix, substr)
        self.assertGreater(substr, miss)

    def test_shared_words_add_to_the_score(self):
        self.assertGreater(MusicLibrary.score("al leila", self.BLOB),
                           MusicLibrary.score("al", self.BLOB))

    def test_squashed_spelling_still_matches(self):
        """'alleila' (no space) must still find 'al leila'."""
        self.assertGreater(MusicLibrary.score("alleila", self.BLOB), 0)

    def test_unrelated_query_scores_zero(self):
        self.assertEqual(MusicLibrary.score("completely different", self.BLOB), 0)


class SyntheticLibrary(unittest.TestCase):
    """A library built from empty files in a temp dir: deterministic, no real audio."""

    FILES = ["Amr Diab - Al Leila.mp3", "hip_hop.mp3",
             "Some Artist - Another Song.m4a", "notes.txt"]

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        for n in self.FILES:
            (self.dir / n).write_bytes(b"")
        # no TagReader: empty files have no tags, so names come from filenames
        self.lib = MusicLibrary(dirs=[self.dir], tags=TagReader())

    def tearDown(self):
        self._tmp.cleanup()

    def test_only_audio_extensions_are_indexed(self):
        names = {t.path.name for t in self.lib.tracks()}
        self.assertNotIn("notes.txt", names)
        self.assertEqual(len(names), 3)

    def test_not_empty(self):
        self.assertFalse(self.lib.is_empty())

    def test_names_are_tidied_filenames(self):
        self.assertIn("hip hop", self.lib.names())

    def test_empty_query_lists_alphabetically(self):
        self.assertEqual(self.lib.names(), sorted(self.lib.names(), key=str.lower))

    def test_limit_is_respected(self):
        self.assertEqual(len(self.lib.names("", limit=2)), 2)

    def test_search_finds_by_partial_title(self):
        self.assertIn("Amr Diab Al Leila", self.lib.names("leila"))

    def test_search_is_case_insensitive(self):
        self.assertEqual(self.lib.names("LEILA"), self.lib.names("leila"))

    def test_search_misses_return_nothing(self):
        self.assertEqual(self.lib.names("zzqq nonexistent wobble"), [])

    def test_match_resolves_a_spoken_name(self):
        track, names = self.lib.match("al leila")
        self.assertIsNotNone(track)
        self.assertEqual(track.path.name, "Amr Diab - Al Leila.mp3")
        self.assertEqual(len(names), 3)

    def test_match_with_no_query_returns_the_first_track(self):
        track, _ = self.lib.match("")
        self.assertIsNotNone(track)
        self.assertIn(track.path.suffix.lower(), MUSIC_EXTS)

    def test_match_miss_still_returns_the_catalogue(self):
        """So a miss can offer alternatives instead of a dead end."""
        track, names = self.lib.match("zzqq nonexistent wobble")
        self.assertIsNone(track)
        self.assertEqual(len(names), 3)

    def test_duplicate_stems_are_deduped(self):
        (self.dir / "hip_hop.wav").write_bytes(b"")       # same stem, different container
        stems = [t.path.stem for t in self.lib.tracks()]
        self.assertEqual(len(stems), len(set(stems)))

    def test_random_other_never_returns_the_excluded_track(self):
        first = str(self.lib.tracks()[0].path)
        for _ in range(12):
            other = self.lib.random_other(exclude=first)
            self.assertIsNotNone(other)
            self.assertNotEqual(str(other.path), first)

    def test_random_other_returns_none_for_a_single_track_library(self):
        only = MusicLibrary(dirs=[self.dir / "nope"], tags=TagReader())
        self.assertIsNone(only.random_other())

    def test_display_name_works_for_paths_outside_the_index(self):
        self.assertEqual(self.lib.display_name(Path("/elsewhere/My_Song.mp3")), "My Song")

    def test_new_files_are_picked_up_without_a_restart(self):
        before = len(self.lib.tracks())
        (self.dir / "Brand New Track.mp3").write_bytes(b"")
        self.assertEqual(len(self.lib.tracks()), before + 1)


class EmptyLibrary(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.lib = MusicLibrary(dirs=[Path(self._tmp.name)])

    def tearDown(self):
        self._tmp.cleanup()

    def test_is_empty(self):
        self.assertTrue(self.lib.is_empty())

    def test_search_and_names_are_empty(self):
        self.assertEqual(self.lib.search("anything"), [])
        self.assertEqual(self.lib.names(), [])

    def test_match_returns_nothing_and_no_names(self):
        track, names = self.lib.match("anything")
        self.assertIsNone(track)
        self.assertEqual(names, [])

    def test_missing_directory_is_not_an_error(self):
        lib = MusicLibrary(dirs=[Path("/definitely/not/here")])
        self.assertEqual(lib.tracks(), [])


class RealLibrary(unittest.TestCase):
    """Against the repo's actual music/ dir — skipped when it's empty."""

    def setUp(self):
        self.lib = MusicLibrary()
        if self.lib.is_empty():
            self.skipTest("no local music library present")

    def test_lists_at_least_one_track(self):
        self.assertGreaterEqual(len(self.lib.names()), 1)

    def test_every_indexed_file_exists_with_an_audio_extension(self):
        for t in self.lib.tracks():
            self.assertTrue(t.path.exists())
            self.assertIn(t.path.suffix.lower(), MUSIC_EXTS)

    def test_every_track_has_a_non_empty_name(self):
        for t in self.lib.tracks():
            self.assertTrue(t.name.strip(), t.path)

    def test_gibberish_matches_nothing(self):
        track, names = self.lib.match("zzqqxnonexistent wobble")
        self.assertIsNone(track)
        self.assertTrue(names)


class Tags(unittest.TestCase):
    """TagReader degrades to filenames rather than raising."""

    def setUp(self):
        self.tags = TagReader()
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_file_falls_back_to_the_filename(self):
        m = self.tags.read(self.dir / "Some_Song.mp3")
        self.assertEqual(m["name"], "Some Song")
        self.assertIsNone(m["title"])
        self.assertFalse(m["has_art"])

    def test_untagged_file_falls_back_to_the_filename(self):
        p = self.dir / "Another_One.mp3"
        p.write_bytes(b"")
        self.assertEqual(self.tags.name_for(p), "Another One")

    def test_artwork_absent(self):
        self.assertEqual(self.tags.artwork(self.dir / "nope.mp3"), (None, None))

    def test_cache_is_per_instance(self):
        p = self.dir / "x.mp3"
        p.write_bytes(b"")
        self.tags.read(p)
        self.assertTrue(self.tags._cache)
        self.assertFalse(TagReader()._cache)

    def test_repeated_reads_are_cached(self):
        p = self.dir / "x.mp3"
        p.write_bytes(b"")
        self.assertIs(self.tags.read(p), self.tags.read(p))


class TrackRepr(unittest.TestCase):

    def test_repr_names_the_track(self):
        self.assertIn("Al Leila", repr(Track(Path("/a.mp3"), "Al Leila", "al leila")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
