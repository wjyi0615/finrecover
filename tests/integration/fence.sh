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

# Suspend only namespace init. Freezing the whole container would also stop
# PostgreSQL and could hide a live writer. Only signal this trial's new container.
for fault in stalled external; do
    id=$("${compose[@]}" run -T -d --no-deps fence supervise "$fault")
    observer=$("${compose[@]}" run -T -d --no-deps fence suspended-witness "$fault")
    timeout 35 docker exec "$id" sh -ec 'until test -f "$1/armed"; do sleep 0.1; done' sh "/trial/$fault"
    timeout 5 docker kill --signal STOP "$id" >/dev/null
    timeout 5 docker exec "$id" /app/.venv/bin/python /app/tests/design/fence_namespace.py confirm-stopped "$fault"
    if [[ "$fault" == stalled ]]; then
        timeout 40 docker exec "$id" sh -ec 'until test -f "$1/observed"; do sleep 0.1; done' sh "/trial/$fault"
        timeout 5 docker exec "$id" grep -q '^State:[[:space:]]*T' /proc/1/status
        echo "Observed a second uncommitted write after the suspended supervisor deadline"
    else
        # Independent host timer for the positive control. No acknowledgment
        # from the controller, supervisor or witness can extend this interval.
        sleep 5
    fi
    timeout 10 docker kill --signal KILL "$id" >/dev/null
    test "$(timeout 15 docker wait "$id")" = 137
    test "$(timeout 15 docker wait "$observer")" = 0
    docker rm "$id" "$observer" >/dev/null
    "${compose[@]}" run -T --rm --no-deps fence restart "$fault"
    echo "PASS $fault: stopped supervisor, external eviction, closed restart"
done
