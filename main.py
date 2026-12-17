"""
Xenith — demo banking API (simulated money only).

What changed in this rebuild
----------------------------
1. One account per email/phone, forever.
   Registering again with an email or phone that already has an account
   returns the SAME account number and balance instead of creating a new
   account. The account number is derived from the identifier, so even a
   fresh database would give that email/phone the same number back.
2. Every new account starts with a 200,000.00 demo balance.
3. Admin page works from a phone (remote access, real client IP behind a
   tunnel/proxy, password required).
4. The HTML/CSS/JS frontend is served from inside this file, so there is
   no separate index.html to lose.

Run it:
    pip install fastapi uvicorn pydantic psycopg[binary]
    python main.py

Then open http://<your-laptop-ip>:8000/admin on your phone (same Wi-Fi),
or use a tunnel (ngrok etc.) to reach it from anywhere.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import sqlite3
import time
import webbrowser
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import FileResponse

try:  # optional: only needed when DATABASE_URL is set
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None
    dict_row = None

APP_DIR = Path(__file__).resolve().parent
DATABASE_URL = os.environ.get("DATABASE_URL")
DATABASE_PATH = Path(os.environ.get("XENITH_DATABASE_PATH", APP_DIR / "xenith.sqlite3"))
SESSION_COOKIE = "xenith_session"
ADMIN_SESSION_COOKIE = "xenith_admin_session"
SESSION_SECONDS = 14 * 24 * 60 * 60
ADMIN_SESSION_SECONDS = 8 * 60 * 60
PIN_ITERATIONS = 310_000
LEGACY_PIN_ITERATIONS = 150_000
MAX_BALANCE_CENTS = 1_000_000_000_000
MAX_PHOTO_CHARS = 350_000

# --- Demo settings -----------------------------------------------------------
STARTING_BALANCE_CENTS = 2_000_000 * 100  # 200,000.00 on every new account
ACCOUNT_NUMBER_PREFIX = "90"            # keeps demo numbers apart from real bank numbers


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


# Admin access from a phone / tunnel. Allowed by default; set
# XENITH_ADMIN_REMOTE=0 (or false) to lock the admin page to this computer only.
ADMIN_REMOTE_ALLOWED = os.environ.get("XENITH_ADMIN_REMOTE", "1").strip().lower() not in {"0", "false", "no", "off"}
# Listen on all interfaces so your phone can reach the laptop on the same Wi-Fi.
HOST = os.environ.get("XENITH_HOST", "0.0.0.0")
PORT = int(os.environ.get("XENITH_PORT", "8000"))


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    initialize_database()
    yield


app = FastAPI(title="Xenith demo account service", lifespan=lifespan)


# --- Request models ----------------------------------------------------------
class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Registration(StrictModel):
    name: str = Field(min_length=2, max_length=60)
    email: str = Field(min_length=3, max_length=254)
    phone: str = Field(min_length=8, max_length=20)
    dateOfBirth: date
    pin: str = Field(pattern=r"^\d{6}$")


class Login(StrictModel):
    identifier: str = Field(min_length=3, max_length=254)
    pin: str = Field(pattern=r"^\d{6}$")


class PinSetup(StrictModel):
    identifier: str = Field(min_length=3, max_length=254)
    pin: str = Field(pattern=r"^\d{6}$")


class TransferPinUpdate(StrictModel):
    currentPin: str | None = Field(default=None, pattern=r"^\d{6}$")
    newPin: str = Field(pattern=r"^\d{6}$")


class PhotoUpdate(StrictModel):
    avatarData: str | None = Field(default=None, max_length=MAX_PHOTO_CHARS)


class Deposit(StrictModel):
    amountCents: int = Field(gt=0, le=MAX_BALANCE_CENTS)
    note: str = Field(default="Demo deposit", max_length=80)


class Transfer(StrictModel):
    accountNumber: str = Field(pattern=r"^\d{10}$")
    amountCents: int = Field(gt=0, le=MAX_BALANCE_CENTS)
    note: str = Field(default="", max_length=80)
    pin: str = Field(pattern=r"^\d{6}$")


class LegacyImport(StrictModel):
    version: int = Field(ge=1, le=1)
    profiles: dict[str, dict[str, Any]]
    lastIdentifier: str | None = Field(default=None, max_length=254)


class PreviewReset(StrictModel):
    confirmation: str = Field(pattern=r"^RESET$")


class AdminSetup(StrictModel):
    password: str = Field(min_length=12, max_length=128)
    setupToken: str | None = Field(default=None, max_length=128)


class AdminLogin(StrictModel):
    password: str = Field(min_length=1, max_length=128)


class CustomerPin(StrictModel):
    pin: str = Field(pattern=r"^\d{6}$")


# --- Database ----------------------------------------------------------------
def connect_db() -> sqlite3.Connection | "PostgresConnection":
    if DATABASE_URL:
        if psycopg is None:
            raise RuntimeError("Install psycopg to use DATABASE_URL.")
        connection = psycopg.connect(
            DATABASE_URL,
            connect_timeout=10,
            prepare_threshold=None,
            row_factory=dict_row,
        )
        return PostgresConnection(connection)
    if os.environ.get("VERCEL"):
        raise RuntimeError("DATABASE_URL must be set to a persistent PostgreSQL database on Vercel.")
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def row_lock_clause() -> str:
    return " FOR UPDATE" if DATABASE_URL else ""


class PostgresConnection:
    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def execute(self, query: str, parameters: tuple[Any, ...] = ()) -> Any:
        query = query.replace("BEGIN IMMEDIATE", "BEGIN").replace("?", "%s")
        return self.connection.execute(query, parameters, prepare=False)

    def executescript(self, script: str) -> None:
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self) -> None:
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()


DatabaseConnection = sqlite3.Connection | PostgresConnection


def initialize_database() -> None:
    if DATABASE_URL:
        initialize_postgres_database()
        return
    with closing(connect_db()) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS profiles (
                id INTEGER PRIMARY KEY,
                identifier TEXT NOT NULL UNIQUE,
                identifier_type TEXT NOT NULL CHECK(identifier_type IN ('email', 'phone')),
                name TEXT NOT NULL,
                age INTEGER CHECK(age IS NULL OR age BETWEEN 0 AND 120),
                phone TEXT UNIQUE,
                date_of_birth TEXT,
                account_number TEXT NOT NULL UNIQUE,
                balance_cents INTEGER NOT NULL DEFAULT 0 CHECK(balance_cents >= 0),
                avatar_data TEXT,
                account_pin_salt BLOB,
                account_pin_hash BLOB,
                account_pin_iterations INTEGER,
                transfer_pin_salt BLOB,
                transfer_pin_hash BLOB,
                transfer_pin_iterations INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS login_attempts (
                bucket TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL,
                window_started INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                password_salt BLOB NOT NULL,
                password_hash BLOB NOT NULL,
                password_iterations INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admin_sessions (
                token_hash TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY,
                profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK(kind IN ('deposit', 'transfer')),
                amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                counterparty TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                reference TEXT,
                sender_account TEXT,
                recipient_account TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transfer_receipts (
                reference TEXT PRIMARY KEY,
                sender_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                recipient_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                sender_name TEXT NOT NULL,
                sender_account TEXT NOT NULL,
                sender_email TEXT,
                sender_phone TEXT,
                recipient_name TEXT NOT NULL,
                recipient_account TEXT NOT NULL,
                bank_name TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                fee_cents INTEGER NOT NULL DEFAULT 0,
                total_cents INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS transactions_profile_date
                ON transactions(profile_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS receipts_sender_date
                ON transfer_receipts(sender_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS receipts_recipient_date
                ON transfer_receipts(recipient_id, created_at DESC);
            """
        )
        profile_columns = {row["name"] for row in db.execute("PRAGMA table_info(profiles)")}
        if "phone" not in profile_columns:
            db.execute("ALTER TABLE profiles ADD COLUMN phone TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS profiles_phone_unique ON profiles(phone)")
        if "date_of_birth" not in profile_columns:
            db.execute("ALTER TABLE profiles ADD COLUMN date_of_birth TEXT")

        transaction_columns = {row["name"] for row in db.execute("PRAGMA table_info(transactions)")}
        for column in ("reference", "sender_account", "recipient_account"):
            if column not in transaction_columns:
                db.execute(f"ALTER TABLE transactions ADD COLUMN {column} TEXT")
        db.execute("PRAGMA journal_mode = WAL")
        db.commit()
        backfill_identifiers(db)


def initialize_postgres_database() -> None:
    with closing(connect_db()) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS profiles (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                identifier TEXT NOT NULL UNIQUE,
                identifier_type TEXT NOT NULL CHECK(identifier_type IN ('email', 'phone')),
                name TEXT NOT NULL,
                age INTEGER CHECK(age IS NULL OR age BETWEEN 0 AND 120),
                phone TEXT UNIQUE,
                date_of_birth TEXT,
                account_number TEXT NOT NULL UNIQUE,
                balance_cents BIGINT NOT NULL DEFAULT 0 CHECK(balance_cents >= 0),
                avatar_data TEXT,
                account_pin_salt BYTEA,
                account_pin_hash BYTEA,
                account_pin_iterations INTEGER,
                transfer_pin_salt BYTEA,
                transfer_pin_hash BYTEA,
                transfer_pin_iterations INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                profile_id BIGINT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                expires_at BIGINT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS login_attempts (
                bucket TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL,
                window_started BIGINT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                password_salt BYTEA NOT NULL,
                password_hash BYTEA NOT NULL,
                password_iterations INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admin_sessions (
                token_hash TEXT PRIMARY KEY,
                expires_at BIGINT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transactions (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                profile_id BIGINT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK(kind IN ('deposit', 'transfer')),
                amount_cents BIGINT NOT NULL CHECK(amount_cents > 0),
                counterparty TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                reference TEXT,
                sender_account TEXT,
                recipient_account TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transfer_receipts (
                reference TEXT PRIMARY KEY,
                sender_id BIGINT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                recipient_id BIGINT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                sender_name TEXT NOT NULL,
                sender_account TEXT NOT NULL,
                sender_email TEXT,
                sender_phone TEXT,
                recipient_name TEXT NOT NULL,
                recipient_account TEXT NOT NULL,
                bank_name TEXT NOT NULL,
                amount_cents BIGINT NOT NULL,
                fee_cents BIGINT NOT NULL DEFAULT 0,
                total_cents BIGINT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS transactions_profile_date
                ON transactions(profile_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS receipts_sender_date
                ON transfer_receipts(sender_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS receipts_recipient_date
                ON transfer_receipts(recipient_id, created_at DESC);
            ALTER TABLE profiles ADD COLUMN IF NOT EXISTS phone TEXT;
            ALTER TABLE profiles ADD COLUMN IF NOT EXISTS date_of_birth TEXT;
            ALTER TABLE transactions ADD COLUMN IF NOT EXISTS reference TEXT;
            ALTER TABLE transactions ADD COLUMN IF NOT EXISTS sender_account TEXT;
            ALTER TABLE transactions ADD COLUMN IF NOT EXISTS recipient_account TEXT;
            CREATE UNIQUE INDEX IF NOT EXISTS profiles_phone_unique ON profiles(phone);
            """
        )
        db.commit()
        backfill_identifiers(db)


def backfill_identifiers(db: DatabaseConnection) -> None:
    """Give old rows the same identifier their phone number would produce.

    Older versions stored a phone-only signup under the phone number, so the
    email and phone were two different accounts. This links them up.
    """
    rows = db.execute("SELECT id, identifier, identifier_type, phone FROM profiles").fetchall()
    changed = False
    for row in rows:
        if row["identifier_type"] != "phone" or not row["phone"]:
            continue
        phone = row["phone"]
        if db.execute("SELECT 1 FROM profiles WHERE identifier = ?", (phone,)).fetchone() is not None:
            continue
        db.execute("UPDATE profiles SET identifier = ? WHERE id = ?", (phone, row["id"]))
        changed = True
    if changed:
        db.commit()


# --- Helpers -----------------------------------------------------------------
def normalize_identifier(value: str) -> tuple[str, str]:
    value = value.strip()
    if "@" in value:
        normalized = value.casefold()
        if len(normalized) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized):
            raise HTTPException(status_code=422, detail="Enter a valid email address or phone number.")
        return normalized, "email"

    compact = re.sub(r"[\s().-]", "", value)
    if compact.startswith("00"):
        compact = "+" + compact[2:]
    if not re.fullmatch(r"\+?[1-9]\d{7,14}", compact):
        raise HTTPException(status_code=422, detail="Enter a valid email address or international phone number.")
    if not compact.startswith("+"):
        compact = "+" + compact
    return compact, "phone"


def normalize_email(value: str) -> str:
    email, kind = normalize_identifier(value)
    if kind != "email":
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    return email


def normalize_phone(value: str) -> str:
    phone, kind = normalize_identifier(value)
    if kind != "phone":
        raise HTTPException(status_code=422, detail="Enter a valid international phone number.")
    return phone


def account_number_for(identifier: str) -> str:
    """Deterministic, stable 10-digit demo account number.

    The same email/phone always maps to the same number, so re-registering
    never produces a different account.
    """
    digest = hashlib.sha256(f"xenith-demo-account:{identifier}".encode("utf-8")).digest()
    body = str(int.from_bytes(digest[:8], "big") % 10**8).zfill(8)
    return ACCOUNT_NUMBER_PREFIX + body


def hash_pin(pin: str, salt: bytes | None = None, iterations: int = PIN_ITERATIONS) -> tuple[bytes, bytes]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, iterations, dklen=32)
    return salt, digest


def verify_pin(pin: str, salt: bytes | None, expected: bytes | None, iterations: int | None) -> bool:
    if salt is None or expected is None or iterations is None:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, iterations, dklen=len(expected))
    return hmac.compare_digest(actual, expected)


def age_on_date(date_of_birth: date, today: date | None = None) -> int:
    current_date = today or datetime.now(timezone.utc).date()
    return current_date.year - date_of_birth.year - (
        (current_date.month, current_date.day) < (date_of_birth.month, date_of_birth.day)
    )


def receipt_payload(receipt: Any) -> dict[str, object]:
    return {
        "reference": receipt["reference"],
        "type": "Transfer",
        "status": receipt["status"],
        "date": receipt["created_at"],
        "senderName": receipt["sender_name"],
        "senderAccount": receipt["sender_account"],
        "senderEmail": receipt["sender_email"],
        "senderPhone": receipt["sender_phone"],
        "recipientName": receipt["recipient_name"],
        "recipientAccount": receipt["recipient_account"],
        "bankName": receipt["bank_name"],
        "amountCents": receipt["amount_cents"],
        "feeCents": receipt["fee_cents"],
        "totalCents": receipt["total_cents"],
        "note": receipt["note"],
    }


def profile_payload(db: DatabaseConnection, profile: Any) -> dict[str, object]:
    transactions = db.execute(
        """
        SELECT kind, amount_cents, counterparty, note, reference, sender_account, recipient_account, created_at
        FROM transactions WHERE profile_id = ?
        ORDER BY created_at DESC, id DESC LIMIT 500
        """,
        (profile["id"],),
    ).fetchall()
    identifier_type = profile["identifier_type"]
    date_of_birth = profile["date_of_birth"]
    calculated_age = (
        age_on_date(date.fromisoformat(date_of_birth))
        if date_of_birth
        else profile["age"]
    )
    return {
        "identifier": profile["identifier"],
        "identifierType": identifier_type,
        "email": profile["identifier"] if identifier_type == "email" else None,
        "phone": profile["phone"] or (profile["identifier"] if identifier_type == "phone" else None),
        "name": profile["name"],
        "age": calculated_age,
        "dateOfBirth": date_of_birth,
        "accountNumber": profile["account_number"],
        "balanceCents": profile["balance_cents"],
        "avatarData": profile["avatar_data"],
        "hasTransferPin": profile["transfer_pin_hash"] is not None,
        "isDemo": True,
        "transactions": [
            {
                "type": transaction["kind"],
                "cents": transaction["amount_cents"],
                "name": transaction["counterparty"],
                "note": transaction["note"],
                "reference": transaction["reference"],
                "senderAccount": transaction["sender_account"],
                "recipientAccount": transaction["recipient_account"],
                "date": transaction["created_at"],
            }
            for transaction in transactions
        ],
    }


def session_profile_id(request: Request) -> int:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = int(time.time())
    with closing(connect_db()) as db:
        session = db.execute(
            "SELECT profile_id FROM sessions WHERE token_hash = ? AND expires_at > ?",
            (token_hash, now),
        ).fetchone()
        if session is None:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            db.commit()
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        return int(session["profile_id"])


def set_session(db: DatabaseConnection, response: Response, profile_id: int) -> None:
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db.execute(
        "INSERT INTO sessions(token_hash, profile_id, expires_at) VALUES (?, ?, ?)",
        (token_hash, profile_id, int(time.time()) + SESSION_SECONDS),
    )
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_SECONDS,
        httponly=True,
        secure=os.environ.get("XENITH_COOKIE_SECURE") == "1" or bool(os.environ.get("VERCEL")),
        samesite="lax",
        path="/",
    )


def clear_profile_session(request: Request, response: Response, db: DatabaseConnection) -> None:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax")


def clear_admin_session(request: Request, response: Response, db: DatabaseConnection) -> None:
    token = request.cookies.get(ADMIN_SESSION_COOKIE)
    if token:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        db.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,))
    response.delete_cookie(ADMIN_SESSION_COOKIE, path="/", httponly=True, samesite="strict")


# --- Admin access ------------------------------------------------------------
def is_loopback_request(request: Request) -> bool:
    client_host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        return False


def require_admin_access(request: Request) -> bool:
    """Allow the admin page from a phone/tunnel unless explicitly locked down.

    Being reachable is not the same as being open: the admin still has to
    sign in with the admin password (see admin_session()).
    """
    is_remote = not is_loopback_request(request)
    if is_remote and not ADMIN_REMOTE_ALLOWED:
        raise HTTPException(status_code=403, detail="Remote admin access is disabled (XENITH_ADMIN_REMOTE=0).")
    return is_remote


def admin_session(request: Request) -> None:
    require_admin_access(request)
    token = request.cookies.get(ADMIN_SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Sign in as the administrator to continue.")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with closing(connect_db()) as db:
        session = db.execute(
            "SELECT token_hash FROM admin_sessions WHERE token_hash = ? AND expires_at > ?",
            (token_hash, int(time.time())),
        ).fetchone()
        if session is None:
            db.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,))
            db.commit()
            raise HTTPException(status_code=401, detail="Sign in as the administrator to continue.")


def set_admin_session(db: DatabaseConnection, response: Response) -> None:
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db.execute(
        "INSERT INTO admin_sessions(token_hash, expires_at) VALUES (?, ?)",
        (token_hash, int(time.time()) + ADMIN_SESSION_SECONDS),
    )
    response.set_cookie(
        ADMIN_SESSION_COOKIE,
        token,
        max_age=ADMIN_SESSION_SECONDS,
        httponly=True,
        secure=os.environ.get("XENITH_COOKIE_SECURE") == "1" or bool(os.environ.get("VERCEL")),
        samesite="strict",
        path="/",
    )


def pin_attempt_bucket(profile_id: int, request: Request) -> str:
    client_ip = request.client.host if request.client else "unknown"
    return hashlib.sha256(f"pin:{profile_id}:{client_ip}".encode("utf-8")).hexdigest()


def pin_attempts_limited(db: DatabaseConnection, bucket: str, now: int) -> bool:
    attempt = db.execute(
        "SELECT attempts, window_started FROM login_attempts WHERE bucket = ?",
        (bucket,),
    ).fetchone()
    return bool(attempt and now - int(attempt["window_started"]) < 900 and int(attempt["attempts"]) >= 5)


def record_failed_pin_attempt(db: DatabaseConnection, bucket: str, now: int) -> None:
    attempt = db.execute(
        "SELECT attempts, window_started FROM login_attempts WHERE bucket = ?",
        (bucket,),
    ).fetchone()
    within_window = attempt is not None and now - int(attempt["window_started"]) < 900
    window_started = int(attempt["window_started"]) if within_window else now
    attempts = int(attempt["attempts"]) + 1 if within_window else 1
    db.execute(
        """
        INSERT INTO login_attempts(bucket, attempts, window_started) VALUES (?, ?, ?)
        ON CONFLICT(bucket) DO UPDATE SET attempts = excluded.attempts, window_started = excluded.window_started
        """,
        (bucket, attempts, window_started),
    )


def admin_attempt_bucket(request: Request, profile_id: int | None = None) -> str:
    client_ip = request.client.host if request.client else "unknown"
    scope = f"admin:{profile_id if profile_id is not None else 'login'}:{client_ip}"
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()


def add_transaction(
    db: DatabaseConnection,
    profile_id: int,
    kind: str,
    amount_cents: int,
    counterparty: str,
    note: str = "",
    reference: str | None = None,
    sender_account: str | None = None,
    recipient_account: str | None = None,
    created_at: str | None = None,
) -> int:
    created_at = created_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    cursor = db.execute(
        """
        INSERT INTO transactions(
            profile_id, kind, amount_cents, counterparty, note, reference,
            sender_account, recipient_account, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
        """,
        (profile_id, kind, amount_cents, counterparty, note, reference, sender_account, recipient_account, created_at),
    )
    db.execute(
        """
        DELETE FROM transactions WHERE profile_id = ? AND id NOT IN (
            SELECT id FROM transactions WHERE profile_id = ?
            ORDER BY created_at DESC, id DESC LIMIT 500
        )
        """,
        (profile_id, profile_id),
    )
    return int(cursor.fetchone()["id"])


def legacy_pin_record(value: Any) -> tuple[bytes, bytes] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("salt"), str) or not isinstance(value.get("hash"), str):
        raise HTTPException(status_code=400, detail="The browser export contains an invalid PIN record.")
    try:
        salt = base64.b64decode(value["salt"], validate=True)
        digest = base64.b64decode(value["hash"], validate=True)
    except ValueError as error:
        raise HTTPException(status_code=400, detail="The browser export contains an invalid PIN record.") from error
    if len(salt) != 16 or len(digest) != 32:
        raise HTTPException(status_code=400, detail="The browser export contains an invalid PIN record.")
    return salt, digest


def prepare_legacy_profiles(profiles: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    if not profiles or len(profiles) > 500:
        raise HTTPException(status_code=400, detail="The browser export must contain between 1 and 500 profiles.")
    imported: list[dict[str, Any]] = []
    seen_identifiers: set[str] = set()
    seen_account_numbers: set[str] = set()
    seen_phones: set[str] = set()
    for raw_identifier, raw_profile in profiles.items():
        if not isinstance(raw_profile, dict):
            raise HTTPException(status_code=400, detail="The browser export contains an invalid profile.")
        identifier, identifier_type = normalize_identifier(raw_identifier)
        profile_identifier = raw_profile.get("identifier", raw_identifier)
        if not isinstance(profile_identifier, str) or normalize_identifier(profile_identifier)[0] != identifier:
            raise HTTPException(status_code=400, detail="The browser export contains mismatched account details.")
        name = raw_profile.get("name")
        account_number = raw_profile.get("accountNumber")
        balance_cents = raw_profile.get("balanceCents")
        transactions = raw_profile.get("transactions")
        if not isinstance(name, str) or not 2 <= len(name.strip()) <= 60:
            raise HTTPException(status_code=400, detail="The browser export contains an invalid account name.")
        if not isinstance(account_number, str) or not re.fullmatch(r"\d{10}", account_number):
            raise HTTPException(status_code=400, detail="The browser export contains an invalid account number.")
        if account_number in seen_account_numbers or identifier in seen_identifiers:
            raise HTTPException(status_code=400, detail="The browser export contains duplicate accounts.")
        if isinstance(balance_cents, bool) or not isinstance(balance_cents, int) or not 0 <= balance_cents <= MAX_BALANCE_CENTS:
            raise HTTPException(status_code=400, detail="The browser export contains an invalid account balance.")
        if not isinstance(transactions, list) or len(transactions) > 500:
            raise HTTPException(status_code=400, detail="The browser export contains invalid account activity.")

        avatar_data = raw_profile.get("avatarData")
        if avatar_data is not None and (
            not isinstance(avatar_data, str)
            or len(avatar_data) > MAX_PHOTO_CHARS
            or not re.fullmatch(r"data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+={0,2}", avatar_data)
        ):
            raise HTTPException(status_code=400, detail="The browser export contains an invalid profile photo.")

        parsed_transactions: list[dict[str, Any]] = []
        for item in transactions:
            if not isinstance(item, dict):
                raise HTTPException(status_code=400, detail="The browser export contains invalid account activity.")
            amount = item.get("cents")
            transaction_type = item.get("type")
            transaction_name = item.get("name")
            note = item.get("note")
            date_value = item.get("date")
            if (
                isinstance(amount, bool)
                or not isinstance(amount, int)
                or amount <= 0
                or transaction_type not in {"deposit", "transfer"}
                or not isinstance(transaction_name, str)
                or not isinstance(note, str)
                or not isinstance(date_value, str)
            ):
                raise HTTPException(status_code=400, detail="The browser export contains invalid account activity.")
            try:
                parsed_date = datetime.fromisoformat(date_value.replace("Z", "+00:00"))
            except ValueError as error:
                raise HTTPException(status_code=400, detail="The browser export contains an invalid activity date.") from error
            if parsed_date.tzinfo is None:
                parsed_date = parsed_date.replace(tzinfo=timezone.utc)
            parsed_transactions.append(
                {
                    "type": transaction_type,
                    "amount": amount,
                    "name": transaction_name[:120],
                    "note": note[:160],
                    "date": parsed_date.astimezone(timezone.utc).isoformat(timespec="seconds"),
                }
            )

        account_pin = legacy_pin_record(raw_profile.get("accountPin"))
        transfer_pin = legacy_pin_record(raw_profile.get("transferPin"))
        raw_phone = raw_profile.get("phone")
        phone = None
        if isinstance(raw_phone, str) and raw_phone.strip():
            phone, phone_type = normalize_identifier(raw_phone)
            if phone_type != "phone":
                raise HTTPException(status_code=400, detail="The browser export contains an invalid phone number.")
        elif identifier_type == "phone":
            phone = identifier
        if phone and phone in seen_phones:
            raise HTTPException(status_code=400, detail="The browser export contains duplicate phone numbers.")
        seen_identifiers.add(identifier)
        seen_account_numbers.add(account_number)
        if phone:
            seen_phones.add(phone)
        imported.append(
            {
                "identifier": identifier,
                "identifier_type": identifier_type,
                "phone": phone,
                "name": name.strip(),
                "age": raw_profile.get("age") if isinstance(raw_profile.get("age"), int) and not isinstance(raw_profile.get("age"), bool) and 0 <= raw_profile["age"] <= 120 else None,
                "date_of_birth": None,
                "account_number": account_number,
                "balance": balance_cents,
                "avatar_data": avatar_data,
                "account_pin": account_pin,
                "transfer_pin": transfer_pin,
                "transactions": parsed_transactions,
            }
        )
    return imported


# --- Account lookup / registration ------------------------------------------
def find_account(db: DatabaseConnection, identifier: str) -> Any:
    """Find the one account that owns this email or phone number."""
    return db.execute(
        "SELECT * FROM profiles WHERE identifier = ? OR phone = ? ORDER BY id LIMIT 1",
        (identifier, identifier),
    ).fetchone()


def find_account_for_signup(db: DatabaseConnection, email: str, phone: str) -> Any:
    """An account is the same account if the email OR the phone matches."""
    return db.execute(
        """
        SELECT * FROM profiles
        WHERE identifier = ? OR phone = ? OR identifier = ? OR phone = ?
        ORDER BY id LIMIT 1
        """,
        (email, email, phone, phone),
    ).fetchone()


def identifier_conflicts(db: DatabaseConnection, email: str, phone: str, profile_id: int) -> bool:
    """True if this email/phone is already used by a *different* account."""
    clash = db.execute(
        """
        SELECT 1 FROM profiles
        WHERE id <> ? AND (identifier = ? OR phone = ? OR identifier = ? OR phone = ?)
        LIMIT 1
        """,
        (profile_id, email, email, phone, phone),
    ).fetchone()
    return clash is not None


def ensure_account_number(db: DatabaseConnection, profile: Any) -> Any:
    """Make sure the account number is the one derived from its identifier."""
    desired = account_number_for(profile["identifier"])
    if profile["account_number"] == desired:
        return profile
    taken = db.execute(
        "SELECT 1 FROM profiles WHERE account_number = ? AND id <> ?",
        (desired, profile["id"]),
    ).fetchone()
    if taken is None:
        db.execute("UPDATE profiles SET account_number = ? WHERE id = ?", (desired, profile["id"]))
        db.commit()
        return db.execute("SELECT * FROM profiles WHERE id = ?", (profile["id"],)).fetchone()
    return profile


def open_session_for(
    db: DatabaseConnection,
    request: Request,
    response: Response,
    profile: Any,
    *,
    created: bool,
    reused: bool,
    pin_accepted: bool,
) -> dict[str, object]:
    clear_admin_session(request, response, db)
    set_session(db, response, int(profile["id"]))
    db.commit()
    profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile["id"],)).fetchone()
    return {
        "profile": profile_payload(db, profile),
        "created": created,
        "reused": reused,
        "pinAccepted": pin_accepted,
    }


def create_account(
    db: DatabaseConnection,
    *,
    email: str,
    phone: str,
    name: str,
    date_of_birth: date,
    pin: str,
) -> Any:
    """Insert a new account. The account number comes from the identifier."""
    account_number = account_number_for(email)
    clash = db.execute("SELECT 1 FROM profiles WHERE account_number = ?", (account_number,)).fetchone()
    if clash is not None:
        raise HTTPException(
            status_code=409,
            detail="That email or phone is already registered. Sign in to your existing account.",
        )
    salt, pin_hash = hash_pin(pin)
    cursor = db.execute(
        """
        INSERT INTO profiles(
            identifier, identifier_type, name, phone, date_of_birth, account_number, balance_cents,
            account_pin_salt, account_pin_hash, account_pin_iterations, created_at
        ) VALUES (?, 'email', ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
        """,
        (
            email,
            name,
            phone,
            date_of_birth.isoformat(),
            account_number,
            STARTING_BALANCE_CENTS,
            salt,
            pin_hash,
            PIN_ITERATIONS,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        ),
    )
    profile_id = int(cursor.fetchone()["id"])
    add_transaction(
        db,
        profile_id,
        "deposit",
        STARTING_BALANCE_CENTS,
        "Demo starting balance",
        "Demo funds for testing transfers",
    )
    return db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()


# --- Admin endpoints ---------------------------------------------------------
@app.get("/api/admin/status")
def admin_status(request: Request) -> dict[str, object]:
    is_remote = require_admin_access(request)
    with closing(connect_db()) as db:
        configured = db.execute("SELECT 1 FROM admins WHERE id = 1").fetchone() is not None
    return {
        "setupRequired": not configured,
        "setupTokenRequired": bool(is_remote and os.environ.get("XENITH_ADMIN_SETUP_TOKEN")),
        "setupEnabled": not is_remote or bool(os.environ.get("XENITH_ADMIN_SETUP_TOKEN")) or not configured,
        "remote": is_remote,
    }


@app.post("/api/admin/setup", status_code=201)
def setup_admin(body: AdminSetup, request: Request, response: Response) -> dict[str, bool]:
    is_remote = require_admin_access(request)
    with closing(connect_db()) as db:
        already_configured = db.execute("SELECT 1 FROM admins WHERE id = 1").fetchone() is not None
    if is_remote and already_configured:
        raise HTTPException(
            status_code=403,
            detail="The administrator is already set up. Sign in with the admin password instead.",
        )
    if is_remote:
        expected_token = os.environ.get("XENITH_ADMIN_SETUP_TOKEN")
        if expected_token:
            if not body.setupToken or not hmac.compare_digest(body.setupToken, expected_token):
                raise HTTPException(status_code=401, detail="Admin setup token is incorrect.")
        elif not is_loopback_request(request):
            raise HTTPException(
                status_code=503,
                detail="Set up the admin password on the computer running the server first, "
                       "or set XENITH_ADMIN_SETUP_TOKEN.",
            )
    salt, password_hash = hash_pin(body.password)
    with closing(connect_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM admins WHERE id = 1").fetchone() is not None:
            raise HTTPException(status_code=409, detail="The administrator has already been set up.")
        db.execute(
            """
            INSERT INTO admins(id, password_salt, password_hash, password_iterations, created_at)
            VALUES (1, ?, ?, ?, ?)
            """,
            (salt, password_hash, PIN_ITERATIONS, datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        clear_profile_session(request, response, db)
        set_admin_session(db, response)
        db.commit()
    return {"ok": True}


@app.post("/api/admin/login")
def login_admin(body: AdminLogin, request: Request, response: Response) -> dict[str, bool]:
    is_remote = require_admin_access(request)
    if is_remote and len(body.password) < 12:
        raise HTTPException(status_code=401, detail="Administrator password is incorrect.")
    now = int(time.time())
    bucket = admin_attempt_bucket(request)
    with closing(connect_db()) as db:
        if pin_attempts_limited(db, bucket, now):
            raise HTTPException(status_code=429, detail="Too many attempts. Wait 15 minutes and try again.")
        admin = db.execute("SELECT * FROM admins WHERE id = 1").fetchone()
        if admin is None:
            raise HTTPException(status_code=409, detail="Set up the administrator account first.")
        if not verify_pin(
            body.password,
            admin["password_salt"],
            admin["password_hash"],
            admin["password_iterations"],
        ):
            record_failed_pin_attempt(db, bucket, now)
            db.commit()
            raise HTTPException(status_code=401, detail="Administrator password is incorrect.")
        db.execute("DELETE FROM login_attempts WHERE bucket = ?", (bucket,))
        clear_profile_session(request, response, db)
        set_admin_session(db, response)
        db.commit()
    return {"ok": True}


@app.post("/api/admin/logout")
def logout_admin(request: Request, response: Response) -> dict[str, bool]:
    require_admin_access(request)
    token = request.cookies.get(ADMIN_SESSION_COOKIE)
    if token:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with closing(connect_db()) as db:
            db.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,))
            db.commit()
    response.delete_cookie(ADMIN_SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    return {"ok": True}


@app.get("/api/admin/customers")
def admin_customers(request: Request) -> dict[str, object]:
    admin_session(request)
    with closing(connect_db()) as db:
        profiles = db.execute(
            """
            SELECT id, name, identifier, identifier_type, phone, date_of_birth,
                   account_number, balance_cents, created_at
            FROM profiles ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
    return {
        "customers": [
            {
                "id": profile["id"],
                "name": profile["name"],
                "email": profile["identifier"] if profile["identifier_type"] == "email" else None,
                "phone": profile["phone"] or (profile["identifier"] if profile["identifier_type"] == "phone" else None),
                "dateOfBirth": profile["date_of_birth"],
                "accountNumber": profile["account_number"],
                "balanceCents": profile["balance_cents"],
                "createdAt": profile["created_at"],
            }
            for profile in profiles
        ]
    }


@app.post("/api/admin/customers/{profile_id}/transactions")
def admin_customer_transactions(profile_id: int, body: CustomerPin, request: Request) -> dict[str, object]:
    admin_session(request)
    now = int(time.time())
    bucket = admin_attempt_bucket(request, profile_id)
    with closing(connect_db()) as db:
        if pin_attempts_limited(db, bucket, now):
            raise HTTPException(status_code=429, detail="Too many PIN attempts. Wait 15 minutes and try again.")
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if profile is None:
            raise HTTPException(status_code=404, detail="Customer account not found.")
        if not verify_pin(
            body.pin,
            profile["account_pin_salt"],
            profile["account_pin_hash"],
            profile["account_pin_iterations"],
        ):
            record_failed_pin_attempt(db, bucket, now)
            db.commit()
            raise HTTPException(status_code=401, detail="Customer account PIN is incorrect.")
        db.execute("DELETE FROM login_attempts WHERE bucket = ?", (bucket,))
        transactions = db.execute(
            """
            SELECT kind, amount_cents, counterparty, note, reference,
                   sender_account, recipient_account, created_at
            FROM transactions WHERE profile_id = ?
            ORDER BY created_at DESC, id DESC LIMIT 500
            """,
            (profile_id,),
        ).fetchall()
        db.commit()
    return {
        "customer": {
            "id": profile["id"],
            "name": profile["name"],
            "email": profile["identifier"] if profile["identifier_type"] == "email" else None,
            "phone": profile["phone"] or (profile["identifier"] if profile["identifier_type"] == "phone" else None),
            "dateOfBirth": profile["date_of_birth"],
            "accountNumber": profile["account_number"],
            "balanceCents": profile["balance_cents"],
        },
        "transactions": [
            {
                "type": transaction["kind"],
                "cents": transaction["amount_cents"],
                "name": transaction["counterparty"],
                "note": transaction["note"],
                "reference": transaction["reference"],
                "senderAccount": transaction["sender_account"],
                "recipientAccount": transaction["recipient_account"],
                "date": transaction["created_at"],
            }
            for transaction in transactions
        ],
    }


# --- Customer endpoints ------------------------------------------------------
@app.get("/api/me")
def get_me(request: Request) -> dict[str, object]:
    try:
        profile_id = session_profile_id(request)
    except HTTPException as error:
        if error.status_code == 401:
            return {"profile": None}
        raise
    with closing(connect_db()) as db:
        profile = db.execute(
            f"SELECT * FROM profiles WHERE id = ?{row_lock_clause()}",
            (profile_id,),
        ).fetchone()
        if profile is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        profile = ensure_account_number(db, profile)
        return {"profile": profile_payload(db, profile)}


@app.post("/api/auth/register", status_code=201)
def register(body: Registration, request: Request, response: Response) -> dict[str, object]:
    """Create an account — or hand back the existing one for this email/phone.

    Registering 1, 5 or 50 times with the same email or phone never creates a
    second account and never changes the account number.
    """
    email = normalize_email(body.email)
    phone = normalize_phone(body.phone)
    name = body.name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Enter a name with at least two characters.")
    today = datetime.now(timezone.utc).date()
    if body.dateOfBirth > today or age_on_date(body.dateOfBirth, today) > 120:
        raise HTTPException(status_code=422, detail="Enter a valid date of birth no more than 120 years ago.")

    with closing(connect_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        existing = find_account_for_signup(db, email, phone)
        if existing is not None:
            if identifier_conflicts(db, email, phone, int(existing["id"])):
                raise HTTPException(
                    status_code=409,
                    detail="That email and phone belong to two different accounts. "
                           "Use the same email and phone as your existing account, or sign in.",
                )
            pin_accepted = verify_pin(
                body.pin,
                existing["account_pin_salt"],
                existing["account_pin_hash"],
                existing["account_pin_iterations"],
            )
            if existing["account_pin_hash"] is None:
                salt, pin_hash = hash_pin(body.pin)
                db.execute(
                    """
                    UPDATE profiles SET account_pin_salt = ?, account_pin_hash = ?, account_pin_iterations = ?
                    WHERE id = ?
                    """,
                    (salt, pin_hash, PIN_ITERATIONS, existing["id"]),
                )
                pin_accepted = True
            existing = ensure_account_number(db, existing)
            return open_session_for(
                db,
                request,
                response,
                existing,
                created=False,
                reused=True,
                pin_accepted=pin_accepted,
            )

        try:
            profile = create_account(
                db,
                email=email,
                phone=phone,
                name=name,
                date_of_birth=body.dateOfBirth,
                pin=body.pin,
            )
        except (sqlite3.IntegrityError, getattr(psycopg, "IntegrityError", sqlite3.IntegrityError)) as error:
            raise HTTPException(
                status_code=409,
                detail="That email or phone is already registered. Sign in to your existing account.",
            ) from error
        return open_session_for(
            db,
            request,
            response,
            profile,
            created=True,
            reused=False,
            pin_accepted=True,
        )


@app.post("/api/auth/login")
def login(body: Login, request: Request, response: Response) -> dict[str, object]:
    identifier, _ = normalize_identifier(body.identifier)
    client_ip = request.client.host if request.client else "unknown"
    bucket = hashlib.sha256(f"{client_ip}:{identifier}".encode("utf-8")).hexdigest()
    now = int(time.time())
    with closing(connect_db()) as db:
        attempt = db.execute(
            "SELECT attempts, window_started FROM login_attempts WHERE bucket = ?",
            (bucket,),
        ).fetchone()
        if attempt and now - int(attempt["window_started"]) < 900 and int(attempt["attempts"]) >= 5:
            raise HTTPException(status_code=429, detail="Too many attempts. Wait 15 minutes and try again.")

        profile = find_account(db, identifier)
        if profile is not None and profile["account_pin_hash"] is None:
            raise HTTPException(status_code=409, detail="This imported account needs a one-time PIN setup.")
        if profile is None or not verify_pin(
            body.pin,
            profile["account_pin_salt"] if profile else None,
            profile["account_pin_hash"] if profile else None,
            profile["account_pin_iterations"] if profile else None,
        ):
            window_started = int(attempt["window_started"]) if attempt and now - int(attempt["window_started"]) < 900 else now
            attempts = int(attempt["attempts"]) + 1 if attempt and window_started == int(attempt["window_started"]) else 1
            db.execute(
                """
                INSERT INTO login_attempts(bucket, attempts, window_started) VALUES (?, ?, ?)
                ON CONFLICT(bucket) DO UPDATE SET attempts = excluded.attempts, window_started = excluded.window_started
                """,
                (bucket, attempts, window_started),
            )
            db.commit()
            raise HTTPException(status_code=401, detail="Email/phone or PIN is incorrect.")

        db.execute("DELETE FROM login_attempts WHERE bucket = ?", (bucket,))
        profile = ensure_account_number(db, profile)
        return open_session_for(
            db,
            request,
            response,
            profile,
            created=False,
            reused=False,
            pin_accepted=True,
        )


@app.post("/api/auth/setup-pin")
def setup_legacy_pin(body: PinSetup, request: Request, response: Response) -> dict[str, object]:
    identifier, _ = normalize_identifier(body.identifier)
    with closing(connect_db()) as db:
        profile = db.execute("SELECT * FROM profiles WHERE identifier = ?", (identifier,)).fetchone()
        if profile is None or profile["account_pin_hash"] is not None:
            raise HTTPException(status_code=409, detail="This account is not eligible for PIN setup.")
        salt, pin_hash = hash_pin(body.pin)
        db.execute(
            """
            UPDATE profiles SET account_pin_salt = ?, account_pin_hash = ?, account_pin_iterations = ?
            WHERE id = ?
            """,
            (salt, pin_hash, PIN_ITERATIONS, profile["id"]),
        )
        clear_admin_session(request, response, db)
        set_session(db, response, int(profile["id"]))
        db.commit()
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile["id"],)).fetchone()
        return {"profile": profile_payload(db, profile)}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response) -> dict[str, bool]:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with closing(connect_db()) as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            db.commit()
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax")
    return {"ok": True}


@app.put("/api/profile/photo")
def update_photo(body: PhotoUpdate, request: Request) -> dict[str, object]:
    profile_id = session_profile_id(request)
    if body.avatarData is not None and not re.fullmatch(
        r"data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+={0,2}", body.avatarData
    ):
        raise HTTPException(status_code=422, detail="Choose a valid JPEG, PNG, or WebP profile photo.")
    with closing(connect_db()) as db:
        db.execute("UPDATE profiles SET avatar_data = ? WHERE id = ?", (body.avatarData, profile_id))
        db.commit()
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return {"profile": profile_payload(db, profile)}


@app.put("/api/profile/transfer-pin")
def update_transfer_pin(body: TransferPinUpdate, request: Request) -> dict[str, object]:
    profile_id = session_profile_id(request)
    bucket = pin_attempt_bucket(profile_id, request)
    now = int(time.time())
    with closing(connect_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if profile is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        if pin_attempts_limited(db, bucket, now):
            raise HTTPException(status_code=429, detail="Too many PIN attempts. Wait 15 minutes and try again.")
        if profile["transfer_pin_hash"] is not None and not verify_pin(
            body.currentPin or "",
            profile["transfer_pin_salt"],
            profile["transfer_pin_hash"],
            profile["transfer_pin_iterations"],
        ):
            record_failed_pin_attempt(db, bucket, now)
            db.commit()
            raise HTTPException(status_code=401, detail="Current transfer PIN is incorrect.")
        salt, pin_hash = hash_pin(body.newPin)
        db.execute("DELETE FROM login_attempts WHERE bucket = ?", (bucket,))
        db.execute(
            """
            UPDATE profiles SET transfer_pin_salt = ?, transfer_pin_hash = ?, transfer_pin_iterations = ?
            WHERE id = ?
            """,
            (salt, pin_hash, PIN_ITERATIONS, profile_id),
        )
        db.commit()
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return {"profile": profile_payload(db, profile)}


@app.get("/api/recipients/{account_number}")
def recipient_lookup(account_number: str, request: Request) -> dict[str, str]:
    session_profile_id(request)
    if not re.fullmatch(r"\d{10}", account_number):
        raise HTTPException(status_code=404, detail="Account not found.")
    with closing(connect_db()) as db:
        profile = db.execute(
            "SELECT name, account_number FROM profiles WHERE account_number = ?",
            (account_number,),
        ).fetchone()
        if profile is None:
            raise HTTPException(status_code=404, detail="Account not found.")
        return {
            "name": profile["name"],
            "accountNumber": profile["account_number"],
            "bankName": "Xenith (demo)",
        }


@app.post("/api/actions/deposit")
def deposit(body: Deposit, request: Request) -> dict[str, object]:
    profile_id = session_profile_id(request)
    with closing(connect_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if profile is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        new_balance = int(profile["balance_cents"]) + body.amountCents
        if new_balance > MAX_BALANCE_CENTS:
            raise HTTPException(status_code=400, detail="That amount exceeds the account limit.")
        db.execute("UPDATE profiles SET balance_cents = ? WHERE id = ?", (new_balance, profile_id))
        add_transaction(db, profile_id, "deposit", body.amountCents, "Demo deposit", body.note.strip())
        db.commit()
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return {"profile": profile_payload(db, profile)}


@app.post("/api/actions/transfer")
def transfer(body: Transfer, request: Request) -> dict[str, object]:
    profile_id = session_profile_id(request)
    bucket = pin_attempt_bucket(profile_id, request)
    now = int(time.time())
    with closing(connect_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        profiles_query = "SELECT * FROM profiles WHERE id = ? OR account_number = ?"
        if DATABASE_URL:
            profiles_query += " ORDER BY id FOR UPDATE"
        profiles = db.execute(profiles_query, (profile_id, body.accountNumber)).fetchall()
        sender = next((profile for profile in profiles if int(profile["id"]) == profile_id), None)
        recipient = next(
            (profile for profile in profiles if profile["account_number"] == body.accountNumber),
            None,
        )
        if sender is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        if pin_attempts_limited(db, bucket, now):
            raise HTTPException(status_code=429, detail="Too many PIN attempts. Wait 15 minutes and try again.")
        if not verify_pin(
            body.pin,
            sender["transfer_pin_salt"],
            sender["transfer_pin_hash"],
            sender["transfer_pin_iterations"],
        ):
            record_failed_pin_attempt(db, bucket, now)
            db.commit()
            raise HTTPException(status_code=401, detail="Transfer PIN is incorrect.")
        db.execute("DELETE FROM login_attempts WHERE bucket = ?", (bucket,))
        if recipient is None:
            raise HTTPException(status_code=404, detail="Recipient account was not found.")
        if int(sender["id"]) == int(recipient["id"]):
            raise HTTPException(status_code=400, detail="Choose a different account for this transfer.")
        if int(sender["balance_cents"]) < body.amountCents:
            raise HTTPException(status_code=400, detail="There are not enough demo funds for this transfer.")
        if int(recipient["balance_cents"]) + body.amountCents > MAX_BALANCE_CENTS:
            raise HTTPException(status_code=400, detail="The recipient account has reached its limit.")

        db.execute(
            "UPDATE profiles SET balance_cents = balance_cents - ? WHERE id = ?",
            (body.amountCents, profile_id),
        )
        db.execute(
            "UPDATE profiles SET balance_cents = balance_cents + ? WHERE id = ?",
            (body.amountCents, recipient["id"]),
        )
        note = body.note.strip()
        reference = f"XEN{datetime.now(timezone.utc):%Y%m%d}{secrets.token_hex(4).upper()}"
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        add_transaction(
            db,
            profile_id,
            "transfer",
            body.amountCents,
            recipient["name"],
            note,
            reference,
            sender["account_number"],
            recipient["account_number"],
            created_at,
        )
        add_transaction(
            db,
            int(recipient["id"]),
            "deposit",
            body.amountCents,
            sender["name"],
            note,
            reference,
            sender["account_number"],
            recipient["account_number"],
            created_at,
        )
        fee_cents = 0
        db.execute(
            """
            INSERT INTO transfer_receipts(
                reference, sender_id, recipient_id, sender_name, sender_account, sender_email,
                sender_phone, recipient_name, recipient_account, bank_name, amount_cents,
                fee_cents, total_cents, note, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reference,
                profile_id,
                recipient["id"],
                sender["name"],
                sender["account_number"],
                sender["identifier"] if sender["identifier_type"] == "email" else None,
                sender["phone"] or (sender["identifier"] if sender["identifier_type"] == "phone" else None),
                recipient["name"],
                recipient["account_number"],
                "Xenith (demo)",
                body.amountCents,
                fee_cents,
                body.amountCents + fee_cents,
                note,
                "Completed (simulated)",
                created_at,
            ),
        )
        db.commit()
        sender = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        receipt = db.execute("SELECT * FROM transfer_receipts WHERE reference = ?", (reference,)).fetchone()
        return {"profile": profile_payload(db, sender), "receipt": receipt_payload(receipt)}


@app.get("/api/receipts/{reference}")
def get_transfer_receipt(reference: str, request: Request) -> dict[str, object]:
    profile_id = session_profile_id(request)
    with closing(connect_db()) as db:
        receipt = db.execute(
            """
            SELECT * FROM transfer_receipts
            WHERE reference = ? AND (sender_id = ? OR recipient_id = ?)
            """,
            (reference, profile_id, profile_id),
        ).fetchone()
        if receipt is None:
            raise HTTPException(status_code=404, detail="Transfer receipt not found.")
        return {"receipt": receipt_payload(receipt)}


@app.post("/api/actions/reset-preview")
def reset_preview(body: PreviewReset, request: Request) -> dict[str, object]:
    """Put the demo balance back to 200,000 so you can test again."""
    profile_id = session_profile_id(request)
    with closing(connect_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE profiles SET balance_cents = ? WHERE id = ?", (STARTING_BALANCE_CENTS, profile_id))
        db.execute("DELETE FROM transactions WHERE profile_id = ?", (profile_id,))
        add_transaction(
            db,
            profile_id,
            "deposit",
            STARTING_BALANCE_CENTS,
            "Demo starting balance",
            "Reset for testing",
        )
        db.commit()
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return {"profile": profile_payload(db, profile)}


# --- Legacy browser import ---------------------------------------------------
@app.post("/api/migrate-legacy")
def migrate_legacy(body: LegacyImport, request: Request) -> dict[str, object]:
    client_host = request.client.host if request.client else ""
    try:
        if not ipaddress.ip_address(client_host).is_loopback:
            raise HTTPException(status_code=403, detail="Browser data migration is available only on this computer.")
    except ValueError as error:
        raise HTTPException(status_code=403, detail="Browser data migration is available only on this computer.") from error
    imported = prepare_legacy_profiles(body.profiles)
    with closing(connect_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM profiles LIMIT 1").fetchone() is not None:
            raise HTTPException(status_code=409, detail="Migration is available only before creating server accounts.")
        for profile in imported:
            account_pin = profile["account_pin"]
            transfer_pin = profile["transfer_pin"]
            cursor = db.execute(
                """
                INSERT INTO profiles(
                    identifier, identifier_type, name, age, phone, date_of_birth, account_number, balance_cents, avatar_data,
                    account_pin_salt, account_pin_hash, account_pin_iterations,
                    transfer_pin_salt, transfer_pin_hash, transfer_pin_iterations, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
                """,
                (
                    profile["identifier"],
                    profile["identifier_type"],
                    profile["name"],
                    profile["age"],
                    profile["phone"],
                    profile["date_of_birth"],
                    profile["account_number"],
                    profile["balance"],
                    profile["avatar_data"],
                    account_pin[0] if account_pin else None,
                    account_pin[1] if account_pin else None,
                    LEGACY_PIN_ITERATIONS if account_pin else None,
                    transfer_pin[0] if transfer_pin else None,
                    transfer_pin[1] if transfer_pin else None,
                    LEGACY_PIN_ITERATIONS if transfer_pin else None,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            imported_profile_id = int(cursor.fetchone()["id"])
            for transaction in profile["transactions"]:
                db.execute(
                    """
                    INSERT INTO transactions(profile_id, kind, amount_cents, counterparty, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        imported_profile_id,
                        transaction["type"],
                        transaction["amount"],
                        transaction["name"],
                        transaction["note"],
                        transaction["date"],
                    ),
                )
        db.commit()
    last_identifier = body.lastIdentifier
    if last_identifier:
        try:
            last_identifier = normalize_identifier(last_identifier)[0]
        except HTTPException:
            last_identifier = None
    return {"imported": len(imported), "lastIdentifier": last_identifier}


# --- Frontend ----------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def homepage() -> HTMLResponse:
    index_file = APP_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return HTMLResponse(CUSTOMER_PAGE)


@app.get("/admin", response_class=HTMLResponse)
def admin_page() -> HTMLResponse:
    return HTMLResponse(ADMIN_PAGE)


@app.get("/{asset_name}")
def frontend_asset(asset_name: str) -> FileResponse:
    if asset_name in {"login.html"} and (APP_DIR / asset_name).exists():
        return FileResponse(APP_DIR / asset_name)
    if asset_name == "admin":
        return RedirectResponse("/admin")
    raise HTTPException(status_code=404, detail="Not found.")


ADMIN_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b1120">
<title>Xenith demo — admin</title>
<style>
  :root { color-scheme: dark; --bg:#0b1120; --card:#151d2e; --line:#26314a; --text:#e8eefc; --muted:#93a0bb; --accent:#4f8cff; --ok:#2ecc71; --bad:#ff6b6b; }
  * { box-sizing: border-box; }
  body { margin:0; font:16px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:var(--bg); color:var(--text); padding:16px; padding-bottom:calc(24px + env(safe-area-inset-bottom)); }
  h1 { font-size:1.25rem; margin:0 0 4px; }
  h2 { font-size:1rem; margin:0 0 8px; }
  .muted { color:var(--muted); font-size:.85rem; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:14px; margin:12px 0; }
  input, button { font:inherit; }
  input { width:100%; padding:12px 14px; border-radius:10px; border:1px solid var(--line); background:#0e1524; color:var(--text); margin:6px 0; }
  button { padding:12px 16px; border-radius:10px; border:0; background:var(--accent); color:#fff; font-weight:600; width:100%; margin-top:6px; }
  button.secondary { background:#243049; }
  button:disabled { opacity:.55; }
  .row { display:flex; gap:8px; align-items:center; }
  .row > input { flex:1; }
  .row > button { width:auto; margin-top:0; }
  .stat { display:flex; justify-content:space-between; gap:12px; padding:8px 0; border-bottom:1px solid var(--line); }
  .stat:last-child { border-bottom:0; }
  .stat b { font-variant-numeric: tabular-nums; }
  .acct { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; letter-spacing:.06em; }
  .ok { color:var(--ok); } .bad { color:var(--bad); }
  .hidden { display:none !important; }
  .tx { padding:10px 0; border-bottom:1px solid var(--line); font-size:.9rem; }
  .tx:last-child { border-bottom:0; }
  .tx .top { display:flex; justify-content:space-between; gap:10px; }
  .pill { display:inline-block; font-size:.7rem; padding:2px 8px; border-radius:999px; background:#243049; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; }
</style>
</head>
<body>
  <h1>Xenith demo — admin</h1>
  <div class="muted">Simulated money. Not a real bank.</div>

  <div id="msg" class="muted" style="margin-top:8px"></div>

  <section id="loginView" class="card hidden">
    <h2>Admin sign in</h2>
    <form id="loginForm">
      <input id="password" type="password" placeholder="Admin password" autocomplete="current-password" required>
      <button type="submit">Sign in</button>
    </form>
  </section>

  <section id="setupView" class="card hidden">
    <h2>Create admin password</h2>
    <div class="muted">At least 12 characters. Do this on the computer running the server.</div>
    <form id="setupForm">
      <input id="setupPassword" type="password" placeholder="New admin password" autocomplete="new-password" minlength="12" required>
      <input id="setupToken" type="password" placeholder="Setup token (only if asked)" autocomplete="off">
      <button type="submit">Create admin</button>
    </form>
  </section>

  <section id="dashView" class="hidden">
    <div class="card">
      <div class="stat"><span>Customers</span><b id="statCount">0</b></div>
      <div class="stat"><span>Total demo balances</span><b id="statTotal">—</b></div>
      <button id="refresh" class="secondary">Refresh</button>
      <button id="logout" class="secondary">Sign out</button>
    </div>
    <div class="card">
      <h2>Customers</h2>
      <input id="search" placeholder="Search name, email, phone or account number" autocomplete="off">
      <div id="customers"></div>
    </div>
  </section>

<script>
const $ = (id) => document.getElementById(id);
const money = (cents) => (cents / 100).toLocaleString("en-NG", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c]));
let customers = [];

function say(text, ok) { const el = $("msg"); el.textContent = text || ""; el.className = "muted " + (ok === false ? "bad" : ok ? "ok" : ""); }

async function api(path, options = {}) {
  const res = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...options });
  let data = null;
  try { data = await res.json(); } catch (_) {}
  if (!res.ok) {
    const detail = data && data.detail;
    const message = typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map((d) => d.msg).join(", ") : "Request failed.";
    const error = new Error(message);
    error.status = res.status;
    throw error;
  }
  return data;
}

function show(view) {
  for (const id of ["loginView", "setupView", "dashView"]) $(id).classList.toggle("hidden", id !== view);
}

async function boot() {
  try {
    const status = await api("/api/admin/status");
    if (status.setupRequired) { show("setupView"); return; }
    await loadCustomers();
  } catch (error) {
    if (error.status === 401) { show("loginView"); return; }
    if (error.status === 403) { show("loginView"); say(error.message, false); return; }
    say(error.message, false);
  }
}

async function loadCustomers() {
  const data = await api("/api/admin/customers");
  customers = data.customers || [];
  show("dashView");
  render();
}

function render() {
  const q = $("search").value.trim().toLowerCase();
  const list = q ? customers.filter((c) => [c.name, c.email, c.phone, c.accountNumber].some((v) => String(v || "").toLowerCase().includes(q))) : customers;
  $("statCount").textContent = customers.length;
  $("statTotal").textContent = money(customers.reduce((sum, c) => sum + c.balanceCents, 0));
  $("customers").innerHTML = list.length ? list.map((c) => `
    <div class="tx">
      <div class="top"><b>${esc(c.name)}</b><b>${money(c.balanceCents)}</b></div>
      <div class="muted acct">${esc(c.accountNumber)}</div>
      <div class="muted">${esc(c.email || "")}${c.email && c.phone ? " · " : ""}${esc(c.phone || "")}</div>
      <div class="muted">Joined ${esc(String(c.createdAt).slice(0, 10))}</div>
    </div>`).join("") : '<div class="muted" style="padding:8px 0">No customers yet.</div>';
}

$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  say("Signing in…");
  try {
    await api("/api/admin/login", { method: "POST", body: JSON.stringify({ password: $("password").value }) });
    $("password").value = "";
    say("");
    await loadCustomers();
  } catch (error) { say(error.message, false); }
});

$("setupForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  say("Creating admin…");
  try {
    await api("/api/admin/setup", { method: "POST", body: JSON.stringify({ password: $("setupPassword").value, setupToken: $("setupToken").value || null }) });
    $("setupPassword").value = "";
    say("Admin created.", true);
    await loadCustomers();
  } catch (error) { say(error.message, false); }
});

$("refresh").addEventListener("click", () => loadCustomers().catch((e) => say(e.message, false)));
$("logout").addEventListener("click", async () => {
  try { await api("/api/admin/logout", { method: "POST" }); } catch (_) {}
  show("loginView"); say("Signed out.");
});
$("search").addEventListener("input", render);

boot();
</script>
</body>
</html>
"""


CUSTOMER_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Xenith demo</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; font:16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:#0b1120; color:#e8eefc; padding:20px; }
  .card { max-width:520px; margin:0 auto 14px; background:#151d2e; border:1px solid #26314a; border-radius:14px; padding:16px; }
  h1 { font-size:1.3rem; margin:0 0 4px; } h2 { font-size:1rem; margin:0 0 10px; }
  .muted { color:#93a0bb; font-size:.85rem; }
  input, button { font:inherit; width:100%; padding:12px 14px; border-radius:10px; margin:6px 0; }
  input { border:1px solid #26314a; background:#0e1524; color:#e8eefc; }
  button { border:0; background:#4f8cff; color:#fff; font-weight:600; }
  .acct { font-family: ui-monospace, Menlo, monospace; letter-spacing:.08em; font-size:1.15rem; }
  .hidden { display:none !important; }
  .tx { padding:8px 0; border-bottom:1px solid #26314a; font-size:.9rem; display:flex; justify-content:space-between; gap:10px; }
  .tx:last-child { border-bottom:0; }
</style>
</head>
<body>
  <div class="card">
    <h1>Xenith demo</h1>
    <div class="muted">Simulated money for testing transfers. Not a real bank.</div>
    <div id="msg" class="muted" style="margin-top:8px"></div>
  </div>

  <section id="authView" class="card">
    <h2>Register or sign in</h2>
    <form id="registerForm">
      <input name="name" placeholder="Full name" required>
      <input name="email" type="email" placeholder="Email" required>
      <input name="phone" placeholder="Phone (+234…)" required>
      <input name="dateOfBirth" type="date" required>
      <input name="pin" inputmode="numeric" pattern="\\d{6}" placeholder="6-digit PIN" required>
      <button type="submit">Register</button>
    </form>
    <div class="muted" style="margin-top:14px">Already have an account? Registering again with the same email or phone just signs you in — your account number never changes.</div>
    <form id="loginForm" style="margin-top:10px">
      <input name="identifier" placeholder="Email or phone" required>
      <input name="pin" inputmode="numeric" pattern="\\d{6}" placeholder="6-digit PIN" required>
      <button type="submit">Sign in</button>
    </form>
  </section>

  <section id="accountView" class="hidden">
    <div class="card">
      <h2 id="accountName">—</h2>
      <div class="muted">Account number</div>
      <div class="acct" id="accountNumber">—</div>
      <div class="muted" style="margin-top:10px">Demo balance</div>
      <div style="font-size:1.6rem; font-weight:700" id="balance">—</div>
      <div class="muted" id="accountContact"></div>
      <button id="logout" style="margin-top:12px">Sign out</button>
    </div>
    <div class="card">
      <h2>Send demo money</h2>
      <form id="transferForm">
        <input name="accountNumber" inputmode="numeric" pattern="\\d{10}" placeholder="Recipient 10-digit account" required>
        <input name="amount" inputmode="decimal" placeholder="Amount (e.g. 5000)" required>
        <input name="note" placeholder="Note (optional)">
        <input name="pin" inputmode="numeric" pattern="\\d{6}" placeholder="Transfer PIN" required>
        <button type="submit">Transfer</button>
      </form>
      <div class="muted" style="margin-top:10px">First transfer? The transfer PIN you enter is saved as your transfer PIN.</div>
    </div>
    <div class="card">
      <h2>Activity</h2>
      <div id="transactions"></div>
    </div>
  </section>

<script>
const $ = (id) => document.getElementById(id);
const money = (cents) => (cents / 100).toLocaleString("en-NG", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c]));
function say(text, ok) { const el = $("msg"); el.textContent = text || ""; el.style.color = ok === false ? "#ff6b6b" : ok ? "#2ecc71" : ""; }

async function api(path, options = {}) {
  const res = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...options });
  let data = null;
  try { data = await res.json(); } catch (_) {}
  if (!res.ok) {
    const detail = data && data.detail;
    const message = typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map((d) => d.msg).join(", ") : "Request failed.";
    const error = new Error(message);
    error.status = res.status;
    throw error;
  }
  return data;
}

function render(profile) {
  if (!profile) { $("authView").classList.remove("hidden"); $("accountView").classList.add("hidden"); return; }
  $("authView").classList.add("hidden");
  $("accountView").classList.remove("hidden");
  $("accountName").textContent = profile.name;
  $("accountNumber").textContent = profile.accountNumber;
  $("balance").textContent = money(profile.balanceCents);
  $("accountContact").textContent = [profile.email, profile.phone].filter(Boolean).join(" · ");
  $("transactions").innerHTML = (profile.transactions || []).map((t) => `
    <div class="tx"><span>${esc(t.name)}${t.note ? " — " + esc(t.note) : ""}</span>
    <span style="color:${t.type === "transfer" ? "#ff9f6b" : "#2ecc71"}">${t.type === "transfer" ? "-" : "+"}${money(t.cents)}</span></div>`).join("")
    || '<div class="muted">No activity yet.</div>';
}

async function refresh() {
  const data = await api("/api/me");
  render(data.profile);
}

$("registerForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = new FormData(e.target);
  say("Working…");
  try {
    const data = await api("/api/auth/register", { method: "POST", body: JSON.stringify(Object.fromEntries(form)) });
    render(data.profile);
    say(data.reused ? (data.pinAccepted ? "Welcome back — this is your existing account." : "This is your existing account. (PIN didn't match, so check it before transferring.)") : "Account created.", true);
  } catch (error) { say(error.message, false); }
});

$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = new FormData(e.target);
  say("Signing in…");
  try {
    const data = await api("/api/auth/login", { method: "POST", body: JSON.stringify(Object.fromEntries(form)) });
    render(data.profile);
    say("Signed in.", true);
  } catch (error) { say(error.message, false); }
});

$("transferForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = new FormData(e.target);
  const payload = {
    accountNumber: form.get("accountNumber"),
    amountCents: Math.round(Number(form.get("amount")) * 100),
    note: form.get("note") || "",
    pin: form.get("pin"),
  };
  say("Sending…");
  try {
    const data = await api("/api/actions/transfer", { method: "POST", body: JSON.stringify(payload) });
    render(data.profile);
    say("Transfer complete (simulated). Ref " + data.receipt.reference, true);
    e.target.reset();
  } catch (error) { say(error.message, false); }
});

$("logout").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch (_) {}
  render(null); say("Signed out.");
});

refresh().catch(() => render(null));
</script>
</body>
</html>
"""


if __name__ == "__main__":
    class LocalBrowserServer(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            await super().startup(sockets=sockets)
            if self.started and is_loopback_request_host():
                webbrowser.open(f"http://127.0.0.1:{PORT}")

    def is_loopback_request_host() -> bool:
        return env_flag("XENITH_OPEN_BROWSER") or HOST in {"127.0.0.1", "localhost"}

    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        proxy_headers=True,          # trust X-Forwarded-For / X-Forwarded-Proto from a tunnel
        forwarded_allow_ips="*",     # needed for ngrok / cloudflared / a phone on your Wi-Fi
    )
