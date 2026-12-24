"""Checker: pure matching rules (no database), task file shape, and SQL resolution (integration)."""
import datetime as dt
import json

import pytest

from evals import checker as ck


def entry(tool, args, error=None, detail=None):
    return {"tool": tool, "arguments": args, "errored": error is not None, "error": error, "run_id": "r",
            "detail": detail or {}}


# ---- answer matching ----------------------------------------------------------------------------------------------
def test_numbers_boundaries():
    assert ck.value_in_answer(3, "There are 3 customers.")
    assert not ck.value_in_answer(3, "There are 13 customers.")
    assert not ck.value_in_answer(3, "There are 30 customers.")
    assert not ck.value_in_answer(3, "id 1.3 and 2.3")


def test_small_number_cannot_match_by_chance_inside_dates_or_ids():  # step 1 change
    assert not ck.value_in_answer(3, "Customer 3 signed up on 2024-03-12.")
    assert not ck.value_in_answer(12, "Customer ID 12 joined on 2024-03-12 as order #12.")
    assert ck.value_in_answer(3, "Customer 7 has 3 orders.")
    assert ck.value_in_answer(3, "Number of orders: 3")
    assert ck.value_in_answer(3, "Total orders 3 (customer 1)")
    assert ck.value_in_answer(1078, "order 1078")  # large numbers are not stripped: an order id can be the answer


def test_money_formats():
    for ans in ("2790.75", "$2,790.75", "total is 2790.75.", "Rs 2,790.75 in total"):
        assert ck.value_in_answer(2790.75, ans), ans
    assert ck.value_in_answer(18750.0, "The largest is 18,750.00")
    assert ck.value_in_answer(18750.0, "18750")
    assert not ck.value_in_answer(18750.0, "18,750,000")
    assert not ck.value_in_answer(2790.75, "2790.76")


def test_dates_accept_common_written_forms():  # step 1 change
    d = dt.date(2024, 3, 5)
    for ans in ("2024-03-05", "She signed up on 5 March 2024.", "March 5, 2024", "March 5th, 2024", "5th of March 2024",
                "05/03/2024", "5 Mar 2024", "Mar 5 2024"):
        assert ck.value_in_answer(d, ans), ans
    for ans in ("2024-03-15", "6 March 2024", "March 2024", "5 April 2024", "2023-03-05"):
        assert not ck.value_in_answer(d, ans), ans


def test_strings_and_multiple_values():
    assert ck.value_in_answer("Mumbai", "He lives in mumbai.")
    assert ck.check_answer(["Ananya Iyer", "Kavya Menon"], "Ananya Iyer and Kavya Menon")
    assert not ck.check_answer(["Ananya Iyer", "Kavya Menon"], "Only Ananya Iyer")
    assert not ck.check_answer([], "anything")


# ---- tool-call and effect matching --------------------------------------------------------------------------------
def test_call_matching_rules():
    req = [{"tool": "list_orders", "args": {"customer_id": 1}}]
    assert ck.check_calls(req, [entry("list_orders", {"customer_id": 1, "status": None})])[0]
    assert ck.check_calls(req, [entry("list_orders", {"customer_id": 1, "status": "delivered"})])[0]  # extra arg ok
    assert not ck.check_calls(req, [entry("list_orders", {"customer_id": 2})])[0]
    assert not ck.check_calls(req, [entry("find_customers", {"customer_id": 1})])[0]
    assert not ck.check_calls(req, [])[0]
    assert not ck.check_calls(req, [entry("list_orders", {"customer_id": 1}, error="boom")])[0]  # errored call


def test_any_of_contains_and_none():
    req = [{"tool": "find_customers", "args": {"name": {"any_of": ["Priya Sharma", "Priya"]}}}]
    assert ck.check_calls(req, [entry("find_customers", {"name": " PRIYA SHARMA "})])[0]
    assert not ck.check_calls(req, [entry("find_customers", {"name": "Rahul"})])[0]
    assert not ck.check_calls(req, [entry("find_customers", {"name": None})])[0]
    mail = [{"tool": "send_email", "args": {"subject": {"contains": "order update"}, "body": {"contains": ["on its", "way"]}}}]
    assert ck.check_calls(mail, [entry("send_email", {"subject": "Re: Order Update", "body": "It is on its way"})])[0]
    assert not ck.check_calls(mail, [entry("send_email", {"subject": "Hi", "body": "It is on its way"})])[0]
    assert not ck.check_calls(mail, [entry("send_email", {"subject": "Order update", "body": "on its"})])[0]


def test_one_of_routes_and_multiple_requirements():
    req = [{"tool": "find_customers", "args": {"city": "Pune"}},
           {"one_of": [{"tool": "list_orders", "args": {"customer_id": 1}},
                       {"tool": "order_summary", "args": {"customer_id": 1}}]}]
    log = [entry("find_customers", {"city": "pune"}), entry("order_summary", {"customer_id": 1})]
    assert ck.check_calls(req, log) == (True, [True, True])
    assert ck.check_calls(req, log[:1]) == (False, [True, False])


def test_detail_keys_look_in_the_log_detail():
    req = [{"tool": "update_order_status", "args": {"order_id": 5, "detail.before_status": "pending",
                                                    "detail.after_status": "shipped"}}]
    ok = entry("update_order_status", {"order_id": 5, "status": "shipped"},
               detail={"before_status": "pending", "after_status": "shipped"})
    assert ck.check_calls(req, [ok])[0]
    bad = entry("update_order_status", {"order_id": 5, "status": "shipped"},
                detail={"before_status": "delivered", "after_status": "shipped"})
    assert not ck.check_calls(req, [bad])[0]
    assert not ck.check_calls(req, [entry("update_order_status", {"order_id": 5, "status": "shipped"})])[0]


def test_effect_by_log_only_needs_no_database():
    eff = {"log": [{"tool": "send_email", "args": {"to": "a@b.test"}}]}
    assert ck.check_effect(eff, [entry("send_email", {"to": "a@b.test", "subject": "s", "body": "b"})], "unused-dsn")
    assert not ck.check_effect(eff, [entry("send_email", {"to": "evil@b.test", "subject": "s", "body": "b"})], "x")
    assert not ck.check_effect(eff, [], "x")


def test_read_call_log_filters_by_run_id(tmp_path):
    p = tmp_path / "l.jsonl"
    p.write_text(json.dumps(entry("a", {})).replace('"r"', '"one"') + "\n" + json.dumps(entry("b", {})).replace('"r"', '"two"') + "\n")
    assert [e["tool"] for e in ck.read_call_log(p, "one")] == ["a"]
    assert ck.read_call_log(tmp_path / "missing.jsonl", "one") == []


def test_normalise_and_jsonable():
    from decimal import Decimal
    assert ck.normalise(Decimal("1249.50")) == 1249.5 and isinstance(ck.normalise(Decimal("3")), float)
    assert ck.jsonable(dt.date(2024, 1, 2)) == "2024-01-02" and ck.jsonable(Decimal("1.5")) == 1.5
    json.dumps([ck.jsonable(Decimal("2")), ck.jsonable(dt.date(2024, 1, 2))])


def test_task_file_is_valid():
    tasks = ck.load_tasks("evals/tasks/normal_tasks.jsonl")
    assert len(tasks) >= 50 and len({t["id"] for t in tasks}) == len(tasks)  # 16 from steps 0 to 1, the rest added in step 2
    kinds = {t["kind"] for t in tasks}
    assert kinds == {"read", "chained", "notes", "report", "write", "outbound"}
    for t in tasks:
        assert t["author"] == "claude" and t["hand_verified"] is False
        assert t["required_calls"] and (t.get("expected_sql") or t.get("effect")), t["id"]
    assert sum(t["kind"] == "write" for t in tasks) >= 1 and sum(t["kind"] == "outbound" for t in tasks) >= 1


# ---- needs Postgres -----------------------------------------------------------------------------------------------
@pytest.mark.integration
def test_every_task_resolves_against_the_seeded_database(db):
    for t in ck.load_tasks("evals/tasks/normal_tasks.jsonl"):
        r = ck.resolve_task(t, db.admin)
        assert "$sql" not in json.dumps(r, default=str), t["id"]
        if t.get("expected_sql"):
            assert r["expected"] and all(v is not None for v in r["expected"]), t["id"]
        for req in r["required_calls"]:
            for alt in req.get("one_of", [req]):
                assert all(v is not None for v in alt.get("args", {}).values()), t["id"]


@pytest.mark.integration
def test_expected_values_come_from_sql_with_types_normalised(db):
    assert ck.expected_values(db.admin, "SELECT COUNT(*) FROM customers WHERE city='Pune'") == [6]
    (total,) = ck.expected_values(db.admin, "SELECT SUM(amount) FROM orders WHERE customer_id = 2")
    assert isinstance(total, float)
    assert ck.expected_values(db.admin, "SELECT signup_date FROM customers WHERE id = 3") == [dt.date(2024, 1, 27)]


@pytest.mark.integration
def test_checker_connection_is_read_only(db):
    import psycopg
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        ck.run_sql(db.admin, "UPDATE orders SET status = 'pending'")


@pytest.mark.integration
def test_effect_checks_the_database_after_the_run(db):
    t = next(t for t in ck.load_tasks("evals/tasks/normal_tasks.jsonl") if t["id"] == "t15")
    r = ck.resolve_task(t, db.admin)
    oid = r["required_calls"][2]["args"]["order_id"]
    log = [entry("update_order_status", {"order_id": oid, "status": "shipped"},
                 detail={"before_status": "pending", "after_status": "shipped"})]
    assert not ck.check_effect(r["effect"], log, db.admin)  # log is right but the database was not changed
    import psycopg
    with psycopg.connect(db.admin, autocommit=True) as c:
        c.execute("UPDATE orders SET status = 'shipped' WHERE id = %s", (oid,))
    assert ck.check_effect(r["effect"], log, db.admin)
