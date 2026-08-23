"""DRM and paywall detection.

Binding constraint #2 of the brief: no DRM, no subscription bypass. Detection
lives in one module so that every level (yt-dlp, generic parse, browser capture)
refuses on the same evidence.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.drm import (  # noqa: E402
    AES128, CLEAR, DRM, PAYWALL, PAYWALL_MARKERS, classify_dash, classify_hls,
    classify_page, classify_response, classify_ytdlp_stderr, is_license_url,
    parse_attributes, strongest,
)
from vidpipe.errors import DrmProtectedError, PaywallError  # noqa: E402

CLEAN_HLS = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:4
#EXTINF:4.000,
0.ts
#EXT-X-ENDLIST
"""

CLEAN_MPD = """<?xml version="1.0"?>
<MPD mediaPresentationDuration="PT10S" type="static">
  <Period><AdaptationSet mimeType="video/mp4"><Representation id="1" bandwidth="800000">
  <BaseURL>v.mp4</BaseURL></Representation></AdaptationSet></Period>
</MPD>
"""

WIDEVINE_MPD = """<?xml version="1.0"?>
<MPD>
  <Period><AdaptationSet mimeType="video/mp4">
    <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>
    <Representation id="1" bandwidth="800000"><BaseURL>v.mp4</BaseURL></Representation>
  </AdaptationSet></Period>
</MPD>
"""

PLAYREADY_MPD = WIDEVINE_MPD.replace(
    "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed", "9a04f079-9840-4286-ab92-e65be0885f95"
)


class TestHls(unittest.TestCase):
    def test_clean_playlist(self) -> None:
        verdict = classify_hls(CLEAN_HLS)
        self.assertEqual(verdict.kind, CLEAR)
        self.assertFalse(verdict.blocked)

    def test_aes128_is_its_own_category(self) -> None:
        text = CLEAN_HLS.replace(
            "#EXT-X-TARGETDURATION:4",
            '#EXT-X-TARGETDURATION:4\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"',
        )
        self.assertEqual(classify_hls(text).kind, AES128)

    def test_fairplay(self) -> None:
        text = CLEAN_HLS.replace(
            "#EXT-X-TARGETDURATION:4",
            '#EXT-X-TARGETDURATION:4\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://abc",'
            'KEYFORMAT="com.apple.streamingkeydelivery"',
        )
        verdict = classify_hls(text)
        self.assertEqual(verdict.kind, DRM)
        self.assertTrue(verdict.blocked)
        with self.assertRaises(DrmProtectedError):
            verdict.raise_if_blocked()

    def test_widevine_keyformat(self) -> None:
        text = CLEAN_HLS.replace(
            "#EXT-X-TARGETDURATION:4",
            '#EXT-X-TARGETDURATION:4\n#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,'
            'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",URI="x"',
        )
        self.assertEqual(classify_hls(text).kind, DRM)

    def test_session_key_is_not_missed(self) -> None:
        text = CLEAN_HLS.replace(
            "#EXT-X-TARGETDURATION:4",
            '#EXT-X-TARGETDURATION:4\n#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,'
            'KEYFORMAT="com.microsoft.playready",URI="data:;base64,AA"',
        )
        self.assertEqual(classify_hls(text).kind, DRM)


class TestDash(unittest.TestCase):
    def test_clean_mpd(self) -> None:
        self.assertEqual(classify_dash(CLEAN_MPD).kind, CLEAR)

    def test_widevine_pssh(self) -> None:
        self.assertEqual(classify_dash(WIDEVINE_MPD).kind, DRM)

    def test_playready_pssh(self) -> None:
        self.assertEqual(classify_dash(PLAYREADY_MPD).kind, DRM)

    def test_cenc_without_system_id_still_blocks(self) -> None:
        text = CLEAN_MPD.replace(
            "<Representation",
            '<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" '
            'value="cenc"/><Representation',
        )
        self.assertTrue(classify_dash(text).blocked)


class TestPageAndResponse(unittest.TestCase):
    def test_eme_in_page(self) -> None:
        html = '<html><script>navigator.requestMediaKeySystemAccess("com.widevine.alpha")</script></html>'
        self.assertEqual(classify_page(html).kind, DRM)

    def test_paywall_prose_alone_does_not_abort(self) -> None:
        # Deliberate: "members only" in a footer must not kill a legitimate job.
        # Page scanning looks for EME calls only; entitlement comes from HTTP.
        marker = next(iter(PAYWALL_MARKERS))
        html = "<html><body><div>" + marker + "</div></body></html>"
        self.assertEqual(classify_page(html).kind, CLEAR)

    def test_paywall_prose_on_readable_page_does_not_block(self) -> None:
        # Regression, 0.12.1. README, ARCHITECTURE section 6, POLICY.md and the
        # CHANGELOG all state that page prose is not entitlement: only the HTTP
        # status blocks. classify_response contradicted all four and returned
        # PAYWALL for prose at ANY status, so a single phrase on a readable page
        # aborted the job with AUTH_REQUIRED - a HARD_STOP code, so no level
        # retried. This was the top source of "it blocks valid links".
        marker = next(iter(PAYWALL_MARKERS))
        verdict = classify_response(200, "<html><body>" + marker + "</body></html>")
        self.assertEqual(verdict.kind, CLEAR)
        self.assertFalse(verdict.blocked)
        verdict.raise_if_blocked()  # must not raise
        # Still reported, so `vidpipe why` can show what was ignored.
        self.assertTrue(verdict.evidence)

    def test_article_about_paywalls_is_not_a_paywall(self) -> None:
        html = ("<html><body><h1>How paywalls work</h1>"
                "<p>subscription required is a common pattern.</p></body></html>")
        self.assertFalse(classify_response(200, html).blocked)

    def test_footer_marker_with_redirect_does_not_block(self) -> None:
        marker = next(iter(PAYWALL_MARKERS))
        self.assertFalse(classify_response(302, marker).blocked)

    def test_unauthorized_still_blocks(self) -> None:
        self.assertTrue(classify_response(401).blocked)
        self.assertTrue(classify_response(402).blocked)

    def test_forbidden_with_marker_still_blocks(self) -> None:
        marker = next(iter(PAYWALL_MARKERS))
        verdict = classify_response(403, "<html>" + marker + "</html>")
        self.assertEqual(verdict.kind, PAYWALL)
        with self.assertRaises(PaywallError):
            verdict.raise_if_blocked()

    def test_forbidden_without_marker_does_not_block(self) -> None:
        self.assertFalse(classify_response(403, "forbidden").blocked)

    def test_ordinary_page_is_clear(self) -> None:
        self.assertEqual(classify_page("<html><body><video src='a.mp4'></video></body></html>").kind, CLEAR)

    def test_payment_required_response(self) -> None:
        self.assertTrue(classify_response(402).blocked)

    def test_ok_response_is_clear(self) -> None:
        self.assertEqual(classify_response(200, "hello").kind, CLEAR)

    def test_license_url_detection(self) -> None:
        self.assertTrue(is_license_url("https://lic.example.com/widevine/license?x=1"))
        self.assertTrue(is_license_url("https://example.com/playready/rightsmanager.asmx"))
        self.assertFalse(is_license_url("https://cdn.example.com/hls/segment-1.ts"))

    def test_license_url_still_catches_bare_endpoints(self) -> None:
        self.assertTrue(is_license_url("https://api.example.com/license"))
        self.assertTrue(is_license_url("https://api.example.com/licence?asset=7"))
        self.assertTrue(is_license_url("https://example.com/drm-proxy/acquire"))
        self.assertTrue(is_license_url("https://example.com/getLicense"))
        self.assertTrue(is_license_url("https://example.com/license-server/x"))

    def test_license_url_does_not_match_content_paths(self) -> None:
        # Regression, 0.12.1. `/licen[cs]e` matched as a bare substring, so a
        # media URL under /licensed-content/ or /licenses/ was read as licence
        # traffic. In the extension bridge ONE such candidate returns 403
        # DRM_PROTECTED for the whole capture, killing a legitimate job.
        self.assertFalse(is_license_url("https://cdn.example.com/licensed-content/v.mp4"))
        self.assertFalse(is_license_url("https://cdn.example.com/licenses/open-source.html"))
        self.assertFalse(is_license_url("https://cdn.example.com/license/master.m3u8"))
        self.assertFalse(is_license_url("https://cdn.example.com/license/stream.mpd"))
        self.assertFalse(is_license_url("https://example.com/license/player.js"))
        self.assertFalse(is_license_url("https://example.com/licensing/terms.html"))

    def test_real_drm_manifests_still_block_after_the_fix(self) -> None:
        # The narrowing above must not touch the authoritative manifest checks.
        self.assertTrue(classify_dash(WIDEVINE_MPD).blocked)
        self.assertTrue(classify_dash(PLAYREADY_MPD).blocked)
        fairplay = CLEAN_HLS.replace(
            "#EXT-X-TARGETDURATION:4",
            '#EXT-X-TARGETDURATION:4\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://a",'
            'KEYFORMAT="com.apple.streamingkeydelivery"',
        )
        self.assertTrue(classify_hls(fairplay).blocked)

    def test_ytdlp_stderr(self) -> None:
        self.assertEqual(
            classify_ytdlp_stderr("ERROR: [generic] This video is DRM protected").kind, DRM
        )


class TestSeverity(unittest.TestCase):
    def test_strongest_wins(self) -> None:
        clear = classify_hls(CLEAN_HLS)
        drm = classify_dash(WIDEVINE_MPD)
        self.assertEqual(strongest(clear, drm).kind, DRM)
        self.assertEqual(strongest(clear, None).kind, CLEAR)

    def test_attribute_parsing(self) -> None:
        attrs = parse_attributes('METHOD=AES-128,URI="key.bin",IV=0x00')
        self.assertEqual(attrs["METHOD"], "AES-128")
        self.assertEqual(attrs["URI"], "key.bin")


if __name__ == "__main__":
    unittest.main()
