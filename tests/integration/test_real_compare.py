"""The compare command against two real databases."""

import json

from test_real_backup import execute, pytestmark, safe_result, setup  # noqa: F401
from test_real_fingerprint import SCHEMA, database, sql  # noqa: F401


def compare(setup_, first, second, expected, *extra):
    root, env, cli, _ = setup_
    env = {**env, "OLD_DB": first["DATABASE_URL"], "NEW_DB": second["DATABASE_URL"]}
    raw = execute([*cli, "compare", "OLD_DB", "NEW_DB", "--json", *extra], env, root, expected)
    return safe_result(raw, env)


def test_compare_names_missing_extra_and_changed_rows(database):  # noqa: F811
    create, setup_ = database
    root = setup_[0]
    old, new = create(), create()
    # now() would differ between the two loads.
    schema = SCHEMA.replace("DEFAULT now()", "DEFAULT '2026-01-01Z'")
    pair = (
        'CREATE TABLE pair("Tenant" text, id int, "r" text, PRIMARY KEY (id, "Tenant"));'
        "INSERT INTO pair SELECT 'it''s', g, 'x' FROM generate_series(1, 3000) g;"
    )
    for side in (old, new):
        sql(side, root, schema + pair)
    report = compare(setup_, old, new, 0)
    assert report["ok"] and report["result"]["same"] and report["result"]["schema"] == []

    shop = '"Shop\'s"'
    sql(new, root, f"UPDATE {shop}.pair SET r = 'y' WHERE id = 7")
    sql(new, root, f"DELETE FROM {shop}.orders WHERE id = 4999")
    sql(new, root, f"INSERT INTO {shop}.orders(id, amount) VALUES (90000, 1)")
    sql(new, root, f"UPDATE {shop}.no_key SET msg = 'other' WHERE ctid = '(0,1)'")
    sql(new, root, f"ALTER TABLE {shop}.child ADD COLUMN more int")
    sql(new, root, "CREATE TABLE public.added(id int)")
    result = compare(setup_, old, new, 1)["result"]
    different = {t["table"].split(".")[1]: t for t in result["tables"] if not t["same"]}
    assert set(different) == {"pair", "orders", "no_key", "child", "added"}
    assert different["pair"]["changed"] == ["id=7, Tenant=it's (r)"]
    orders = different["orders"]
    # Equal counts would hide this from a row-count check.
    assert orders["rows"] == [5000, 5000]
    assert orders["only_first"] == ["id=4999"] and orders["only_second"] == ["id=90000"]
    assert orders["changed"] == [] and orders["note"] is None
    assert "primary key" in different["no_key"]["note"]
    assert "Columns" in different["child"]["note"]
    assert "does not exist in OLD_DB" in different["added"]["note"]
    assert "columns differ" in result["schema"]

    sql(new, root, f"UPDATE {shop}.orders SET amount = 0")
    orders = [t for t in compare(setup_, old, new, 1, "--limit", "3")["result"]["tables"]]
    [orders] = [t for t in orders if t["table"].endswith(".orders")]
    assert len(orders["changed"]) == 3 and "more" in orders["note"]


def test_unreadable_side_is_not_reported_as_a_difference(database):  # noqa: F811
    create, setup_ = database
    good = create()
    bad = {"DATABASE_URL": good["DATABASE_URL"].replace("/fp_", "/missing_")}
    report = compare(setup_, good, bad, 3)
    assert "Cannot read NEW_DB" in report["messages"][0]
    root, env, cli, _ = setup_
    raw = execute([*cli, "compare", good["DATABASE_URL"], "NEW_DB", "--json"], env, root, 2)
    assert good["PGPASSWORD"].encode() not in raw and "names" in json.loads(raw)["messages"][0]
