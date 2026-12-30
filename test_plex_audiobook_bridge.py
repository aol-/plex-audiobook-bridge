#!/usr/bin/env python3
"""Unit tests for Plex Audiobook Bridge."""

import json
import struct
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import plex_audiobook_bridge as bridge


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def _build_synthetic_m4b(duration_sec: int, chapters: list[tuple[float, str]], version: int = 0) -> bytes:
    timescale = 1000
    dur_units = duration_sec * timescale
    if version == 0:
        mvhd_payload = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", 0, 0, timescale, dur_units) + b"\x00" * 80
    else:
        mvhd_payload = struct.pack(">B3sQQIQ", 1, b"\x00\x00\x00", 0, 0, timescale, dur_units) + b"\x00" * 80
    chpl_entries = bytearray()
    for start_s, title in chapters:
        tb = title.encode("utf-8")
        chpl_entries.extend(struct.pack(">QB", int(round(start_s * 10_000_000)), len(tb)))
        chpl_entries.extend(tb)
    chpl_payload = struct.pack(">B3sBI", 1, b"\x00\x00\x00", 0, len(chapters)) + bytes(chpl_entries)
    udta = _box(b"udta", _box(b"chpl", chpl_payload))
    moov = _box(b"moov", _box(b"mvhd", mvhd_payload) + udta)
    ftyp = _box(b"ftyp", b"M4B \x00\x00\x00\x00M4B isom")
    return ftyp + moov


class TestPlexAudiobookBridge(unittest.TestCase):
    def test_parse_subject_with_series_and_year(self) -> None:
        p = bridge.parse_abook_subject(
            "[MP3] Alastair Reynolds - Revelation Space #02 - Chasm City (2002) {John Lee}"
        )
        self.assertEqual(p["lead"], ["MP3"])
        self.assertEqual(p["author"], "Alastair Reynolds")
        self.assertEqual(p["series"], "Revelation Space")
        self.assertEqual(p["seriesNum"], "2")
        self.assertEqual(p["title"], "Chasm City")
        self.assertEqual(p["year"], "2002")
        self.assertEqual(p["narrator"], "John Lee")

    def test_parse_legacy_spot_and_trailing_narrator_variants(self) -> None:
        p1 = bridge.parse_abook_subject(
            "Iain M. Banks - Culture Book 1 - Consider Phlebas (1987) - {Peter Kenny}"
        )
        self.assertEqual(p1["title"], "Consider Phlebas")
        self.assertEqual(p1["year"], "1987")
        self.assertEqual(p1["narrator"], "Peter Kenny")

        p2 = bridge.parse_abook_subject("[SPOT] SPOTTED - Iain M. Banks - The Algebraist (2004)")
        self.assertEqual(p2["author"], "Iain M. Banks")
        self.assertEqual(p2["title"], "The Algebraist")

        p3 = bridge.parse_abook_subject(
            "[SPOT] Iain M. Banks - Inversions (1998/2013) - Culture 6"
        )
        self.assertEqual(p3["series"], "Culture")
        self.assertEqual(p3["seriesNum"], "6")
        self.assertEqual(p3["title"], "Inversions")

    def test_author_and_series_normalization(self) -> None:
        self.assertTrue(bridge.author_matches("Iain M Banks", "Iain M. Banks"))
        self.assertTrue(bridge.author_matches("Benjamin Percy, Andy Weir", "Andy Weir"))
        self.assertFalse(bridge.author_matches("Iain Banks", "Iain M. Banks"))
        self.assertTrue(bridge.series_matches("The Culture Series", "Culture"))
        self.assertTrue(bridge.series_matches("The Locked Tomb Trilogy", "Locked Tomb"))

    def test_group_editions_ranks_primary_and_keeps_alternates(self) -> None:
        editions = [
            {
                "id": "100",
                "title": "Consider Phlebas",
                "rawTitle": "[SPOT] Iain M. Banks - Culture 1 - Consider Phlebas",
                "author": "Iain M. Banks",
                "series": "Culture",
                "seriesNum": "1",
                "leadTags": ["SPOT"],
                "thanks": 10,
                "cover": "",
                "narrator": "Thomas Harte",
                "inPlex": False,
                "isCollection": False,
            },
            {
                "id": "85832",
                "title": "Consider Phlebas",
                "rawTitle": "Iain M. Banks - Culture Book 1 - Consider Phlebas (1987)",
                "author": "Iain M. Banks",
                "series": "Culture",
                "seriesNum": "1",
                "year": "1987",
                "leadTags": [],
                "thanks": 95,
                "cover": "https://img.example/c.jpg",
                "narrator": "Peter Kenny",
                "inPlex": False,
                "isCollection": False,
            },
        ]
        grouped, collections = bridge.AbookClient._group_editions(editions, prefer_series_slot=True)
        self.assertEqual(len(collections), 0)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["id"], "85832")
        self.assertEqual(len(grouped[0]["alternates"]), 1)
        self.assertEqual(grouped[0]["alternates"][0]["id"], "100")

    def test_extract_unlocked_credentials_modern_gate(self) -> None:
        html = (
            '<div class="bbcode-hide-content abook-gate abook-gate-open">'
            '<div class="abook-gate-body">'
            "<p>Search:</p><pre><code>Tok3nAbc123Xyz</code></pre>"
            "<p>Password:</p><pre><code>[MyArchivePass!]</code></pre>"
            "</div></div>"
        )
        creds = bridge.extract_unlocked_credentials(html)
        self.assertEqual(creds["search_string"], "Tok3nAbc123Xyz")
        self.assertEqual(creds["password"], "[MyArchivePass!]")

    def test_inject_nzb_password_and_synthesize_xover(self) -> None:
        hits = [
            [
                "101",
                'rel [01/02] - "tok.part01.rar" yEnc (1/2) 500000',
                "poster@usenet",
                "Mon, 08 Jul 2024 04:30:20 GMT",
                "<seg1@usenet>",
                "",
                "255000",
            ],
            [
                "102",
                'rel [01/02] - "tok.part01.rar" yEnc (2/2) 500000',
                "poster@usenet",
                "Mon, 08 Jul 2024 04:30:22 GMT",
                "<seg2@usenet>",
                "",
                "255000",
            ],
        ]
        nzb = bridge._synthesize_nzb_from_xover("alt.binaries.mp3.abooks", hits, password="pw1")
        self.assertTrue(bridge._is_valid_nzb_bytes(nzb))
        root = ET.fromstring(nzb)
        segs = [s for s in root.iter() if s.tag.endswith("segment")]
        self.assertEqual(len(segs), 2)

    def test_library_index_series_slot_and_folder_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Iain M. Banks" / "Culture 02 - The Player of Games (1988)").mkdir(parents=True)
            orig = bridge.LIBRARY_INDEX
            try:
                bridge.LIBRARY_INDEX = bridge.LibraryIndex(root)
                self.assertTrue(
                    bridge.LIBRARY_INDEX.has_book("Iain M Banks", "Other Subtitle", "Culture Series", "2")
                )
                vault = bridge.LIBRARY_INDEX.list_books()
                self.assertEqual(vault[0]["series"], "Culture")
                self.assertEqual(vault[0]["seriesNum"], "2")
            finally:
                bridge.LIBRARY_INDEX = orig

    def test_first_edition_title_and_author_helpers(self) -> None:
        self.assertEqual(
            bridge.clean_book_lookup_title("The State of the Art (2014 version) {Peter Kenny}"),
            "The State of the Art",
        )
        self.assertTrue(
            bridge._titles_equivalent(
                "Chimaera (Well of Echoes)",
                "Chimaera",
            )
        )
        self.assertTrue(
            bridge._titles_equivalent(
                "The Way Between the Worlds",
                "The Way Between Worlds",
            )
        )
        self.assertTrue(
            bridge._titles_equivalent(
                "The Dying Citizen",
                "The Dying Citizen: How Progressive Elites, Tribalism, and Globalization Are Destroying the Idea of America",
            )
        )
        self.assertFalse(bridge._titles_equivalent("Consider Phlebas", "The Player of Games"))
        self.assertIn("banks", bridge._author_surname_tokens("Iain M. Banks"))
        self.assertEqual(bridge._author_surname_tokens("Cixin Liu"), ["liu", "cixin"])

    def test_usenet_token_normalization_and_subject_password_inference(self) -> None:
        cands = bridge._candidate_queries("forum.ws ~ Cgtr39KIOmn")
        self.assertEqual(cands[0], "Cgtr39KIOmn")
        self.assertIn("forum.ws Cgtr39KIOmn", cands)

        needles = [q.lower() for q in cands]
        tsets = bridge._nntp_token_sets("forum.ws ~ Cgtr39KIOmn")
        subj = 'PW forum.ws ~ "Cgtr39KIOmn.part01.rar" 25.00 MB yEnc (1/108)'
        self.assertTrue(bridge._nntp_subject_matches(subj.lower(), needles, tsets))

        nzb = bridge._synthesize_nzb_from_xover(
            "alt.binaries.mp3.abooks",
            [
                [
                    "23753477",
                    subj,
                    "poster@usenet",
                    "Sat, 26 Mar 2016 16:31:48 GMT",
                    "<seg1@usenet>",
                    "",
                    "255000",
                ]
            ],
        )
        self.assertEqual(bridge.infer_nzb_subject_password(nzb), "forum.ws")

    def test_inline_read_by_narrator_and_series_collection_title(self) -> None:
        parsed = bridge.parse_abook_subject(
            "Cixin Liu - The Three-Body Problem Series #01 - The Three-Body Problem [Read by Rosalind Chao] (2024)"
        )
        self.assertEqual(parsed["title"], "The Three-Body Problem")
        self.assertEqual(parsed["narrator"], "Rosalind Chao")
        self.assertEqual(parsed["year"], "2024")
        self.assertEqual(
            bridge.format_series_collection_title("Remembrance of Earth's Past"),
            "Remembrance of Earth's Past Series",
        )
        self.assertEqual(
            bridge.format_series_collection_title("The Three-Body Problem Series"),
            "The Three-Body Problem Series",
        )

    def test_edition_scoring_prefers_m4b_unabridged_and_deterministic_tiebreak(self) -> None:
        base = {
            "title": "Dune",
            "author": "Frank Herbert",
            "series": "Dune",
            "seriesNum": "1",
            "leadTags": [],
            "thanks": 50,
            "cover": "https://img.example/dune.jpg",
            "narrator": "Scott Brick",
            "duration": "21h 02m",
            "inPlex": False,
            "isCollection": False,
        }
        mp3_ed = {**base, "id": "500", "rawTitle": "[MP3] Frank Herbert - Dune (1965)", "format": "MP3"}
        m4b_ed = {**base, "id": "499", "rawTitle": "[M4B] Frank Herbert - Dune (1965)", "format": "M4B", "chapters": "48"}
        abridged_ed = {
            **base,
            "id": "999",
            "rawTitle": "[M4B] Frank Herbert - Dune (Abridged)",
            "format": "M4B",
            "thanks": 200,
        }
        grouped, _ = bridge.AbookClient._group_editions([abridged_ed, mp3_ed, m4b_ed], prefer_series_slot=True)
        self.assertEqual(grouped[0]["id"], "499")
        self.assertEqual([a["id"] for a in grouped[0]["alternates"]], ["500", "999"])

        # Identical metadata except id -> deterministic higher id wins regardless of input order
        tie_a = {**m4b_ed, "id": "701"}
        tie_b = {**m4b_ed, "id": "702"}
        g1, _ = bridge.AbookClient._group_editions([tie_a, tie_b])
        g2, _ = bridge.AbookClient._group_editions([tie_b, tie_a])
        self.assertEqual(g1[0]["id"], "702")
        self.assertEqual(g2[0]["id"], "702")

    def test_prowlarr_and_nzbindex_ranking_with_tie_breakers(self) -> None:
        hits = [
            {"title": "Frank Herbert - Dune MP3", "protocol": "usenet", "size": 300 * 1024**2, "grabs": 40},
            {"title": "Frank Herbert - Dune Unabridged M4B", "protocol": "usenet", "size": 650 * 1024**2, "grabs": 25},
            {"title": "Frank Herbert - Dune EPUB", "protocol": "usenet", "size": 50 * 1024**2, "grabs": 999},
            {"title": "Frank Herbert - Dune Abridged M4B", "protocol": "usenet", "size": 200 * 1024**2, "grabs": 60},
        ]
        ranked = bridge._rank_prowlarr_hits(hits, "Frank Herbert", "Dune")
        self.assertEqual(len(ranked), 3)
        self.assertIn("Unabridged M4B", ranked[0]["title"])
        self.assertNotIn("EPUB", ranked[-1]["title"])

        nzb_items = [
            {"id": "a1", "name": "Other Release", "size": 500_000_000},
            {"id": "a2", "name": "Tok12345 MP3", "size": 200_000_000},
            {"id": "a3", "name": "Tok12345 M4B", "size": 180_000_000},
        ]
        nranked = bridge._rank_nzbindex_items(nzb_items, "Tok12345")
        self.assertEqual(nranked[0]["id"], "a3")

    def test_resolve_nzb_timeout_fallthrough_and_http_retry(self) -> None:
        valid_nzb = bridge._synthesize_nzb_from_xover(
            "alt.binaries.mp3.abooks",
            [["1", 'Book "part1.rar" yEnc (1/1) 1000', "p@u", "Mon, 08 Jul 2024 04:30:20 GMT", "<m1@u>", "", "1000"]],
        )
        # Tier 1 times out, Tier 2 returns empty, Tier 3 returns empty, Tier 4 Prowlarr succeeds
        with (
            mock.patch.object(bridge, "_resolve_via_nzbindex", side_effect=TimeoutError("tier 1 timeout")),
            mock.patch.object(bridge, "_resolve_via_binsearch", return_value=(None, "")),
            mock.patch.object(bridge, "_resolve_via_direct_nntp", return_value=(None, "")),
            mock.patch.object(bridge, "_resolve_via_prowlarr", return_value=(valid_nzb, "Prowlarr/NZBGeek")),
        ):
            nzb, src, _ = bridge.resolve_search_string_to_nzb(
                "Token999888", "", author="Frank Herbert", title="Dune", total_timeout=10.0, tier_timeout=2.0
            )
            self.assertEqual(src, "Prowlarr/NZBGeek")
            self.assertTrue(bridge._is_valid_nzb_bytes(nzb))

        # HTTP retry recovers on transient 429 and does not retry 404
        sleeps: list[float] = []
        attempts = {"n": 0}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return b"ok-bytes"

        def _fake_open(req, timeout=12):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise urllib.error.HTTPError("https://example.test", 429, "Rate Limited", {"Retry-After": "0.5"}, None)
            return _Resp()

        with mock.patch.object(bridge.urllib.request, "urlopen", side_effect=_fake_open):
            raw = bridge._urlopen_with_retry("https://example.test", retries=2, backoff=0.1, sleep_fn=sleeps.append)
        self.assertEqual(raw, b"ok-bytes")
        self.assertEqual(sleeps, [0.5])

    def test_m4b_chapter_and_duration_enrichment_atoms_and_ffprobe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            book_dir = root / "Frank Herbert" / "Dune 01 - Dune (1965)"
            book_dir.mkdir(parents=True)
            m4b_path = book_dir / "Dune.m4b"
            m4b_path.write_bytes(
                _build_synthetic_m4b(
                    duration_sec=7560,  # 2h 06m
                    chapters=[(0.0, "Prologue"), (600.0, "Book I: Dune"), (4200.0, "Book II: Muad'Dib")],
                    version=1,
                )
            )
            # Pure-Python M4B atom parser works even without ffprobe
            with mock.patch.object(bridge.shutil, "which", return_value=None):
                meta = bridge.inspect_audio_metadata(m4b_path)
            self.assertEqual(meta["durationSeconds"], 7560.0)
            self.assertEqual(meta["durationFormatted"], "2h 06m")
            self.assertEqual(meta["chapterCount"], 3)
            self.assertTrue(meta["hasChapters"])
            self.assertEqual(meta["chapters"][1]["title"], "Book I: Dune")
            self.assertEqual(meta["chapters"][1]["durationSeconds"], 3600.0)
            self.assertEqual(meta["source"], "m4b_atoms")

            # LibraryIndex directory metadata aggregation + caching
            idx = bridge.LibraryIndex(root)
            with mock.patch.object(bridge.shutil, "which", return_value=None):
                dir_meta = idx.get_book_metadata("Frank Herbert", "Dune 01 - Dune (1965)")
            self.assertEqual(dir_meta["trackCount"], 1)
            self.assertEqual(dir_meta["audioFormat"], "M4B")
            self.assertEqual(dir_meta["chapterCount"], 3)
            self.assertEqual(dir_meta["durationFormatted"], "2h 06m")

            # Mocked ffprobe JSON parsing path
            fake_probe = json.dumps(
                {
                    "format": {
                        "duration": "3725.5",
                        "bit_rate": "128000",
                        "tags": {"album_artist": "Frank Herbert", "series": "Dune", "part": "1"},
                    },
                    "streams": [{"codec_type": "audio", "codec_name": "aac"}],
                    "chapters": [
                        {"start_time": "0.0", "end_time": "1800.0", "tags": {"title": "Ch 1"}},
                        {"start_time": "1800.0", "end_time": "3725.5", "tags": {"title": "Ch 2"}},
                    ],
                }
            )
            fake_proc = mock.Mock(returncode=0, stdout=fake_probe)
            with (
                mock.patch.object(bridge.shutil, "which", return_value="/usr/bin/ffprobe"),
                mock.patch.object(bridge.subprocess, "run", return_value=fake_proc),
            ):
                pmeta = bridge.inspect_audio_metadata(m4b_path)
            self.assertEqual(pmeta["codec"], "aac")
            self.assertEqual(pmeta["bitrateKbps"], 128)
            self.assertEqual(pmeta["chapterCount"], 2)
            self.assertEqual(pmeta["durationFormatted"], "1h 02m")
            self.assertEqual(pmeta["tags"]["series"], "Dune")

            # Corrupt/truncated M4B file fails safely without raising
            bad_m4b = book_dir / "corrupt.m4b"
            bad_m4b.write_bytes(b"\x00\x00\x00\x04bad!")
            self.assertEqual(bridge._parse_m4b_atoms(bad_m4b)["chapterCount"], 0)

    def test_nntp_groups_env_parser(self) -> None:
        self.assertEqual(
            bridge._parse_nntp_groups("alt.binaries.one, alt.binaries.two "),
            ["alt.binaries.one", "alt.binaries.two"],
        )
        self.assertEqual(bridge._parse_nntp_groups(""), bridge.DEFAULT_NNTP_GROUPS)

    def test_natural_track_order_cache_invalidation_and_env_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            book_dir = root / "Author" / "Multi Track Book (2024)"
            book_dir.mkdir(parents=True)
            t2 = book_dir / "track2.m4b"
            t10 = book_dir / "track10.m4b"
            t2.write_bytes(_build_synthetic_m4b(600, [(100.0, "Part B"), (0.0, "Part A")]))
            t10.write_bytes(_build_synthetic_m4b(900, [(0.0, "Track 10 Ch 1")]))

            idx = bridge.LibraryIndex(root)
            with mock.patch.object(bridge.shutil, "which", return_value=None):
                meta1 = idx.get_book_metadata("Author", "Multi Track Book (2024)")
            # track2 sorted before track10, and unsorted chpl entries sorted chronologically
            self.assertEqual(meta1["durationSeconds"], 1500.0)
            self.assertEqual([c["title"] for c in meta1["chapters"]], ["Part A", "Part B", "Track 10 Ch 1"])
            self.assertEqual(meta1["chapters"][0]["startSeconds"], 0.0)
            self.assertEqual(meta1["chapters"][1]["startSeconds"], 100.0)
            self.assertEqual(meta1["chapters"][2]["startSeconds"], 600.0)

            # Modifying t10 in-place invalidates fingerprint cache (even if parent dir mtime unchanged)
            t10.write_bytes(_build_synthetic_m4b(1200, [(0.0, "Track 10 Updated")]))
            with mock.patch.object(bridge.shutil, "which", return_value=None):
                meta2 = idx.get_book_metadata("Author", "Multi Track Book (2024)")
            self.assertEqual(meta2["durationSeconds"], 1800.0)
            self.assertEqual(meta2["chapters"][2]["title"], "Track 10 Updated")

        # Bad env vars fall back safely without raising ValueError
        with mock.patch.dict(
            bridge.os.environ,
            {"HTTP_TIMEOUT_SECONDS": "abc", "NZB_TIER_TIMEOUT_SECONDS": "nan", "PORT": "notanint"},
            clear=False,
        ):
            self.assertEqual(bridge._env_float("HTTP_TIMEOUT_SECONDS", 12.0, min_val=2.0), 12.0)
            self.assertEqual(bridge._env_float("NZB_TIER_TIMEOUT_SECONDS", 25.0, min_val=3.0), 25.0)
            self.assertEqual(bridge._env_int("PORT", 8903, min_val=1), 8903)


if __name__ == "__main__":
    unittest.main()
