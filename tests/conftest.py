from collections import namedtuple

import pytest

from server import db as dbmod
from server.config import pg_config

TestDb = namedtuple("TestDb", "admin app name cfg")

SKIP_MESSAGE = (
    "Postgres container is not up: run `docker compose up -d --wait` and `uv run python -m server.seed` "
    "(see README, 'Run it'). Integration tests are skipped."
)


@pytest.fixture(scope="session")
def pg_test_database():
    """The integration tests use their OWN database (mcpdc_test) in the same container, so they never touch eval data."""
    try:
        cfg = pg_config()
    except RuntimeError as e:  # no .env
        pytest.skip(f"{e} {SKIP_MESSAGE}")
    if not dbmod.server_available(cfg):
        pytest.skip(SKIP_MESSAGE)
    dbmod.ensure_database(cfg.test_database, cfg)
    return cfg


@pytest.fixture()
def db(pg_test_database):
    """Test database reset to the seeded state before every test that asks for it."""
    cfg = pg_test_database
    dbmod.reset_database(cfg.test_database, cfg)
    return TestDb(cfg.admin_url(cfg.test_database), cfg.app_url(cfg.test_database), cfg.test_database, cfg)
