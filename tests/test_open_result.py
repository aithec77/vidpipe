"""The GUI can open a finished download - but never outside the output folder."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.app import App
from vidpipe.config import Config
from vidpipe.errors import VidpipeError
from vidpipe.reveal import argv_for, reveal_path
from vidpipe.server import UiServer


class RevealArgvTests(unittest.TestCase):
    """Pure command shapes per platform; nothing is spawned here."""

    def test_windows_reveals_the_file(self):
        self.assertEqual(
            argv_for("C:/out/clip.mkv", select=True, platform="win32"),
            ["explorer", "/select,", str(Path("C:/out/clip.mkv"))],
        )

    def test_windows_opens_the_file(self):
        self.assertEqual(
            argv_for("C:/out/clip.mkv", select=False, platform="win32"),
            ["explorer", str(Path("C:/out/clip.mkv"))],
        )

    def test_macos_reveals_the_file(self):
        self.assertEqual(
            argv_for("/out/clip.mkv", select=True, platform="darwin"),
            ["open", "-R", "/out/clip.mkv"],
        )

    def test_linux_has_no_select_so_the_folder_opens(self):
        self.assertEqual(
            argv_for("/out/clip.mkv", select=True, platform="linux"),
            ["xdg-open", "/out"],
        )

    def test_linux_opens_the_file(self):
        self.assertEqual(
            argv_for("/out/clip.mkv", select=False, platform="linux"),
            ["xdg-open", "/out/clip.mkv"],
        )

    def test_a_missing_file_manager_is_a_readable_error(self):
        def boom(argv):
            raise OSError("no such binary")

        with self.assertRaises(VidpipeError) as ctx:
            reveal_path("/out/clip.mkv", opener=boom)
        self.assertIn("file manager", ctx.exception.user_message)


class OpenResultTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.out = root / "out"
        self.out.mkdir()
        cfg = Config.from_dict({"output_dir": str(self.out), "update": {"channel": "off"}})
        self.app = App(cfg=cfg, home=root / "state")
        self.server = UiServer(self.app, port=0).start()
        self.base = "http" + "://127.0.0.1:" + str(self.server.port)
        self.opened = []

        def record(path, select=True):
            self.opened.append((str(path), select))

        patcher = mock.patch("vidpipe.server.reveal_path", record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def post(self, path: str, body: dict, token: bool = True):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Vidpipe-Token"] = self.server.token
        request = Request(
            self.base + path, data=json.dumps(body).encode("utf-8"),
            headers=headers, method="POST",
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def finish_job(self, path: Path, status: str = "done") -> str:
        job = self.app.store.add("https://example.com/watch?v=1", {})
        self.app.store.finish(job["id"], status, {"path": str(path), "level": 1})
        return job["id"]

    def test_folder_target_reveals_the_file(self):
        clip = self.out / "clip.mkv"
        clip.write_bytes(b"x")
        job_id = self.finish_job(clip)
        status, payload = self.post(f"/api/jobs/{job_id}/open", {"target": "folder"})
        self.assertEqual(status, 200)
        self.assertEqual(self.opened, [(str(clip.resolve()), True)])
        self.assertEqual(payload["target"], "folder")

    def test_file_target_plays_the_file(self):
        clip = self.out / "clip.mkv"
        clip.write_bytes(b"x")
        job_id = self.finish_job(clip)
        status, _ = self.post(f"/api/jobs/{job_id}/open", {"target": "file"})
        self.assertEqual(status, 200)
        self.assertEqual(self.opened, [(str(clip.resolve()), False)])

    def test_the_default_target_is_the_folder(self):
        clip = self.out / "clip.mkv"
        clip.write_bytes(b"x")
        job_id = self.finish_job(clip)
        status, _ = self.post(f"/api/jobs/{job_id}/open", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.opened[0][1], True)

    def test_an_unknown_job_is_a_404(self):
        status, _ = self.post("/api/jobs/nope/open", {})
        self.assertEqual(status, 404)
        self.assertEqual(self.opened, [])

    def test_an_unfinished_job_is_a_409(self):
        job = self.app.store.add("https://example.com/watch?v=2", {})
        status, payload = self.post(f"/api/jobs/{job['id']}/open", {})
        self.assertEqual(status, 409)
        self.assertIn("user_message", payload)
        self.assertEqual(self.opened, [])

    def test_a_path_outside_the_output_folder_is_refused(self):
        secret = Path(self.tmp.name) / "secret.mkv"
        secret.write_bytes(b"x")
        job_id = self.finish_job(secret)
        status, _ = self.post(f"/api/jobs/{job_id}/open", {})
        self.assertEqual(status, 403)
        self.assertEqual(self.opened, [])

    def test_a_deleted_file_says_so(self):
        gone = self.out / "gone.mkv"  # never created
        job_id = self.finish_job(gone)
        status, payload = self.post(f"/api/jobs/{job_id}/open", {})
        self.assertEqual(status, 404)
        self.assertIn("moved or deleted", payload["user_message"])
        self.assertEqual(self.opened, [])

    def test_open_output_folder(self):
        status, payload = self.post("/api/output/open", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.opened, [(str(self.out.resolve()), False)])
        self.assertEqual(payload["opened"], str(self.out.resolve()))

    def test_open_output_folder_creates_it_first(self):
        import shutil
        shutil.rmtree(self.out)
        status, _ = self.post("/api/output/open", {})
        self.assertEqual(status, 200)
        self.assertTrue(self.out.is_dir())

    def test_no_token_no_open(self):
        clip = self.out / "clip.mkv"
        clip.write_bytes(b"x")
        job_id = self.finish_job(clip)
        status, _ = self.post(f"/api/jobs/{job_id}/open", {}, token=False)
        self.assertEqual(status, 401)
        self.assertEqual(self.opened, [])


if __name__ == "__main__":
    unittest.main()
