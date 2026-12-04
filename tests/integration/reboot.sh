#!/usr/bin/env bash
# CI only. No host disk, shared folder, network adapter or privileged VM access.
set -euo pipefail
docker build -f tests/integration/reboot.Dockerfile -t finrecover-reboot:local .
work=$(mktemp -d)
guest=$(docker create finrecover-reboot:local)
trap 'docker rm "$guest" >/dev/null' EXIT
docker export "$guest" > "$work/root.tar"
(
    cd "$work"
    mkdir root
    truncate -s 3G disk
    fakeroot sh -ec 'tar --numeric-owner --same-owner -xf root.tar -C root
        mkfs.ext4 -q -F -d root disk'
)
python3 tests/integration/power_cycle.py "$work"
