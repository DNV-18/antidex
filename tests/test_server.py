import socket
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import antidex
import storage


class DashboardServerTest(unittest.TestCase):
    def setUp(self):
        self.started = threading.Event()
        self.finished = threading.Event()
        started, finished = self.started, self.finished

        class Handler(antidex.DashboardHandler):
            timeout = 0.4

            def handle(self):
                started.set()
                super().handle()

        class Server(antidex.DashboardServer):
            max_workers = 1

            def process_request_thread(self, *args):
                try:
                    super().process_request_thread(*args)
                finally:
                    finished.set()

        self.server = Server(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def health(self):
        client = HTTPConnection(*self.server.server_address, timeout=2)
        try:
            client.request("GET", "/api/health")
            response = client.getresponse()
            response.read()
            return response.status
        finally:
            client.close()

    def test_idle_connection_times_out_and_capacity_recovers(self):
        self.assertGreater(antidex.DashboardHandler.timeout, 0)
        with socket.create_connection(self.server.server_address, timeout=2) as idle:
            self.assertTrue(self.started.wait(2))
            self.assertEqual(self.health(), 503)
            self.assertTrue(self.finished.wait(2))
            self.assertEqual(idle.recv(1), b"")
        self.assertEqual(self.health(), 200)

    def test_unfinished_request_body_times_out(self):
        with socket.create_connection(self.server.server_address, timeout=2) as client:
            client.sendall((f"POST /api/settings HTTP/1.0\r\nHost: 127.0.0.1:{self.server.server_port}\r\n"
                            "X-Antidex-Request: 1\r\nContent-Type: application/json\r\n"
                            "Content-Length: 2\r\n\r\n{").encode())
            self.assertTrue(self.started.wait(2))
            self.assertTrue(self.finished.wait(2))
            self.assertEqual(client.recv(1), b"")
        self.assertEqual(self.health(), 200)

    def test_worker_start_failure_releases_capacity(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
            with self.assertRaises(RuntimeError):
                self.server.process_request(None, self.server.server_address)
        self.assertEqual(self.health(), 200)


class RefreshTest(unittest.TestCase):
    def test_fifteen_second_default_and_selectable_intervals(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage.sqlite3"
            storage.initialize(path)
            db = storage.connect(path)
            try:
                self.assertEqual(storage.settings(db)["refresh_seconds"], 15)
                self.assertEqual(storage.menu_status(db, storage.settings(db))["refresh_seconds"], 15)
                for seconds in (5, 10, 15, 30, 60, 300):
                    storage.update_settings(db, {"refresh_seconds": seconds})
                    self.assertEqual(storage.settings(db)["refresh_seconds"], seconds)
                storage.initialize(path)
                self.assertEqual(storage.settings(db)["refresh_seconds"], 300)
            finally:
                db.close()
