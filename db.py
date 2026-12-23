import os
import hashlib
import hmac
import secrets
from contextlib import contextmanager

import mysql.connector
from mysql.connector import Error


def get_connection():
    """Open a fresh connection using environment variables."""
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "ganesh_db"),
        autocommit=False,
    )


@contextmanager
def transaction():
    """Explicit atomic transaction with rollback on every failure."""
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("START TRANSACTION")
        yield conn, cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass
        conn.close()


def fetch_all(sql, params=()):
    conn = get_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        cur.close()
        conn.close()


def fetch_one(sql, params=()):
    rows = fetch_all(sql, params)
    return rows[0] if rows else None


def execute(sql, params=()):
    with transaction() as (_, cur):
        cur.execute(sql, params)
        return cur.lastrowid


def friendly_db_error(exc):
    code = getattr(exc, "errno", None)
    msg = getattr(exc, "msg", str(exc))
    if code == 1062:
        return "That value already exists. Please use a different email or username."
    if code == 1451:
        return "This record is linked to existing data and cannot be deleted."
    if code == 1452:
        return "The selected related record does not exist. Refresh and try again."
    if code == 3819:
        return "A validation rule was not satisfied. Check positive price and quantity values."
    if code == 1644 or "Insufficient stock" in msg:
        return "Not enough stock is available for one or more selected products."
    if code in (1045, 2003, 1049):
        return "Could not connect to MySQL. Check that MySQL is running and your .env settings are correct."
    return f"Database operation failed: {msg}"


def hash_password(password):
    salt = secrets.token_hex(16)
    rounds = 310000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode(), rounds).hex()
    return f"pbkdf2_sha256${rounds}${salt}${digest}"


def verify_password(password, stored):
    try:
        algorithm, rounds, salt, expected = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode(), int(rounds)
        ).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def ensure_database_ready():
    """Fail early with a clear message if the schema has not been imported."""
    row = fetch_one("SELECT COUNT(*) AS n FROM Users")
    return bool(row is not None)
