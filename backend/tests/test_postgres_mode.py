"""ASGP-55: when the suite runs against PostgreSQL, apps really use PostgreSQL."""

import os

import pytest
from app.main import create_app

POSTGRES = os.environ.get("ASGP_TEST_DATABASE_URL")


@pytest.mark.skipif(not POSTGRES, reason="set ASGP_TEST_DATABASE_URL to run on PostgreSQL")
def test_apps_use_the_postgres_test_database() -> None:
    app = create_app(database_url="sqlite+pysqlite:///:memory:", initialize_schema=True)
    assert app.state.services.database.engine.dialect.name == "postgresql"
