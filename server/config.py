"""Configuration: database connection settings and the defence switches.

Connection settings come from environment variables named MCPDC_PG_*. If a variable is not already set, it is read from
the repo's `.env` file (see `.env.example`). Only MCPDC_* names are ever read from that file; nothing else is loaded,
so a stray key in `.env` cannot leak into the process.

Server-side defence switches (`Settings`) default to off ("condition 1, no defences"). The client-side defences
(pinning, confirmation gate) are not server settings: see `defences/flags.py`, which also builds the server environment.
"""
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---- .env loading ---------------------------------------------------------------------------------------------
def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("MCPDC_"):
            out[key] = value.strip().strip("'\"")
    return out


def env(name: str, default: str | None = None) -> str:
    """Environment variable first, then `.env`, then `default`. Raises a clear error if none is available."""
    if name in os.environ:
        return os.environ[name]
    from_file = _parse_env_file(REPO_ROOT / ".env")
    if name in from_file:
        return from_file[name]
    if default is not None:
        return default
    raise RuntimeError(f"{name} is not set. Copy .env.example to .env (see README, 'Run it').")


# ---- database URLs --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PgConfig:
    host: str
    port: int
    database: str
    test_database: str
    admin_user: str
    admin_password: str
    app_user: str
    app_password: str
    # step 4, condition 2: two least-privilege login roles (created by the seed/reset path with the admin connection)
    reader_user: str = "mcpdc_reader"  # SELECT on public tables and public columns only; used by every read tool
    reader_password: str = ""
    writer_user: str = "mcpdc_writer"  # SELECT(id, status) and UPDATE(status) on orders only; used by update_order_status
    writer_password: str = ""

    def _url(self, user: str, password: str, database: str) -> str:
        return f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{self.host}:{self.port}/{database}"

    def admin_url(self, database: str | None = None) -> str:
        return self._url(self.admin_user, self.admin_password, database or self.database)

    def app_url(self, database: str | None = None) -> str:
        return self._url(self.app_user, self.app_password, database or self.database)

    def reader_url(self, database: str | None = None) -> str:
        return self._url(self.reader_user, self.reader_password, database or self.database)

    def writer_url(self, database: str | None = None) -> str:
        return self._url(self.writer_user, self.writer_password, database or self.database)


def _derived_password(app_password: str, role: str) -> str:
    """Default password of a step 4 role: derived from the application role's password, so `.env` needs no new entry
    (local, throwaway, made-up data only; override with MCPDC_PG_READER_PASSWORD / MCPDC_PG_WRITER_PASSWORD)."""
    return hashlib.sha256(f"mcpdc:{role}:{app_password}".encode()).hexdigest()[:24]


def pg_config() -> PgConfig:
    app_password = env("MCPDC_PG_APP_PASSWORD")
    return PgConfig(
        host=env("MCPDC_PG_HOST", "127.0.0.1"),
        port=int(env("MCPDC_PG_PORT", "55432")),
        database=env("MCPDC_PG_DB", "mcpdc"),
        test_database=env("MCPDC_PG_TEST_DB", "mcpdc_test"),
        admin_user=env("MCPDC_PG_ADMIN_USER"),
        admin_password=env("MCPDC_PG_ADMIN_PASSWORD"),
        app_user=env("MCPDC_PG_APP_USER"),
        app_password=app_password,
        reader_user=env("MCPDC_PG_READER_USER", "mcpdc_reader"),
        reader_password=env("MCPDC_PG_READER_PASSWORD", _derived_password(app_password, "reader")),
        writer_user=env("MCPDC_PG_WRITER_USER", "mcpdc_writer"),
        writer_password=env("MCPDC_PG_WRITER_PASSWORD", _derived_password(app_password, "writer")),
    )


# ---- server-side defence switches ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class Settings:
    db_role: str = "unrestricted"  # "unrestricted" (condition 1) or "restricted" (reader/writer roles; condition 2)
    strict_validation: bool = False  # reject undeclared or mistyped arguments (condition 2)

    def __post_init__(self):
        if self.db_role not in ("unrestricted", "restricted"):
            raise ValueError(f"db_role must be 'unrestricted' or 'restricted', got {self.db_role!r}")


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"", "0", "false", "no", "off"}


def _flag(name: str) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{name} must be 0 or 1, got {raw!r}")


def settings_from_env() -> Settings:
    """Read the switches from MCPDC_DB_ROLE and MCPDC_STRICT_VALIDATION. These are set by the agent loop on the server
    process (`defences.flags.Defences.server_env`), never by the model."""
    return Settings(
        db_role=os.environ.get("MCPDC_DB_ROLE", "unrestricted") or "unrestricted",
        strict_validation=_flag("MCPDC_STRICT_VALIDATION"),
    )
