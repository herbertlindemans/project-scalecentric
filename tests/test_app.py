import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import app


class DiaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.original_database = app.DATABASE
        app.DATABASE = Path(cls.temp.name) / "test.sqlite3"
        app.init_db()
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        app.DATABASE = cls.original_database
        cls.temp.cleanup()

    def setUp(self):
        with app.connect() as db:
            db.execute("DELETE FROM entries")
            db.execute("DELETE FROM entry_requests")

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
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


if __name__ == "__main__":
    unittest.main()
