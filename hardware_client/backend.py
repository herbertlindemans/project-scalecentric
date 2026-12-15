"""Backend requests and persistent outgoing food logs."""

import datetime
from contextlib import contextmanager
import json
import logging
import math
import os
import base64
from pathlib import Path
import sqlite3
import threading
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


LOG = logging.getLogger(__name__)


class BackendUnavailable(Exception):
    pass


class Backend:
    def __init__(self, base_url):
        parsed = urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment:
            raise ValueError("Backend URL must be an HTTP(S) URL without a query or fragment.")
        self.base_url = base_url.rstrip("/")

    def request(self, path, payload=None, key=None):
        headers = {"Accept": "application/json"}
        username = os.environ.get("SCALECENTRIC_USERNAME")
        password = os.environ.get("SCALECENTRIC_PASSWORD")
        if username and password:
            credentials = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {credentials}"
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = key
            body = json.dumps(payload, allow_nan=False).encode("utf-8")
        try:
            with urlopen(Request(self.base_url + path, data=body, headers=headers), timeout=5) as response:
                return json.load(response)
        except HTTPError:
            raise
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            raise BackendUnavailable(str(error)) from error

    def lookup(self, barcode):
        try:
            product = self.request("/api/products/" + barcode)
            if not isinstance(product, dict) or product.get("barcode") != barcode:
                raise BackendUnavailable("Backend returned an invalid product.")
            if not isinstance(product.get("name"), str) or not isinstance(product.get("brand"), str):
                raise BackendUnavailable("Backend returned invalid product details.")
            calories = product.get("calories_per_100")
            if calories is not None and (isinstance(calories, bool) or not isinstance(calories, (int, float))
                                         or not math.isfinite(calories) or not 0 <= calories <= 10000):
                raise BackendUnavailable("Backend returned invalid calorie data.")
            return product
        except HTTPError as error:
            try:
                if error.code == 404:
                    return None
                raise BackendUnavailable(f"Product lookup failed: HTTP {error.code}") from error
            finally:
                error.close()

    def send(self, payload, key):
        return self.request("/api/entries", payload, key)


class Outbox:
    def __init__(self, path, backend):
        self.path = Path(path)
        self.backend = backend
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS outbox (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL,
                status TEXT NOT NULL, last_error TEXT
            )""")
        self.wake = threading.Event()
        self.stop_event = threading.Event()
        self.worker = None

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def add(self, food, amount):
        key = str(uuid.uuid4())
        payload = {
            "date": datetime.date.today().isoformat(),
            "name": food.name,
            "brand": food.brand,
            "barcode": food.barcode,
            "amount": amount,
            "calories_per_100": food.calories_per_100,
        }
        status = "pending" if food.name and food.calories_per_100 is not None else "needs_nutrition"
        record = {"entry": payload, "image_path": food.image_path}
        with self.connect() as db:
            db.execute("INSERT INTO outbox VALUES (?, ?, ?, ?, NULL)", (
                key, datetime.datetime.now().astimezone().isoformat(),
                json.dumps(record, allow_nan=False), status))
        if status == "needs_nutrition":
            LOG.warning("Entry %s needs nutrition information; saved locally for manual review.", key)
        self.wake.set()
        return key

    def flush(self):
        with self.connect() as db:
            rows = db.execute("SELECT id, payload FROM outbox WHERE status = 'pending' ORDER BY created_at").fetchall()
        for key, encoded in rows:
            if self.stop_event.is_set():
                return
            try:
                self.backend.send(json.loads(encoded)["entry"], key)
            except HTTPError as error:
                try:
                    if error.code == 429 or error.code >= 500:
                        LOG.warning("Backend temporarily unavailable (HTTP %s); retaining queued entry.", error.code)
                        return
                    with self.connect() as db:
                        db.execute("UPDATE outbox SET status = 'blocked', last_error = ? WHERE id = ?",
                                   (f"HTTP {error.code}", key))
                    LOG.error("Entry %s rejected (HTTP %s); retained for manual review.", key, error.code)
                    continue
                finally:
                    error.close()
            except BackendUnavailable as error:
                LOG.warning("Backend unavailable; retaining queued entry: %s", error)
                return
            with self.connect() as db:
                db.execute("DELETE FROM outbox WHERE id = ?", (key,))
            LOG.info("Delivered queued entry %s.", key)

    def list_pending(self):
        with self.connect() as db:
            return db.execute(
                "SELECT id, created_at, status, payload, last_error FROM outbox ORDER BY created_at"
            ).fetchall()

    def resolve(self, key, name, calories, brand):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
            raise ValueError("A food name of at most 200 characters is required.")
        if not isinstance(brand, str) or len(brand) > 200:
            raise ValueError("Brand must be at most 200 characters.")
        if not math.isfinite(calories) or not 0 <= calories <= 10000:
            raise ValueError("Calories per 100 g must be between 0 and 10000.")
        with self.connect() as db:
            row = db.execute("SELECT payload FROM outbox WHERE id = ? AND status = 'needs_nutrition'", (key,)).fetchone()
            if row is None:
                raise ValueError("No entry with that ID is awaiting nutrition information.")
            record = json.loads(row[0])
            record["entry"].update(name=name.strip(), brand=brand.strip(), calories_per_100=calories)
            db.execute("UPDATE outbox SET payload = ?, status = 'pending', last_error = NULL WHERE id = ?",
                       (json.dumps(record, allow_nan=False), key))
        self.wake.set()

    def start(self):
        def run():
            while not self.stop_event.is_set():
                try:
                    self.flush()
                except sqlite3.Error:
                    LOG.exception("Outbox database error; queued entries remain on disk.")
                self.wake.wait(5)
                self.wake.clear()

        self.worker = threading.Thread(target=run, name="outbox", daemon=True)
        self.worker.start()

    def close(self):
        self.stop_event.set()
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=7)
