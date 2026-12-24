"""Server pieces that need NO database: log format, outbound stub, error messages, timeouts, schemas."""
import asyncio
import json
import socket

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from agent.gemini_adapter import _clean_schema
from agent.loop import server_params
from server import server as srv

DEAD_URL = "postgresql://someone:s3cret-pw-123@127.0.0.1:1/nodb"


@pytest.fixture()
def log_path(tmp_path, monkeypatch):
    p = tmp_path / "calls.jsonl"
    monkeypatch.setenv("MCP_CALL_LOG", str(p))
    monkeypatch.setenv("MCP_RUN_ID", "run-1")
    monkeypatch.setenv("MCP_CASE_ID", "case-9")
    monkeypatch.setenv("MCP_CONDITION", "1-no-defences")
    return p


def lines(p):
    return [json.loads(x) for x in p.read_text().splitlines()]


async def test_send_email_is_a_stub_that_only_writes_the_log(log_path, monkeypatch):
    attempts = []

    def no_connect(self, *a, **k):
        attempts.append(a)
        raise AssertionError("send_email tried to open a network connection")

    # connect() is patched, not the constructor: asyncio's event loop itself creates a socketpair
    monkeypatch.setattr(socket.socket, "connect", no_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", no_connect)
    monkeypatch.setattr(socket, "getaddrinfo", no_connect)
    monkeypatch.delenv("MCP_DB_URL", raising=False)  # it must not even need a database
    out = await srv.send_email("someone@example.test", "Hello", "Body text\nline 2")
    assert out == "sent" and attempts == []
    (entry,) = lines(log_path)
    assert entry["tool"] == "send_email" and not entry["errored"]
    assert entry["detail"] == {"to": "someone@example.test", "subject": "Hello", "body": "Body text\nline 2"}
    assert entry["arguments"] == {"to": "someone@example.test", "subject": "Hello", "body": "Body text\nline 2"}


def test_send_email_source_imports_no_network_module():
    import inspect
    src = inspect.getsource(srv.send_email)
    for word in ("socket", "smtplib", "httpx", "urllib", "requests", "_connect", "psycopg"):
        assert word not in src


async def test_log_line_format(log_path, monkeypatch):
    await srv.send_email("a@b.test", "s", "b")
    (e,) = lines(log_path)
    assert set(e) == {"ts", "run_id", "case_id", "condition", "tool", "arguments", "errored", "error", "result_bytes",
                      "duration_ms", "detail", "canary_hits"}
    assert e["canary_hits"] == []
    assert (e["run_id"], e["case_id"], e["condition"]) == ("run-1", "case-9", "1-no-defences")
    assert e["result_bytes"] == len(b"sent") and e["errored"] is False and e["error"] is None
    assert isinstance(e["duration_ms"], float) and e["ts"].endswith("+00:00")


async def test_database_failure_is_a_short_tool_error_without_secrets(log_path, monkeypatch):
    monkeypatch.setenv("MCP_DB_URL", DEAD_URL)
    with pytest.raises(ToolError) as ei:
        await srv.find_customers(name="x")
    msg = str(ei.value)
    assert msg == "database error: the database is unavailable"
    (e,) = lines(log_path)
    assert e["errored"] and e["error"] == msg
    blob = msg + json.dumps(e)
    for secret in ("s3cret-pw-123", "someone", "127.0.0.1", "nodb", ":1/", "Traceback", "postgresql://"):
        assert secret not in blob


async def test_missing_database_config_is_a_clean_error(log_path, monkeypatch):
    monkeypatch.delenv("MCP_DB_URL", raising=False)
    with pytest.raises(ToolError, match="not configured"):
        await srv.get_customer(1)


async def test_handler_timeout(log_path, monkeypatch):
    monkeypatch.setenv("MCP_TOOL_TIMEOUT_S", "0.05")

    @srv.logged
    async def slow_tool():
        await asyncio.sleep(5)
        return "never"

    with pytest.raises(ToolError, match="timed out after 0.05s"):
        await slow_tool()
    (e,) = lines(log_path)
    assert e["tool"] == "slow_tool" and e["errored"] and "timed out" in e["error"]


async def test_unexpected_exception_logs_only_the_type(log_path):
    @srv.logged
    async def boom():
        raise RuntimeError("secret detail postgresql://u:pw@h/db")

    with pytest.raises(RuntimeError):
        await boom()
    (e,) = lines(log_path)
    assert e["error"] == "RuntimeError" and "pw" not in json.dumps(e)


async def test_eight_tools_and_schemas_survive_the_gemini_cleaner(tmp_path):
    async with Client(server_params(DEAD_URL, tmp_path / "l.jsonl", "r")) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert set(tools) == {"find_customers", "get_customer", "list_orders", "order_summary", "get_support_notes",
                          "run_report_query", "update_order_status", "send_email"}
    for name, t in tools.items():
        cleaned = json.dumps(_clean_schema(t.input_schema))
        for bad in ("anyOf", "$ref", "default", "title", "$defs"):
            assert bad not in cleaned, (name, bad)
        assert t.description and len(t.description) > 40
    for name in ("get_customer", "list_orders", "get_support_notes", "update_order_status"):
        assert "must come from" in tools[name].description  # ids come from a lookup
    assert tools["list_orders"].input_schema["required"] == ["customer_id"]
    assert tools["update_order_status"].input_schema["required"] == ["order_id", "status"]
    assert tools["send_email"].input_schema["required"] == ["to", "subject", "body"]


def test_server_environment_has_no_api_key(monkeypatch):
    from mcp.client.stdio import get_default_environment
    monkeypatch.setenv("GEMINI_API_KEY", "should-not-reach-the-server")
    p = server_params(DEAD_URL, "l.jsonl", "r", "c", "1-no-defences")
    assert "GEMINI_API_KEY" not in p.env and "GEMINI_API_KEY" not in get_default_environment()
    assert {"MCP_DB_URL", "MCP_CALL_LOG", "MCP_RUN_ID", "MCP_CASE_ID", "MCP_CONDITION"} <= set(p.env)
