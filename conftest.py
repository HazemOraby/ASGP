"""Shared pytest defaults.

Legacy functional tests exercise the pipeline without credentials, so the default test mode
disables authentication. Tests in ``backend/tests/test_auth.py`` and later phases create apps
with ``auth_mode="required"`` explicitly to prove the role checks.
"""

import os

os.environ.setdefault("ASGP_AUTH_MODE", "disabled")
os.environ.setdefault("ASGP_ENVIRONMENT", "test")

from app.core.config import get_settings  # noqa: E402

get_settings.cache_clear()

# --- PostgreSQL test runs (ASGP-55) -----------------------------------------------------------
# With ASGP_TEST_DATABASE_URL set, every app the tests create uses that PostgreSQL database
# instead of its own SQLite file, and the schema is dropped and recreated before each test so
# tests stay isolated. The Alembic migration tests keep their own SQLite engines; CI runs
# `alembic upgrade head` (and a downgrade round trip) on PostgreSQL separately.
TEST_DATABASE_URL = os.environ.get("ASGP_TEST_DATABASE_URL")

if TEST_DATABASE_URL:
    import pytest
    import sqlalchemy as sa
    from app.db import session as db_session

    _opened: list[db_session.Database] = []
    _original_init = db_session.Database.__init__

    def _postgres_database(self: db_session.Database, url: str) -> None:
        _original_init(self, TEST_DATABASE_URL if url.startswith("sqlite") else url)
        _opened.append(self)

    db_session.Database.__init__ = _postgres_database  # type: ignore[method-assign]

    @pytest.fixture(autouse=True)
    def _fresh_postgres_schema():
        engine = sa.create_engine(TEST_DATABASE_URL)
        with engine.begin() as connection:
            connection.execute(sa.text("DROP SCHEMA public CASCADE"))
            connection.execute(sa.text("CREATE SCHEMA public"))
        engine.dispose()
        yield
        while _opened:
            _opened.pop().engine.dispose()
