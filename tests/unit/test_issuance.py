import base64
import copy
import hashlib
import json
import os
import time

import pytest

from finrecover.issuance import _enrollment, _read_policy, current_policy
from finrecover.observations import PROFILE, expected_schema
from finrecover.process import OperationError

SERVICE = "example-postgres"
# Synthetic public wire shape only. Real signature tests generate disposable keys.
KEY = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(32)).decode()


def policy():
    now = int(time.time())
    return dict(
        service=SERVICE,
        profile=PROFILE,
        source=dict(system_id="123", database_oid=42, database_name="ledger"),
        valid_from=now - 30,
        expires_at=now + 300,
        public_key=KEY,
        revoked_keys=[],
    )


@pytest.mark.parametrize(
    "fault",
    [
        "missing_revocations",
        "revoked",
        "expired",
        "future",
        "too_long",
        "wrong_service",
        "wrong_profile",
        "invalid_source",
        "wildcard",
        "malformed_revocation",
        "duplicate",
        "unknown",
        "bool_time",
        "oversized",
    ],
)
def test_policy_denials(fault):
    obj = policy()
    if fault == "missing_revocations":
        del obj["revoked_keys"]
    elif fault == "revoked":
        obj["revoked_keys"] = [KEY]
    elif fault == "expired":
        obj["expires_at"] = int(time.time())
    elif fault == "future":
        obj["valid_from"] = int(time.time()) + 60
    elif fault == "too_long":
        obj["expires_at"] = obj["valid_from"] + 86401
    elif fault == "wrong_service":
        obj["service"] = "other"
    elif fault == "wrong_profile":
        obj["profile"] = "other"
    elif fault == "invalid_source":
        obj["source"]["database_oid"] = True
    elif fault == "wildcard":
        obj["public_key"] = KEY + "\n* " + KEY
    elif fault == "malformed_revocation":
        obj["revoked_keys"] = ["private-canary"]
    elif fault == "unknown":
        obj["extra"] = True
    elif fault == "bool_time":
        obj["valid_from"] = True
    raw = json.dumps(obj).encode()
    if fault == "duplicate":
        raw = b'{"service":"other",' + raw[1:]
    elif fault == "oversized":
        raw += b" " * 65536
    with pytest.raises(OperationError) as error:
        current_policy(raw, SERVICE)
    assert "private-canary" not in str(error.value)


@pytest.mark.parametrize(
    "fault", ["directory", "policy", "key", "symlink", "hardlink", "fifo", "parent"]
)
def test_private_enrollment(tmp_path, fault):
    root = tmp_path / ".finrecover-producer"
    root.mkdir(mode=0o700)
    service = root / SERVICE
    service.mkdir(mode=0o700)
    key = service / "signing_key"
    key.touch(mode=0o600)
    key.write_bytes(b"placeholder")
    current = service / "policy.json"
    current.touch(mode=0o600)
    current.write_text(json.dumps(policy()))
    _enrollment(tmp_path, SERVICE)
    if fault == "directory":
        service.chmod(0o755)
    elif fault == "parent":
        root.chmod(0o777)
    elif fault == "policy":
        current.chmod(0o644)
    elif fault == "key":
        key.chmod(0o644)
    elif fault == "symlink":
        key.rename(service / "original")
        key.symlink_to("original")
    elif fault == "hardlink":
        os.link(key, service / "alias")
    elif fault == "fifo":
        current.unlink()
        os.mkfifo(current, 0o600)
    with pytest.raises(OperationError):
        _enrollment(tmp_path, SERVICE)
    if fault == "parent":
        with pytest.raises(OperationError):
            _read_policy(current, SERVICE)


@pytest.mark.parametrize(
    "fault", ["extra", "missing", "duplicate", "nullable_key", "type", "count", "digest", "name"]
)
def test_invalid_profile_expectations(fault):
    entry = dict(
        columns=[dict(name="id", type="int4", nullable=False)],
        primary_key=dict(name="items_pkey", column="id"),
        row_count=0,
        sha256=hashlib.sha256(b"").hexdigest(),
    )
    expected = {"public.items": entry}
    assert expected_schema(expected) == {"items": ("items_pkey", "id", {"id": True})}
    if fault == "extra":
        entry["extra"] = True
    elif fault == "missing":
        del entry["sha256"]
    elif fault == "duplicate":
        entry["columns"].append(copy.copy(entry["columns"][0]))
    elif fault == "nullable_key":
        entry["columns"][0]["nullable"] = True
    elif fault == "type":
        entry["columns"][0]["type"] = "text"
    elif fault == "count":
        entry["row_count"] = False
    elif fault == "digest":
        entry["sha256"] = "0" * 64
    elif fault == "name":
        expected = {"other.items": entry}
    with pytest.raises(OperationError):
        expected_schema(expected)


def test_policy_change_during_readback_denies_handle(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from finrecover.issuance import enrolled_archive

    path = tmp_path / "policy.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps(policy()))

    @contextmanager
    def changed(*args, **kwargs):
        path.write_text(json.dumps({**policy(), "revoked_keys": [KEY]}))
        yield object()

    monkeypatch.setattr("finrecover.issuance.producer_archive", changed)
    with (
        pytest.raises(OperationError),
        enrolled_archive(
            None, SERVICE, "a" * 64, tmp_path, b'{"receipt":"fixture","signature":"fixture"}', path
        ),
    ):
        pytest.fail("released a handle under changed policy")
