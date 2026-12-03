"""Reject malformed or mismatched receipt data before any external command."""

import json

import pytest

from finrecover.config import TEMPLATE, parse_config
from finrecover.process import OperationError
from finrecover.provenance import producer_archive

SOURCE = {"system_id": "123", "database_oid": 42, "database_name": "example"}
SERVICE = "example-postgres"
SNAPSHOT = "1" * 64


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate",
        "noncanonical",
        "oversized",
        "nan",
        "extra",
        "service",
        "snapshot_id",
        "run_id",
        "archive_sha256",
        "profile",
        "expected",
        "source",
        "bool_oid",
        "overflow",
        "missing_policy",
    ],
)
def test_reject_before_external_access(tmp_path, monkeypatch, fault):
    def unexpected(*args, **kwargs):
        pytest.fail("external tool ran before receipt validation")

    monkeypatch.setattr("finrecover.provenance.run_tool", unexpected)
    monkeypatch.setattr("finrecover.artifact.run_tool", unexpected)
    obj = dict(
        service=SERVICE,
        snapshot_id=SNAPSHOT,
        run_id="2" * 32,
        archive_sha256="3" * 64,
        source=SOURCE,
        profile="example-v1",
        expected={"rows": 1},
    )
    if fault in {
        "extra",
        "service",
        "snapshot_id",
        "run_id",
        "archive_sha256",
        "profile",
        "expected",
        "source",
    }:
        obj[fault] = "private-canary"
    elif fault == "bool_oid":
        obj["source"] = {**SOURCE, "database_oid": True}
    elif fault == "overflow":
        obj["source"] = {**SOURCE, "system_id": str(2**64)}
    elif fault == "nan":
        obj["expected"] = {"rows": float("nan")}
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    if fault == "duplicate":
        raw = b'{"service":"private-canary",' + raw[1:]
    elif fault == "noncanonical":
        raw += b" "
    elif fault == "oversized":
        raw = b"x" * 65537
    state = tmp_path / "state"
    with (
        pytest.raises(OperationError) as error,
        producer_archive(
            parse_config(TEMPLATE),
            SERVICE,
            SNAPSHOT,
            state,
            source=SOURCE,
            profile="example-v1",
            receipt=raw,
            signature=b"invalid",
            allowed_signers=b"" if fault == "missing_policy" else b"fixture",
            revoked_keys=b"",
        ),
    ):
        pytest.fail("unverified bytes exposed")
    assert "private-canary" not in str(error.value)
    assert not list(state.iterdir())
