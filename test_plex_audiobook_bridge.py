#!/usr/bin/env python3
"""Unit tests for Plex Audiobook Bridge."""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import plex_audiobook_bridge as bridge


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


if __name__ == "__main__":
    unittest.main()
