"""Alembic upgrade/downgrade matches the SQLAlchemy metadata on a fresh database."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import inspect

from app.db import Base, get_engine

ROOT = Path(__file__).resolve().parents[1]


def _alembic(url: str, *args: str) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = url
    env["PYTHONPATH"] = str(ROOT)
    # Migrations must not require the rest of the application settings.
    env.pop("PUBLIC_BASE_URL", None)
    env.pop("EMERGENCY_OUTBOUND_KILL_SWITCH", None)
    env.pop("TEST_TARGET_PHONE", None)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_alembic_upgrade_and_downgrade_on_sqlite(tmp_path) -> None:
    url = f"sqlite:///{tmp_path / 'speakease.db'}"
    _alembic(url, "upgrade", "head")
    migrated = get_engine(url)
    fresh = get_engine("sqlite://")
    Base.metadata.create_all(fresh)
    migrated_info = inspect(migrated)
    fresh_info = inspect(fresh)

    assert set(Base.metadata.tables) <= set(migrated_info.get_table_names())
    for table_name in Base.metadata.tables:
        migrated_columns = {column["name"]: column["nullable"] for column in migrated_info.get_columns(table_name)}
        fresh_columns = {column["name"]: column["nullable"] for column in fresh_info.get_columns(table_name)}
        assert migrated_columns == fresh_columns
        migrated_checks = {check["name"] for check in migrated_info.get_check_constraints(table_name)}
        fresh_checks = {check["name"] for check in fresh_info.get_check_constraints(table_name)}
        assert migrated_checks == fresh_checks

    _alembic(url, "downgrade", "base")
    downgraded = set(inspect(get_engine(url)).get_table_names())
    assert "requests" not in downgraded
    assert "background_jobs" not in downgraded
    _alembic(url, "upgrade", "head")
    assert "requests" in inspect(get_engine(url)).get_table_names()
    migrated.dispose()
    fresh.dispose()
