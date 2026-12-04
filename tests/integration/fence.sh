#!/usr/bin/env bash
# Use only a fresh disposable project built from tests/integration/compose.yaml.
set -euo pipefail
compose=(docker compose -p "${1:?test project required}" -f tests/integration/compose.yaml)
for fault in controller expiry supervisor; do
    id=$("${compose[@]}" run -T -d --no-deps fence supervise "$fault")
    "${compose[@]}" run -T --rm --no-deps fence witness "$fault"
    status=$(timeout 60 docker wait "$id")
    case "$fault:$status" in
        controller:70|expiry:71|supervisor:72) ;;
        *) echo "Unexpected supervisor outcome for $fault" >&2; exit 1 ;;
    esac
    docker rm "$id" >/dev/null
    "${compose[@]}" run -T --rm --no-deps fence restart "$fault"
    echo "PASS $fault: external session lost, epoch blocked, restart denied login"
done
