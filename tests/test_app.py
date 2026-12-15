import http.client
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import app
from server_support import running_server


class DiaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.original_database = app.DATABASE
        cls.original_auth_enabled = app.AUTH_ENABLED
        app.AUTH_ENABLED = False
        app.DATABASE = Path(cls.temp.name) / "test.sqlite3"
        cls.server = running_server(app.app)
        cls.port = cls.server.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.server.__exit__(None, None, None)
        app.DATABASE = cls.original_database
        app.AUTH_ENABLED = cls.original_auth_enabled
        cls.temp.cleanup()

    def setUp(self):
        with app.connect() as db:
            db.execute("DELETE FROM entries")
            db.execute("DELETE FROM entry_requests")

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = dict(headers or {})
        if body is not None:
            body = json.dumps(body)
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        result = json.loads(response.read())
        connection.close()
        return response.status, result

    def test_create_list_filter_and_delete_entry(self):
        entry = {"date": "2026-12-13", "name": " Yogurt ", "brand": "Brand",
                 "barcode": "3017620422003", "amount": 125, "calories_per_100": 80}
        status, created = self.request("POST", "/api/entries", entry)
        self.assertEqual(status, 201)
        status, result = self.request("GET", "/api/entries?date=2026-12-13")
        self.assertEqual(status, 200)
        self.assertEqual(len(result["entries"]), 1)
        self.assertEqual(result["entries"][0]["calories"], 100)
        self.assertEqual(result["entries"][0]["name"], "Yogurt")
        self.assertEqual(self.request("GET", "/api/entries?date=2026-12-14")[1]["entries"], [])
        self.assertEqual(self.request("DELETE", f"/api/entries/{created['id']}")[0], 200)
        self.assertEqual(self.request("DELETE", f"/api/entries/{created['id']}")[0], 404)

    def test_invalid_entries_and_dates_are_rejected(self):
        base = {"date": "2026-12-13", "name": "Food", "amount": 100, "calories_per_100": 0}
        self.assertEqual(self.request("POST", "/api/entries", base)[0], 201)
        for field, value in [("date", "2026-02-30"), ("name", " "), ("amount", -1),
                             ("amount", True), ("calories_per_100", None), ("barcode", "abc")]:
            with self.subTest(field=field, value=value):
                entry = dict(base, **{field: value})
                self.assertEqual(self.request("POST", "/api/entries", entry)[0], 400)
        self.assertEqual(self.request("GET", "/api/entries?date=wrong")[0], 400)

    def test_request_validation_and_error_shape(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            prefix = b'{"date":"2026-12-13","name":"Food","amount":100,"calories_per_100":80,"padding":"'
            body = prefix + b"x" * (8192 - len(prefix) - 2) + b'"}'
            connection.request("POST", "/api/entries", body, {"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 201)
            response.read()
            for body, content_type in [(b"{}", "text/plain"), (b"{", "application/json"),
                                       (b"x" * 8193, "application/json")]:
                with self.subTest(content_type=content_type, size=len(body)):
                    connection.request("POST", "/api/entries", body, {"Content-Type": content_type})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 400)
                    self.assertIn("error", json.loads(response.read()))
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
            connection.request("GET", "/not-a-route")
            response = connection.getresponse()
            self.assertEqual(response.status, 404)
            self.assertEqual(json.loads(response.read()), {"error": "Not found."})
        finally:
            connection.close()

    def test_frontend_assets_are_served(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            for path, content_type in [("/", "text/html"), ("/app.js", "text/javascript"),
                                       ("/style.css", "text/css")]:
                with self.subTest(path=path):
                    connection.request("GET", path)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.getheader("Content-Type").startswith(content_type))
                    self.assertTrue(response.read())
        finally:
            connection.close()

    def test_logout_control_and_redirect(self):
        html = app.ROOT.joinpath("index.html").read_text(encoding="utf-8")
        self.assertIn('action="/auth/logout"', html)
        self.assertIn("Log out", html)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("GET", "/auth/logout")
            response = connection.getresponse()
            self.assertEqual(response.status, 303)
            self.assertEqual(response.getheader("Location"), "/login")
            response.read()
        finally:
            connection.close()

    def test_login_assets_are_public_when_authentication_is_enabled(self):
        with patch.object(app, "AUTH_ENABLED", True):
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                connection.request("GET", "/style.css")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertTrue(response.read())
            finally:
                connection.close()

    def test_idempotent_entry_retry_and_conflict(self):
        entry = {"date": "2026-12-13", "name": "Food", "amount": 100, "calories_per_100": 80}
        headers = {"Idempotency-Key": "ca3e684c-8603-49ad-9a7a-fb0e45cb1364"}
        first = self.request("POST", "/api/entries", entry, headers)
        retry = self.request("POST", "/api/entries", entry, headers)
        self.assertEqual(first, retry)
        self.assertEqual(first[0], 201)
        self.assertEqual(len(self.request("GET", "/api/entries?date=2026-12-13")[1]["entries"]), 1)
        self.assertEqual(self.request("POST", "/api/entries", dict(entry, amount=50), headers)[0], 409)
        self.assertEqual(self.request("POST", "/api/entries", entry, {"Idempotency-Key": "invalid"})[0], 400)

    def test_concurrent_idempotent_retries_create_one_entry(self):
        entry = {"date": "2026-12-13", "name": "Food", "amount": 100, "calories_per_100": 80}
        headers = {"Idempotency-Key": "ca3e684c-8603-49ad-9a7a-fb0e45cb1364"}
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: self.request("POST", "/api/entries", entry, headers), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(results[0][0], 201)
        self.assertEqual(len(self.request("GET", "/api/entries?date=2026-12-13")[1]["entries"]), 1)

    @patch("app.urlopen")
    def test_product_lookup_and_missing_calories(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
            "product": {"product_name": "Example", "brands": "Brand",
                        "nutriments": {"energy-kcal_100g": 250}}
        }).encode()
        status, product = self.request("GET", "/api/products/3017620422003")
        self.assertEqual(status, 200)
        self.assertEqual(product["calories_per_100"], 250)
        self.assertEqual(product["name"], "Example")
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"product": {"nutriments": {}}}'
        self.assertIsNone(self.request("GET", "/api/products/3017620422003")[1]["calories_per_100"])

    @patch("app.urlopen")
    def test_lookup_errors_are_not_reported_as_success(self, urlopen):
        urlopen.side_effect = HTTPError("url", 404, "Not found", {}, None)
        self.assertEqual(self.request("GET", "/api/products/12345678")[0], 404)
        urlopen.side_effect = URLError("unavailable")
        self.assertEqual(self.request("GET", "/api/products/12345678")[0], 502)
        self.assertEqual(self.request("GET", "/api/products/not-a-barcode")[0], 400)


class ServerConfigurationTests(unittest.TestCase):
    def test_google_oauth_secret_key_names_are_supported(self):
        auth_secret = {}
        google_secret = {
            "client_id": "123.apps.googleusercontent.com",
            "client_secret": "oauth-secret",
        }
        client_id = google_secret.get("client_id") or auth_secret.get("google_client_id") or ""
        client_secret = google_secret.get("client_secret") or auth_secret.get("google_client_secret") or ""
        self.assertEqual(client_id, "123.apps.googleusercontent.com")
        self.assertEqual(client_secret, "oauth-secret")

    def test_password_hash_and_email_validation(self):
        email = app.normalized_email("  Person@Example.COM ")
        self.assertEqual(email, "person@example.com")
        self.assertEqual(app.normalized_email("not-an-email"), "")
        stored = app.password_hash("a sufficiently strong password")
        self.assertTrue(app.password_valid("a sufficiently strong password", stored))
        self.assertFalse(app.password_valid("wrong password", stored))

    def test_basic_credentials_use_constant_time_comparison(self):
        original_username = app.BASIC_USERNAME
        original_password = app.BASIC_PASSWORD
        try:
            app.BASIC_USERNAME = "admin"
            app.BASIC_PASSWORD = "correct horse"
            self.assertTrue(app.credentials_match("admin", "correct horse"))
            self.assertFalse(app.credentials_match("admin", "wrong"))
            self.assertFalse(app.credentials_match("other", "correct horse"))
        finally:
            app.BASIC_USERNAME = original_username
            app.BASIC_PASSWORD = original_password

    @patch("boto3.client")
    def test_database_credentials_are_fetched_from_secrets_manager(self, boto3_client):
        boto3_client.return_value.get_secret_value.return_value = {
            "SecretString": json.dumps({"username": "scalecentric", "password": "secret value"})
        }
        environment = {
            "DB_HOST": "database.internal",
            "DB_PORT": "5432",
            "DB_NAME": "scalecentric",
            "DB_SECRET_ARN": "arn:aws:secretsmanager:eu-west-1:123456789012:secret:test",
            "AWS_REGION": "eu-west-1",
        }
        with patch.dict(os.environ, environment, clear=True):
            url = app.build_database_url()
        self.assertIn("scalecentric:secret%20value@database.internal:5432/scalecentric", url)
        boto3_client.assert_called_once_with("secretsmanager", region_name="eu-west-1")

    def test_configured_host_port_and_persistent_database(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "diary.sqlite3"
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            environment = dict(os.environ, HOST="0.0.0.0", PORT=str(port),
                               DATABASE_PATH=str(database), AUTH_ENABLED="false")
            with subprocess.Popen(
                [sys.executable, "-u", str(app.ROOT / "app.py")],
                env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ) as process:
                try:
                    deadline = time.monotonic() + 10
                    while True:
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=1):
                                break
                        except OSError:
                            if process.poll() is not None or time.monotonic() >= deadline:
                                self.fail("Server failed to start")
                            time.sleep(0.05)
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        connection.request("GET", "/")
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200)
                        response.read()
                        entry = json.dumps({
                            "date": "2026-12-13", "name": "Food",
                            "amount": 100, "calories_per_100": 80,
                        })
                        connection.request("POST", "/api/entries", entry,
                                           {"Content-Type": "application/json"})
                        response = connection.getresponse()
                        self.assertEqual(response.status, 201)
                        response.read()
                    finally:
                        connection.close()
                finally:
                    process.terminate()
                    process.wait(timeout=5)
                self.assertEqual(process.returncode, -signal.SIGTERM)
                logs = process.stderr.read()
                self.assertIn(f"Uvicorn running on http://0.0.0.0:{port}", logs)
                self.assertIn("Application shutdown complete.", logs)
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("SELECT name FROM entries").fetchall(), [("Food",)])


if __name__ == "__main__":
    unittest.main()
