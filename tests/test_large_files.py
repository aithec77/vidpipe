"""Large-file streaming, resume integrity and storage errors."""

from __future__ import annotations

import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vidpipe.config import Config
from vidpipe.errors import InsufficientStorageError
from vidpipe.http import HttpClient, SegmentPool
from vidpipe.manifest import Segment, Track
from vidpipe.media import run_ffmpeg


class FakeResponse:
    def __init__(self, chunks, *, status=200, headers=None):
        self.status = status
        self.headers = headers or {}
        self.chunks = list(chunks)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, _size=-1):
        return self.chunks.pop(0) if self.chunks else b""


class FailingSink:
    def write(self, _chunk):
        raise OSError(errno.ENOSPC, "No space left on device")


class TestLargeFileStreaming(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = Config.from_dict({"network": {"retries": 0}}).network
        self.client = HttpClient(self.cfg)

    def test_large_content_length_streams_to_sink_without_body_buffer(self) -> None:
        advertised = 25_000_000_000
        chunks = [b"x" * self.cfg.chunk_size for _ in range(8)]
        response = FakeResponse(chunks, headers={"content-length": str(advertised)})
        with tempfile.TemporaryDirectory() as tmp, \
                patch("vidpipe.http.urlopen", return_value=response):
            target = Path(tmp) / "large.part"
            with target.open("wb") as sink:
                result = self.client.request("http://large.test/video.mp4", sink=sink)
            self.assertEqual(result.length, advertised)
            self.assertEqual(result.body, b"")
            self.assertEqual(target.stat().st_size, self.cfg.chunk_size * 8)

    def test_ignored_resume_range_restarts_instead_of_appending(self) -> None:
        payload = b"fresh-complete-media"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "video.mp4"
            target.with_suffix(".mp4.part").write_bytes(b"stale-partial")
            ignored = FakeResponse([payload], status=200,
                                   headers={"content-length": str(len(payload))})
            restarted = FakeResponse([payload], status=200,
                                     headers={"content-length": str(len(payload))})
            pool = SegmentPool(self.cfg, self.client)
            with patch("vidpipe.http.urlopen", side_effect=[ignored, restarted]) as request:
                result = pool._download_file("http://large.test/video.mp4", target)
            self.assertEqual(result.read_bytes(), payload)
            self.assertEqual(request.call_count, 2)

    def test_valid_resume_appends_only_the_requested_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "video.mp4"
            target.with_suffix(".mp4.part").write_bytes(b"abc")
            response = FakeResponse(
                [b"def"], status=206,
                headers={"content-range": "bytes 3-5/6", "content-length": "3"},
            )
            pool = SegmentPool(self.cfg, self.client)
            with patch("vidpipe.http.urlopen", return_value=response) as request:
                result = pool._download_file("http://large.test/video.mp4", target)
            self.assertEqual(result.read_bytes(), b"abcdef")
            self.assertEqual(request.call_count, 1)

    def test_byte_range_resume_uses_absolute_offset(self) -> None:
        seen_ranges = []

        def open_range(request, timeout=None):
            del timeout
            seen_ranges.append(request.get_header("Range"))
            return FakeResponse(
                [b"def"], status=206,
                headers={"content-range": "bytes 103-105/1000", "content-length": "3"},
            )

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "video_000000.part").write_bytes(b"abc")
            track = Track(
                kind="video", ext="mp4",
                segments=[Segment("http://large.test/all.mp4", index=0, byte_range=(100, 6))],
            )
            pool = SegmentPool(self.cfg, self.client)
            with patch("vidpipe.http.urlopen", side_effect=open_range):
                result = pool.download_track(track, dest)
            self.assertEqual(seen_ranges, ["bytes=103-105"])
            self.assertEqual(result.read_bytes(), b"abcdef")

    def test_disk_full_is_actionable_storage_error(self) -> None:
        response = FakeResponse([b"chunk"], headers={"content-length": "5"})
        with patch("vidpipe.http.urlopen", return_value=response):
            with self.assertRaises(InsufficientStorageError) as caught:
                self.client.request("http://large.test/video.mp4", sink=FailingSink())
        self.assertEqual(caught.exception.code, "STORAGE_FULL")

    def test_ffmpeg_disk_full_is_actionable_storage_error(self) -> None:
        process = Mock(returncode=1, stderr="No space left on device", stdout="")
        with patch("vidpipe.media.subprocess.run", return_value=process):
            with self.assertRaises(InsufficientStorageError):
                run_ffmpeg(["-i", "in.mp4", "out.mkv"], ffmpeg="ffmpeg")


if __name__ == "__main__":
    unittest.main()
