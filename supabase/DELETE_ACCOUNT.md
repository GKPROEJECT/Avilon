# Eliminación de cuentas (Edge Function `delete-account`)

AVILON 4.2 permite eliminar la cuenta desde «Mi perfil → Eliminar cuenta». El
borrado de Supabase Auth necesita privilegios de administrador, así que lo hace
esta Edge Function en el servidor. La clave de servicio **nunca** está en AVILON
ni en la web: Supabase la inyecta en la función como `SUPABASE_SERVICE_ROLE_KEY`.

Mientras la función no esté desplegada, AVILON responde «El servidor de AVILON
todavía no tiene activada la eliminación de cuentas» y no borra nada.

## Qué borra

Todo lo vinculado al UUID del usuario que llama:

| Dato | Cómo |
|---|---|
| Archivos en `avilon-media/<uuid>/…` (portadas y mapas) | Storage API: lista recursiva con paginación y borrado en lotes de 100. Se comprueba que no queda nada. |
| Usuario de Supabase Auth | `auth.admin.deleteUser(uuid, false)`: borrado definitivo, no «soft delete». Sus sesiones y refresh tokens desaparecen con él. |
| `profiles`, `games`, `user_settings` | `ON DELETE CASCADE` hacia `auth.users` (ver `schema.sql`). Si la base real no tuviera la cascada, la función borra las filas de ese UUID y repite. Al final comprueba que no queda ninguna fila. |

No hay más tablas, buckets ni funciones RPC con datos de usuario. Esto se
verificó en `schema.sql`, en las migraciones, en el código de AVILON y en el de
la web.

## Seguridad

- **Quién es el usuario:** se obtiene solo del token, validado por Supabase Auth
  (`auth.getUser(token)`).
- **El `user_id` del cuerpo:** no elige nada. Debe coincidir con el del token; si
  no coincide, la respuesta es `403 not_owner`. Así una sesión de otra cuenta no
  puede borrar nada.
- **Confirmación:** el cuerpo debe incluir `"confirm": "DELETE_MY_ACCOUNT"`. AVILON
  solo lo envía tras la doble confirmación del usuario.
- **Alcance:** solo se borran claves que empiezan por `<uuid>/`.
- **Orden y reintentos:** primero Storage y después Auth. Si falla Storage, la
  cuenta y sus filas siguen intactas. Repetir la operación nunca hace daño.

## Despliegue (configuración manual pendiente)

Necesitas la CLI de Supabase y haber iniciado sesión en ella (`supabase login`).
Desde `~/Proyectos/Avilon`:

```bash
supabase link --project-ref erhreflhzfdkxmpihihs
supabase functions deploy delete-account --no-verify-jwt
```

`--no-verify-jwt` hace falta porque el proyecto usa claves nuevas
(`sb_publishable_…`), y la verificación JWT de la pasarela no es compatible con
las claves de firma nuevas. La función verifica el token por su cuenta con
Supabase Auth y rechaza (401) cualquier petición sin una sesión válida.

No hay que crear secretos: `SUPABASE_URL` y `SUPABASE_SERVICE_ROLE_KEY` existen
por defecto en las Edge Functions.

### Comprobar las relaciones reales antes de usarla

Ejecútalo en el editor SQL del panel. Debe devolver tres filas, todas con
`delete_rule = CASCADE`:

```sql
select tc.table_name, kcu.column_name, rc.delete_rule
from information_schema.table_constraints tc
join information_schema.key_column_usage kcu
  on tc.constraint_name = kcu.constraint_name and tc.table_schema = kcu.table_schema
join information_schema.referential_constraints rc
  on rc.constraint_name = tc.constraint_name and rc.constraint_schema = tc.table_schema
where tc.table_schema = 'public' and tc.constraint_type = 'FOREIGN KEY'
  and tc.table_name in ('profiles', 'games', 'user_settings');
```

Para buscar otras tablas que apunten a `auth.users` (no debería haber más):

```sql
select conrelid::regclass as tabla, conname, confdeltype
from pg_constraint
where confrelid = 'auth.users'::regclass;
```

### Prueba con una cuenta de prueba (nunca con una real)

1. Crea una cuenta de prueba en AVILON, añade un juego con portada y espera a
   que se sincronice.
2. En «Mi perfil», pulsa «Eliminar cuenta», confirma y escribe el correo.
3. En el panel de Supabase comprueba que:
   - el usuario ya no aparece en Authentication → Users;
   - no quedan filas de ese UUID en `profiles`, `games` ni `user_settings`;
   - la carpeta `<uuid>/` ya no existe en Storage → `avilon-media`.
4. En el equipo, `~/.local/share/Avilon/accounts/<uuid>/` y
   `cloud/sync_<uuid>.json` deben haber desaparecido. La biblioteca sin cuenta
   y las carpetas de otras cuentas no deben haber cambiado.

## Respuestas

| Estado | Cuerpo | AVILON |
|---|---|---|
| 200 | `{deleted: true, user_id, removed_files}` | Comprueba en Auth que la cuenta ya no existe, borra los datos locales de esa cuenta y vuelve a la ventana de acceso. |
| 401 / 403 / 400 / 405 | `{error, message, data_removed: false}` | No se borró nada. Conserva todo y muestra el error. |
| 502 `storage_failed` | `data_removed: true` (algunos archivos) | Conserva todo. Las filas siguen y la sincronización continúa. |
| 502 `auth_failed` | `data_removed: true` | Conserva lo local y pausa la sincronización de esa cuenta hasta repetir la eliminación (evita reescribir datos a medio borrar). |
| 404 `NOT_FOUND` | (función no desplegada) | «Todavía no tiene activada la eliminación de cuentas.» |
