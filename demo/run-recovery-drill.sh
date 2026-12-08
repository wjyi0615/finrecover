#!/usr/bin/env bash
set -eu
unset CDPATH
umask 077
cd "$(dirname "$0")/.."
if [ "$#" -ne 0 ]; then
    echo "This synthetic drill accepts no arguments or external targets." >&2
    exit 2
fi

report=recovery-report.json
lock=.recovery-report.lock
mkdir "$lock" 2>/dev/null || {
    echo "Another drill may be running. See demo/README.md." >&2
    exit 1
}
trap 'rm -f "$lock/result"; rmdir "$lock"' EXIT
trap 'exit 130' INT TERM HUP
if [ -L "$report" ] || { [ -e "$report" ] && {
    [ ! -f "$report" ] || ! grep -q '"demo": "finrecover-synthetic-v1"' "$report"
}; }; then
    echo "Refusing to replace an unrelated file or link at $report." >&2
    exit 1
fi

# Invalidate any previous success before setup. Publish only complete files.
printf '%s\n' '{"demo": "finrecover-synthetic-v1", "status": "incomplete", "production_authorized": false}' > "$lock/result"
mv "$lock/result" "$report"
echo "FinRecover synthetic drill (disposable PostgreSQL 15 only)"
export PATH="$PWD/.demo-bin:$PATH"
run_demo() {
    if command -v docker >/dev/null 2>&1; then
        echo "Preparing the isolated demo image..." >&2
        image=$(docker build -q -f tests/integration/Dockerfile .) || return 1
        docker run --rm --init --network none --read-only --cap-drop ALL \
            --security-opt no-new-privileges --tmpfs /tmp:rw,mode=1777,size=768m \
            "$image" /app/.venv/bin/python -I /app/demo/drill.py
    else
        if command -v brew >/dev/null 2>&1; then
            PATH="$(brew --prefix)/opt/postgresql@15/bin:$PATH"
        fi
        for tool in uv initdb postgres psql pg_dump pg_restore restic ssh-keygen; do
            command -v "$tool" >/dev/null 2>&1 || {
                echo "Missing $tool. Start Docker or follow the native setup in demo/README.md." >&2
                return 1
            }
        done
        uv run --locked --no-env-file python -I demo/drill.py
    fi
}

if run_demo > "$lock/result" && grep -qx '  "status": "passed",' "$lock/result"; then
    mv "$lock/result" "$report"
    echo "Recovery drill completed."
    echo "Evidence: $report"
else
    if grep -qx '  "status": "failed",' "$lock/result"; then
        mv "$lock/result" "$report"
    fi
    echo "Drill failed. See $report and demo/README.md." >&2
    exit 1
fi
