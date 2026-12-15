# Eliminación de cuentas (Edge Function `delete-account`)

AVILON 4.2 permite eliminar la cuenta desde «Mi perfil → Eliminar cuenta», y la
web desde «Mi cuenta → Perfil → Zona de peligro → Eliminar mi cuenta». Ambos usan
la misma función. El borrado de Supabase Auth necesita privilegios de administrador, así que lo hace
esta Edge Function en el servidor. La clave de servicio **nunca** está en AVILON
ni en la web: Supabase la inyecta en la función como `SUPABASE_SERVICE_ROLE_KEY`.

Mientras la función no esté desplegada, AVILON responde «El servidor de AVILON
todavía no tiene activada la eliminación de cuentas» y no borra nada.

## Qué borra

Todo lo vinculado al UUID del usuario que llama:

| Dato | Cómo |
|---|---|
| Archivos en `avilon-media/<uuid>/…` (portadas y mapas de los juegos, foto y portada del perfil en `<uuid>/profile/`) | Storage API: lista recursiva con paginación y borrado en lotes de 100. Se comprueba que no queda nada. **Después de borrar el usuario de Auth se repite el barrido**, por si otro equipo con una sesión aún válida subió algo entre medias. |
| Usuario de Supabase Auth | `auth.admin.deleteUser(uuid, false)`: borrado definitivo, no «soft delete». Sus sesiones y refresh tokens desaparecen con él. |
| `profiles`, `games`, `user_settings` | `ON DELETE CASCADE` hacia `auth.users` (ver `schema.sql`). Si la base real no tuviera la cascada, la función borra las filas de ese UUID y repite. Al final comprueba que no queda ninguna fila. |

No hay más tablas, buckets ni funciones RPC con datos de usuario. Esto se
verificó en `schema.sql`, en las migraciones, en el código de AVILON y en el de
la web, y el 2026-12-14 en el proyecto real con una consulta de solo lectura. Las
únicas claves foráneas hacia `auth.users` fuera del esquema `auth` son las de
`profiles`, `games` y `user_settings`, y las tres son `ON DELETE CASCADE`. No hay
tabla de donaciones.

### Qué se conserva y por qué

- **Justificantes de donaciones:** AVILON no los guarda. Los conserva Stripe,
  como responsable de esos datos de pago, según sus propias obligaciones legales.
  En el Payment Link, la web solo envía el UUID de la cuenta
  (`client_reference_id`) y el correo. Esos datos quedan en Stripe y no se pueden
  borrar desde AVILON. Si hace falta, se gestionan desde el panel de Stripe.
- **Registros técnicos de Supabase:** la auditoría de Auth y los registros de la
  propia función, que incluyen el UUID. Los guarda y borra Supabase según la
  retención de tu plan. Solo tienen acceso los administradores del proyecto.
- **Copias locales del escritorio:** si se elimina la cuenta desde la web, la web
  no puede acceder a los equipos del usuario. Se le avisa en el diálogo. Desde el
  programa sí se borran.

Revisa la política de privacidad de la web (`/privacidad`) para que describa este
derecho de supresión y estos plazos. La política está en el bundle compilado de la
web y no se ha modificado.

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
- **Reautenticación (web):** antes de llamar a la función, la web pide la
  contraseña y vuelve a iniciar sesión (`signInWithPassword`). Así comprueba que
  quien pulsa el botón conoce la contraseña, y la petición sale con un token
  recién emitido. También exige escribir el correo de la cuenta y marcar la casilla
  «Entiendo…».
  - **Límite:** la función no exige un inicio de sesión reciente. Exigirlo en el
    servidor (por ejemplo, con el `iat`/`amr` del JWT) rompería AVILON 4.2 de
    escritorio, que llama con su sesión guardada tras una doble confirmación.
    Quien robe un token de acceso válido podría llamar a la función directamente,
    igual que hoy podría borrar la biblioteca con ese mismo token.
- **CORS:** la función responde con `Access-Control-Allow-Origin: *`. No supone
  riesgo de CSRF, porque sin un token válido en `Authorization` la respuesta es
  401.

## Despliegue

**Estado el 2026-12-14** (`supabase functions list`): `delete-account` está
desplegada (versión 1, ACTIVE, `verify_jwt: false`). Su código es idéntico al
del repositorio **antes** de añadir el barrido final de Storage. La versión
desplegada funciona con la web y con el escritorio. Para tener también el barrido
final, vuelve a desplegarla con el comando de abajo. El cambio no modifica las
respuestas: es compatible con AVILON 4.2.

### Limpiar archivos huérfanos (procedimiento)

Tras una eliminación, un equipo con un token de acceso emitido antes del borrado
(caduca en 1 hora como máximo) aún podría subir un archivo a `<uuid>/`. La
función hace un barrido final, pero lo que se suba después solo se detecta así
(solo lectura):

```sql
select o.name, o.created_at
from storage.objects o
where o.bucket_id = 'avilon-media'
  and not exists (
    select 1 from auth.users u
    where u.id::text = (storage.foldername(o.name))[1]
  );
```

Bórralos desde el panel: Storage → `avilon-media` → carpeta `<uuid>` → Delete.
Conviene hacerlo de vez en cuando, por ejemplo una vez al mes.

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
