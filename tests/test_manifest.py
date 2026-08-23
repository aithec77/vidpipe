"""Manifest parsing, variant choice, and the two refusals.

These tests are the reason the DRM constraint is real code and not a promise:
a Widevine or FairPlay signal must raise before a single segment is fetched.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.errors import (  # noqa: E402
    HARD_STOP_CODES, DrmProtectedError, EncryptedStreamError, ManifestError,
)
from vidpipe.manifest import HLS, resolve_hls  # noqa: E402

BASE = "http://127.0.0.1:9/"

MEDIA = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:2
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-PLAYLIST-TYPE:VOD
#EXTINF:2.000,
{prefix}0.ts
#EXTINF:2.000,
{prefix}1.ts
#EXT-X-ENDLIST
"""

SUBS = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:4
#EXTINF:4.000,
sub.vtt
#EXT-X-ENDLIST
"""

MASTER = """#EXTM3U
#EXT-X-VERSION:4
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="a.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Russian",LANGUAGE="ru",URI="a-ru.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",DEFAULT=YES,URI="s.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x480,CODECS="avc1.42c01e,mp4a.40.2",AUDIO="aud",SUBTITLES="subs"
v480.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",AUDIO="aud",SUBTITLES="subs"
v1080.m3u8
"""

FILES = {
    "master.m3u8": MASTER,
    "v480.m3u8": MEDIA.format(prefix="v480-"),
    "v1080.m3u8": MEDIA.format(prefix="v1080-"),
    "a.m3u8": MEDIA.format(prefix="a-en-"),
    "a-ru.m3u8": MEDIA.format(prefix="a-ru-"),
    "s.m3u8": SUBS,
}


def fetch(url: str) -> str:
    name = url.rsplit("/", 1)[-1]
    if name not in FILES:
        raise OSError(f"404 {name}")
    return FILES[name]


class TestHls(unittest.TestCase):
    def resolve(self, **kwargs):
        options = {"max_height": None, "languages": ["en"], "want_subtitles": True,
                   "audio_only": False}
        options.update(kwargs)
        return resolve_hls(BASE + "master.m3u8", MASTER, fetch, **options)

    def test_separate_audio_and_subtitles_are_found(self) -> None:
        media = self.resolve()
        self.assertEqual(media.kind, HLS)
        self.assertIsNotNone(media.video)
        self.assertIsNotNone(media.audio)
        self.assertTrue(media.expects_audio)
        self.assertEqual(len(media.video.segments), 2)
        self.assertEqual(len(media.audio.segments), 2)
        self.assertEqual(len(media.subtitles), 1)
        self.assertTrue(media.evidence.get("separate_audio"))

    def test_highest_variant_by_default(self) -> None:
        media = self.resolve()
        self.assertIn("v1080", media.evidence["variant"])

    def test_quality_cap_selects_lower_variant(self) -> None:
        media = self.resolve(max_height=480)
        self.assertIn("v480", media.evidence["variant"])

    def test_language_priority(self) -> None:
        media = self.resolve(languages=["ru", "en"])
        self.assertTrue(any("a-ru" in segment.url for segment in media.audio.segments))

    def test_audio_only_returns_audio_track(self) -> None:
        media = self.resolve(audio_only=True)
        self.assertIsNone(media.video)
        self.assertIsNotNone(media.audio)

    def test_missing_subtitle_never_fails_the_job(self) -> None:
        broken = MASTER.replace('URI="s.m3u8"', 'URI="s-missing.m3u8"')
        media = resolve_hls(BASE + "master.m3u8", broken, fetch, max_height=None,
                            languages=["en"], want_subtitles=True, audio_only=False)
        self.assertEqual(media.subtitles, [])
        self.assertIsNotNone(media.audio)

    def test_missing_audio_is_remembered_not_ignored(self) -> None:
        """A declared-but-unfetchable audio track must still force the gate."""
        broken = MASTER.replace('URI="a.m3u8"', 'URI="a-missing.m3u8"')
        broken = broken.replace('URI="a-ru.m3u8"', 'URI="a-ru-missing.m3u8"')
        media = resolve_hls(BASE + "master.m3u8", broken, fetch, max_height=None,
                            languages=["en"], want_subtitles=False, audio_only=False)
        self.assertIsNone(media.audio)
        self.assertTrue(media.audio_declared)
        self.assertTrue(media.expects_audio, "silent output must be treated as a failure")


class TestRefusals(unittest.TestCase):
    def test_fairplay_media_playlist_aborts(self) -> None:
        text = MEDIA.format(prefix="v-").replace(
            "#EXT-X-MEDIA-SEQUENCE:0",
            '#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key",'
            'KEYFORMAT="com.apple.streamingkeydelivery"',
        )
        with self.assertRaises(DrmProtectedError):
            resolve_hls(BASE + "v.m3u8", text, fetch, max_height=None, languages=["en"],
                        want_subtitles=False, audio_only=False)

    def test_widevine_keyformat_aborts(self) -> None:
        text = MEDIA.format(prefix="v-").replace(
            "#EXT-X-MEDIA-SEQUENCE:0",
            '#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,AAA",'
            'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"',
        )
        with self.assertRaises(DrmProtectedError):
            resolve_hls(BASE + "v.m3u8", text, fetch, max_height=None, languages=["en"],
                        want_subtitles=False, audio_only=False)

    def test_aes128_is_refused_loudly_not_garbled(self) -> None:
        """We cannot decrypt AES-128, so we must not pretend the file is fine."""
        text = MEDIA.format(prefix="v-").replace(
            "#EXT-X-MEDIA-SEQUENCE:0",
            '#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"',
        )
        with self.assertRaises(ManifestError) as caught:
            resolve_hls(BASE + "v.m3u8", text, fetch, max_height=None, languages=["en"],
                        want_subtitles=False, audio_only=False)
        message = f"{caught.exception.user_message} {caught.exception.remediation}"
        self.assertIn("AES-128", message)
        self.assertIn("Level 1", message)
        # Reported accurately, but still a ManifestError so the candidate loops in
        # manifest.py and level2_generic.py keep moving to the next variant.
        self.assertEqual(caught.exception.code, "ENCRYPTED_STREAM")

    def test_encrypted_stream_is_not_a_hard_stop(self) -> None:
        """AES-128 is transport encryption, not a protection measure.

        If this code ever lands in HARD_STOP_CODES, an AES-128 playlist would
        abort the whole job instead of falling through to Level 1, which decrypts
        it natively. That would be a regression dressed up as a safety feature.
        """
        self.assertNotIn(EncryptedStreamError.code, HARD_STOP_CODES)
        self.assertTrue(EncryptedStreamError.retryable)
        self.assertTrue(issubclass(EncryptedStreamError, ManifestError))


if __name__ == "__main__":
    unittest.main()
