#!/usr/bin/env bash
# CI only. No host disk, shared folder, network adapter or privileged VM access.
set -euo pipefail
docker build -f tests/integration/reboot.Dockerfile -t finrecover-reboot:local .
work=$(mktemp -d)
guest=$(docker create finrecover-reboot:local)
compose=(docker compose -p "fr-guest-$$" -f tests/integration/compose.yaml)
trap 'docker rm "$guest" >/dev/null; "${compose[@]}" down --volumes --remove-orphans; rm -rf -- "$work"' EXIT
"${compose[@]}" up -d --wait postgres
# The fixture administrator selects the key and queries the source directly
# before the producer runs. Never accept a policy or tar paths from the sender.
ssh-keygen -q -t ed25519 -N '' -C synthetic -f "$work/signer"
"${compose[@]}" exec -T postgres createdb -U testuser -T template0 -E UTF8 guest_source
"${compose[@]}" exec -T postgres psql -XqAtw -U testuser -d guest_source \
    -v ON_ERROR_STOP=1 -v key="$(cut -d ' ' -f 1,2 "$work/signer.pub")" > "$work/policy.json" <<'SQL'
SELECT json_build_object(
    'service', 'example-postgres', 'profile', 'postgres15-int4-v1',
    'source', json_build_object('system_id', system_identifier::text,
                                'database_oid', oid::bigint, 'database_name', datname),
    'valid_from', extract(epoch FROM now())::bigint - 10,
    'expires_at', extract(epoch FROM now())::bigint + 3600,
    'public_key', :'key', 'revoked_keys', json_build_array())
FROM pg_control_system(), pg_database WHERE datname=current_database();
SQL
test -s "$work/policy.json"
"${compose[@]}" run --rm -T --no-deps -e FINRECOVER_GUEST_PRODUCER=1 tests sh -ec '
    umask 077
    cat > /scratch/signer
    exec /app/.venv/bin/pytest -q -p no:cacheprovider --basetemp=/scratch/pytest \
        tests/integration/test_real_backup.py::test_live_producer_receipt
' < "$work/signer"
# A post-backup change distinguishes the live source from the restored snapshot.
source_sql=("${compose[@]}" exec -T postgres psql -XqAtw -U testuser -d guest_source -v ON_ERROR_STOP=1)
"${source_sql[@]}" -c 'INSERT INTO public.items VALUES (2)'
source_state() {
    "${source_sql[@]}" <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT system_identifier, oid, datname FROM pg_control_system(), pg_database
WHERE datname = current_database();
SELECT table_name, column_name, data_type, is_nullable
FROM information_schema.columns WHERE table_schema = 'public'
ORDER BY table_name, ordinal_position;
SELECT conrelid, pg_get_constraintdef(oid) FROM pg_constraint
WHERE connamespace = 'public'::regnamespace ORDER BY conrelid, conname;
SELECT ARRAY(SELECT id FROM public.items ORDER BY id),
       ARRAY(SELECT id FROM public.empty ORDER BY id);
COMMIT;
SQL
}
source_state > "$work/before"
test "$(tail -1 "$work/before")" = '{1,2}|{}'
for name in archive bundle snapshot; do
    "${compose[@]}" run --rm -T --no-deps tests cat "/handoff/$name" > "$work/$name"
done
docker export "$guest" > "$work/root.tar"
(
    cd "$work"
    mkdir root
    truncate -s 3G disk
    fakeroot sh -ec 'tar --numeric-owner --same-owner -xf root.tar -C root
        install -m 0644 policy.json root/public/policy.json
        install -m 0600 archive bundle snapshot root/handoff/
        chown --reference=root/handoff root/handoff/*
        mkfs.ext4 -q -F -d root disk'
)
python3 tests/integration/power_cycle.py "$work"
source_state > "$work/after"
cmp -s "$work/before" "$work/after"
echo 'PASS source identity, fixture schema and rows including post-backup change preserved'
