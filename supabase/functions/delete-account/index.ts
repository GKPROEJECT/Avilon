// AVILON — Eliminación definitiva de la cuenta del usuario que llama.
//
// Se ejecuta en Supabase (Edge Function) con la clave de servicio, que Supabase
// inyecta como variable de entorno: NUNCA está en AVILON ni en la web.
//
// Petición:  POST /functions/v1/delete-account
//            Authorization: Bearer <access token del usuario>
//            apikey: <publishable key>
//            { "user_id": "<uuid de la sesión>", "confirm": "DELETE_MY_ACCOUNT" }
//
// Seguridad
//  * El usuario se obtiene SOLO del token, validado por Supabase Auth
//    (auth.getUser).  El "user_id" del cuerpo no elige nada: tiene que coincidir
//    con el del token; si no, 403 (evita borrar otra cuenta con una sesión vieja).
//  * Solo se tocan datos de ese UUID: carpeta "<uuid>/" del bucket y filas con
//    user_id / id = uuid.
//
// Orden (cada paso solo si el anterior terminó bien; se puede repetir sin daño)
//  1. Storage: borrar todo "<uuid>/" del bucket avilon-media y comprobar que
//     no queda nada.  Si falla, la cuenta y sus datos siguen intactos.
//  2. Auth: borrar el usuario (borrado definitivo, no "soft delete").  Las
//     tablas profiles, games y user_settings referencian auth.users con
//     ON DELETE CASCADE: se borran en la misma transacción.
//  3. Comprobar: el usuario ya no existe, no queda ningún archivo en "<uuid>/"
//     (barrido final por si otro equipo subió algo entre 1 y 2) y no quedan
//     filas de ese UUID en ninguna tabla (si la base real no tuviera la
//     cascada, se borran aquí).
//
// Respuestas: 200 {deleted:true,user_id,removed_files}; 4xx/5xx {error, message,
// data_removed[, account_deleted]}.  data_removed=true indica que algo se borró antes del fallo:
// AVILON no debe volver a sincronizar esa cuenta hasta repetir la eliminación.

import { createClient } from "npm:@supabase/supabase-js@2";

const BUCKET = "avilon-media";
const TABLES: Array<[string, string]> = [
  ["games", "user_id"],
  ["user_settings", "user_id"],
  ["profiles", "id"],
];
const CONFIRM = "DELETE_MY_ACCOUNT";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, apikey, content-type, x-client-info",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

function reply(status: number, body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...CORS, "Content-Type": "application/json" },
  });
}

function fail(status: number, error: string, message: string, dataRemoved = false): Response {
  return reply(status, { error, message, data_removed: dataRemoved });
}

// deno-lint-ignore no-explicit-any
type Admin = any;

/** Todas las claves de objetos bajo "prefix/" (recursivo, paginado). */
async function listObjects(admin: Admin, prefix: string): Promise<string[]> {
  const keys: string[] = [];
  const folders = [prefix];
  while (folders.length) {
    const folder = folders.pop()!;
    for (let offset = 0; ; offset += 1000) {
      const { data, error } = await admin.storage.from(BUCKET).list(folder, {
        limit: 1000,
        offset,
        sortBy: { column: "name", order: "asc" },
      });
      if (error) throw new Error(`storage list: ${error.message}`);
      for (const entry of data ?? []) {
        const path = `${folder}/${entry.name}`;
        // Las carpetas no tienen id; los ficheros sí.
        if (entry.id === null || entry.id === undefined) folders.push(path);
        else keys.push(path);
      }
      if (!data || data.length < 1000) break;
    }
  }
  return keys;
}

async function removeObjects(admin: Admin, userId: string): Promise<number> {
  let removed = 0;
  // Varias pasadas por si el usuario subía algo mientras tanto (máx. 5).
  for (let pass = 0; pass < 5; pass++) {
    const keys = await listObjects(admin, userId);
    if (!keys.length) return removed;
    for (let i = 0; i < keys.length; i += 100) {
      const chunk = keys.slice(i, i + 100);
      // Defensa adicional: nunca borrar nada fuera de la carpeta del usuario.
      if (chunk.some((key) => !key.startsWith(`${userId}/`))) {
        throw new Error("storage: clave fuera de la carpeta del usuario");
      }
      const { error } = await admin.storage.from(BUCKET).remove(chunk);
      if (error) throw new Error(`storage remove: ${error.message}`);
      removed += chunk.length;
    }
  }
  if ((await listObjects(admin, userId)).length) {
    throw new Error("storage: siguen quedando archivos del usuario");
  }
  return removed;
}

async function remainingRows(admin: Admin, userId: string): Promise<string[]> {
  const left: string[] = [];
  for (const [table, column] of TABLES) {
    const { count, error } = await admin.from(table).select(column, { count: "exact", head: true })
      .eq(column, userId);
    if (error) throw new Error(`${table}: ${error.message}`);
    if (count) left.push(table);
  }
  return left;
}

async function deleteRows(admin: Admin, userId: string): Promise<void> {
  for (const [table, column] of TABLES) {
    const { error } = await admin.from(table).delete().eq(column, userId);
    if (error) throw new Error(`${table}: ${error.message}`);
  }
}

Deno.serve(async (request: Request) => {
  if (request.method === "OPTIONS") return new Response("ok", { headers: CORS });
  if (request.method !== "POST") return fail(405, "method_not_allowed", "Usa POST.");

  const url = Deno.env.get("SUPABASE_URL");
  const serviceKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
  if (!url || !serviceKey) return fail(500, "not_configured", "Falta la configuración del servidor.");

  const match = (request.headers.get("Authorization") ?? "").match(/^Bearer\s+(.+)$/i);
  if (!match) return fail(401, "no_token", "Falta el token de sesión.");
  const token = match[1].trim();

  let body: Record<string, unknown> = {};
  try {
    body = await request.json();
  } catch {
    return fail(400, "bad_request", "Cuerpo JSON no válido.");
  }
  if (body.confirm !== CONFIRM) return fail(400, "not_confirmed", "Falta la confirmación explícita.");
  const requested = String(body.user_id ?? "").toLowerCase();
  if (!UUID.test(requested)) return fail(400, "bad_request", "user_id no válido.");

  const admin = createClient(url, serviceKey, {
    auth: { persistSession: false, autoRefreshToken: false, detectSessionInUrl: false },
  });

  // 1) ¿Quién llama?  Supabase Auth valida el token (firma, caducidad, sesión).
  const { data: who, error: whoError } = await admin.auth.getUser(token);
  if (whoError || !who?.user?.id) return fail(401, "invalid_token", "La sesión no es válida.");
  const userId = who.user.id.toLowerCase();
  if (userId !== requested) {
    return fail(403, "not_owner", "Solo puedes eliminar tu propia cuenta.");
  }

  // 2) Archivos del bucket privado.
  let removedFiles = 0;
  try {
    removedFiles = await removeObjects(admin, userId);
  } catch (error) {
    console.error("delete-account storage", userId, error);
    return fail(502, "storage_failed", "No se pudieron borrar los archivos. La cuenta sigue intacta.",
      true);
  }

  // 3) Usuario de Auth (cascada → profiles, games, user_settings).
  let { error: authError } = await admin.auth.admin.deleteUser(userId, false);
  if (authError && !/not.?found/i.test(authError.message ?? "")) {
    // Si la base real no tuviera ON DELETE CASCADE, las filas impedirían borrar
    // el usuario: se borran explícitamente (solo las de este UUID) y se repite.
    try {
      await deleteRows(admin, userId);
      ({ error: authError } = await admin.auth.admin.deleteUser(userId, false));
    } catch (error) {
      console.error("delete-account rows", userId, error);
    }
    if (authError && !/not.?found/i.test(authError.message ?? "")) {
      console.error("delete-account auth", userId, authError);
      return fail(502, "auth_failed", "No se pudo eliminar la cuenta. Inténtalo de nuevo.", true);
    }
  }

  // 4) Comprobaciones finales.
  try {
    const { data: still } = await admin.auth.admin.getUserById(userId);
    if (still?.user) return fail(502, "auth_failed", "La cuenta sigue existiendo.", true);
    // Barrido final de Storage: otro equipo con una sesión todavía válida pudo
    // subir algo entre el paso 2 y el 3.  Sin este barrido quedaría un archivo
    // huérfano de una cuenta que ya no existe.
    removedFiles += await removeObjects(admin, userId);
    let left = await remainingRows(admin, userId);
    if (left.length) {
      await deleteRows(admin, userId);
      left = await remainingRows(admin, userId);
    }
    if (left.length) throw new Error(`quedan filas en ${left.join(", ")}`);
  } catch (error) {
    console.error("delete-account verify", userId, error);
    return reply(502, {
      error: "cleanup_failed",
      message: "La cuenta se eliminó pero quedó algún dato por limpiar.",
      data_removed: true,
      account_deleted: true,
      user_id: userId,
    });
  }

  return reply(200, { deleted: true, user_id: userId, removed_files: removedFiles });
});
