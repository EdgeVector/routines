// launchd integration for routinesd.
//
// Unattended loops must survive session exit (never a background subagent), so
// routinesd runs as a launchd user agent. `routines install-daemon` writes the
// plist and bootstraps it; `routines uninstall-daemon` reverses it.
//
// One command form for every writer. `scripts/registry-services.py` (the
// manifest's post_install) writes
//   <apps root>/routines/current/source/bin/registry-routines <verb> <args>
// and this file writes the same command, so a first install and a later app
// upgrade agree. `current` is the app registry's link to the installed version,
// so the command never names a version.

import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

import { daemonLogDir, routinesHome, withoutLastDbAppIdentity } from "./paths.ts";

export const LAUNCHD_LABEL = "com.edgevector.routinesd";

/**
 * The launchd QoS band a timer-driven job must ask for.
 *
 * macOS holds a `Background` job in the throttled band: low CPU priority,
 * low-priority disk I/O, and — the part that matters here — COALESCED TIMERS.
 * Child processes inherit the band, so every `spawnSync` on the dispatch path
 * inherits it too.
 *
 * Measured on Tom's Mac, 2026-09-05, same host and the same documented
 * `tickMs = 15_000`:
 *
 * | ProcessType | observed tick gaps        | dispatch rate |
 * |-------------|---------------------------|---------------|
 * | Background  | 90 s - 1153 s             | ~10-24 / hour |
 * | Standard    | 15.3 - 18.3 s             | ~60 / hour    |
 *
 * Under `Background` a freshly booted daemon logged NOTHING for 9m15s — not
 * even its own start line — while a `sample` put 3214 of 3214 main-thread
 * samples in `kevent64`. It was not busy. It was asleep on a 15 s timer that
 * the system declined to fire. The fleet shipped nothing for over four hours.
 *
 * `Standard` is the value that was measured, so `Standard` is what we write.
 * The papercut prescribed `Adaptive`; that value was never tested on this
 * host, and a generator that disagrees with the healed live plist is the
 * drift that caused this in the first place.
 *
 * See papercut-routinesd-tick-loop-stalls-as-inflight-grows-fleet-dispatch-stops-silently-20260905.
 */
export const SCHEDULER_PROCESS_TYPE = "Standard";

/**
 * ProcessType values that put a job in the throttled band.
 *
 * Apple documents `Background` as "not visible to the user, may be throttled".
 * A job whose correctness depends on firing ON TIME — a scheduler, a watchdog,
 * a memory guard — must never ask for it.
 */
export const THROTTLED_PROCESS_TYPES: readonly string[] = ["Background"];

/**
 * The registry command launchd runs: `<apps root>/routines/current/source/bin/registry-routines`.
 *
 * The same formula as `command` in `scripts/registry-services.py`. A refusal
 * (instead of a path that does not exist) when the app is not installed, because
 * launchd would otherwise load a job that exits at once and KeepAlive loops it.
 */
export function registryRoutinesCommand(): string {
  const root = process.env.LASTDB_APPS_ROOT || join(homedir(), ".local", "share", "lastdb-apps");
  const command = join(root, "routines", "current", "source", "bin", "registry-routines");
  if (!existsSync(command)) {
    throw new Error(`${command} does not exist; install the app first (lastdb app install routines)`);
  }
  return command;
}

/** argv of the daemon job: `registry-routines daemon --stagger-ms <n>`. */
export function daemonArgv(): string[] {
  return [registryRoutinesCommand(), "daemon", "--stagger-ms", process.env.ROUTINES_STAGGER_MS || "60000"];
}

export function plistPath(): string {
  return join(homedir(), "Library", "LaunchAgents", `${LAUNCHD_LABEL}.plist`);
}

export interface PlistOptions {
  /** The full ProgramArguments of the job. */
  argv: readonly string[];
  /** Extra env to inject (e.g. ROUTINES_HOME). */
  env?: Record<string, string>;
}

function xmlEscape(s: string): string {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

export function renderPlist(opts: PlistOptions): string {
  const logDir = daemonLogDir();
  const argXml = opts.argv.map((a) => `    <string>${xmlEscape(a)}</string>`).join("\n");

  const env = { ROUTINES_HOME: routinesHome(), ...(opts.env ?? {}) };
  const envXml = Object.entries(env)
    .map(([k, v]) => `    <key>${xmlEscape(k)}</key>\n    <string>${xmlEscape(v)}</string>`)
    .join("\n");

  return `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LAUNCHD_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
${argXml}
  </array>
  <key>EnvironmentVariables</key>
  <dict>
${envXml}
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ProcessType</key>
  <string>${SCHEDULER_PROCESS_TYPE}</string>
  <key>StandardOutPath</key>
  <string>${xmlEscape(join(logDir, "routinesd.out.log"))}</string>
  <key>StandardErrorPath</key>
  <string>${xmlEscape(join(logDir, "routinesd.err.log"))}</string>
</dict>
</plist>
`;
}

export interface InstallResult {
  plistPath: string;
  loaded: boolean;
  message: string;
}

export function writePlist(opts: PlistOptions): string {
  const p = plistPath();
  mkdirSync(join(homedir(), "Library", "LaunchAgents"), { recursive: true });
  mkdirSync(daemonLogDir(), { recursive: true });
  writeFileSync(p, renderPlist(opts));
  return p;
}

export type LaunchctlRunner = (args: string[]) => void;

function systemLaunchctl(args: string[]): void {
  execFileSync("launchctl", args, { stdio: "pipe", env: withoutLastDbAppIdentity() });
}

function daemonLoaded(uid: number, runLaunchctl: LaunchctlRunner): boolean {
  try {
    runLaunchctl(["print", `gui/${uid}/${LAUNCHD_LABEL}`]);
    return true;
  } catch {
    return false;
  }
}

/** Reload a daemon plist and recover if the first bootstrap loses the job. */
export function reloadDaemonPlist(
  p: string,
  uid: number,
  runLaunchctl: LaunchctlRunner = systemLaunchctl,
): Pick<InstallResult, "loaded" | "message"> {
  const domain = `gui/${uid}`;
  const service = `${domain}/${LAUNCHD_LABEL}`;
  try {
    runLaunchctl(["bootout", service]);
  } catch {
    /* not loaded yet */
  }

  const errors: string[] = [];
  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      runLaunchctl(["bootstrap", domain, p]);
    } catch (err) {
      errors.push(`bootstrap ${attempt}: ${(err as Error).message}`);
    }
    if (daemonLoaded(uid, runLaunchctl)) {
      const recovered = attempt > 1 || errors.length > 0 ? " after retry" : "";
      return { loaded: true, message: `bootstrapped ${service}${recovered}` };
    }
  }

  // `load -w` is the compatibility recovery path for a failed modern
  // bootstrap. Verify the service after it returns; command success alone is
  // not enough because the original incident left the plist but lost the job.
  try {
    runLaunchctl(["load", "-w", p]);
  } catch (err) {
    errors.push(`load: ${(err as Error).message}`);
  }
  if (daemonLoaded(uid, runLaunchctl)) {
    return { loaded: true, message: `loaded ${service} with compatibility recovery` };
  }

  return {
    loaded: false,
    message: `could not load ${service}: ${errors.join("; ") || "launchctl did not register the service"}`,
  };
}

export function installDaemon(opts: PlistOptions): InstallResult {
  const p = writePlist(opts);
  const uid = process.getuid?.() ?? 0;
  return { plistPath: p, ...reloadDaemonPlist(p, uid) };
}

export function uninstallDaemon(): InstallResult {
  const p = plistPath();
  const uid = process.getuid?.() ?? 0;
  let msg = "";
  try {
    execFileSync("launchctl", ["bootout", `gui/${uid}/${LAUNCHD_LABEL}`], { stdio: "pipe", env: withoutLastDbAppIdentity() });
    msg = `booted out gui/${uid}/${LAUNCHD_LABEL}`;
  } catch (err) {
    msg = `bootout skipped: ${(err as Error).message}`;
  }
  return { plistPath: p, loaded: false, message: msg + (existsSync(p) ? ` (plist left at ${p})` : "") };
}

/**
 * The out-of-fleet freeze watchdog's launchd label.
 *
 * A SECOND agent, deliberately. Every detector that watched routinesd was
 * dispatched BY routinesd, so each shared the fate of its subject: on
 * 2026-10-01 a 59h48m dispatch freeze and an 81-minute mass pause were both
 * reported by nothing, and `why-stopped` / `routine-fleet-health` answered `ok`
 * minutes after each one ended. launchd fires this job whether or not the
 * scheduler is dispatching, which is the only way the watcher outlives the
 * outage it exists to catch.
 *
 * `ProcessType` is `SCHEDULER_PROCESS_TYPE` for the reason stated on that
 * constant: a job whose correctness depends on firing ON TIME must never ask
 * for the throttled band.
 */
export const FREEZE_WATCH_LAUNCHD_LABEL = "com.edgevector.routines-freeze-watch";

export function freezeWatchPlistPath(): string {
  return join(homedir(), "Library", "LaunchAgents", `${FREEZE_WATCH_LAUNCHD_LABEL}.plist`);
}

/** The verb the watchdog agent runs. `--notify` is what surfaces an episode. */
export const FREEZE_WATCH_VERB: readonly string[] = ["freeze-watch", "--notify"];

/**
 * Render the watchdog plist from an argv. Callers use `freezeWatchArgv`.
 */
export function renderFreezeWatchPlist(opts: {
  argv: readonly string[];
  intervalSec?: number;
  env?: Record<string, string>;
}): string {
  const interval = opts.intervalSec ?? 900;
  const logDir = daemonLogDir();
  const argXml = opts.argv.map((a) => `    <string>${xmlEscape(a)}</string>`).join("\n");
  const env = { ROUTINES_HOME: routinesHome(), ...(opts.env ?? {}) };
  const envXml = Object.entries(env)
    .map(([k, v]) => `    <key>${xmlEscape(k)}</key>\n    <string>${xmlEscape(v)}</string>`)
    .join("\n");

  return `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${FREEZE_WATCH_LAUNCHD_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
${argXml}
  </array>
  <key>EnvironmentVariables</key>
  <dict>
${envXml}
  </dict>
  <key>StartInterval</key>
  <integer>${interval}</integer>
  <key>RunAtLoad</key>
  <true/>
  <key>ProcessType</key>
  <string>${SCHEDULER_PROCESS_TYPE}</string>
  <key>StandardOutPath</key>
  <string>${xmlEscape(join(logDir, "freeze-watch.out.log"))}</string>
  <key>StandardErrorPath</key>
  <string>${xmlEscape(join(logDir, "freeze-watch.err.log"))}</string>
</dict>
</plist>
`;
}

export function freezeWatchArgv(): string[] {
  return [registryRoutinesCommand(), ...FREEZE_WATCH_VERB];
}

export function installFreezeWatch(opts: {
  intervalSec?: number;
  env?: Record<string, string>;
}): InstallResult {
  const argv = freezeWatchArgv();
  const p = freezeWatchPlistPath();
  mkdirSync(join(homedir(), "Library", "LaunchAgents"), { recursive: true });
  mkdirSync(daemonLogDir(), { recursive: true });
  writeFileSync(p, renderFreezeWatchPlist({ ...opts, argv }));
  const uid = process.getuid?.() ?? 0;
  try {
    try {
      execFileSync("launchctl", ["bootout", `gui/${uid}/${FREEZE_WATCH_LAUNCHD_LABEL}`], {
        stdio: "ignore",
        env: withoutLastDbAppIdentity(),
      });
    } catch {
      /* not loaded */
    }
    execFileSync("launchctl", ["bootstrap", `gui/${uid}`, p], { stdio: "pipe", env: withoutLastDbAppIdentity() });
    return {
      plistPath: p,
      loaded: true,
      message: `bootstrapped gui/${uid}/${FREEZE_WATCH_LAUNCHD_LABEL}`,
    };
  } catch (err) {
    return {
      plistPath: p,
      loaded: false,
      message:
        `wrote plist but launchctl bootstrap failed: ${(err as Error).message}. ` +
        `Load manually: launchctl bootstrap gui/${uid} ${p}`,
    };
  }
}

export function uninstallFreezeWatch(): InstallResult {
  const p = freezeWatchPlistPath();
  const uid = process.getuid?.() ?? 0;
  let msg: string;
  try {
    execFileSync("launchctl", ["bootout", `gui/${uid}/${FREEZE_WATCH_LAUNCHD_LABEL}`], {
      stdio: "pipe",
      env: withoutLastDbAppIdentity(),
    });
    msg = `booted out gui/${uid}/${FREEZE_WATCH_LAUNCHD_LABEL}`;
  } catch {
    msg = `${FREEZE_WATCH_LAUNCHD_LABEL} was not loaded`;
  }
  return {
    plistPath: p,
    loaded: false,
    message: msg + (existsSync(p) ? ` (plist left at ${p})` : ""),
  };
}
