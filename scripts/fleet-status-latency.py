#!/usr/bin/env python3
"""Hosted-CI comparison of actual Routines commands and owned setup on the latest LastDB nightly."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def save(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def nightly_node(Node):
    class NightlyNode(Node):
        # The lastdb node helper accepts only its own "bench-<revision>" builds. A prebuilt nightly
        # reports "<core>-nightly.<date>.g<oid9>", so this replaces that one check and keeps every
        # other start step. Valid only with workers=0: start() skips its worker check after the error.
        def start(self):
            require(not self.workers, "The nightly start check does not verify a worker count")
            try:
                super().start()
            except RuntimeError as error:
                if "differs from the selected revision" not in str(error) or self.process is None or self.process.poll() is not None:
                    raise
            reported = json.dumps(json.loads((self.output / "version.json").read_text()))
            require("-nightly." in reported and f".g{self.revision[:9]}" in reported,
                "The actual daemon version is not the nightly of the selected revision")
    return NightlyNode


def finish_setup(node, output, cleanup):
    # Setup reclamation is a one-time cost, outside the steady-state requests.
    flushed = node.call("/api/db/flush", {})[0]
    require(flushed.get("durable") is True, "The app setup lacks a durable flush")
    save(output / "setup-cleanup.json", cleanup.request_and_wait(node))


def record_keys_for(entry):
    # Current LastDB owned schemas take explicit record_keys. A pull-request-base
    # manifest still has field-derived key and alternate_keys. Translate that
    # shape so placement matches the installer. Product code does not declare.
    existing = entry.get("record_keys")
    if isinstance(existing, dict) and isinstance(existing.get("primary"), dict):
        return {"primary": dict(existing["primary"]),
            "alternates": {name: dict(value) for name, value in (existing.get("alternates") or {}).items()}}
    key = entry.get("key") if isinstance(entry.get("key"), dict) else None
    require(key is not None, "A manifest schema has no record_keys")
    primary = {"kind": "hash_range", "range_type": "String"} if key.get("range_field") else {"kind": "hash"}
    alternates = {name: {"kind": "hash_range", "range_type": "String"} for name in (entry.get("alternate_keys") or {})}
    return {"primary": primary, "alternates": alternates}


def fleet_via(contract):
    # A manifest with marked fields reads through the field; a base arm from before the move names by_fleet.
    status = contract["status"]
    return status["field_map"]["fleet_bucket"] if status["definition"].get("field_keys") else "by_fleet"


def place_app_schemas(node, checkout):
    # The app no longer declares schemas. Place them the way the installer does,
    # through the owner socket, from this arm's manifest.
    manifest = json.loads((Path(checkout) / "lastdb-app.json").read_text())
    app_id = manifest.get("app_id")
    schemas = manifest.get("schemas")
    require(app_id == "routines" and isinstance(schemas, list) and schemas, "lastdb-app.json does not list routines schemas")
    for entry in schemas:
        schema = dict(entry)
        retention = schema.pop("retention", None)
        schema.pop("key", None)
        schema.pop("alternate_keys", None)
        schema["record_keys"] = record_keys_for(entry)
        body = {"app_id": app_id, "schema": schema}
        if retention is not None:
            body["retention"] = retention
        node.call("/api/apps/declare-schema", body)


def bound_schema(owned, runtime, definition):
    if runtime in owned:
        return owned[runtime]
    wanted = definition.get("descriptive_name")
    matches = [schema for schema in owned.values()
        if schema.get("descriptive_name") == wanted or schema.get("name") == f"routines/{wanted}"]
    require(len(matches) == 1, "The publisher binding does not match one installed schema")
    return matches[0]


def installed_schemas(node, bindings, contract, output, phase):
    # Schema listing rejects include_counts and no longer returns record totals.
    directory = node.call("/api/schemas?include_full=true")[0]
    save(output / f"installed-{phase}.json", directory)
    require(directory.get("ready") is True and directory.get("full_included") is True,
        "The actual installed schema metadata is incomplete")
    owned = {schema["name"]: schema for schema in directory.get("schemas", []) if schema.get("owner_app_id") == "routines"}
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
        require(not schema.get("transform_fields"), "A native runtime has transform fields")
    require(set(owned) == {schema["name"] for schema in canonical.values()}, "Setup retains an unexpected local schema")
    field_keys = [field_key for schema in canonical.values() for field_key in schema.get("field_key_ids", {}).values()]
    require(len(set(field_keys)) == len(field_keys), "Two native schemas share a field key")


def cli(args, binary, node, home, verb, *flags, allow_failure=False):
    environment = {key: value for key, value in os.environ.items()
        if not key.startswith(("ROUTINES_", "LASTDB", "FOLD", "SENTRY", "OBS_", "OTEL_"))
        and key not in ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")}
    absent = node.root / "posture-dependency-absent"
    require(not absent.exists(), "The explicitly absent posture dependency unexpectedly exists")
    trace = node.output / "read-pages.jsonl"
    trace_offset = trace.stat().st_size if trace.exists() else 0
    call_id = f"{verb}-{time.perf_counter_ns()}"
    environment.update(ROUTINES_HOME=str(home), ROUTINES_LASTDB_SOCKET=str(node.socket),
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
    with (node.output / "commands.jsonl").open("a") as stream:
        stream.write(json.dumps({"verb": verb, "call_id": call_id, "elapsed_ms": elapsed, "exit_code": result.returncode,
            "hash_pages": len(pages), "continued_hash_pages": sum(page["cursor"] is not None or page["offset"] != 0 for page in pages),
            "page_statuses": sorted({page["status"] for page in pages if isinstance(page["status"], int)}),
            "pages_without_status": sum(page["status"] is None for page in pages)}) + "\n")
    if result.returncode:
        (node.output / f"failed-{verb}.stderr").write_text(result.stderr[:65536])
        if verb == "read-status":
            # Repeat only the actual failed read on the same owned live node.
            # Keep its real batch item statuses before normal cleanup; no data changes.
            try:
                configured = json.loads((home / "state/status-schemas.json").read_text())
                limit = max(1, min(128, 5000 // (16 * (1 + 2 * len(args.contract["status"]["definition"]["fields"])))))
                reads = [{"schema": configured["schemas"]["status"]["runtime"],
                    "range": {"hash": f"routines#{bucket:02x}"},
                    "via": fleet_via(args.contract), "limit": limit} for bucket in range(16)]
                save(node.output / "failed-native-read.json", {"reads": reads, "actual_reply": node.call("/v1/read", {"reads": reads})[0]})
                save(node.output / "failed-read-node-status.json", node.call("/api/status")[0])
            except Exception as error:
                save(node.output / "failed-native-read-diagnostic.json", {"error": str(error)})
    require(result.returncode == 0 or allow_failure, f"Actual Routines {verb} failed; see its retained error")
    return result, elapsed


def call_json(args, binary, node, home, verb, *flags):
    result, elapsed = cli(args, binary, node, home, verb, *flags, "--json")
    return json.loads(result.stdout), elapsed


def cloud_off(node, phase):
    # Explicit off is GET /api/status cloud_sync: no connection, no accepted-write capture, no transfer.
    body = node.call("/api/status")[0]
    reported = body.get("status") if isinstance(body, dict) else None
    status = reported.get("cloud_sync") if isinstance(reported, dict) else None
    require(isinstance(status, dict)
        and status.get("connected") is False
        and status.get("captures_accepted") is False
        and status.get("payment_hold") is False
        and status.get("last_error") is None
        and status.get("environment") is None
        and status.get("databases") == {},
        "Cloud sync is not explicitly off; no app operations continue")
    save(node.output / f"cloud-off-{phase}.json", status)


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


def read_pages(node, reads):
    reply = node.call("/v1/read", {"reads": reads})[0]
    results = reply.get("results")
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


def snapshot(node, bindings, contract, coordinates):
    reads = [{"schema": bindings[key], "key": {"hash": address, "range": range_value}, "limit": 2}
             for key, address, range_value in coordinates]
    observed = {}
    for start in range(0, len(reads), 64):
        batch = reads[start:start + 64]
        for offset, item in enumerate(read_pages(node, batch)):
            key, address, range_value = coordinates[start + offset]
            if item["next_cursor"] is not None or len(item["records"]) > 1:
                # Keep the node's answer. Without it the failure names no cause.
                save(node.output / "failed-known-key-snapshot.json", {"coordinate": [key, address, range_value],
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
                save(node.output / "failed-known-key-snapshot.json", {"coordinate": [key, address, range_value],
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


def native_pages(node, binding, contract, expected_rows):
    names = contract["status"]["field_map"]
    observed = []
    pending = [{"hash": f"routines#{bucket:02x}", "cursor": None, "previous": None, "seen": set()} for bucket in range(16)]
    for _ in range(10000):
        reads = [{"schema": binding, "range": {"hash": state["hash"]}, "via": fleet_via(contract), "limit": 7,
                  **({"cursor": state["cursor"]} if state["cursor"] is not None else {})} for state in pending]
        remaining = []
        for state, reply in zip(pending, read_pages(node, reads)):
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


def measure(args, binary, node, home, expected):
    samples = {"publish_unchanged": [], "read_complete": [], "publish_changed": []}
    for _ in range(args.samples):
        value, elapsed = call_json(args, binary, node, home, "publish-status")
        publication(value, expected)
        samples["publish_unchanged"].append(elapsed)
        value, elapsed = call_json(args, binary, node, home, "read-status")
        rows = view(value, expected)
        samples["read_complete"].append(elapsed)
    changed = sorted(expected)[0]
    for index in range(args.samples):
        cli(args, binary, node, home, "pause" if index % 2 == 0 else "resume", changed)
        value, elapsed = call_json(args, binary, node, home, "publish-status")
        publication(value, expected)
        samples["publish_changed"].append(elapsed)
        value, _ = call_json(args, binary, node, home, "read-status")
        rows = view(value, expected)
        require(next(row for row in rows if row["id"] == changed)["status"] == ("paused" if index % 2 == 0 else "active"),
            "A primary mutation did not update its fleet address")
    return samples, rows


def arm(args, Node, finish_setup, contract, label, pair):
    output = args.output / f"pair-{pair}-{label}"
    output.mkdir()
    args.contract = contract
    binary = args.control_binary if label == "control" else args.candidate_binary
    node = Node(args.daemon, args.daemon_revision, output, temporary_directory=Path(os.environ["RUNNER_TEMP"]).resolve(),
        environment={"ENVIRONMENT": args.schema_environment, "EXEMEM_ENV": args.schema_environment,
            "LASTDB_SELF_METRICS_TO_DB": "false", "LASTDB_BYTE_BACKUP_V2_ENABLED": "false", "LASTDB_TTL_SWEEP": "0"})
    try:
        node.start()
        version_body = node.call("/api/version")[0]
        args.node_api_version = version_body.get("api_version") if isinstance(version_body, dict) else None
        require(isinstance(args.node_api_version, int) and args.node_api_version >= 40,
            "The hosted operation requires the API 40 batched record contract")
        cloud_off(node, "start")
        place_app_schemas(node, args.control if label == "control" else args.candidate)
        home = node.root / "routines"
        expected = registry(home, args.records)
        setup = binary
        installed, _ = call_json(args, setup, node, home, "init-status")
        require(set(installed["schemas"]) == {"status", "runSummaryV2", "fleetSummary"},
            "Fresh setup created a duplicate record type")
        # Run real checksum routines. These completed histories come from the
        # product runner, never handcrafted run metadata or collector responses.
        for identifier in sorted(expected)[:4]:
            cli(args, setup, node, home, "run", identifier, "--quiet")
        published, _ = call_json(args, setup, node, home, "publish-status")
        save(output / "publication.json", published)
        publication(published, expected)
        read, _ = call_json(args, setup, node, home, "read-status")
        rows = view(read, expected)
        bindings = published["schemaHashes"]
        installed_schemas(node, bindings, contract, output, "published")
        histories = run_keys(home)
        coordinates = [("status", identifier, None) for identifier in sorted(expected)]
        coordinates += [("fleetSummary", "routines", None)]
        coordinates += [("runSummaryV2", identifier, stamp) for identifier, stamp in histories]
        before = snapshot(node, bindings, contract, coordinates)
        require(all(value is not None for value in before.values()), "An actual published record is absent before reopen")
        save(output / "before-records.json", before)
        save(output / "before-field-volume.json", field_volume(before, contract))
        finish_setup(node, output)
        cloud_off(node, "before-reopen")
        node.stop()
        node.start()
        cloud_off(node, "reopened")
        reopened = snapshot(node, bindings, contract, coordinates)
        require(reopened == before, "The actual reopen changed values, record metadata, or membership")
        save(output / "reopened-records.json", reopened)
        # Normal publication refreshes the digest marker once before any timed native reader request.
        published, _ = call_json(args, binary, node, home, "publish-status")
        publication(published, expected)
        samples, rows = measure(args, binary, node, home, expected)
        changed = sorted(expected)[0]
        volume = native_pages(node, bindings["status"], contract, rows)
        removed = changed
        (home / "registry" / f"{removed}.toml").unlink()
        expected.remove(removed)
        value, _ = call_json(args, binary, node, home, "publish-status")
        publication(value, expected)
        value, _ = call_json(args, binary, node, home, "read-status")
        rows = view(value, expected)
        require(snapshot(node, bindings, contract, [("status", removed, None)])[json.dumps(["status", removed, None])] is None,
            "A normal stale primary deletion left the record visible")
        native_pages(node, bindings["status"], contract, rows)
        removed_runs = [("runSummaryV2", identifier, stamp) for identifier, stamp in histories if identifier == removed]
        require(snapshot(node, bindings, contract, removed_runs) == {key: before[key] for key in
            (json.dumps([kind, identifier, stamp]) for kind, identifier, stamp in removed_runs)},
            "A status deletion changed the separate retained run records")
        changed = sorted(expected)[0]
        # Exercise the unchanged default retention policy through actual runs.
        for _ in range(101):
            cli(args, binary, node, home, "run", changed, "--quiet")
        all_runs = run_keys(home)
        value, _ = call_json(args, binary, node, home, "publish-status", "--runs", "200")
        publication(value, expected)
        selected = [(identifier, stamp) for identifier, stamp in all_runs if identifier == changed]
        require(len(selected) >= 102, "The real run history does not cross the default retention bound")
        retained = snapshot(node, bindings, contract, [("runSummaryV2", identifier, stamp) for identifier, stamp in selected])
        expected_stamps = {stamp for _, stamp in selected[-100:]}
        require(all((value is not None) == (json.loads(key)[2] in expected_stamps) for key, value in retained.items()),
            "The actual run-retention result differs from its 100-record bound")
        cloud_off(node, "final")
        finish_setup(node, output)
        node.stop()
        node.start()
        cloud_off(node, "final-reopen")
        value, _ = call_json(args, binary, node, home, "read-status")
        view(value, expected)
        require(snapshot(node, bindings, contract, [("runSummaryV2", identifier, stamp) for identifier, stamp in selected]) == retained,
            "Run-retention values or record metadata differ after the second actual reopen")
        save(output / "retention-records.json", retained)
        save(output / "samples.json", samples)
        result = {"label": label, "pair": pair, "samples": samples, "volume": volume,
            "initial_logical_records": len(before), "posture": "unknown: real ENOENT from explicit absent dependency",
            "cloud_sync": "off at every phase", "owned_setup": True, "node_api_version": args.node_api_version,
            "current_status_primary_and_alternate_delete": True, "actual_run_retention_and_reopen": True}
        save(output / "result.json", result)
        return result
    finally:
        node.close()


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("candidate", "control", "control-binary", "candidate-binary", "daemon", "lastdb-source", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("candidate-revision", "control-revision", "daemon-revision"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--records", type=int, default=256)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--schema-environment", choices=("dev", "prod"), required=True)
    args = parser.parse_args()
    require(os.environ.get("GITHUB_ACTIONS") == "true", "This operational comparison runs only in hosted CI")
    require(128 <= args.records <= 4096 and 16 <= args.samples <= 100, "The comparison volume or sample count is outside its finite bound")
    args.output.mkdir(parents=True)
    # Receipt checks are the local scripts/cleanup.py. The node helper still comes from the nightly.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.path.insert(1, str(args.lastdb_source / "scripts/benchmarks"))
    from node import Node, file_hash
    import cleanup
    Node = nightly_node(Node)
    source = '''import {SCHEMAS,canonicalDefinition,definitionIdentity,fieldRules} from "./src/status-schema.ts";
console.log(JSON.stringify(Object.fromEntries(Object.keys(SCHEMAS).map(key=>[key,{identity:definitionIdentity(canonicalDefinition(key)),definition:canonicalDefinition(key),field_map:Object.fromEntries(Object.entries(fieldRules(key)).map(([field,[name]])=>[field,name]))}]))));'''
    contracts = {label: json.loads(subprocess.check_output(["bun", "--eval", source], cwd=checkout, text=True))
        for label, checkout in (("candidate", args.candidate), ("control", args.control))}
    summary = {"complete": False, "schema_environment": args.schema_environment, "candidate_revision": args.candidate_revision,
        "control_revision": args.control_revision, "daemon_revision": args.daemon_revision,
        "records": args.records, "samples_per_operation_per_arm": args.samples,
        "scope": "publication/lookup with the real posture dependency absent; PR-base control; no generic-field migration proof",
        "program_sha256": {key: file_hash(getattr(args, key)) for key in ("control_binary", "candidate_binary", "daemon")}, "arms": []}
    try:
        for pair, order in enumerate((("control", "candidate"), ("candidate", "control"))):
            for label in order:
                summary["arms"].append(arm(args, Node, lambda node, output: finish_setup(node, output, cleanup), contracts[label], label, pair))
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
        lines = ["## Routines publication and lookup latency", "", f"Schema service environment: {args.schema_environment}.", "", summary["scope"], "",
            "Both balanced orders passed actual CLI operations. Cloud sync stayed off.",
            f"Every arm ran on the latest prebuilt LastDB nightly (source {args.daemon_revision}).",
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
        if getattr(args, "node_api_version", None) is not None:
            summary["node_api_version"] = args.node_api_version
        save(args.output / "comparison.json", summary)


if __name__ == "__main__":
    main()
