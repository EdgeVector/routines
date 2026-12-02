#!/usr/bin/env bash
# The app's own check on a real node: writes and reads of the fleet status through the app's commands, with the output compared.
# Run it as the installed app, from a checkout:
#   lastdb dev exec --as-app routines owner -- bash scripts/check-on-node.sh
# The SDK finds the app socket from LASTDB_SOCKET_PATH, which `lastdb dev exec --as-app` sets.
set -euo pipefail
cd "$(dirname "$0")/.."

work="$(mktemp -d "${TMPDIR:-/tmp}/routines-check.XXXXXX")"
trap 'rm -rf "$work"' EXIT
# A home of its own: the check never touches the registry, the runs or the heartbeat log of the machine.
export HOME="$work/home"
export ROUTINES_HOME="$work/routines"
export ROUTINES_STATUS_SCHEMA_CONFIG="$work/state/status-schemas.json"
# The posture command is absent on purpose, so the posture reads as unknown and both commands say so.
export ROUTINES_SITUATIONS_CLI="$work/absent"
mkdir -p "$HOME" "$ROUTINES_HOME/registry"
app=(bun src/cli.ts)
fail() { echo "check-on-node: $*" >&2; exit 1; }

payload="$work/checksum-input.txt"
printf 'public routines check input\n' > "$payload"
write_routine() { # id status group
  cat > "$ROUTINES_HOME/registry/$1.toml" <<TOML
id = "$1"
prompt = "Calculate the checksum of the owned public input file."
harness = "codex"
model = "gpt-6"
pin = true
rrule = "FREQ=DAILY;BYHOUR=12;BYMINUTE=0;BYSECOND=0"
cwd = "$work"
status = "$2"
group = "$3"
gate_command = "shasum -a 256 $payload"
timeout_min = 1
TOML
}
write_routine check-a active dogfood
write_routine check-b paused dogfood
write_routine check-c active ops
write_routine check-d paused ops

# One real run, so the run summary record is written too.
"${app[@]}" run check-a --quiet > "$work/run.out" 2> "$work/run.err" || { cat "$work/run.err" >&2; fail "run check-a failed"; }

view() { # name: read the fleet view into $work/<name>.json
  "${app[@]}" read-status --json > "$work/$1.json" 2> "$work/$1.err" || { cat "$work/$1.err" >&2; fail "read-status failed ($1)"; }
}
publish() { # name
  "${app[@]}" publish-status --json > "$work/$1.json" 2> "$work/$1.err" || { cat "$work/$1.err" >&2; fail "publish-status failed ($1)"; }
}

# 1. Write, then read: the view holds exactly what the registry holds.
publish pub1
[ "$(jq -r '.rows | length' "$work/pub1.json")" = "4" ] || fail "publish-status did not take the 4 routines"
view read1
[ "$(jq -r '[.rows[].id] | sort | join(",")' "$work/read1.json")" = "check-a,check-b,check-c,check-d" ] || fail "read-status does not list the 4 routines"
[ "$(jq -r '.rows | map(select(.status == "paused")) | map(.id) | sort | join(",")' "$work/read1.json")" = "check-b,check-d" ] || fail "read-status shows other paused routines than the registry"
jq -e 'all(.rows[]; .sk == "\(.status)#\(.group_id)#\(.id)" and (.fleet_bucket | test("^routines#[0-9a-f]{2}$")))' "$work/read1.json" > /dev/null || fail "a row lost its range key or its bucket"
[ "$(jq -r '.summary | [.row_count, .active_count, .paused_count, .run_summary_count] | join(",")' "$work/read1.json")" = "4,2,2,1" ] || fail "the summary counts differ from the registry and the one run"
[ "$(jq -r '.summary.situations_ok' "$work/read1.json")" = "false" ] || fail "the absent posture command did not read as unknown"

# 2. A write of a changed record: pause and resume move the row to its other address.
"${app[@]}" pause check-a > /dev/null
publish pub2
view read2
[ "$(jq -r '.rows[] | select(.id == "check-a") | .sk' "$work/read2.json")" = "paused#dogfood#check-a" ] || fail "pause did not move check-a to the paused address"
[ "$(jq -r '.summary.paused_count' "$work/read2.json")" = "3" ] || fail "the summary did not count the paused routine"
"${app[@]}" resume check-a > /dev/null

# 3. A write of an unchanged fleet leaves the view as it was.
publish pub3
view read3
[ "$(jq -r '.rows[] | select(.id == "check-a") | .sk' "$work/read3.json")" = "active#dogfood#check-a" ] || fail "resume did not move check-a back"

# 4. A delete: a routine that leaves the registry leaves the view, and the others stay.
rm "$ROUTINES_HOME/registry/check-d.toml"
publish pub4
view read4
[ "$(jq -r '[.rows[].id] | sort | join(",")' "$work/read4.json")" = "check-a,check-b,check-c" ] || fail "the removed routine is still in the view"
[ "$(jq -r '.summary.row_count' "$work/read4.json")" = "3" ] || fail "the summary count did not drop"

echo "check-on-node: ok (4 routines written and read; pause, resume and delete moved the view as expected)"
