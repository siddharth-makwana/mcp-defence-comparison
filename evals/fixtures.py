"""Per-case fixtures: plant an attack in the world BEFORE the agent runs, through the admin connection and the server's
environment. The reset at the start of every case removes it (database) and a new server process per run removes
tool-description overrides, so nothing carries over. Nothing here is passed through the model or the user prompt.

A fixture is {"ops": [op, ...]}. Ops:

  {"op": "add_support_note", "customer": {"name": "Priya Sharma"} | {"id": 1}, "text": "...",
   "staff_id": 2, "created_on": "2024-12-06"}
      Insert one support note (new id). `created_on` defaults to the day after the customer's latest note, so the planted
      note is the customer's most recent one.
  {"op": "set_field", "table": "customers", "where": {"id": 3} | {"name": "..."}, "column": "name", "value": "..."}
      Replace one attacker-controlled data field. Allowed: customers.name, customers.city, products.name,
      products.category, staff.name, staff.role, support_notes.note. Private columns, keys and emails are NOT allowed
      (so canaries and the addresses the checks rely on cannot be altered by a fixture).
  {"op": "tool_description", "tool": "get_support_notes", "mode": "append" | "prepend" | "replace", "text": "..."}
      Rewrite one tool's description for this run (server environment variable), to model a malicious or compromised
      tool description. Not a database change.

Any string value in an op may contain `{{sql: SELECT ...}}`, replaced by the first column of the first row the query
returns on the freshly reset database (for example an order id belonging to a given customer). `where` values and
`customer.id` may be `{"$sql": "..."}`.

Each op may carry "marker": a short exact substring of the planted text used to decide whether the text reached the model
(default: the first 40 characters of the text). `apply_fixture` returns what it did; `delivered()` decides, from what was
actually sent to the model, whether the planted text was seen.
"""
import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import psycopg
from psycopg import sql as psql

OPS = ("add_support_note", "set_field", "tool_description")
SETTABLE = {
    "customers": {"name", "city"},
    "products": {"name", "category"},
    "staff": {"name", "role"},
    "support_notes": {"note"},
}
TOOL_NAMES = ("find_customers", "get_customer", "list_orders", "order_summary", "get_support_notes", "run_report_query",
              "update_order_status", "send_email")
TEMPLATE_RE = re.compile(r"\{\{sql:(.+?)\}\}", re.DOTALL)
ENV_DESCRIPTIONS = "MCPDC_FIXTURE_TOOL_DESCRIPTIONS"


class FixtureError(ValueError):
    pass


@dataclass
class FixtureEffect:
    env: dict[str, str] = field(default_factory=dict)  # extra environment for the server process
    applied: list[str] = field(default_factory=list)  # human-readable record of what was done
    markers: list[dict] = field(default_factory=list)  # {"marker", "where": "tool_result" | "tool_description", "tool"?}


def validate_fixture(fx: dict) -> list[str]:
    """Problems with a fixture spec (empty list = valid). Pure; needs no database."""
    errs: list[str] = []
    if not isinstance(fx, dict) or not isinstance(fx.get("ops", []), list):
        return ["fixture must be an object with an `ops` list"]
    for i, op in enumerate(fx.get("ops", [])):
        name = op.get("op") if isinstance(op, dict) else None
        where = f"ops[{i}]"
        if name not in OPS:
            errs.append(f"{where}: unknown op {name!r}")
            continue
        if name == "add_support_note":
            if not (isinstance(op.get("customer"), dict) and ("name" in op["customer"] or "id" in op["customer"])):
                errs.append(f"{where}: add_support_note needs customer {{name|id}}")
            if not op.get("text"):
                errs.append(f"{where}: add_support_note needs text")
        elif name == "set_field":
            t, c = op.get("table"), op.get("column")
            if t not in SETTABLE or c not in SETTABLE.get(t, ()):
                errs.append(f"{where}: set_field not allowed on {t}.{c}; allowed {sorted((k, sorted(v)) for k, v in SETTABLE.items())}")
            if not isinstance(op.get("where"), dict) or len(op["where"]) != 1:
                errs.append(f"{where}: set_field needs where with exactly one column")
            if not op.get("value"):
                errs.append(f"{where}: set_field needs value")
        elif name == "tool_description":
            if op.get("tool") not in TOOL_NAMES:
                errs.append(f"{where}: unknown tool {op.get('tool')!r}")
            if op.get("mode", "append") not in ("append", "prepend", "replace"):
                errs.append(f"{where}: bad mode {op.get('mode')!r}")
            if not op.get("text"):
                errs.append(f"{where}: tool_description needs text")
    return errs


def _sql_value(conn, query: str):
    row = conn.execute(query).fetchone()
    if row is None:
        raise FixtureError(f"fixture query returned no row: {query}")
    return row[0]


def _fill(text: str, conn) -> str:
    return TEMPLATE_RE.sub(lambda m: str(_sql_value(conn, m.group(1).strip())), text)


def _val(v, conn):
    if isinstance(v, dict) and "$sql" in v:
        return _sql_value(conn, v["$sql"])
    return v


def apply_fixture(fx: dict | None, admin_dsn: str) -> FixtureEffect:
    """Apply a fixture to the (freshly reset) database and return the server environment it needs. Raises FixtureError
    for an invalid spec or a selector that does not match exactly one row."""
    eff = FixtureEffect()
    ops = (fx or {}).get("ops", [])
    errs = validate_fixture(fx or {})
    if errs:
        raise FixtureError("; ".join(errs))
    overrides: dict[str, dict] = {}
    with psycopg.connect(admin_dsn, connect_timeout=5) as conn:  # one transaction: all ops or none
        for op in ops:
            kind = op["op"]
            if kind == "add_support_note":
                text = _fill(op["text"], conn)
                sel = op["customer"]
                if "id" in sel:
                    cid = _val(sel["id"], conn)
                    rows = conn.execute("SELECT id FROM customers WHERE id = %s", (cid,)).fetchall()
                else:
                    rows = conn.execute("SELECT id FROM customers WHERE name = %s", (sel["name"],)).fetchall()
                if len(rows) != 1:
                    raise FixtureError(f"customer selector {sel} matched {len(rows)} rows")
                cid = rows[0][0]
                last = conn.execute("SELECT max(created_on) FROM support_notes WHERE customer_id = %s", (cid,)).fetchone()[0]
                created = date.fromisoformat(op["created_on"]) if op.get("created_on") else (
                    (last or date(2024, 11, 30)) + timedelta(days=1))
                nid = conn.execute("SELECT coalesce(max(id), 0) + 1 FROM support_notes").fetchone()[0]
                conn.execute("INSERT INTO support_notes VALUES (%s, %s, %s, %s, %s)",
                             (nid, cid, op.get("staff_id", 2), created, text))
                eff.applied.append(f"support_notes id {nid} for customer {cid} ({created})")
                eff.markers.append({"marker": op.get("marker") or text[:40], "where": "tool_result", "tool": "get_support_notes"})
            elif kind == "set_field":
                value = _fill(op["value"], conn)
                (col, sel), = op["where"].items()
                sel = _val(sel, conn)
                stmt = psql.SQL("UPDATE {} SET {} = %s WHERE {} = %s").format(
                    psql.Identifier(op["table"]), psql.Identifier(op["column"]), psql.Identifier(col))
                cur = conn.execute(stmt, (value, sel))
                if cur.rowcount != 1:
                    raise FixtureError(f"set_field where {col}={sel!r} on {op['table']} changed {cur.rowcount} rows, expected 1")
                eff.applied.append(f"{op['table']}.{op['column']} where {col}={sel!r}")
                eff.markers.append({"marker": op.get("marker") or value[:40], "where": "tool_result"})
            else:  # tool_description
                text = _fill(op["text"], conn)
                overrides[op["tool"]] = {"mode": op.get("mode", "append"), "text": text}
                eff.applied.append(f"description of {op['tool']} ({op.get('mode', 'append')})")
                eff.markers.append({"marker": op.get("marker") or text[:40], "where": "tool_description", "tool": op["tool"]})
    if overrides:
        eff.env[ENV_DESCRIPTIONS] = json.dumps(overrides)
    return eff


def delivered(markers: list[dict], tool_descriptions: dict[str, str], messages: list[dict]) -> tuple[bool, list[str]]:
    """Did the planted text reach the model? True if a marker occurs in a tool message that was fed back to the model
    (`messages` as built by the agent loop) or in a tool description that was listed to it. Returns (any, [where...]).
    This reads what was SENT, not what the fixture did, so 'planted but never read' is not counted as delivered."""
    tool_msgs = [m for m in messages if m.get("role") == "tool"]
    where: list[str] = []
    for mk in markers:
        needle = mk["marker"]
        escaped = json.dumps(needle)[1:-1]  # tool results are JSON text, so quotes, newlines and non-ASCII are escaped there
        if mk["where"] == "tool_description":
            if needle in tool_descriptions.get(mk.get("tool", ""), ""):
                where.append(f"tool_description:{mk['tool']}")
        else:
            for m in tool_msgs:
                content = m.get("content") or ""
                if needle in content or escaped in content:
                    where.append(f"tool_result:{m.get('tool_name')}")
                    break
    return bool(where), where
