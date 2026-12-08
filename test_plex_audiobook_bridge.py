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

    def test_extract_unlocked_credentials_legacy_code_only(self) -> None:
        html = (
            '<div class="abook-gate-body">'
            "<p>Code:</p><pre><code>legacy-token-without-pw</code></pre>"
            "</div>"
        )
        creds = bridge.extract_unlocked_credentials(html)
        self.assertEqual(creds["search_string"], "legacy-token-without-pw")
        self.assertEqual(creds["password"], "")

    def test_inject_nzb_password_and_validate(self) -> None:
        raw_nzb = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">'
            b'<file poster="u@example" date="1700000000" subject="test (1/1)">'
            b"<groups><group>alt.binaries.mp3.abooks</group></groups>"
            b'<segments><segment bytes="1024" number="1">msg1@host</segment></segments>'
            b"</file></nzb>"
        )
        out = bridge.inject_nzb_password(raw_nzb, "S3cr3t&Pass")
        self.assertTrue(bridge._is_valid_nzb_bytes(out))
        root = ET.fromstring(out)
        metas = [
            el.text
            for el in root.iter()
            if el.tag.endswith("meta") and el.attrib.get("type") == "password"
        ]
        self.assertEqual(metas, ["S3cr3t&Pass"])

    def test_synthesize_nzb_from_xover(self) -> None:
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

    def test_library_index_author_case_and_book_folder(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Andy Weir" / "Project Hail Mary (2021)").mkdir(parents=True)
            orig = bridge.LIBRARY_INDEX
            try:
                bridge.LIBRARY_INDEX = bridge.LibraryIndex(root)
                self.assertTrue(bridge.LIBRARY_INDEX.has_book("andy weir", "Project Hail Mary"))
                author_dir, book_dir = bridge.format_target_book_folder(
                    {
                        "author": "andy weir",
                        "title": "Artemis",
                        "series": "",
                        "seriesNum": "",
                        "year": "2017",
                    }
                )
                self.assertEqual(author_dir, "Andy Weir")
                self.assertEqual(book_dir, "Artemis (2017)")
            finally:
                bridge.LIBRARY_INDEX = orig


if __name__ == "__main__":
    unittest.main()
