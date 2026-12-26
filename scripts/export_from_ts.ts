/**
 * One-off sync helper: dumps the scenario fixtures of the TypeScript OpsPilot
 * repo as plain JSON so both implementations share the same synthetic data.
 *
 * Usage (from the TypeScript repo, which has tsx installed):
 *   node_modules/.bin/tsx <this file> <ts repo>/src/lib/sim/scenarios <out dir>
 *
 * Writes <out>/scenarios/<id>.json (the simulated world), <out>/mock_scripts/<id>.json
 * (what the scripted model says) and <out>/truth/<id>.json (eval ground truth).
 * Functions in the TS fixtures cannot be exported: the k8s state builders and two
 * "recoveredTo" lambdas are ported by hand in src/opspilot/sim/dynamics.py.
 */
import { mkdirSync, readdirSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";

const GENERIC = ["rollback_deploy", "restart_workload", "scale_workload", "set_memory_limit", "set_log_level", "prune_logs"].map(
  (action) => ({ action, target: "*" }),
);
const snake = (s: string) => s.replace(/[A-Z]/g, (c) => "_" + c.toLowerCase());
const write = (path: string, value: unknown) => writeFileSync(path, JSON.stringify(value, null, 2) + "\n");

/* eslint-disable @typescript-eslint/no-explicit-any */
function exportSeries(spec: any, fixActions: any[]) {
  const o: any = { unit: spec.unit, baseline: spec.baseline, noise: spec.noise ?? 0.03 };
  if (spec.incident) o.incident = spec.incident;
  if (spec.integer) o.integer = true;
  if (typeof spec.recoveredTo === "number") o.recovered_to = spec.recoveredTo;
  if (typeof spec.recoveredTo === "function") o.recovered_to_dynamic = true;
  if (spec.recoversWhen) {
    // Probe the predicate with the scenario's own fix actions to find the one it reacts to.
    const hit = [...fixActions, ...GENERIC].find((a) => spec.recoversWhen([a]));
    if (!hit) o.never_recovers = true;
    else {
      o.recovers_when = { action: hit.action, target: hit.target };
      if (hit.log_level) o.recovers_when.log_level = hit.log_level;
    }
  }
  return o;
}

async function main() {
  const [srcDir, outDir] = [resolve(process.argv[2]), resolve(process.argv[3])];
  for (const d of ["scenarios", "mock_scripts", "truth"]) mkdirSync(join(outDir, d), { recursive: true });
  for (const file of readdirSync(srcDir).filter((f) => f.endsWith(".ts"))) {
    const mod: any = await import(join(srcDir, file));
    const sc: any = Object.values(mod).find((v: any) => v && typeof v === "object" && v.id && v.alert);
    const fixActions = sc.truth.fixes.flat();
    const world = {
      id: sc.id,
      title: sc.title,
      blurb: sc.blurb,
      category: sc.category,
      fired_at: sc.firedAt,
      alert: sc.alert,
      services: sc.services.map((s: any) => ({
        name: s.name,
        kind: s.kind,
        namespace: s.namespace,
        description: s.description,
        depends_on: s.dependsOn ?? [],
        metrics: Object.fromEntries(Object.entries(s.metrics).map(([m, spec]) => [m, exportSeries(spec, fixActions)])),
      })),
      logs: sc.logs.map((l: any) => ({ t: l.t, service: l.service, level: l.level, message: l.message, ...(l.afterFix ? { after_fix: true } : {}) })),
      changes: sc.changes,
      events: sc.events.map(({ afterFix, ...rest }: any) => (afterFix ? { ...rest, after_fix: true } : rest)),
      health: sc.health,
      fixes: sc.truth.fixes,
    };
    const { fixes: _fixes, ...truth } = sc.truth;
    write(join(outDir, "scenarios", `${sc.id}.json`), world);
    write(join(outDir, "mock_scripts", `${sc.id}.json`), sc.mock);
    write(join(outDir, "truth", `${sc.id}.json`), Object.fromEntries(Object.entries(truth).map(([k, v]) => [snake(k), v])));
    console.log(`${sc.id}: ${world.logs.length} log lines`);
  }
}
main();
