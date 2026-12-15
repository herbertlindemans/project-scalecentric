"""Food diary API and frontend."""

import datetime
import html
from contextlib import asynccontextmanager, contextmanager
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import uuid
import hmac
import secrets
import base64
import binascii
import hashlib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import quote

from fastapi import FastAPI, Request as FastAPIRequest
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, HTMLResponse
from starlette.middleware.sessions import SessionMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
from authlib.integrations.starlette_client import OAuth
import uvicorn


ROOT = Path(__file__).resolve().parent
USER_AGENT = "ScaleCentric/1.0 (https://github.com/herbertlindemans/project-scalecentric)"
BARCODE = re.compile(r"^[0-9]{8,14}$")


def fetch_secret(secret_arn):
    if not secret_arn:
        return {}
    try:
        import boto3
    except ImportError:
        raise RuntimeError("Secrets Manager support requires the boto3 package.") from None
    response = boto3.client(
        "secretsmanager",
        region_name=os.environ.get("AWS_REGION"),
    ).get_secret_value(SecretId=secret_arn)
    try:
        secret = json.loads(response["SecretString"])
    except (KeyError, json.JSONDecodeError) as error:
        raise RuntimeError("Secret is missing or is not valid JSON.") from error
    if not isinstance(secret, dict):
        raise RuntimeError("Secret must contain a JSON object.")
    return secret


def build_database_url():
    host = os.environ.get("DB_HOST")
    if not host:
        return None
    port = os.environ.get("DB_PORT", "5432")
    name = os.environ.get("DB_NAME")
    user = os.environ.get("DB_USER")
    password = os.environ.get("DB_PASSWORD")

    secret_arn = os.environ.get("DB_SECRET_ARN")
    if secret_arn:
        secret = fetch_secret(secret_arn)
        user = secret.get("username")
        password = secret.get("password")

    if not all((name, user, password)):
        raise RuntimeError("Database host, name, username and password are required.")
    return (f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@"
            f"{host}:{port}/{quote(name, safe='')}")


DATABASE = Path(os.environ.get("DATABASE_PATH", str(ROOT / "diary.sqlite3")))
DATABASE_URL = os.environ.get("DATABASE_URL") or build_database_url()


AUTH_SECRET = fetch_secret(os.environ.get("AUTH_SECRET_ARN"))
GOOGLE_OAUTH_SECRET = fetch_secret(os.environ.get("GOOGLE_OAUTH_SECRET_ARN"))
AUTH_ENABLED = os.environ.get("AUTH_ENABLED", "true").lower() == "true"
BASIC_USERNAME = AUTH_SECRET.get("basic_username") or os.environ.get("BASIC_USERNAME", "admin")
LOCAL_GENERATED_PASSWORD = not AUTH_SECRET.get("basic_password") and not os.environ.get("BASIC_PASSWORD")
BASIC_PASSWORD = (AUTH_SECRET.get("basic_password")
                  or os.environ.get("BASIC_PASSWORD")
                  or secrets.token_urlsafe(18))
GOOGLE_CLIENT_ID = (
    GOOGLE_OAUTH_SECRET.get("client_id")
    or AUTH_SECRET.get("google_client_id")
    or os.environ.get("GOOGLE_CLIENT_ID", "")
)
GOOGLE_CLIENT_SECRET = (
    GOOGLE_OAUTH_SECRET.get("client_secret")
    or AUTH_SECRET.get("google_client_secret")
    or os.environ.get("GOOGLE_CLIENT_SECRET", "")
)
GOOGLE_ALLOWED_EMAILS = {
    value.strip().lower()
    for value in (
        AUTH_SECRET.get("google_allowed_emails")
        or os.environ.get("GOOGLE_ALLOWED_EMAILS", "")
    ).replace(",", "\n").splitlines()
    if value.strip()
}
SESSION_SECRET = (AUTH_SECRET.get("session_secret")
                  or os.environ.get("SESSION_SECRET")
                  or secrets.token_urlsafe(32))


@contextmanager
def connect():
    if DATABASE_URL:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError:
            raise RuntimeError("PostgreSQL support requires the psycopg package.") from None
        connection = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)
    else:
        connection = sqlite3.connect(DATABASE, timeout=10)
        connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def init_db():
    with connect() as db:
        if DATABASE_URL:
            db.execute("""CREATE TABLE IF NOT EXISTS entries (
            id BIGSERIAL PRIMARY KEY,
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
            entry_id BIGINT NOT NULL,
            entry_json TEXT NOT NULL
        )""")
            db.execute("""CREATE TABLE IF NOT EXISTS user_accounts (
            email TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        else:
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
            db.execute("""CREATE TABLE IF NOT EXISTS user_accounts (
            email TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")


def query(db, statement, parameters=()):
    if DATABASE_URL:
        statement = statement.replace("?", "%s")
    return db.execute(statement, parameters)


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


@asynccontextmanager
async def lifespan(application):
    init_db()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

oauth = OAuth()
if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )


def is_authenticated(request):
    return not AUTH_ENABLED or bool(request.session.get("authenticated"))


def credentials_match(username, password):
    if not BASIC_USERNAME or not BASIC_PASSWORD:
        return False
    username_ok = hmac.compare_digest(username.encode(), BASIC_USERNAME.encode())
    password_ok = hmac.compare_digest(password.encode(), BASIC_PASSWORD.encode())
    return username_ok and password_ok


def password_hash(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return "pbkdf2_sha256$200000$" + base64.b64encode(salt).decode("ascii") + "$" + base64.b64encode(digest).decode("ascii")


def password_valid(password, stored):
    try:
        algorithm, iterations, salt_text, digest_text = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_text, validate=True)
        expected = base64.b64decode(digest_text, validate=True)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(actual, expected)
    except (ValueError, binascii.Error):
        return False


def normalized_email(value):
    if not isinstance(value, str):
        return ""
    email = value.strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return ""
    return email


@app.middleware("http")
async def require_authentication(request, call_next):
    if not AUTH_ENABLED:
        return await call_next(request)
    public_paths = {
        "/health", "/login", "/auth/basic", "/auth/register",
        "/auth/google", "/auth/google/callback", "/auth/logout",
        "/style.css", "/app.js",
    }
    if request.url.path in public_paths:
        return await call_next(request)
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(authorization.split(None, 1)[1], validate=True).decode("utf-8")
            username, password = decoded.split(":", 1)
            if credentials_match(username, password):
                return await call_next(request)
        except (ValueError, UnicodeDecodeError, binascii.Error):
            pass
    if not is_authenticated(request):
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                status_code=401,
                content={"error": "Authentication required."},
                headers={"Cache-Control": "no-store"},
            )
        return RedirectResponse(url="/login", status_code=303)
    return await call_next(request)


if AUTH_ENABLED:
    if not SESSION_SECRET:
        raise RuntimeError("AUTH_ENABLED requires a session secret.")
    app.add_middleware(
        SessionMiddleware,
        secret_key=SESSION_SECRET,
        session_cookie="scalecentric_session",
        https_only=os.environ.get("COOKIE_SECURE",
                                  "true" if os.environ.get("APP_BASE_URL", "").startswith("https://") else "false").lower() == "true",
        same_site="lax",
        max_age=60 * 60 * 24 * 7,
    )


def send_json(status, data):
    return JSONResponse(status_code=status, content=data, headers={"Cache-Control": "no-store"})


@app.exception_handler(StarletteHTTPException)
async def http_error(request, error):
    message = "Not found." if error.status_code == 404 else str(error.detail)
    return send_json(error.status_code, {"error": message})


def login_page(error=""):
    google_form = ""
    if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
        google_form = '<a class="auth-google" href="/auth/google"><span aria-hidden="true">G</span> Continue with Google</a>'
    if error:
        error_html = f'<p class="error" role="alert">{html.escape(error)}</p>'
    else:
        error_html = ""
    return HTMLResponse("""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sign in · ScaleCentric</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body class="auth-page">
  <header class="topbar">
    <div class="topbar-inner">
      <a class="brand" href="/" aria-label="ScaleCentric home"><span class="brand-icon">✳</span> scalecentric<span class="brand-dot">.</span></a>
      <span class="top-label">YOUR FOOD DIARY</span>
    </div>
  </header>
  <main class="auth-main">
    <section class="intro auth-intro">
      <div>
        <p class="eyebrow"><span class="green-dot"></span> A LITTLE MORE MINDFUL, EVERY DAY</p>
        <h1 id="auth-title">Welcome back.</h1>
        <p class="intro-copy auth-intro-copy">Sign in to continue to your personal diary.</p>
      </div>
      <div class="intro-decoration" aria-hidden="true">✳</div>
    </section>
    <section class="auth-card add-card" aria-label="Account access">
      """ + error_html + google_form + ("""<div class="login-divider"><span>or continue with email</span></div>""" if google_form else "") + """
      <form id="login-form" class="auth-form" method="post" action="/auth/basic">
        <label for="email">Email address</label>
        <input id="email" name="email" type="email" autocomplete="email" placeholder="you@example.com" required>
        <div class="auth-label-row">
          <label for="password">Password</label>
        </div>
        <input id="password" name="password" type="password" autocomplete="current-password" placeholder="Enter your password" required>
        <button class="auth-submit" type="submit">Log in <span aria-hidden="true">→</span></button>
      </form>
      <p class="auth-switch">New to ScaleCentric? <button type="button" id="show-register">Create an account</button></p>
      <form id="register-form" class="auth-form" method="post" action="/auth/register" hidden>
        <label for="register-email">Email address</label>
        <input id="register-email" name="email" type="email" autocomplete="email" placeholder="you@example.com" required>
        <label for="register-password">Password</label>
        <input id="register-password" name="password" type="password" autocomplete="new-password" minlength="12" placeholder="At least 12 characters" required>
        <button class="auth-submit" type="submit">Create account <span aria-hidden="true">→</span></button>
      </form>
      <p class="auth-switch" id="register-switch" hidden>Already have an account? <button type="button" id="show-login">Log in</button></p>
    </section>
  </main>
  <footer><span>© ScaleCentric</span><span>Made for a little more balance.</span></footer>
  <script>
    const loginForm = document.getElementById("login-form");
    const registerForm = document.getElementById("register-form");
    const registerSwitch = document.getElementById("register-switch");
    document.getElementById("show-register").addEventListener("click", () => {
      loginForm.hidden = true;
      document.querySelector(".auth-switch").hidden = true;
      registerForm.hidden = false;
      registerSwitch.hidden = false;
      document.getElementById("auth-title").textContent = "Create account.";
      document.querySelector(".auth-intro-copy").textContent = "Register to start your food diary.";
    });
    document.getElementById("show-login").addEventListener("click", () => {
      registerForm.hidden = true;
      registerSwitch.hidden = true;
      loginForm.hidden = false;
      document.querySelector(".auth-switch").hidden = false;
      document.getElementById("auth-title").textContent = "Welcome back.";
      document.querySelector(".auth-intro-copy").textContent = "Sign in to continue to your personal diary.";
    });
  </script>
</body>
</html>
""", media_type="text/html")


@app.get("/login")
def login(request: FastAPIRequest):
    if is_authenticated(request):
        return RedirectResponse("/", status_code=303)
    return login_page()


@app.post("/auth/basic")
async def basic_login(request: FastAPIRequest):
    form = await request.form()
    email = normalized_email(str(form.get("email", "")))
    password = str(form.get("password", ""))
    if not email:
        return login_page("Enter a valid email address.")
    with connect() as db:
        row = query(db, "SELECT password_hash FROM user_accounts WHERE email = ?", (email,)).fetchone()
    account_valid = bool(row and password_valid(password, row["password_hash"]))
    bootstrap_valid = (
        normalized_email(BASIC_USERNAME) == email
        or BASIC_USERNAME == email
    ) and credentials_match(BASIC_USERNAME, password)
    if not account_valid and not bootstrap_valid:
        return login_page("Incorrect email or password.")
    request.session.clear()
    request.session["authenticated"] = True
    request.session["subject"] = "basic:" + email
    return RedirectResponse("/", status_code=303)


@app.post("/auth/register")
async def register_account(request: FastAPIRequest):
    form = await request.form()
    email = normalized_email(str(form.get("email", "")))
    password = str(form.get("password", ""))
    if not email:
        return login_page("Enter a valid email address.")
    if len(password) < 12 or len(password) > 1024:
        return login_page("Use a password with 12 to 1024 characters.")
    with connect() as db:
        existing = query(db, "SELECT 1 FROM user_accounts WHERE email = ?", (email,)).fetchone()
        if existing:
            return login_page("An account with this email already exists.")
        query(db,
              "INSERT INTO user_accounts (email, password_hash, created_at) VALUES (?, ?, ?)",
              (email, password_hash(password), datetime.datetime.now(datetime.timezone.utc).isoformat()))
    request.session.clear()
    request.session["authenticated"] = True
    request.session["subject"] = "account:" + email
    return RedirectResponse("/", status_code=303)


@app.get("/auth/google")
async def google_login(request: FastAPIRequest):
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return login_page("Google sign-in is not configured.")
    redirect_uri = str(request.url_for("google_callback"))
    if os.environ.get("APP_BASE_URL"):
        redirect_uri = os.environ["APP_BASE_URL"].rstrip("/") + "/auth/google/callback"
    request.session["google_nonce"] = secrets.token_urlsafe(32)
    return await oauth.google.authorize_redirect(
        request,
        redirect_uri,
        nonce=request.session["google_nonce"],
    )


@app.get("/auth/google/callback")
async def google_callback(request: FastAPIRequest):
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return login_page("Google sign-in is not configured.")
    try:
        token = await oauth.google.authorize_access_token(request)
        user = await oauth.google.parse_id_token(
            token,
            nonce=request.session.pop("google_nonce", None),
        )
        if not user:
            raise ValueError("Google did not return identity information.")
        email = str(user.get("email", "")).strip().lower()
        email_verified = user.get("email_verified") is True
        if not email_verified or (GOOGLE_ALLOWED_EMAILS and email not in GOOGLE_ALLOWED_EMAILS):
            raise ValueError("This Google account is not allowed.")
    except Exception as error:
        return login_page("Google sign-in failed. " + str(error))
    request.session.clear()
    request.session["authenticated"] = True
    request.session["subject"] = "google:" + email
    return RedirectResponse("/", status_code=303)


@app.post("/auth/logout")
@app.get("/auth/logout")
def logout(request: FastAPIRequest):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/")
def index():
    return FileResponse(ROOT / "index.html", media_type="text/html")


@app.get("/health")
def health():
    return send_json(200, {"status": "ok"})


@app.get("/app.js")
def javascript():
    return FileResponse(ROOT / "app.js", media_type="text/javascript")


@app.get("/style.css")
def stylesheet():
    return FileResponse(ROOT / "style.css", media_type="text/css")


@app.get("/api/entries")
def list_entries(request: FastAPIRequest):
    dates = [value for value in request.query_params.getlist("date") if value]
    try:
        date = valid_date(dates[0] if dates else None)
    except ValueError as error:
        return send_json(400, {"error": str(error)})
    with connect() as db:
        entries = [dict(row) for row in query(db,
            "SELECT * FROM entries WHERE date = ? ORDER BY id DESC", (date,))]
    return send_json(200, {"entries": entries})


@app.get("/api/products/{barcode:path}")
def get_product(barcode: str):
    try:
        product = lookup_product(barcode)
    except ValueError as error:
        return send_json(400, {"error": str(error)})
    except HTTPError as error:
        try:
            if error.code == 404:
                return send_json(404, {"error": "Product not found. You can enter it manually."})
            return send_json(502, {"error": f"Open Food Facts returned an error ({error.code}). Try again later."})
        finally:
            error.close()
    except (URLError, TimeoutError, OSError, json.JSONDecodeError):
        return send_json(502, {"error": "Could not reach Open Food Facts. Try again or enter the food manually."})
    if product is None:
        return send_json(404, {"error": "Product not found. You can enter it manually."})
    return send_json(200, product)


def save_entry(entry, request_id):
    with connect() as db:
        if not DATABASE_URL:
            db.execute("BEGIN IMMEDIATE")
        elif request_id:
            query(db, "SELECT pg_advisory_xact_lock(hashtext(?))", (request_id,))
        entry_json = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if request_id:
            existing = query(db,
                "SELECT entry_id, entry_json FROM entry_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if existing:
                if existing["entry_json"] != entry_json:
                    return send_json(409, {"error": "Idempotency key already used for a different entry."})
                return send_json(201, {"id": existing["entry_id"]})
        if DATABASE_URL:
            cursor = query(db,
                """INSERT INTO entries
                (date, name, brand, barcode, amount, calories_per_100, calories)
                VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                entry,
            )
            entry_id = cursor.fetchone()["id"]
        else:
            cursor = db.execute(
                """INSERT INTO entries
                (date, name, brand, barcode, amount, calories_per_100, calories)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                entry,
            )
            entry_id = cursor.lastrowid
        if request_id:
            query(db, "INSERT INTO entry_requests VALUES (?, ?, ?)",
                  (request_id, entry_id, entry_json))
    return send_json(201, {"id": entry_id})


@app.post("/api/entries")
async def create_entry(request: FastAPIRequest):
    try:
        request_id = request.headers.get("Idempotency-Key")
        if request_id is not None:
            try:
                request_id = str(uuid.UUID(request_id))
            except (ValueError, AttributeError):
                raise ValueError("Idempotency-Key must be a UUID.") from None
        length = int(request.headers.get("Content-Length", "0"))
        if not 0 < length <= 8192:
            raise ValueError("Invalid request size.")
        if request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ValueError("Expected JSON.")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 8192:
                raise ValueError("Invalid request size.")
        entry = clean_entry(json.loads(body))
    except (ValueError, UnicodeDecodeError) as error:
        return send_json(400, {"error": str(error)})
    return await run_in_threadpool(save_entry, entry, request_id)


@app.delete("/api/entries/{entry_id}")
def delete_entry(entry_id: str):
    if not re.fullmatch(r"[0-9]{1,18}", entry_id):
        return send_json(404, {"error": "Not found."})
    with connect() as db:
        deleted = query(db, "DELETE FROM entries WHERE id = ?", (int(entry_id),)).rowcount
    if not deleted:
        return send_json(404, {"error": "Entry not found."})
    return send_json(200, {"deleted": True})


if __name__ == "__main__":
    if AUTH_ENABLED and LOCAL_GENERATED_PASSWORD:
        print("Basic authentication enabled.")
        print(f"Local login email: {BASIC_USERNAME}")
        print(f"Local login password: {BASIC_PASSWORD}")
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"),
                port=int(os.environ.get("PORT", "8000")))
