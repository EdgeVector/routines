#!/usr/bin/env bash
# The app's own check on a real node: real writes (a run, a pause, a resume) and reads (status, logs, list) through the app's commands, with the output compared.
# The app keeps its state on disk, not in LastDB, so the check runs in a scratch home and needs no node socket.
# CI runs it as the installed app, from a checkout:
#   lastdb dev exec --as-app routines owner -- bash scripts/check-on-node.sh
set -euo pipefail
cd "$(dirname "$0")/.."

work="$(mktemp -d "${TMPDIR:-/tmp}/routines-check.XXXXXX")"
trap 'rm -rf "$work"' EXIT
# A home of its own: the check never touches the registry, the runs or the heartbeat log of the machine.
export HOME="$work/home"
export ROUTINES_HOME="$work/routines"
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

# One real run: it writes the run directory (meta.json, logs) and the heartbeat line under the scratch home.
"${app[@]}" run check-a --quiet > "$work/run.out" 2> "$work/run.err" || { cat "$work/run.err" >&2; fail "run check-a failed"; }

read_status() { # name: read the status of every routine into $work/<name>.json
  "${app[@]}" status --json > "$work/$1.json" 2> "$work/$1.err" || { cat "$work/$1.err" >&2; fail "status failed ($1)"; }
}

# 1. Read what the registry holds.
read_status read1
[ "$(jq -r '[.rows[].id] | sort | join(",")' "$work/read1.json")" = "check-a,check-b,check-c,check-d" ] || fail "status does not list the 4 routines"
[ "$(jq -r '.rows | map(select(.status == "paused")) | map(.id) | sort | join(",")' "$work/read1.json")" = "check-b,check-d" ] || fail "status shows other paused routines than the registry"

# 2. The run wrote its record, and the log reader finds it.
"${app[@]}" logs check-a --json > "$work/logs.json" 2> "$work/logs.err" || { cat "$work/logs.err" >&2; fail "logs check-a failed"; }
[ "$(jq -r '.runs | length' "$work/logs.json")" = "1" ] || fail "logs does not show the one run of check-a"
[ "$(jq -r '.meta.exitCode' "$work/logs.json")" = "0" ] || fail "the run of check-a did not exit 0"

# 3. A write of the registry: pause and resume rewrite the file, and status reads the change back.
"${app[@]}" pause check-a > /dev/null
read_status read2
[ "$(jq -r '.rows | map(select(.status == "paused")) | map(.id) | sort | join(",")' "$work/read2.json")" = "check-a,check-b,check-d" ] || fail "pause did not show in status"
[ "$(grep -c '"key":"status"' "$ROUTINES_HOME/registry-audit.log" || true)" -ge 1 ] || fail "pause left no line in the registry audit log"
"${app[@]}" resume check-a > /dev/null
read_status read3
[ "$(jq -r '.rows | map(select(.status == "paused")) | map(.id) | sort | join(",")' "$work/read3.json")" = "check-b,check-d" ] || fail "resume did not show in status"

# 4. A delete: a routine whose file leaves the registry leaves the status, and the others stay.
rm "$ROUTINES_HOME/registry/check-d.toml"
read_status read4
[ "$(jq -r '[.rows[].id] | sort | join(",")' "$work/read4.json")" = "check-a,check-b,check-c" ] || fail "the removed routine is still in status"

echo "check-on-node: ok (a run, a pause and a resume written; status and logs read back; a removed routine left the status)"
