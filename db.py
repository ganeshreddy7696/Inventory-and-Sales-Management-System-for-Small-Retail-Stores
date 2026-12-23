
import os
import hashlib
import hmac
import secrets
from contextlib import contextmanager
from pathlib import Path

import streamlit as st
import mysql.connector
from mysql.connector import Error


def get_connection():
    """Connect to TiDB Cloud on Streamlit, or local MySQL during development."""

    try:
        cfg = st.secrets["mysql"]

        host = cfg["host"]
        port = int(cfg["port"])
        user = cfg["user"]
        password = cfg["password"]
        database = cfg["database"]

        # TiDB Cloud Starter uses TLS.
        # Debian/Ubuntu system CA bundle:
        ca_path = cfg.get(
            "ssl_ca",
            "/etc/ssl/certs/ca-certificates.crt"
        )

        connection_options = {
            "host": host,
            "port": port,
            "user": user,
            "password": password,
            "database": database,
            "autocommit": False,
            "connection_timeout": 20,
            "ssl_verify_cert": True,
            "ssl_verify_identity": True,
        }

        if Path(ca_path).is_file():
            connection_options["ssl_ca"] = ca_path

        return mysql.connector.connect(**connection_options)

    except KeyError:
        # Local development fallback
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
    conn = get_connection()
    cur = None
    try:
        cur = conn.cursor()
        cur.execute("START TRANSACTION")
        yield conn, cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if cur:
            cur.close()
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
    if code in (1045, 2003, 1049, 2005, 2026):
        return "Could not connect to the database. Check your cloud credentials, TLS settings and database availability."

    return f"Database operation failed: {msg}"


def hash_password(password):
    salt = secrets.token_hex(16)
    rounds = 310000
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode(),
        rounds
    ).hex()
    return f"pbkdf2_sha256${rounds}${salt}${digest}"


def verify_password(password, stored):
    try:
        algorithm, rounds, salt, expected = stored.split("$", 3)

        if algorithm != "pbkdf2_sha256":
            return False

        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode(),
            int(rounds)
        ).hex()

        return hmac.compare_digest(actual, expected)

    except (ValueError, TypeError):
        return False


def ensure_database_ready():
    """Check whether the database schema is available."""
    row = fetch_one("SELECT COUNT(*) AS n FROM users")
    return bool(row is not None)
