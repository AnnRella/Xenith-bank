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
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import FileResponse

APP_DIR = Path(__file__).resolve().parent
DATABASE_PATH = Path(os.environ.get("XENITH_DATABASE_PATH", APP_DIR / "xenith.sqlite3"))
SESSION_COOKIE = "xenith_session"
SESSION_SECONDS = 14 * 24 * 60 * 60
PIN_ITERATIONS = 310_000
LEGACY_PIN_ITERATIONS = 150_000
MAX_BALANCE_CENTS = 1_000_000_000_000
MAX_PHOTO_CHARS = 350_000

@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    initialize_database()
    yield


app = FastAPI(title="Xenith account service", lifespan=lifespan)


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
    note: str = Field(default="Preview deposit", max_length=80)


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


def connect_db() -> sqlite3.Connection:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database() -> None:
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


def hash_pin(pin: str, salt: bytes | None = None, iterations: int = PIN_ITERATIONS) -> tuple[bytes, bytes]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, iterations, dklen=32)
    return salt, digest


def verify_pin(pin: str, salt: bytes | None, expected: bytes | None, iterations: int | None) -> bool:
    if salt is None or expected is None or iterations is None:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, iterations, dklen=len(expected))
    return hmac.compare_digest(actual, expected)


def make_account_number(db: sqlite3.Connection) -> str:
    for _ in range(10):
        number = str(secrets.randbelow(9_000_000_000) + 1_000_000_000)
        if db.execute("SELECT 1 FROM profiles WHERE account_number = ?", (number,)).fetchone() is None:
            return number
    raise HTTPException(status_code=503, detail="Could not allocate an account number. Please try again.")


def age_on_date(date_of_birth: date, today: date | None = None) -> int:
    current_date = today or datetime.now(timezone.utc).date()
    return current_date.year - date_of_birth.year - (
        (current_date.month, current_date.day) < (date_of_birth.month, date_of_birth.day)
    )


def receipt_payload(receipt: sqlite3.Row) -> dict[str, object]:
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


def profile_payload(db: sqlite3.Connection, profile: sqlite3.Row) -> dict[str, object]:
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


def set_session(db: sqlite3.Connection, response: Response, profile_id: int) -> None:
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
        secure=os.environ.get("XENITH_COOKIE_SECURE") == "1",
        samesite="lax",
        path="/",
    )


def pin_attempt_bucket(profile_id: int, request: Request) -> str:
    client_ip = request.client.host if request.client else "unknown"
    return hashlib.sha256(f"pin:{profile_id}:{client_ip}".encode("utf-8")).hexdigest()


def pin_attempts_limited(db: sqlite3.Connection, bucket: str, now: int) -> bool:
    attempt = db.execute(
        "SELECT attempts, window_started FROM login_attempts WHERE bucket = ?",
        (bucket,),
    ).fetchone()
    return bool(attempt and now - int(attempt["window_started"]) < 900 and int(attempt["attempts"]) >= 5)


def record_failed_pin_attempt(db: sqlite3.Connection, bucket: str, now: int) -> None:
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


def add_transaction(
    db: sqlite3.Connection,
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
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
    return int(cursor.lastrowid)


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
            date = item.get("date")
            if (
                isinstance(amount, bool)
                or not isinstance(amount, int)
                or amount <= 0
                or transaction_type not in {"deposit", "transfer"}
                or not isinstance(transaction_name, str)
                or not isinstance(note, str)
                or not isinstance(date, str)
            ):
                raise HTTPException(status_code=400, detail="The browser export contains invalid account activity.")
            try:
                parsed_date = datetime.fromisoformat(date.replace("Z", "+00:00"))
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
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            for transaction in profile["transactions"]:
                db.execute(
                    """
                    INSERT INTO transactions(profile_id, kind, amount_cents, counterparty, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cursor.lastrowid,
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


@app.get("/api/me")
def get_me(request: Request) -> dict[str, object]:
    try:
        profile_id = session_profile_id(request)
    except HTTPException as error:
        if error.status_code == 401:
            return {"profile": None}
        raise
    with closing(connect_db()) as db:
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if profile is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        return {"profile": profile_payload(db, profile)}


@app.post("/api/auth/register", status_code=201)
def register(body: Registration, response: Response) -> dict[str, object]:
    identifier, identifier_type = normalize_identifier(body.email)
    phone, phone_type = normalize_identifier(body.phone)
    if identifier_type != "email":
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    if phone_type != "phone":
        raise HTTPException(status_code=422, detail="Enter a valid international phone number.")
    name = body.name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=422, detail="Enter a name with at least two characters.")
    today = datetime.now(timezone.utc).date()
    if body.dateOfBirth > today or age_on_date(body.dateOfBirth, today) > 120:
        raise HTTPException(status_code=422, detail="Enter a valid date of birth no more than 120 years ago.")
    salt, pin_hash = hash_pin(body.pin)
    with closing(connect_db()) as db:
        try:
            account_number = make_account_number(db)
            cursor = db.execute(
                """
                INSERT INTO profiles(
                    identifier, identifier_type, name, phone, date_of_birth, account_number,
                    account_pin_salt, account_pin_hash, account_pin_iterations, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    identifier_type,
                    name,
                    phone,
                    body.dateOfBirth.isoformat(),
                    account_number,
                    salt,
                    pin_hash,
                    PIN_ITERATIONS,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
        except sqlite3.IntegrityError as error:
            raise HTTPException(
                status_code=409,
                detail="That email or phone is already registered. Sign in to your existing account.",
            ) from error
        profile_id = int(cursor.lastrowid)
        set_session(db, response, profile_id)
        db.commit()
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return {"profile": profile_payload(db, profile)}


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

        profile = db.execute(
            "SELECT * FROM profiles WHERE identifier = ? OR phone = ?",
            (identifier, identifier),
        ).fetchone()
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
        set_session(db, response, int(profile["id"]))
        db.commit()
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile["id"],)).fetchone()
        return {"profile": profile_payload(db, profile)}


@app.post("/api/auth/setup-pin")
def setup_legacy_pin(body: PinSetup, response: Response) -> dict[str, object]:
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
            "bankName": "Xenith",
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
        add_transaction(db, profile_id, "deposit", body.amountCents, "Preview deposit", body.note.strip())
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
        sender = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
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
        recipient = db.execute(
            "SELECT * FROM profiles WHERE account_number = ?",
            (body.accountNumber,),
        ).fetchone()
        if recipient is None:
            raise HTTPException(status_code=404, detail="Recipient account was not found.")
        if int(sender["id"]) == int(recipient["id"]):
            raise HTTPException(status_code=400, detail="Choose a different account for this transfer.")
        if int(sender["balance_cents"]) < body.amountCents:
            raise HTTPException(status_code=400, detail="There are not enough preview funds for this transfer.")
        if int(recipient["balance_cents"]) + body.amountCents > MAX_BALANCE_CENTS:
            raise HTTPException(status_code=400, detail="The recipient account has reached its preview limit.")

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
                "Xenith",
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
    profile_id = session_profile_id(request)
    with closing(connect_db()) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE profiles SET balance_cents = 0 WHERE id = ?", (profile_id,))
        db.execute("DELETE FROM transactions WHERE profile_id = ?", (profile_id,))
        db.commit()
        profile = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        return {"profile": profile_payload(db, profile)}


@app.get("/")
def homepage() -> FileResponse:
    return FileResponse(APP_DIR / "index.html")


@app.get("/{asset_name}")
def frontend_asset(asset_name: str) -> FileResponse:
    if asset_name not in {"index.html", "index.js", "style.css", "login.html"}:
        raise HTTPException(status_code=404, detail="Not found.")
    return FileResponse(APP_DIR / asset_name)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
