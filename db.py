"""قاعدة البيانات (SQLite): الجداول، والاتصال، وتشفير كلمات السر."""
import hashlib
import hmac
import json
import math
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

DB_FILE = Path(__file__).parent / "sehatak.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    email         TEXT UNIQUE,
    phone         TEXT UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    lat           REAL,
    lng           REAL,
    city          TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doctors (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    name_en      TEXT NOT NULL,
    specialty    TEXT NOT NULL,
    specialty_en TEXT NOT NULL,
    fee          INTEGER NOT NULL,
    location     TEXT NOT NULL,
    location_en  TEXT NOT NULL,
    daily_times  TEXT NOT NULL,
    fixed_slots  TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS bookings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    doctor_id      TEXT NOT NULL REFERENCES doctors(id),
    date           TEXT NOT NULL,
    time           TEXT NOT NULL,
    price          INTEGER NOT NULL,
    payment_method TEXT NOT NULL DEFAULT '',
    facility_ar    TEXT NOT NULL DEFAULT '',
    facility_en    TEXT NOT NULL DEFAULT '',
    city           INTEGER NOT NULL DEFAULT 0,
    reminder       INTEGER NOT NULL DEFAULT 60,
    status         TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked', 'cancelled')),
    created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- يمنع حجز نفس الميعاد مرتين، حتى لو طلبين وصلوا في نفس اللحظة
CREATE TABLE IF NOT EXISTS admins (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash TEXT PRIMARY KEY,
    admin_id   INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_booking_per_slot
    ON bookings (doctor_id, date, time) WHERE status = 'booked';
-- طلبات الإسعاف: بتظهر للأدمن فوراً بصوت إنذار لحد ما حد يستلمها
CREATE TABLE IF NOT EXISTS emergencies (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
    name           TEXT NOT NULL,
    phone          TEXT NOT NULL,
    address        TEXT NOT NULL DEFAULT '',
    lat            REAL,
    lng            REAL,
    accuracy       REAL,
    note           TEXT NOT NULL DEFAULT '',
    public_key     TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'ack', 'resolved')),
    stage          TEXT NOT NULL DEFAULT 'pending' CHECK (stage IN ('pending', 'accepted', 'en_route', 'arrived', 'resolved')),
    amb_lat        REAL,
    amb_lng        REAL,
    amb_updated_at TEXT,
    amb_unit       TEXT NOT NULL DEFAULT '',
    driver_name    TEXT NOT NULL DEFAULT '',
    driver_phone   TEXT NOT NULL DEFAULT '',
    eta_minutes    INTEGER,
    created_at     TEXT NOT NULL,
    ack_at         TEXT,
    resolved_at    TEXT
);
CREATE INDEX IF NOT EXISTS emergencies_status ON emergencies (status, id);
"""


def to24(value: str) -> str:
    """بيقبل "10:30 AM" أو "13:00" ويرجّع دايماً "HH:MM"."""
    value = value.strip().upper()
    fmt = "%I:%M %p" if value.endswith("M") else "%H:%M"
    return datetime.strptime(value, fmt).strftime("%H:%M")


@contextmanager
def connect():
    con = sqlite3.connect(DB_FILE, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        with con:  # commit لو نجح، rollback لو فشل
            yield con
    finally:
        con.close()


def insert_doctor(con, d: dict):
    try:
        times = sorted({to24(t) for t in d["daily_times"]})
    except ValueError:
        times = d["daily_times"]
    con.execute(
        """INSERT INTO doctors (id, name, name_en, specialty, specialty_en, fee, location,
           location_en, daily_times, fixed_slots) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (d["id"], d["name"], d["name_en"], d["specialty"], d["specialty_en"], d["consultation_fee"],
         d["location"], d["location_en"], json.dumps(times),
         json.dumps(d.get("available_slots", []), ensure_ascii=False)),
    )


def init_db(data: dict, admin_user: str, admin_password: str):
    """ينشئ الجداول. بيانات clinic_data.json بتتنقل للداتا بيز مرة واحدة بس،
    وبعدها التعديل بيكون من صفحة الأدمن."""
    with connect() as con:
        con.executescript(SCHEMA)
        columns = [r["name"] for r in con.execute("PRAGMA table_info(doctors)")]
        if "active" not in columns:  # ترقية قاعدة بيانات قديمة من غير مسح
            con.execute("ALTER TABLE doctors ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        user_columns = [r["name"] for r in con.execute("PRAGMA table_info(users)")]
        for column, kind in (("lat", "REAL"), ("lng", "REAL"), ("city", "TEXT")):  # موقع المريض وقت التسجيل
            if column not in user_columns:
                con.execute(f"ALTER TABLE users ADD COLUMN {column} {kind}")
        em_columns = [r["name"] for r in con.execute("PRAGMA table_info(emergencies)")]
        for column, ddl in (
            ("stage", "TEXT NOT NULL DEFAULT 'pending'"),
            ("amb_lat", "REAL"),
            ("amb_lng", "REAL"),
            ("amb_updated_at", "TEXT"),
            ("amb_unit", "TEXT NOT NULL DEFAULT ''"),
            ("driver_name", "TEXT NOT NULL DEFAULT ''"),
            ("driver_phone", "TEXT NOT NULL DEFAULT ''"),
            ("eta_minutes", "INTEGER"),
        ):
            if column not in em_columns:
                con.execute(f"ALTER TABLE emergencies ADD COLUMN {column} {ddl}")
        # مزامنة الحالات القديمة اللي ماعندهاش stage مظبوط
        con.execute("UPDATE emergencies SET stage = 'accepted' WHERE status = 'ack' AND stage = 'pending'")
        con.execute("UPDATE emergencies SET stage = 'resolved' WHERE status = 'resolved' AND stage != 'resolved'")
        if not con.execute("SELECT 1 FROM doctors LIMIT 1").fetchone():
            for d in data["doctors"]:
                insert_doctor(con, d)
        # دكاترة المحافظات الجديدة بيتضافوا مرة واحدة للداتا بيز القديمة (من غير ما يتأثر الموجود)
        if not con.execute("SELECT 1 FROM settings WHERE key='doctors_v2'").fetchone():
            have = {r["id"] for r in con.execute("SELECT id FROM doctors")}
            for d in data["doctors"]:
                if d["id"] not in have:
                    insert_doctor(con, d)
            con.execute("INSERT INTO settings VALUES ('doctors_v2', 'done')")
        # توزيع الدكاترة على المدن: بيتطبق مرة واحدة على الداتا بيز القديمة
        if not con.execute("SELECT 1 FROM settings WHERE key='cities_v1'").fetchone():
            for d in data["doctors"]:
                con.execute("UPDATE doctors SET location = ?, location_en = ? WHERE id = ?",
                            (d["location"], d["location_en"], d["id"]))
            con.execute("INSERT INTO settings VALUES ('cities_v1', 'done')")
        # توحيد صيغة مواعيد الدكاترة (كانت مخلوطة 12 و24 ساعة، ومكررة/مش مرتبة): مرة واحدة بس
        if not con.execute("SELECT 1 FROM settings WHERE key='times_v1'").fetchone():
            for r in con.execute("SELECT id, daily_times FROM doctors").fetchall():
                try:
                    times = sorted({to24(t) for t in json.loads(r["daily_times"])})
                except (ValueError, TypeError):
                    continue
                con.execute("UPDATE doctors SET daily_times = ? WHERE id = ?", (json.dumps(times), r["id"]))
            con.execute("INSERT INTO settings VALUES ('times_v1', 'done')")
        con.execute("INSERT OR IGNORE INTO settings VALUES ('clinic_info', ?)",
                    (json.dumps({**data["clinic_info"], "cancel_hours": 4}, ensure_ascii=False),))
        if not con.execute("SELECT 1 FROM admins LIMIT 1").fetchone():
            con.execute("INSERT INTO admins (username, password_hash) VALUES (?,?)",
                        (admin_user, hash_password(admin_password)))


def clinic_info() -> dict:
    with connect() as con:
        return json.loads(con.execute("SELECT value FROM settings WHERE key='clinic_info'").fetchone()[0])


def save_clinic_info(info: dict):
    with connect() as con:
        con.execute("UPDATE settings SET value = ? WHERE key='clinic_info'",
                    (json.dumps(info, ensure_ascii=False),))


def all_doctors(include_hidden: bool = False) -> list:
    where = "" if include_hidden else "WHERE active = 1"
    with connect() as con:
        rows = con.execute(f"SELECT * FROM doctors {where} ORDER BY rowid").fetchall()
    return [
        {**dict(r), "consultation_fee": r["fee"], "daily_times": json.loads(r["daily_times"]),
         "available_slots": json.loads(r["fixed_slots"])}
        for r in rows
    ]


def taken_slots() -> set:
    with connect() as con:
        rows = con.execute("SELECT doctor_id, date, time FROM bookings WHERE status='booked'").fetchall()
    return {tuple(r) for r in rows}


def hash_password(password: str, salt: str = "") -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000).hex()
    return f"{salt}${digest}"


def check_password(password: str, stored: str) -> bool:
    return hmac.compare_digest(hash_password(password, stored.split("$")[0]), stored)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """حساب المسافة التقريبية بالكيلومتر بين نقطتين GPS."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def estimate_eta_minutes(distance_km: float, speed_kmh: float = 40.0) -> int:
    """تقدير وقت الوصول بالدقائق بناءً على المسافة وسرعة إسعاف متوسطة داخل المدينة."""
    if distance_km <= 0.08:
        return 1
    return max(1, math.ceil((distance_km / speed_kmh) * 60))
