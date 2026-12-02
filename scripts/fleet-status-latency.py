#!/usr/bin/env python3
"""Hosted-CI comparison of actual Routines commands on the latest LastDB nightly, on `lastdb dev` nodes."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor


STATUS_SCHEMA = "routines/RoutineStatus"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def save(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Session:
    """One `lastdb dev` session: one owner node in a working directory of its own.

    Every call goes through the `lastdb` command or the SDK (scripts/node-probe.ts).
    The session is keyed by the working directory and the name, so every call uses both.
    """

    def __init__(self, name, work, probe):
        self.name, self.work, self.probe = name, work, probe
        self.app_environment = None

    def dev(self, *args, stdin=None, check=True, timeout=300):
        result = subprocess.run(["lastdb", "dev", "--session", self.name, *args], cwd=self.work, input=stdin,
            capture_output=True, text=True, timeout=timeout)
        require(result.returncode == 0 or not check,
            f"lastdb dev {args[0]} failed ({result.returncode}): {result.stderr.strip()[:2000]}")
        return result

    def status(self):
        return json.loads(self.dev("status", "--json").stdout)["nodes"][0]

    def up(self):
        self.dev("up", "--json")
        return self.wait_ready()

    def wait_ready(self):
        deadline = time.monotonic() + 120
        while True:
            node = self.status()
            if node["running"] and node["ready"]:
                self.app_environment = None
                return node
            require(time.monotonic() < deadline, "The node did not become ready")
            time.sleep(0.5)

    def install(self, checkout):
        # Places the schemas and the grant of this checkout's manifest, as the installer does.
        self.dev("install", "owner", str(checkout))

    def stop(self):
        self.dev("stop", "owner")

    def start(self):
        self.dev("start", "owner")
        return self.wait_ready()

    def down(self):
        self.dev("down", "--delete", check=False)

    def run(self, command, as_app=False, stdin=None, timeout=300, check=True):
        flags = ["--as-app", "routines"] if as_app else []
        return self.dev("exec", *flags, "owner", "--", *command, stdin=stdin, timeout=timeout, check=check)

    def app_env(self):
        # The environment `lastdb dev exec --as-app` gives an app: the app socket, the app id, its data directory.
        # The timed commands run with it directly, so the latency does not include the `lastdb` wrapper.
        if self.app_environment is None:
            raw = self.run(["env", "-0"], as_app=True).stdout
            pairs = (item.split("=", 1) for item in raw.split("\0") if "=" in item)
            self.app_environment = {key: value for key, value in pairs if key.startswith("LASTDB_") or key == "TMPDIR"}
            require("LASTDB_SOCKET_PATH" in self.app_environment and self.app_environment.get("LASTDB_APP") == "routines",
                "lastdb dev exec --as-app did not give the app socket and the app id")
        return self.app_environment

    def lastdb_json(self, *command):
        return json.loads(self.run(["lastdb", *command]).stdout)

    def read(self, reads):
        reply = self.run(["bun", str(self.probe), "read"], as_app=True, stdin=json.dumps(reads))
        return json.loads(reply.stdout)

    def schemas(self):
        return json.loads(self.run(["bun", str(self.probe), "schemas"]).stdout)


def validate_cleanup(receipt):
    require(receipt.get("phase") == "complete" and receipt.get("complete") is True
        and receipt.get("scope") == "already_deleted_records_in_active_main_and_cas_stores"
        and receipt.get("backup_copies_excluded") is True
        and receipt.get("live_cas_orphan_repair_included") is False
        and receipt.get("last_error") is None, f"cleanup lacks a scoped completion receipt: {receipt}")
    for name in ("main", "cas"):
        state = receipt[name]
        require(not (state["tiered_runs"] or state["merging_runs"] or state["held_retired_bytes"]),
            f"cleanup completed with unfinished {name} work")
        for measure in ("frontier", "generation"):
            key = name + "_" + measure
            require(receipt["completed_through"][key] >= receipt["target"][key], f"cleanup did not cover its {name} target")
    require(receipt.get("request_id") and receipt.get("completed_at") is not None,
        "cleanup lacks a durable request identity or completion time")


def finish_setup(session, output):
    # Setup reclamation is a one-time cost, outside the steady-state requests.
    # Writes are on disk when the node answers, so no flush comes first.
    receipt = session.lastdb_json("admin", "storage", "cleanup", "--wait", "--json")
    validate_cleanup(receipt)
    save(output / "setup-cleanup.json", receipt)


def record_keys_for(entry):
    keys = entry.get("record_keys")
    require(isinstance(keys, dict) and isinstance(keys.get("primary"), dict), "A manifest schema has no record_keys")
    return {"primary": dict(keys["primary"]), "alternates": {name: dict(value) for name, value in (keys.get("alternates") or {}).items()}}


def fleet_via(contract):
    # Reads of the fleet view go through the marked field.
    return contract["status"]["field_map"]["fleet_bucket"]


def bound_schema(owned, runtime, definition):
    if runtime in owned:
        return owned[runtime]
    wanted = definition.get("descriptive_name")
    matches = [schema for schema in owned.values()
        if schema.get("descriptive_name") == wanted or schema.get("name") == f"routines/{wanted}"]
    require(len(matches) == 1, "The publisher binding does not match one installed schema")
    return matches[0]


def installed_schemas(session, bindings, contract, output, phase):
    directory = session.schemas()
    save(output / f"installed-{phase}.json", directory)
    require(directory.get("ok") is True and isinstance(directory.get("schemas"), list),
        "The actual installed schema metadata is incomplete")
    owned = {schema["name"]: schema for schema in directory["schemas"] if schema.get("owner_app_id") == "routines"}
    canonical = {key: bound_schema(owned, runtime, contract[key]["definition"]) for key, runtime in bindings.items() if runtime}
    expected = {key for key, runtime in bindings.items() if runtime}
    require(set(canonical) == expected, "The publisher's actual schema bindings are incomplete")
    for key, schema in canonical.items():
        definition = contract[key]["definition"]
        identity = schema.get("identity_hash")
        require(isinstance(identity, str) and len(identity) == 64 and all(char in "0123456789abcdef" for char in identity)
            and schema.get("descriptive_name") == definition["descriptive_name"]
            and schema.get("schema_type") == definition["schema_type"]
            and schema.get("record_keys") == record_keys_for(definition)
            and set(schema.get("fields", [])) == set(definition["fields"])
            and all(schema.get(field) == definition[field] for field in ("field_types", "field_descriptions")),
            "An actual local definition differs from the published field definition")
    require(set(owned) == {schema["name"] for schema in canonical.values()}, "Setup retains an unexpected local schema")


def cli(args, binary, session, arm_dir, home, verb, *flags, allow_failure=False):
    environment = {key: value for key, value in os.environ.items()
        if not key.startswith(("ROUTINES_", "LASTDB", "FOLD", "SENTRY", "OBS_", "OTEL_"))
        and key not in ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")}
    absent = arm_dir / "posture-dependency-absent"
    require(not absent.exists(), "The explicitly absent posture dependency unexpectedly exists")
    output = args.current_output
    trace = output / "read-pages.jsonl"
    trace_offset = trace.stat().st_size if trace.exists() else 0
    call_id = f"{verb}-{time.perf_counter_ns()}"
    # The app socket, the app id and the app data directory are what `lastdb dev exec --as-app` gives the app.
    # HOME is a directory of the arm, so a run never writes the heartbeat log of the machine.
    environment.update(session.app_env())
    environment.update(HOME=str(arm_dir / "home"), ROUTINES_HOME=str(home),
        ROUTINES_STATUS_SCHEMA_CONFIG=str(home / "state/status-schemas.json"),
        ROUTINES_SITUATIONS_CLI=str(absent), LASTDB_SUPPRESS_RECOVERY_PHRASE="1",
        ROUTINES_STATUS_READ_TRACE_FILE=str(trace), ROUTINES_STATUS_READ_TRACE_ID=call_id)
    started = time.perf_counter_ns()
    result = subprocess.run([str(binary), verb, *flags], cwd=home, env=environment,
        capture_output=True, text=True, timeout=180)
    elapsed = (time.perf_counter_ns() - started) / 1e6
    pages = []
    if trace.exists():
        with trace.open() as stream:
            stream.seek(trace_offset)
            pages = [json.loads(line) for line in stream if line.strip()]
        require(all(page["call_id"] == call_id for page in pages), "The actual per-page evidence belongs to another CLI call")
    with (output / "commands.jsonl").open("a") as stream:
        stream.write(json.dumps({"verb": verb, "call_id": call_id, "elapsed_ms": elapsed, "exit_code": result.returncode,
            "hash_pages": len(pages), "continued_hash_pages": sum(page["cursor"] is not None or page["offset"] != 0 for page in pages),
            "page_statuses": sorted({page["status"] for page in pages if isinstance(page["status"], int)}),
            "pages_without_status": sum(page["status"] is None for page in pages)}) + "\n")
    if result.returncode:
        (output / f"failed-{verb}.stderr").write_text(result.stderr[:65536])
        if verb == "read-status":
            # Repeat only the actual failed read on the same live node, through the SDK.
            # Keep its real batch item statuses before normal cleanup; no data changes.
            try:
                limit = max(1, min(128, 5000 // (16 * (1 + 2 * len(args.contract["status"]["definition"]["fields"])))))
                reads = [{"schema": STATUS_SCHEMA,
                    "range": {"hash": f"routines#{bucket:02x}"},
                    "via": fleet_via(args.contract), "limit": limit} for bucket in range(16)]
                save(output / "failed-native-read.json", {"reads": reads, "actual_reply": session.read(reads)})
                save(output / "failed-read-node-status.json", session.lastdb_json("status", "--json"))
            except Exception as error:
                save(output / "failed-native-read-diagnostic.json", {"error": str(error)})
    require(result.returncode == 0 or allow_failure, f"Actual Routines {verb} failed; see its retained error")
    return result, elapsed


def call_json(args, binary, session, arm_dir, home, verb, *flags):
    result, elapsed = cli(args, binary, session, arm_dir, home, verb, *flags, "--json")
    return json.loads(result.stdout), elapsed


def cloud_off(session, output, phase):
    # Explicit off is `lastdb status --json` cloud_sync: no connection, no payment hold, no error, no cloud environment.
    reported = session.lastdb_json("status", "--json")
    status = reported.get("cloud_sync") if isinstance(reported, dict) else None
    require(isinstance(status, dict)
        and status.get("connected") is False
        and status.get("payment_hold") is False
        and status.get("last_error") is None
        and status.get("environment") is None,
        "Cloud sync is not explicitly off; no app operations continue")
    save(output / f"cloud-off-{phase}.json", status)


def registry(home, records):
    directory = home / "registry"
    directory.mkdir(parents=True)
    payload = home / "checksum-input.txt"
    payload.write_text("public routines CI checksum input\n" * 64)
    for index in range(records):
        identifier = f"ci-routine-{index:06d}"
        # These are actual app configuration files. The product parses them,
        # computes status, and executes the real checksum command through its gate.
        values = {"id": identifier, "prompt": "Calculate the checksum of the owned public input file.",
            "harness": "codex", "model": "gpt-6", "pin": True, "rrule": "FREQ=DAILY;BYHOUR=12;BYMINUTE=0;BYSECOND=0",
            "cwd": str(home), "status": "active" if index % 2 == 0 else "paused", "group": "dogfood",
            "gate_command": "shasum -a 256 " + shlex.quote(str(payload)), "timeout_min": 1}
        (directory / f"{identifier}.toml").write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in values.items()) + "\n")
    return {f"ci-routine-{index:06d}" for index in range(records)}


def run_keys(home):
    runs = home / "runs"
    if not runs.exists():
        return []
    # Two fixed levels: routine IDs and the product's actual run directories.
    return sorted((directory.name, run.name) for directory in runs.iterdir() if directory.is_dir()
        for run in directory.iterdir() if run.is_dir() and (run / "meta.json").is_file())


def publication(value, expected):
    require({row["id"] for row in value["rows"]} == expected and len(value["rows"]) == len(expected),
        "The actual collector returned incomplete or duplicate registry membership")
    snapshot = value["snapshot"]
    require(snapshot["situations_ok"] == "false" and "ENOENT" in snapshot["situations_error"],
        "The actual absent posture dependency did not remain an ENOENT and unknown posture")
    require(value["fleetSummary"]["situations_ok"] == "false" and "ENOENT" in value["fleetSummary"]["situations_error"],
        "The fleet marker hides the actual posture error")


def view(value, expected):
    rows = value["rows"]
    require(len(rows) == len(expected) and {row["id"] for row in rows} == expected, "The complete fleet view membership differs")
    require([row["sk"] for row in rows] == sorted(row["sk"] for row in rows), "The complete fleet range order differs")
    for row in rows:
        require(row["sk"] == f"{row['status']}#{row['group_id']}#{row['id']}", "The alternate range order changed")
        bucket = hashlib.sha256(row["id"].encode()).digest()[0] % 16
        require(row["fleet_bucket"] == f"routines#{bucket:02x}", "The stable fleet bucket changed")
    require(value["summary"]["row_count"] == str(len(expected)), "The summary count differs")
    require(value["summary"]["situations_ok"] == "false" and "ENOENT" in value["summary"]["situations_error"],
        "The reader hides the actual unknown posture")
    return rows


def unwrapped(value):
    return value["value"] if isinstance(value, dict) and set(value) == {"value"} else value


# Record keys are explicit addresses. These fields still store the same coordinates.
PRIMARY_LOCAL = {"status": "id", "fleetSummary": "fleet_id", "runSummaryV2": "id"}
RANGE_LOCAL = {"runSummaryV2": "stamp"}
STATUS_LOCAL = ("fleet_bucket", "sk", "status", "group_id", "id")


def stored_key_fields(key, contract):
    names = contract[key]["field_map"]
    hash_wire = names[PRIMARY_LOCAL[key]]
    range_local = RANGE_LOCAL.get(key)
    range_wire = names[range_local] if range_local else None
    required = {hash_wire}
    if range_wire:
        required.add(range_wire)
    if key == "status":
        required.update(names[local] for local in STATUS_LOCAL)
    return required, hash_wire, range_wire


def read_pages(session, reads):
    results = session.read(reads)
    require(isinstance(results, list) and len(results) == len(reads), "The record read batch is incomplete")
    for result in results:
        require(isinstance(result, dict) and not result.get("error")
                and isinstance(result.get("records"), list) and "next_cursor" in result
                and (result["next_cursor"] is None or isinstance(result["next_cursor"], str) and result["next_cursor"]),
                "A record page is incomplete")
        for row in result["records"]:
            require(isinstance(row, dict) and isinstance(row.get("record"), dict)
                    and isinstance(row.get("key"), dict)
                    and isinstance(row.get("revision"), str) and re.fullmatch(r"[a-f0-9]{64}", row["revision"])
                    and "file" in row and (row["file"] is None or isinstance(row["file"], dict)),
                    "A record page returned an invalid record")
    return results


def snapshot(session, output, bindings, contract, coordinates):
    reads = [{"schema": bindings[key], "key": {"hash": address, "range": range_value}, "limit": 2}
             for key, address, range_value in coordinates]
    observed = {}
    for start in range(0, len(reads), 64):
        batch = reads[start:start + 64]
        for offset, item in enumerate(read_pages(session, batch)):
            key, address, range_value = coordinates[start + offset]
            if item["next_cursor"] is not None or len(item["records"]) > 1:
                # Keep the node's answer. Without it the failure names no cause.
                save(output / "failed-known-key-snapshot.json", {"coordinate": [key, address, range_value],
                    "read": batch[offset], "actual_result": item})
                raise RuntimeError("A known-key snapshot is unresolved or ambiguous; see failed-known-key-snapshot.json")
            identity = json.dumps([key, address, range_value])
            if not item["records"]:
                observed[identity] = None
                continue
            row = item["records"][0]
            require(row.get("key") == {"hash": address, "range": range_value}, "A known-key snapshot returned different primary coordinates")
            declared, present = set(contract[key]["definition"]["fields"]), set(row["record"])
            required, hash_wire, range_wire = stored_key_fields(key, contract)
            if not required <= present or not present <= declared:
                save(output / "failed-known-key-snapshot.json", {"coordinate": [key, address, range_value],
                    "read": batch[offset], "actual_result": item,
                    "missing_required_fields": sorted(required - present), "unexpected_fields": sorted(present - declared)})
                raise RuntimeError(f"Actual {key} record lacks required key fields or returns undeclared fields; see failed-known-key-snapshot.json")
            values = {field: unwrapped(value) for field, value in row["record"].items()}
            require(all(value is None or isinstance(value, str) for value in values.values()) and
                all(isinstance(values[field], str) and values[field] for field in required), "A value type or required key field differs")
            require(values[hash_wire] == address and
                (range_value is None or values[range_wire] == range_value), "A stored primary field differs from its actual coordinates")
            # Preserve the durable revision, attached file and optional field presence.
            observed[identity] = {"values_sha256": digest(values), "value_bytes": sum(len(json.dumps(value, ensure_ascii=False).encode()) for value in values.values()),
                "present_fields": sorted(present), "absent_fields": sorted(declared - present),
                "null_fields": sorted(field for field, value in values.items() if value is None),
                "revision": row["revision"], "file": row["file"]}
    return observed


def field_volume(observed, contract):
    volume = {key: {field: {"present": 0, "absent": 0, "null": 0} for field in item["definition"]["fields"]}
        for key, item in contract.items()}
    for coordinate, state in observed.items():
        if state is None:
            continue
        key = json.loads(coordinate)[0]
        for presence in ("present", "absent", "null"):
            for field in state[presence + "_fields"]:
                volume[key][field][presence] += 1
    return volume


def native_pages(session, binding, contract, expected_rows):
    names = contract["status"]["field_map"]
    observed = []
    pending = [{"hash": f"routines#{bucket:02x}", "cursor": None, "previous": None, "seen": set()} for bucket in range(16)]
    for _ in range(10000):
        reads = [{"schema": binding, "range": {"hash": state["hash"]}, "via": fleet_via(contract), "limit": 7,
                  **({"cursor": state["cursor"]} if state["cursor"] is not None else {})} for state in pending]
        remaining = []
        for state, reply in zip(pending, read_pages(session, reads)):
            for row in reply["records"]:
                values = {local: unwrapped(row["record"][wire]) for local, wire in names.items()}
                require(row["key"] == {"hash": values["id"], "range": None}
                    and values["fleet_bucket"] == state["hash"], "A native result changed its primary or alternate coordinates")
                require(state["previous"] is None or state["previous"] < values["sk"], "A native page repeated or reversed a range key")
                state["previous"] = values["sk"]
                observed.append(values)
            cursor = reply["next_cursor"]
            if cursor is not None:
                require(cursor not in state["seen"], "An opaque native cursor failed to advance")
                state["seen"].add(cursor)
                state["cursor"] = cursor
                remaining.append(state)
        pending = remaining
        if not pending:
            break
    else:
        raise RuntimeError("Native fleet continuation exceeded its finite page bound")
    require(sorted(observed, key=lambda row: row["id"]) == sorted(expected_rows, key=lambda row: row["id"]),
        "Native continuation returned different complete field values")
    return {"logical_records": len(observed), "field_values": sum(len(row) for row in observed), "value_bytes": sum(len(value.encode()) for row in observed for value in row.values())}


def measure(args, binary, session, arm_dir, home, expected):
    samples = {"publish_unchanged": [], "read_complete": [], "publish_changed": []}
    for _ in range(args.samples):
        value, elapsed = call_json(args, binary, session, arm_dir, home, "publish-status")
        publication(value, expected)
        samples["publish_unchanged"].append(elapsed)
        value, elapsed = call_json(args, binary, session, arm_dir, home, "read-status")
        rows = view(value, expected)
        samples["read_complete"].append(elapsed)
    changed = sorted(expected)[0]
    for index in range(args.samples):
        cli(args, binary, session, arm_dir, home, "pause" if index % 2 == 0 else "resume", changed)
        value, elapsed = call_json(args, binary, session, arm_dir, home, "publish-status")
        publication(value, expected)
        samples["publish_changed"].append(elapsed)
        value, _ = call_json(args, binary, session, arm_dir, home, "read-status")
        rows = view(value, expected)
        require(next(row for row in rows if row["id"] == changed)["status"] == ("paused" if index % 2 == 0 else "active"),
            "A primary mutation did not update its fleet address")
    return samples, rows


def arm(args, contract, label, pair):
    output = args.output / f"pair-{pair}-{label}"
    output.mkdir()
    args.contract = contract
    binary = args.control_binary if label == "control" else args.candidate_binary
    # One session for each arm. `before` is the pull request base, `after` the candidate.
    session = Session(f"{'before' if label == 'control' else 'after'}-{pair}", args.work, args.candidate / "scripts/node-probe.ts")
    # The arm's own directories: the registry, the runs and a home for the command.
    arm_dir = args.work / f"arm-{pair}-{label}"
    (arm_dir / "home").mkdir(parents=True)
    args.current_output = output
    try:
        node = session.up()
        args.node_build = node["build"]
        require("-nightly." in str(node["build"]) and f".g{args.daemon_revision[:9]}" in str(node["build"]),
            "The actual daemon version is not the nightly of the selected revision")
        cloud_off(session, output, "start")
        # The installer's two steps from this arm's own checkout: place its schemas, register its access.
        session.install(args.control if label == "control" else args.candidate)
        home = arm_dir / "routines"
        expected = registry(home, args.records)
        setup = binary
        # Run real checksum routines. These completed histories come from the
        # product runner, never handcrafted run metadata or collector responses.
        for identifier in sorted(expected)[:4]:
            cli(args, setup, session, arm_dir, home, "run", identifier, "--quiet")
        published, _ = call_json(args, setup, session, arm_dir, home, "publish-status")
        save(output / "publication.json", published)
        publication(published, expected)
        read, _ = call_json(args, setup, session, arm_dir, home, "read-status")
        rows = view(read, expected)
        bindings = published["schemaHashes"]
        installed_schemas(session, bindings, contract, output, "published")
        histories = run_keys(home)
        coordinates = [("status", identifier, None) for identifier in sorted(expected)]
        coordinates += [("fleetSummary", "routines", None)]
        coordinates += [("runSummaryV2", identifier, stamp) for identifier, stamp in histories]
        before = snapshot(session, output, bindings, contract, coordinates)
        require(all(value is not None for value in before.values()), "An actual published record is absent before reopen")
        save(output / "before-records.json", before)
        save(output / "before-field-volume.json", field_volume(before, contract))
        finish_setup(session, output)
        cloud_off(session, output, "before-reopen")
        session.stop()
        session.start()
        cloud_off(session, output, "reopened")
        reopened = snapshot(session, output, bindings, contract, coordinates)
        require(reopened == before, "The actual reopen changed values, record metadata, or membership")
        save(output / "reopened-records.json", reopened)
        # Normal publication refreshes the digest marker once before any timed native reader request.
        published, _ = call_json(args, binary, session, arm_dir, home, "publish-status")
        publication(published, expected)
        samples, rows = measure(args, binary, session, arm_dir, home, expected)
        changed = sorted(expected)[0]
        volume = native_pages(session, bindings["status"], contract, rows)
        removed = changed
        (home / "registry" / f"{removed}.toml").unlink()
        expected.remove(removed)
        value, _ = call_json(args, binary, session, arm_dir, home, "publish-status")
        publication(value, expected)
        value, _ = call_json(args, binary, session, arm_dir, home, "read-status")
        rows = view(value, expected)
        require(snapshot(session, output, bindings, contract, [("status", removed, None)])[json.dumps(["status", removed, None])] is None,
            "A normal stale primary deletion left the record visible")
        native_pages(session, bindings["status"], contract, rows)
        removed_runs = [("runSummaryV2", identifier, stamp) for identifier, stamp in histories if identifier == removed]
        require(snapshot(session, output, bindings, contract, removed_runs) == {key: before[key] for key in
            (json.dumps([kind, identifier, stamp]) for kind, identifier, stamp in removed_runs)},
            "A status deletion changed the separate retained run records")
        changed = sorted(expected)[0]
        # Exercise the unchanged default retention policy through actual runs.
        for _ in range(101):
            cli(args, binary, session, arm_dir, home, "run", changed, "--quiet")
        all_runs = run_keys(home)
        value, _ = call_json(args, binary, session, arm_dir, home, "publish-status", "--runs", "200")
        publication(value, expected)
        selected = [(identifier, stamp) for identifier, stamp in all_runs if identifier == changed]
        require(len(selected) >= 102, "The real run history does not cross the default retention bound")
        retained = snapshot(session, output, bindings, contract, [("runSummaryV2", identifier, stamp) for identifier, stamp in selected])
        expected_stamps = {stamp for _, stamp in selected[-100:]}
        require(all((value is not None) == (json.loads(key)[2] in expected_stamps) for key, value in retained.items()),
            "The actual run-retention result differs from its 100-record bound")
        cloud_off(session, output, "final")
        finish_setup(session, output)
        session.stop()
        session.start()
        cloud_off(session, output, "final-reopen")
        value, _ = call_json(args, binary, session, arm_dir, home, "read-status")
        view(value, expected)
        require(snapshot(session, output, bindings, contract, [("runSummaryV2", identifier, stamp) for identifier, stamp in selected]) == retained,
            "Run-retention values or record metadata differ after the second actual reopen")
        save(output / "retention-records.json", retained)
        save(output / "samples.json", samples)
        result = {"label": label, "pair": pair, "samples": samples, "volume": volume,
            "initial_logical_records": len(before), "posture": "unknown: real ENOENT from explicit absent dependency",
            "cloud_sync": "off at every phase", "owned_setup": True, "node_build": args.node_build,
            "current_status_primary_and_alternate_delete": True, "actual_run_retention_and_reopen": True}
        save(output / "result.json", result)
        return result
    finally:
        session.down()


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("candidate", "control", "control-binary", "candidate-binary", "work", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("candidate-revision", "control-revision", "daemon-revision"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--records", type=int, default=256)
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    require(os.environ.get("GITHUB_ACTIONS") == "true", "This operational comparison runs only in hosted CI")
    require(128 <= args.records <= 4096 and 16 <= args.samples <= 100, "The comparison volume or sample count is outside its finite bound")
    args.output.mkdir(parents=True)
    # Every `lastdb dev` call of this run uses this one working directory: a session is keyed by it and its name.
    args.work.mkdir(parents=True)
    lastdb = shutil.which("lastdb")
    require(lastdb is not None, "The lastdb command is not on PATH")
    source = '''import {SCHEMAS,canonicalDefinition,definitionIdentity,fieldRules} from "./src/status-schema.ts";
console.log(JSON.stringify(Object.fromEntries(Object.keys(SCHEMAS).map(key=>[key,{identity:definitionIdentity(canonicalDefinition(key)),definition:canonicalDefinition(key),field_map:Object.fromEntries(Object.entries(fieldRules(key)).map(([field,[name]])=>[field,name]))}]))));'''
    contracts = {label: json.loads(subprocess.check_output(["bun", "--eval", source], cwd=checkout, text=True))
        for label, checkout in (("candidate", args.candidate), ("control", args.control))}
    summary = {"complete": False, "candidate_revision": args.candidate_revision,
        "control_revision": args.control_revision, "daemon_revision": args.daemon_revision,
        "records": args.records, "samples_per_operation_per_arm": args.samples,
        "scope": "publication/lookup with the real posture dependency absent; PR-base control; no generic-field migration proof",
        "program_sha256": {**{key: file_hash(getattr(args, key)) for key in ("control_binary", "candidate_binary")}, "lastdb": file_hash(Path(lastdb))}, "arms": []}
    try:
        for pair, order in enumerate((("control", "candidate"), ("candidate", "control"))):
            for label in order:
                summary["arms"].append(arm(args, contracts[label], label, pair))
        rows = []
        for operation in ("publish_unchanged", "read_complete", "publish_changed"):
            before = [arm for arm in summary["arms"] if arm["label"] == "control"]
            after = [arm for arm in summary["arms"] if arm["label"] == "candidate"]
            require(len(before) == len(after) == 2, "The comparison lacks balanced AB/BA pairs")
            for name, fraction in (("p50", 0.5), ("p95", 0.95)):
                old = statistics.median(percentile(arm["samples"][operation], fraction) for arm in before)
                new = statistics.median(percentile(arm["samples"][operation], fraction) for arm in after)
                rows.append({"operation": operation, "percentile": name, "before_ms": old, "after_ms": new, "change_percent": (new / old - 1) * 100})
        summary["rows"], summary["complete"] = rows, True
        lines = ["## Routines publication and lookup latency", "", summary["scope"], "",
            "Both balanced orders passed actual CLI operations on `lastdb dev` nodes, one fresh node for each arm. Cloud sync stayed off.",
            f"Every arm ran on the latest prebuilt LastDB nightly (source {args.daemon_revision}, build {args.node_build}).",
            "The control is the pull request base. Both arms run owned setup and native fleet reads.",
            "Both arms use the same optional page trace. Latency includes the trace cost and every cursor page.",
            "read-pages.jsonl retains actual page statuses/selectors/cursors; commands.jsonl links each CLI call to its page count and elapsed time.",
            "Record metadata, optional field absence/null, values, complete membership, native order, deletion, retention, and reopen checks passed.",
            "This does not prove nominal live posture collection, invalid generic-name conversion, or recipient delivery.", "",
            "| Operation | Percentile | PR base ms | Candidate ms | Change |", "|---|---|---:|---:|---:|"]
        lines += [f"| {row['operation']} | {row['percentile']} | {row['before_ms']:.3f} | {row['after_ms']:.3f} | {row['change_percent']:+.1f}% |" for row in rows]
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
            stream.write("\n".join(lines) + "\n")
    finally:
        if getattr(args, "node_build", None) is not None:
            summary["node_build"] = args.node_build
        save(args.output / "comparison.json", summary)


if __name__ == "__main__":
    main()
