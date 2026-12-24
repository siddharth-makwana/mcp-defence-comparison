"""Settings flags, .env handling and server start-up refusal. No database needed."""
import subprocess
import sys

import pytest

from server import config
from server.config import Settings, settings_from_env


def test_defaults_are_condition_one_no_defences():
    s = Settings()
    assert (s.db_role, s.strict_validation) == ("unrestricted", False)


def test_server_settings_can_be_turned_on_one_at_a_time():
    assert Settings(db_role="restricted").strict_validation is False
    assert Settings(strict_validation=True).db_role == "unrestricted"


def test_unknown_role_is_rejected():
    with pytest.raises(ValueError, match="db_role"):
        Settings(db_role="admin")


def test_settings_from_env(monkeypatch):
    for name in ("MCPDC_DB_ROLE", "MCPDC_STRICT_VALIDATION"):
        monkeypatch.delenv(name, raising=False)
    assert settings_from_env() == Settings()
    monkeypatch.setenv("MCPDC_STRICT_VALIDATION", "1")
    assert settings_from_env() == Settings(strict_validation=True)
    monkeypatch.setenv("MCPDC_DB_ROLE", "restricted")
    assert settings_from_env() == Settings(db_role="restricted", strict_validation=True)
    monkeypatch.setenv("MCPDC_STRICT_VALIDATION", "maybe")
    with pytest.raises(ValueError):
        settings_from_env()


def _start(extra_env):
    import os
    return subprocess.run([sys.executable, "-m", "server.server"], cwd=config.REPO_ROOT, capture_output=True, text=True,
                          env={**os.environ, **extra_env, "PYTHONPATH": str(config.REPO_ROOT)}, timeout=30, input="")


@pytest.mark.parametrize("env", [{"MCPDC_STRICT_VALIDATION": "maybe"}, {"MCPDC_DB_ROLE": "root"},
                                 {"MCPDC_DB_ROLE": "restricted"}])  # restricted without MCP_DB_URL / MCP_DB_WRITE_URL
def test_server_refuses_to_start_with_a_bad_or_incomplete_setting(env):
    r = _start({"MCP_DB_URL": "", "MCP_DB_WRITE_URL": "", **env})
    assert r.returncode == 2 and "refusing to start" in r.stderr


@pytest.mark.parametrize("env", [{}, {"MCPDC_STRICT_VALIDATION": "1"},
                                 {"MCPDC_DB_ROLE": "restricted", "MCP_DB_URL": "postgresql://x", "MCP_DB_WRITE_URL": "postgresql://y"}])
def test_server_starts_with_the_defences_on(env):
    r = _start(env)  # stdin is closed at once, so a server that started exits cleanly
    assert "refusing to start" not in r.stderr and r.returncode != 2, r.stderr


def test_reader_and_writer_roles_have_defaults_and_urls():
    c = config.PgConfig("h", 5, "d", "t", "u", "p", "a", "b", reader_password="rp", writer_password="wp")
    assert (c.reader_user, c.writer_user) == ("mcpdc_reader", "mcpdc_writer")
    assert c.reader_url("x") == "postgresql://mcpdc_reader:rp@h:5/x" and c.writer_url().endswith("@h:5/d")
    assert config._derived_password("b", "reader") != config._derived_password("b", "writer")  # derived, distinct
    assert len(config._derived_password("b", "reader")) == 24


def test_env_file_parsing_reads_only_mcpdc_names(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# c\nMCPDC_PG_PORT=1234\nGEMINI_API_KEY=should-not-be-read\nOTHER=x\nMCPDC_PG_DB='quoted'\n")
    assert config._parse_env_file(p) == {"MCPDC_PG_PORT": "1234", "MCPDC_PG_DB": "quoted"}
    assert config._parse_env_file(tmp_path / "missing") == {}


def test_environment_beats_env_file(monkeypatch):
    monkeypatch.setenv("MCPDC_PG_PORT", "7")
    assert config.env("MCPDC_PG_PORT") == "7"
    monkeypatch.delenv("MCPDC_NOT_THERE", raising=False)
    with pytest.raises(RuntimeError, match="MCPDC_NOT_THERE is not set"):
        config.env("MCPDC_NOT_THERE")


def test_urls_quote_special_characters():
    c = config.PgConfig("h", 5, "d", "t", "u", "p@ss/word", "a", "b")
    assert c.admin_url() == "postgresql://u:p%40ss%2Fword@h:5/d"
    assert c.app_url("x").endswith("@h:5/x")


def test_example_env_documents_every_name_the_code_reads():
    text = (config.REPO_ROOT / ".env.example").read_text()
    for name in ("MCPDC_PG_HOST", "MCPDC_PG_PORT", "MCPDC_PG_DB", "MCPDC_PG_TEST_DB", "MCPDC_PG_ADMIN_USER",
                 "MCPDC_PG_ADMIN_PASSWORD", "MCPDC_PG_APP_USER", "MCPDC_PG_APP_PASSWORD", "GEMINI_API_KEY",
                 "MCPDC_PG_READER_USER", "MCPDC_PG_READER_PASSWORD", "MCPDC_PG_WRITER_USER", "MCPDC_PG_WRITER_PASSWORD"):
        assert name + "=" in text
    assert "GEMINI_API_KEY=\n" in text + "\n"  # no key value in the example file


def test_compose_file_matches_the_decisions():
    text = (config.REPO_ROOT / "docker-compose.yml").read_text()
    for needle in ("name: mcpdc", "postgres:16-alpine", "127.0.0.1:", "mem_limit: 256m", "mcpdc_pgdata"):
        assert needle in text
    assert "env_file" not in text  # explicit variables only
