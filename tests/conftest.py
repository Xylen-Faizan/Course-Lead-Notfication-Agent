from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg2
import pytest
from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT

from notifier.config import Settings, load_settings

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO_ROOT / "supabase" / "migrations"


def _swap_db_name(database_url: str, db_name: str) -> str:
    parsed = urlparse(database_url)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


@pytest.fixture(scope="session")
def base_settings() -> Settings:
    return load_settings(REPO_ROOT / ".env")


@pytest.fixture(scope="session")
def test_database_url(base_settings: Settings) -> str:
    """Create a dedicated Postgres test database with all migrations applied.

    Keeps the main local Supabase database (and its seeded demo rows) untouched
    while running real Postgres integration tests, including subprocess crashes.
    """
    test_db_name = os.environ.get("TEST_DB_NAME", "course_lead_test")
    admin_url = base_settings.database_url
    admin_conn = psycopg2.connect(admin_url)
    admin_conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (test_db_name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{test_db_name}"')
            cur.execute(f'CREATE DATABASE "{test_db_name}"')
    finally:
        admin_conn.close()

    test_url = _swap_db_name(admin_url, test_db_name)
    conn = psycopg2.connect(test_url)
    try:
        with conn:
            with conn.cursor() as cur:
                for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    cur.execute(sql_file.read_text(encoding="utf-8"))
    finally:
        conn.close()

    yield test_url

    # Leave DB clean after test session.
    admin_conn = psycopg2.connect(admin_url)
    admin_conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (test_db_name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{test_db_name}"')
    finally:
        admin_conn.close()


@pytest.fixture
def clean_db(test_database_url: str):
    """Truncate all domain tables before each test for isolation."""
    conn = psycopg2.connect(test_database_url)
    conn.autocommit = False
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "TRUNCATE public.notification_attempts, public.notifications, "
                    "public.leads, public.courses, public.campaigns CASCADE"
                )
        yield conn
    finally:
        conn.close()
