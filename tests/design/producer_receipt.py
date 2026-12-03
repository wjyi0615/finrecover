"""Exercise backup-time identity and detached producer signatures on synthetic fixtures."""

import json
import os
import selectors
import subprocess

from fixture_verification import EVIDENCE
from probe_recovery import sql


def dump_source_snapshot(source, dump):
    # The transaction that reads identity also exports the snapshot used by pg_dump.
    with subprocess.Popen(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
        env=source,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as exporter:
        try:
            exporter.stdin.write(
                b"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                b"SET LOCAL search_path = pg_catalog;\n"
                b"SELECT json_build_object('system_id', system_identifier::text, "
                b"'database_oid', oid::bigint, 'database_name', datname, "
                b"'expected', (" + EVIDENCE.encode() + b"), "
                b"'snapshot', pg_export_snapshot()) FROM pg_control_system(), "
                b"pg_database WHERE datname=current_database();\n"
            )
            exporter.stdin.flush()
            with selectors.DefaultSelector() as ready:
                ready.register(exporter.stdout, selectors.EVENT_READ)
                assert ready.select(10), "source did not export its snapshot"
            identity = json.loads(exporter.stdout.readline())
            assert identity["system_id"].isdecimal() and int(identity["database_oid"]) > 0
            # This relation commits between export and dump. The archive must exclude it.
            sql(source, "CREATE TABLE public.after_export(id integer)")
            subprocess.run(
                [
                    "pg_dump",
                    "-Fc",
                    "--no-password",
                    "--snapshot",
                    identity.pop("snapshot"),
                    "-f",
                    dump,
                ],
                env=source,
                check=True,
                timeout=30,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            exporter.communicate(b"COMMIT;\n", timeout=5)
            assert exporter.returncode == 0
            return identity
        finally:
            if exporter.poll() is None:
                exporter.kill()


def check_fixture_signature(root, receipt, authority):
    root = root / authority
    root.mkdir(mode=0o700)
    # One-use integration-test keys. Trust policy is external to the Restic snapshot.
    env = {"HOME": str(root), "PATH": os.environ["PATH"], "LC_ALL": "C"}
    namespace = f"finrecover-{authority}-receipt-v1"
    principal = authority + "/" + receipt["service"]

    def keygen(*args, data=b"", check=True):
        return subprocess.run(
            ["ssh-keygen", *args],
            env=env,
            cwd=root,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=check,
        )

    for name in ("producer", "other"):
        keygen("-q", "-t", "ed25519", "-N", "", "-C", "fixture", "-f", name)
    allowed = root / "allowed"
    public_key = (root / "producer.pub").read_text()
    allowed.write_text(f'{principal} namespaces="{namespace}" {public_key}')
    message = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    signature = root / "receipt.sig"
    verify = ["-Y", "verify", "-I", principal, "-n", namespace, "-f", allowed, "-s", signature]
    for signer in ("other", "producer"):
        signature.write_bytes(
            keygen("-Y", "sign", "-f", signer, "-n", namespace, "-", data=message).stdout
        )
        assert (keygen(*verify, data=message, check=False).returncode == 0) == (
            signer == "producer"
        )
    for field in receipt:
        changed = json.dumps(
            {**receipt, field: "modified"}, sort_keys=True, separators=(",", ":")
        ).encode()
        assert keygen(*verify, data=changed, check=False).returncode != 0
    revoked = root / "revoked"
    revoked.write_text(public_key)
    assert keygen(*verify, "-r", revoked, data=message, check=False).returncode != 0
    return {
        "receipt": message,
        "signature": signature.read_bytes(),
        "allowed_signers": allowed.read_bytes(),
        "revoked_keys": b"",
    }
