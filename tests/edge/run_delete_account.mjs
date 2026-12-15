// Ejecuta la Edge Function real (TypeScript) con un Supabase simulado.
//   node run_delete_account.mjs <ruta a index.ts> ['<escenarios JSON>' | escenarios por stdin]
// Escribe en stdout un JSON con la respuesta y el estado final de cada escenario.
import { registerHooks } from "node:module";
import { pathToFileURL } from "node:url";
import path from "node:path";

const here = path.dirname(new URL(import.meta.url).pathname);
const mockUrl = pathToFileURL(path.join(here, "supabase_mock.mjs")).href;
registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith("npm:@supabase/supabase-js")) return { url: mockUrl, shortCircuit: true };
    return next(specifier, context);
  },
});

let handler = null;
globalThis.Deno = {
  serve(fn) {
    handler = fn;
  },
  env: { get: (name) => globalThis.__ENV__[name] },
};
globalThis.__ENV__ = { SUPABASE_URL: "https://proyecto.supabase.co", SUPABASE_SERVICE_ROLE_KEY: "service-role-de-prueba" };
console.error = () => {};   // los registros de la función no ensucian la salida

const [, , functionPath, argJson] = process.argv;
let scenariosJson = argJson;
if (!scenariosJson) {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  scenariosJson = Buffer.concat(chunks).toString("utf8");
}
await import(pathToFileURL(path.resolve(functionPath)).href);
if (!handler) throw new Error("la función no llamó a Deno.serve");

const results = {};
for (const scenario of JSON.parse(scenariosJson)) {
  const seed = scenario.state;
  globalThis.__SB__ = {
    users: structuredClone(seed.users),
    tokens: structuredClone(seed.tokens),
    tables: structuredClone(seed.tables),
    objects: [...seed.objects],
    fk: seed.fk ?? "cascade",
    fail: { ...(seed.fail ?? {}) },
    lateUpload: seed.lateUpload ?? null,
    authDeleted: false,
    calls: [],
  };
  globalThis.__ENV__ = scenario.env ?? globalThis.__ENV__;
  const request = new Request("https://proyecto.supabase.co/functions/v1/delete-account", {
    method: scenario.method ?? "POST",
    headers: scenario.headers ?? {},
    body: scenario.body == null ? undefined : (typeof scenario.body === "string" ? scenario.body : JSON.stringify(scenario.body)),
  });
  const response = await handler(request);
  const text = await response.text();
  let body = null;
  try {
    body = JSON.parse(text);
  } catch {
    body = text;
  }
  const sb = globalThis.__SB__;
  results[scenario.name] = {
    status: response.status,
    cors: response.headers.get("Access-Control-Allow-Origin"),
    body,
    users: Object.keys(sb.users).sort(),
    tables: sb.tables,
    objects: [...sb.objects].sort(),
    calls: sb.calls,
  };
  globalThis.__ENV__ = { SUPABASE_URL: "https://proyecto.supabase.co", SUPABASE_SERVICE_ROLE_KEY: "service-role-de-prueba" };
}
process.stdout.write(JSON.stringify(results));
