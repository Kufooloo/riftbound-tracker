import os

import psycopg
import pytest

from rbt import db
from rbt.http import Http

TEST_DB = os.environ.get("RBT_TEST_DATABASE_URL", "postgresql://postgres@127.0.0.1:55432/rbt_test")


@pytest.fixture
def http():
    client = Http("rbt-tests/0", min_interval=0)
    yield client
    client.close()


@pytest.fixture
def conn():
    try:
        c = psycopg.connect(TEST_DB)
    except psycopg.OperationalError:
        pytest.skip("test Postgres not available (set RBT_TEST_DATABASE_URL)")
    c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    c.commit()
    db.apply_schema(c)
    yield c
    c.close()
