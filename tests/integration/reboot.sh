#!/usr/bin/env bash
# CI only. No host disk, shared folder, network adapter or privileged VM access.
set -euo pipefail
docker build -f tests/integration/reboot.Dockerfile -t finrecover-reboot:local .
work=$(mktemp -d)
guest=$(docker create finrecover-reboot:local)
compose=(docker compose -p "fr-guest-$$" -f tests/integration/compose.yaml)
trap 'docker rm "$guest" >/dev/null; "${compose[@]}" down --volumes --remove-orphans; rm -rf -- "$work"' EXIT
"${compose[@]}" up -d --wait postgres
"${compose[@]}" run --rm -T --no-deps tests /app/.venv/bin/pytest -q -p no:cacheprovider \
    --basetemp=/scratch/pytest tests/integration/test_real_backup.py::test_live_producer_receipt
# Transfer only this fresh synthetic archive, its signed evidence and public policy.
"${compose[@]}" run --rm -T --no-deps --entrypoint tar tests -C / -cf - \
    handoff/archive handoff/bundle handoff/snapshot public/policy.json > "$work/fixture.tar"
docker export "$guest" > "$work/root.tar"
(
    cd "$work"
    mkdir root
    truncate -s 3G disk
    fakeroot sh -ec 'tar --numeric-owner --same-owner -xf root.tar -C root
        tar --numeric-owner --same-owner -xf fixture.tar -C root
        mkfs.ext4 -q -F -d root disk'
)
python3 tests/integration/power_cycle.py "$work"
