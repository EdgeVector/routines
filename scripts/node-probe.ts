// Reads through the LastDB SDK for the fleet latency comparison.
// Run it as the installed app (the app socket) or on the node (the owner socket), through `lastdb dev exec`:
//   lastdb dev exec --as-app routines owner -- bun scripts/node-probe.ts read < reads.json
//   lastdb dev exec owner -- bun scripts/node-probe.ts schemas
// `read` takes a JSON list of read items on stdin and prints the SDK's list of results.
// `schemas` prints the schemas the node holds for this app, in full.
import { connect, type DatabasesSchemasReply, type ReadItem } from "@lastdb/app-sdk";

const mode = process.argv[2];
const db = await connect({ appId: "routines", requireApiVersion: 0, timeoutMs: 120_000 });
if (mode === "read") {
  const reads = JSON.parse(await Bun.stdin.text()) as ReadItem[];
  console.log(JSON.stringify(await db.read(reads)));
} else if (mode === "schemas") {
  const reply = (await db.databases({ action: "schemas", include_full: true })) as DatabasesSchemasReply;
  console.log(JSON.stringify(reply));
} else {
  console.error("usage: node-probe.ts read|schemas");
  process.exit(2);
}
