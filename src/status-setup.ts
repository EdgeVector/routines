/** The fleet schema names, and the lock that keeps two fleet publications apart. The installer places the schemas. */
import { closeSync, fsyncSync, mkdirSync, openSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { stateDir } from "./paths.ts";
import { LastDbPublishError, type LastDbPublisherClient } from "./status-client.ts";
import { SCHEMA_NAMES, type SchemaKey } from "./status-schema.ts";

function requireValue(ok: unknown, message: string): asserts ok {
  if (!ok) throw new LastDbPublishError("status_schema_setup", message);
}
export function statusSchemaPath(): string { return process.env.ROUTINES_STATUS_SCHEMA_CONFIG || join(stateDir(), "status-schemas.json"); }

export function loadStatusSchemas(client: LastDbPublisherClient): Record<SchemaKey, string> {
  client.bindSchemas(Object.fromEntries((Object.keys(SCHEMA_NAMES) as SchemaKey[]).map((key) => [SCHEMA_NAMES[key], { key, canonical: true }])));
  return { ...SCHEMA_NAMES };
}

export function acquireStatusConfigLock(): () => void { return lock(statusSchemaPath()); }
function lock(path: string): () => void {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  const filename = path + ".lock";
  let fd: number;
  try { fd = openSync(filename, "wx", 0o600); }
  catch { throw new LastDbPublishError("status_schema_busy", "Another fleet schema operation owns this config. Review a stale lock before removal."); }
  writeFileSync(fd, JSON.stringify({ pid: process.pid })); fsyncSync(fd);
  const held = statSync(filename);
  return () => {
    closeSync(fd);
    let now;
    try { now = statSync(filename); }
    catch { throw new LastDbPublishError("status_schema_lock_changed", "The fleet config lock disappeared; review its owner before another write."); }
    requireValue(now.ino === held.ino && now.dev === held.dev && now.uid === held.uid, "The fleet config lock changed; it stays in place.");
    unlinkSync(filename);
  };
}
