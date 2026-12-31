import json

import pytest
from typer.testing import CliRunner

from finrecover import cli, external
from finrecover.config import ConfigError
from finrecover.process import OperationError
from finrecover.track import Track, find_drops, load, save

DAY1, DAY2 = "2026-12-30T04:30:00+09:00", "2026-12-31T04:30:00+09:00"


def test_only_losses_beyond_the_limit_are_drops():
    before = {"public.a": 100, "public.b": 100, "public.c": 0, "public.d": 5, "public.e": 1000}
    now = {"public.a": 80, "public.b": 79, "public.c": 0, "public.e": 2000, "public.new": 1}
    assert find_drops(Track("shop"), before, now) == [
        "table public.b: 100 -> 79 rows (-21.0%)",
        "table public.d: no data in the dump, had 5 rows",
    ]
    # At 100 only a missing table counts; at 0 every lost row does.
    assert len(find_drops(Track("shop", 100), before, now)) == 1
    assert len(find_drops(Track("shop", 0), before, now)) == 3


def test_ignored_tables_may_shrink_or_disappear():
    before = {"public.events_2025": 10, "public.sessions": 10, "public.orders": 10}
    track = Track("shop", ignore=("public.events_*", "public.sessions"))
    assert find_drops(track, before, {"public.sessions": 0, "public.orders": 10}) == []
    assert len(find_drops(track, before, {})) == 1


@pytest.mark.parametrize(
    "options", [("../x",), ("Shop",), ("",), ("a", -1), ("a", 101), ("a", float("nan"))]
)
def test_invalid_options_are_refused(options):
    with pytest.raises(ConfigError):
        Track(*options)


def test_saved_counts_are_private_and_read_back(tmp_path):
    track = Track("shop")
    assert load(tmp_path, track, DAY1) is None
    save(tmp_path, track, DAY1, {"public.a": 1})
    assert [path.name for path in tmp_path.iterdir()] == ["track-shop.json"]
    assert (tmp_path / "track-shop.json").stat().st_mode & 0o777 == 0o600
    assert load(tmp_path, track, DAY2)["tables"] == {"public.a": 1}
    assert load(tmp_path, Track("other"), DAY2) is None
    assert load(tmp_path, Track("shop", accept=True), DAY2) is None


def test_an_older_dump_is_not_compared(tmp_path):
    save(tmp_path, Track("shop"), DAY2, {"public.a": 1})
    with pytest.raises(OperationError, match="older"):
        load(tmp_path, Track("shop"), DAY1)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "{}",
        '{"version": 2, "dump_time": "2026-12-30T04:30:00+09:00", "tables": {}}',
        '{"version": 1, "dump_time": "2026-12-30T04:30:00+09:00", "tables": {"a": "1"}}',
        '{"version": 1, "dump_time": "2026-12-30T04:30:00", "tables": {}}',
    ],
)
def test_a_damaged_record_is_never_taken_for_a_first_check(tmp_path, text):
    (tmp_path / "track-shop.json").write_text(text)
    with pytest.raises(OperationError, match="unreadable"):
        load(tmp_path, Track("shop"), DAY2)


@pytest.fixture
def check(tmp_path, monkeypatch):
    """Run the CLI with the container restore replaced; the integration tests use a real one."""
    source = tmp_path / "shop.dump"
    source.write_bytes(b"x")

    def run(counts, *options, outcome="RESTORABLE", as_json=True):
        def verified(directory, work, dump, timeout, lock_fd, result):
            found = {"outcome": outcome, "message": "", "format": "custom", "postgres_major": 16}
            if outcome == "RESTORABLE":
                rows = sum(counts.values())
                found |= {"restore_seconds": 0.1, "tables": len(counts), "rows": rows}
                found["counts"] = counts
            return {**result, **found}

        monkeypatch.setattr(external, "_verify_dump", verified)
        args = ["verify", "--local", str(source), "--state-dir", str(tmp_path / "state"), *options]
        done = CliRunner().invoke(cli.app, [*args, "--json"] if as_json else args)
        return done.exit_code, json.loads(done.output) if as_json else done.output

    return run


def test_a_drop_is_reported_until_it_is_accepted(check):
    full, less = {"public.orders": 20000, "public.payments": 15000}, {"public.orders": 300}
    code, report = check(full, "--track", "shop")
    assert code == 0 and report["result"]["track"]["previous"] is None
    assert "counts" not in report["result"]
    # A broken dump must not replace the counts either.
    assert check(less, "--track", "shop", outcome="FAILED")[0] == 1
    for _ in range(2):
        code, report = check(less, "--track", "shop")
        assert (code, report["ok"], report["result"]["outcome"]) == (4, False, "SHRUNK")
        assert len(report["result"]["track"]["drops"]) == 2
    code, text = check(less, "--track", "shop", as_json=False)
    assert code == 4 and "orders: 20,000 -> 300 rows (-98.5%)" in text
    assert check(less, "--track", "shop", "--accept")[0] == 0
    assert check(less, "--track", "shop")[0] == 0


def test_without_track_nothing_is_compared_or_saved(check, tmp_path):
    assert check({"public.a": 10})[0] == 0
    code, report = check({"public.a": 1})
    assert code == 0 and "track" not in report["result"] and "counts" not in report["result"]
    assert not list((tmp_path / "state").rglob("track-*"))


@pytest.mark.parametrize(
    "args",
    [
        ["shop", "--track", "shop"],
        ["--local", "x", "--accept"],
        ["--local", "x", "--max-drop", "5"],
        ["--local", "x", "--ignore-table", "public.a"],
        ["--local", "x", "--track", "../x"],
        ["--local", "x", "--track", "shop", "--max-drop", "nan"],
        ["--file", "/x", "--snapshot", "aaaaaaaa", "--track", "shop"],
    ],
)
def test_track_argument_combinations_are_rejected(args, tmp_path):
    result = CliRunner().invoke(cli.app, ["verify", *args, "--json", "--state-dir", str(tmp_path)])
    assert result.exit_code == 2
