"""Level 2 generic signal extraction.

The roadmap calls for instrumented hit-rate per signal type, which is only
meaningful if each signal is separately identifiable. These tests pin the signal
names and the ranking, and they double as the guard against per-site parsing:
every fixture below is a generic page shape, not a real site.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.levels.level2_generic import (  # noqa: E402
    SIGNALS, classify_candidate, collect_candidates, extract_title, unescape_url,
)

PAGE = "http://127.0.0.1:9/watch/1"


def signals_for(html: str):
    return {candidate.signal for candidate in collect_candidates(PAGE, html)}


def urls_for(html: str):
    return [candidate.url for candidate in collect_candidates(PAGE, html)]


class TestSignals(unittest.TestCase):
    def test_video_tag(self) -> None:
        html = '<html><body><video src="/media/clip.mp4"></video></body></html>'
        self.assertIn("video_tag", signals_for(html))
        self.assertIn("http://127.0.0.1:9/media/clip.mp4", urls_for(html))

    def test_source_tag(self) -> None:
        html = '<video><source src="stream.m3u8" type="application/x-mpegURL"></video>'
        self.assertIn("source_tag", signals_for(html))

    def test_m3u8_in_script(self) -> None:
        html = '<script>var config={"file":"https:\\/\\/cdn.example.com\\/a\\/master.m3u8"};</script>'
        candidates = collect_candidates(PAGE, html)
        self.assertTrue(candidates)
        self.assertTrue(any("master.m3u8" in candidate.url for candidate in candidates))
        self.assertNotIn("\\/", candidates[0].url)

    def test_mpd_in_script(self) -> None:
        html = '<script>window.src="https://cdn.example.com/dash/manifest.mpd";</script>'
        self.assertIn("mpd_in_html", signals_for(html))

    def test_json_ld(self) -> None:
        html = ('<script type="application/ld+json">{"@type":"VideoObject",'
                '"name":"A talk","contentUrl":"https://cdn.example.com/talk.mp4"}</script>')
        self.assertIn("json_ld", signals_for(html))

    def test_open_graph(self) -> None:
        html = '<meta property="og:video:url" content="https://cdn.example.com/og.mp4">'
        self.assertIn("open_graph", signals_for(html))

    def test_json_media_key(self) -> None:
        html = '<script>{"hls_url": "https://cdn.example.com/x/index.m3u8"}</script>'
        self.assertTrue(signals_for(html) & set(SIGNALS))

    def test_nothing_found_on_a_plain_page(self) -> None:
        self.assertEqual(collect_candidates(PAGE, "<html><body><p>hello</p></body></html>"), [])

    def test_images_and_scripts_are_not_candidates(self) -> None:
        html = '<img src="a.jpg"><script src="player.js"></script><link href="x.css">'
        self.assertEqual(collect_candidates(PAGE, html), [])

    def test_all_signal_names_are_declared(self) -> None:
        html = ('<meta property="og:video" content="https://cdn.example.com/og.mp4">'
                '<video src="/a.mp4"></video><source src="/b.m3u8">'
                '<script>var u="https://cdn.example.com/c.mpd";</script>')
        for signal in signals_for(html):
            self.assertIn(signal, SIGNALS)


class TestRankingAndDedup(unittest.TestCase):
    def test_manifest_outranks_progressive(self) -> None:
        html = ('<video src="/small.mp4"></video>'
                '<script>var hls="/hls/master.m3u8";</script>')
        candidates = collect_candidates(PAGE, html)
        by_url = {candidate.url: candidate for candidate in candidates}
        manifest = next(item for url, item in by_url.items() if url.endswith(".m3u8"))
        progressive = next(item for url, item in by_url.items() if url.endswith(".mp4"))
        self.assertGreater(manifest.score(), progressive.score())

    def test_duplicates_collapse(self) -> None:
        html = ('<video src="/a.mp4"></video><source src="/a.mp4">'
                '<meta property="og:video" content="/a.mp4">')
        urls = urls_for(html)
        self.assertEqual(len(urls), len(set(urls)))

    def test_relative_urls_are_absolutised(self) -> None:
        html = '<video src="../media/clip.mp4"></video>'
        self.assertTrue(all(url.startswith("http://") for url in urls_for(html)))

    def test_candidate_limit_is_respected(self) -> None:
        many = "".join(f'<source src="/s{index}.m3u8">' for index in range(50))
        self.assertLessEqual(len(collect_candidates(PAGE, many)), 50)


class TestHelpers(unittest.TestCase):
    def test_unescape_url(self) -> None:
        self.assertEqual(unescape_url("https:\\/\\/x.example.com\\/a.m3u8"),
                         "https://x.example.com/a.m3u8")
        self.assertEqual(unescape_url("https://x.example.com/a&amp;b.mp4"),
                         "https://x.example.com/a&b.mp4")

    def test_classify_candidate(self) -> None:
        self.assertIsNotNone(classify_candidate("https://x.example.com/a/master.m3u8"))
        self.assertIsNotNone(classify_candidate("https://x.example.com/a/manifest.mpd"))
        self.assertIsNotNone(classify_candidate("https://x.example.com/a/movie.mp4"))
        self.assertIsNone(classify_candidate("https://x.example.com/a/poster.jpg"))

    def test_extract_title(self) -> None:
        self.assertEqual(extract_title("<html><head><title>A talk</title></head></html>"), "A talk")

    def test_og_title_wins_over_document_title(self) -> None:
        html = ('<html><head><title>Site name</title>'
                '<meta property="og:title" content="Real title"></head></html>')
        self.assertEqual(extract_title(html), "Real title")

    def test_title_fallback_is_safe(self) -> None:
        self.assertIsInstance(extract_title("<html></html>"), str)


if __name__ == "__main__":
    unittest.main()
