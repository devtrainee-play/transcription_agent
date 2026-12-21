"""Tests isolate playback code to avoid initializing legacy AI clients or loading .env."""
import ast
import mimetypes
import os
import posixpath
import secrets
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI, Header, HTTPException, status
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def load_functions(filename, names, namespace):
    tree = ast.parse((ROOT / filename).read_text(encoding="utf-8-sig"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if len(functions) != len(names):
        raise AssertionError("Expected functions not found")
    exec(compile(ast.Module(body=functions, type_ignores=[]), filename, "exec"), namespace)


class RecordingPlaybackTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "fake.wav"
        self.content = bytes(range(256))
        self.file.write_bytes(self.content)
        self.service = Mock(return_value=str(self.file))
        self.app = FastAPI()
        self.scope = dict(app=self.app, services=SimpleNamespace(buscar_audio_no_asterisk=self.service),
                          mimetypes=mimetypes, os=os, posixpath=posixpath, secrets=secrets,
                          Header=Header, HTTPException=HTTPException, status=status,
                          FileResponse=FileResponse, RECORDING_ROOT="/var/spool/asterisk/monitor",
                          PLAYBACK_API_KEY="mock-key")
        load_functions("main.py", {"stream_recording"}, self.scope)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.remote = "/var/spool/asterisk/monitor/2026/12/21/fake.wav"

    def request(self, **kwargs):
        return self.client.get("/api/gravacoes/stream", params={"recording_file": self.remote},
                               headers=kwargs.pop("headers", {"X-Playback-Key": "mock-key"}), **kwargs)

    def test_missing_and_invalid_keys_never_fetch(self):
        for headers in ({}, {"X-Playback-Key": "wrong"}):
            self.assertEqual(self.request(headers=headers).status_code, 401)
        self.service.assert_not_called()

    def test_disabled_configuration(self):
        self.scope["PLAYBACK_API_KEY"] = None
        self.assertEqual(self.request().status_code, 503)
        self.service.assert_not_called()

    def test_invalid_paths_and_formats(self):
        for reference in ("/etc/passwd", "/var/spool/asterisk/monitor/../../etc/passwd",
                          "/var/spool/asterisk/monitor/fake.txt"):
            self.remote = reference
            self.assertEqual(self.request().status_code, 400)
        self.service.assert_not_called()

    def test_complete_download_preserves_bytes_and_name(self):
        response = self.request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.content)
        self.assertIn("fake.wav", response.headers["content-disposition"])
        self.service.assert_called_once_with(self.remote)

    def test_partial_playback_and_invalid_range(self):
        response = self.request(headers={"X-Playback-Key": "mock-key", "Range": "bytes=10-19"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, self.content[10:20])
        self.assertEqual(response.headers["content-range"], "bytes 10-19/256")
        self.assertEqual(self.request(headers={"X-Playback-Key": "mock-key", "Range": "bytes=999-1000"}).status_code, 416)

    def test_gsm_download(self):
        gsm = Path(self.temp.name) / "fake.gsm"
        gsm.write_bytes(self.content)
        self.service.return_value = str(gsm)
        self.remote = self.remote[:-3] + "gsm"
        response = self.request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.content)
        self.assertIn("fake.gsm", response.headers["content-disposition"])

    def test_sftp_errors(self):
        for error, expected in ((FileNotFoundError("fake"), 404),
                                (PermissionError("fake"), 403), (RuntimeError("fake"), 502)):
            self.service.side_effect = error
            self.assertEqual(self.request().status_code, expected)

    def test_portuguese_accents(self):
        self.assertEqual(self.request(headers={}).json()["detail"], "Chave de reprodução inválida.")

    def test_recording_cache_separates_sources_and_reuses_same_path(self):
        transfer = Mock()
        def download(remote, local):
            Path(local).write_bytes(remote.encode())
        transfer.get.side_effect = download
        transport = Mock()
        scope = dict(os=os, posixpath=posixpath, sha256=sha256,
                     LOCAL_DIR=self.temp.name, ASTERISK_HOST="fake-host", ASTERISK_PORT=22,
                     ASTERISK_USER="fake-user", ASTERISK_PASSWORD="fake-password",
                     paramiko=SimpleNamespace(Transport=Mock(return_value=transport),
                         SFTPClient=SimpleNamespace(from_transport=Mock(return_value=transfer))))
        load_functions("services.py", {"buscar_audio_no_asterisk", "_get_recording_cache_path"}, scope)
        fetch = scope["buscar_audio_no_asterisk"]
        first = "/var/spool/asterisk/monitor/2026/12/20/same.wav"
        second = "/var/spool/asterisk/monitor/2026/12/21/same.wav"
        first_file, second_file = fetch(first), fetch(second)
        self.assertNotEqual(first_file, second_file)
        self.assertEqual(Path(first_file).read_text(), first)
        self.assertEqual(Path(second_file).read_text(), second)
        self.assertEqual(Path(first_file).name, "same.wav")
        self.assertEqual(fetch(first), first_file)
        self.assertEqual(transfer.get.call_count, 2)
        scope["ASTERISK_HOST"] = "other-fake-host"
        self.assertNotEqual(fetch(first), first_file)
        self.assertEqual(transfer.get.call_count, 3)


if __name__ == "__main__":
    unittest.main()
