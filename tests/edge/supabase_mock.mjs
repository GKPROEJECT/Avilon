// Supabase simulado para probar supabase/functions/delete-account/index.ts con Node.
// Estado compartido en globalThis.__SB__ (lo prepara run_delete_account.mjs).

function state() {
  return globalThis.__SB__;
}

class Query {
  constructor(table) {
    this.table = table;
    this.action = null;
    this.filters = [];
  }
  select(_column, options = {}) {
    this.action = options.head ? "count" : "select";
    return this;
  }
  delete() {
    this.action = "delete";
    return this;
  }
  eq(column, value) {
    this.filters.push([column, value]);
    return this;
  }
  run() {
    const sb = state();
    sb.calls.push(`${this.action} ${this.table} ${JSON.stringify(this.filters)}`);
    if (sb.fail[`table_${this.action}`]) return { error: { message: `fallo ${this.action}` } };
    const rows = sb.tables[this.table];
    const match = (row) => this.filters.every(([column, value]) => row[column] === value);
    if (this.action === "delete") {
      if (!this.filters.length) throw new Error("DELETE sin filtro");
      sb.tables[this.table] = rows.filter((row) => !match(row));
      return { error: null };
    }
    const found = rows.filter(match);
    return { data: found, count: found.length, error: null };
  }
  then(resolve, reject) {
    try {
      resolve(this.run());
    } catch (error) {
      reject(error);
    }
  }
}

function cascade(sb, userId) {
  for (const [table, column] of [["games", "user_id"], ["user_settings", "user_id"], ["profiles", "id"]]) {
    sb.tables[table] = sb.tables[table].filter((row) => row[column] !== userId);
  }
}

export function createClient(url, key, _options) {
  const sb = state();
  sb.calls.push(`createClient ${url} ${key}`);
  return {
    auth: {
      async getUser(token) {
        const id = sb.tokens[token];
        if (!id || !sb.users[id]) return { data: { user: null }, error: { message: "invalid JWT" } };
        return { data: { user: sb.users[id] }, error: null };
      },
      admin: {
        async deleteUser(id, soft) {
          sb.calls.push(`deleteUser ${id} soft=${soft}`);
          if (soft) throw new Error("no debe usarse soft delete");
          if (sb.fail.delete_user > 0) {
            sb.fail.delete_user -= 1;
            return { data: null, error: { message: "Database error deleting user" } };
          }
          if (!sb.users[id]) return { data: null, error: { message: "User not found" } };
          if (sb.fk === "restrict") {
            const blocked = sb.tables.games.some((r) => r.user_id === id) ||
              sb.tables.user_settings.some((r) => r.user_id === id) ||
              sb.tables.profiles.some((r) => r.id === id);
            if (blocked) return { data: null, error: { message: "violates foreign key constraint" } };
          }
          // Otro equipo con una sesión aún válida sube un archivo justo antes del borrado.
          if (sb.lateUpload) sb.objects.push(...sb.lateUpload);
          delete sb.users[id];
          sb.authDeleted = true;
          for (const [token, owner] of Object.entries(sb.tokens)) if (owner === id) delete sb.tokens[token];
          if (sb.fk === "cascade") cascade(sb, id);
          return { data: {}, error: null };
        },
        async getUserById(id) {
          return { data: { user: sb.users[id] ?? null }, error: null };
        },
      },
    },
    storage: {
      from(bucket) {
        if (bucket !== "avilon-media") throw new Error(`bucket inesperado ${bucket}`);
        return {
          async list(folder, { limit = 100, offset = 0 } = {}) {
            sb.calls.push(`list ${folder} ${offset}`);
            if (sb.fail.storage_list) return { data: null, error: { message: "list falló" } };
            if (sb.fail.storage_list_after_auth && sb.authDeleted) {
              return { data: null, error: { message: "list falló tras borrar el usuario" } };
            }
            const prefix = `${folder}/`;
            const children = new Map();
            for (const key of sb.objects) {
              if (!key.startsWith(prefix)) continue;
              const rest = key.slice(prefix.length);
              const [head, ...tail] = rest.split("/");
              children.set(head, tail.length ? { name: head, id: null } : { name: head, id: `id-${key}` });
            }
            const entries = [...children.values()].sort((a, b) => a.name.localeCompare(b.name));
            return { data: entries.slice(offset, offset + limit), error: null };
          },
          async remove(paths) {
            sb.calls.push(`remove ${paths.length}`);
            if (paths.length > 1000) throw new Error("demasiadas claves");
            if (sb.fail.storage_remove) return { data: null, error: { message: "remove falló" } };
            sb.objects = sb.objects.filter((key) => !paths.includes(key));
            return { data: paths.map((name) => ({ name })), error: null };
          },
        };
      },
    },
    from(table) {
      return new Query(table);
    },
  };
}
