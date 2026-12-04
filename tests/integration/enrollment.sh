#!/usr/bin/env bash
set -euo pipefail
compose=(docker compose -p "${1:?test project required}" -f tests/integration/compose.yaml)
"${compose[@]}" run -T --rm --no-deps enroll
worker=$("${compose[@]}" run -T -d --no-deps worker)
trap 'docker logs "$worker" 2>&1 | grep "^trial: " || true' EXIT
"${compose[@]}" run -T --rm --no-deps closed
test "$(timeout 70 docker wait "$worker")" = 0
trap - EXIT
docker rm "$worker" >/dev/null
echo "PASS administrator enrollment and separate archive inspection"
