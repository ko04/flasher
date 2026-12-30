import asyncio
import json
import threading
import unittest
from http.client import HTTPConnection
from unittest.mock import patch

from flasher.monitor import emit
from flasher.transports.smb import credentials
from flasher.web import Dashboard, options, server


class WebTests(unittest.TestCase):
    def test_options(self):
        data = {
            "command": "sync",
            "source": "~/photos",
            "dest": "smb://nas/share/photos",
            "password": "secret",
            "dry_run": True,
        }
        self.assertNotIn("password", options(data))
        with self.assertRaises(ValueError):
            options({**data, "dest": "host:/path"})
        with self.assertRaises(ValueError):
            options({**data, "dest": "smb://user:secret@nas/share/a"})

    def test_control(self):
        dashboard = Dashboard()
        ready = threading.Event()

        async def transfer(opts):
            self.assertEqual(credentials(), ("viewer", "sensitive"))
            emit(files=21, total_files=42, workers=8)
            ready.set()
            await asyncio.sleep(20)

        data = {
            "command": "probe",
            "dest": "smb://nas/share",
            "user": "viewer",
            "password": "sensitive",
        }
        with patch("flasher.web.dispatch", transfer):
            dashboard.start(data)
            try:
                self.assertTrue(ready.wait(3))
                self.assertEqual(dashboard.snapshot()["current"]["files"], 21)
                with self.assertRaises(ValueError):
                    dashboard.start(data)
            finally:
                dashboard.stop()
                dashboard.worker.join(5)
        self.assertEqual(dashboard.current["phase"], "已停止")
        self.assertNotIn("sensitive", json.dumps(dashboard.snapshot()))

    def test_http(self):
        with server(0) as http:
            thread = threading.Thread(target=http.serve_forever)
            thread.start()
            try:

                def request(path, method="GET", **headers):
                    conn = HTTPConnection(http.address, timeout=5)
                    conn.request(method, path, body=b"{}", headers=headers)
                    res = conn.getresponse()
                    body = res.read()
                    conn.close()
                    return res.status, body

                for path in ("/", "/app.css", "/app.js"):
                    self.assertEqual(request(path)[0], 200)
                self.assertEqual(request("/api/state")[0], 403)
                headers = {"X-Flasher": http.token, "Content-Type": "application/json"}
                self.assertEqual(request("/api/state", **headers)[0], 200)
                self.assertEqual(request("/api/state", Host="other", **headers)[0], 403)
                self.assertEqual(
                    request("/api/stop", "POST", Origin="http://other", **headers)[0],
                    403,
                )
                self.assertEqual(
                    request(
                        "/api/stop", "POST", Origin="http://" + http.address, **headers
                    )[0],
                    200,
                )
            finally:
                http.shutdown()
                thread.join()
