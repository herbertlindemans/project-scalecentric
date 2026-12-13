"""Local food diary server using the Python standard library."""

import datetime
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATABASE = ROOT / "diary.sqlite3"
USER_AGENT = "ScaleCentric/1.0 (https://github.com/herbertlindemans/project-scalecentric)"
BARCODE = re.compile(r"^[0-9]{8,14}$")


@contextmanager
def connect():
    connection = sqlite3.connect(DATABASE, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def init_db():
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY,
            date TEXT NOT NULL,
            name TEXT NOT NULL,
            brand TEXT NOT NULL,
            barcode TEXT NOT NULL,
            amount REAL NOT NULL,
            calories_per_100 REAL NOT NULL,
            calories REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS entry_requests (
            request_id TEXT PRIMARY KEY,
            entry_id INTEGER NOT NULL,
            entry_json TEXT NOT NULL
        )""")


def valid_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Choose a valid date.")
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise ValueError("Choose a valid date.") from None
    return value


def number(value, name, maximum, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number.")
    if not math.isfinite(value) or value > maximum or value < 0 or (not allow_zero and value == 0):
        raise ValueError(f"Enter a valid {name.lower()}.")
    return value


def clean_entry(data):
    if not isinstance(data, dict):
        raise ValueError("Expected an entry.")
    date = valid_date(data.get("date"))
    name = data.get("name")
    brand = data.get("brand", "")
    barcode = data.get("barcode", "")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
        raise ValueError("Enter a food name (up to 200 characters).")
    if not isinstance(brand, str) or len(brand) > 200:
        raise ValueError("Brand must be at most 200 characters.")
    if not isinstance(barcode, str) or (barcode and not BARCODE.fullmatch(barcode)):
        raise ValueError("Barcode must contain 8 to 14 digits.")
    amount = number(data.get("amount"), "Amount", 100000)
    calories_per_100 = number(data.get("calories_per_100"), "Calories per 100", 10000, allow_zero=True)
    return (date, name.strip(), brand.strip(), barcode, amount, calories_per_100,
            amount * calories_per_100 / 100)


def lookup_product(barcode):
    if not BARCODE.fullmatch(barcode):
        raise ValueError("Barcode must contain 8 to 14 digits.")
    url = (f"https://world.openfoodfacts.org/api/v3/product/{barcode}"
           "?fields=code,product_name,brands,nutriments")
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=10) as response:
        data = json.load(response)
    product = data.get("product")
    if not isinstance(product, dict):
        return None
    nutriments = product.get("nutriments") or {}
    calories = nutriments.get("energy-kcal_100g")
    if isinstance(calories, bool) or not isinstance(calories, (int, float)) or not math.isfinite(calories) or not 0 <= calories <= 10000:
        calories = None
    name = product.get("product_name")
    brand = product.get("brands")
    return {
        "barcode": barcode,
        "name": name if isinstance(name, str) else "",
        "brand": brand if isinstance(brand, str) else "",
        "calories_per_100": calories,
    }


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, data):
        body = json.dumps(data, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        from urllib.parse import parse_qs, urlsplit
        url = urlsplit(self.path)
        if url.path == "/api/entries":
            try:
                date = valid_date(parse_qs(url.query).get("date", [None])[0])
            except ValueError as error:
                return self.send_json(400, {"error": str(error)})
            with connect() as db:
                entries = [dict(row) for row in db.execute(
                    "SELECT * FROM entries WHERE date = ? ORDER BY id DESC", (date,))]
            return self.send_json(200, {"entries": entries})
        if url.path.startswith("/api/products/"):
            barcode = url.path.removeprefix("/api/products/")
            try:
                product = lookup_product(barcode)
            except ValueError as error:
                return self.send_json(400, {"error": str(error)})
            except HTTPError as error:
                try:
                    if error.code == 404:
                        return self.send_json(404, {"error": "Product not found. You can enter it manually."})
                    return self.send_json(502, {"error": f"Open Food Facts returned an error ({error.code}). Try again later."})
                finally:
                    error.close()
            except (URLError, TimeoutError, OSError, json.JSONDecodeError):
                return self.send_json(502, {"error": "Could not reach Open Food Facts. Try again or enter the food manually."})
            if product is None:
                return self.send_json(404, {"error": "Product not found. You can enter it manually."})
            return self.send_json(200, product)
        assets = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
        }
        if url.path not in assets:
            return self.send_json(404, {"error": "Not found."})
        filename, content_type = assets[url.path]
        body = (ROOT / filename).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/api/entries":
            return self.send_json(404, {"error": "Not found."})
        try:
            request_id = self.headers.get("Idempotency-Key")
            if request_id is not None:
                try:
                    request_id = str(uuid.UUID(request_id))
                except (ValueError, AttributeError):
                    raise ValueError("Idempotency-Key must be a UUID.") from None
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("Invalid request size.")
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Expected JSON.")
            data = json.loads(self.rfile.read(length))
            entry = clean_entry(data)
        except (ValueError, UnicodeDecodeError) as error:
            return self.send_json(400, {"error": str(error)})
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            entry_json = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            if request_id:
                existing = db.execute(
                    "SELECT entry_id, entry_json FROM entry_requests WHERE request_id = ?", (request_id,)
                ).fetchone()
                if existing:
                    if existing["entry_json"] != entry_json:
                        return self.send_json(409, {"error": "Idempotency key already used for a different entry."})
                    return self.send_json(201, {"id": existing["entry_id"]})
            cursor = db.execute(
                "INSERT INTO entries (date, name, brand, barcode, amount, calories_per_100, calories) VALUES (?, ?, ?, ?, ?, ?, ?)",
                entry,
            )
            entry_id = cursor.lastrowid
            if request_id:
                db.execute("INSERT INTO entry_requests VALUES (?, ?, ?)", (request_id, entry_id, entry_json))
        return self.send_json(201, {"id": entry_id})

    def do_DELETE(self):
        match = re.fullmatch(r"/api/entries/([0-9]+)", self.path)
        if not match or len(match.group(1)) > 18:
            return self.send_json(404, {"error": "Not found."})
        with connect() as db:
            deleted = db.execute("DELETE FROM entries WHERE id = ?", (int(match.group(1)),)).rowcount
        if not deleted:
            return self.send_json(404, {"error": "Entry not found."})
        return self.send_json(200, {"deleted": True})


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"ScaleCentric is running at http://localhost:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping ScaleCentric.")
    finally:
        server.server_close()
