# Foto y portada del perfil (escritorio y web)

AVILON guarda la foto de perfil y la portada (banner) **en la cuenta**, no en el
equipo. Escritorio y web usan exactamente los mismos datos: una fila de
`public.profiles` y unos ficheros del bucket `avilon-media`. No hay un sistema
aparte para cada plataforma.

## Estado: preparado, desplegado y verificado

Tres niveles distintos: **preparado** significa que el código o el SQL existe en el
repositorio; **desplegado** significa que se aplicó en el proyecto Supabase real;
**verificado** indica cómo se ha comprobado.

| Pieza | Preparado | Desplegado | Verificado |
|---|---|---|---|
Estado comprobado el 2026-12-14 con consultas de solo lectura
(`supabase db query --remote --read-only` y `supabase functions list`):

| Pieza | Preparado | Desplegado | Verificado |
|---|---|---|---|
| `migrations/003_profile_media.sql` | Sí | **Sí** | En el proyecto real: las 6 columnas, las restricciones `profiles_*_path_own`, el trigger `profiles_touch_media` y `UPDATE` de `authenticated` solo sobre `username`, `avatar_path` y `banner_path`. |
| `schema.sql` (instalaciones nuevas) | Sí, mismo contenido que 002 + 003 | No aplica | Pruebas estáticas. |
| Bucket `avilon-media` y sus 4 políticas `avilon_media_*_own` | Ya existían; no cambian | **Sí** | En el proyecto real: privado, 50 MB, sin restricción de tipos MIME y las 4 políticas por carpeta `<uuid>/`. |
| Edge Function `delete-account` | Sí; su código borra recursivamente `<uuid>/`, incluido `<uuid>/profile/` | **Sí (versión 1)**, idéntica al repositorio antes del barrido final de Storage añadido después (ver `DELETE_ACCOUNT.md`) | Pruebas con Storage simulado y de extremo a extremo con la web. |
| AVILON escritorio | Sí | No publicado | Pruebas automáticas contra Supabase simulado. |
| Web (`/cuenta/`, pestaña «Perfil») | **Sí** | No publicada | Pruebas de extremo a extremo en Chrome contra un Supabase simulado, con el cliente HTTP real del escritorio. |

Consecuencias:

- Si un servidor no tuviera la 003, el perfil del escritorio muestra «El
  servidor de AVILON todavía no admite fotos ni portadas de perfil» y la web, lo
  mismo; ninguno de los dos cambia nada.
- Si un administrador borra un usuario a mano en el panel de Supabase, la fila de
  `profiles` desaparece (`on delete cascade`), pero los ficheros de
  `avilon-media/<uuid>/` **no**: hay que borrarlos a mano en Storage. Usa
  `delete-account` (desde el programa o la web) en lugar del panel.

## Orden de las migraciones

| Paso | Qué | Cuándo |
|---|---|---|
| 0 | Esquema original (el que ya está desplegado) | Ya hecho |
| 1 | `migrations/002_trigger_and_rls.sql` | Si aún no está aplicada (compruébalo antes, ver abajo) |
| 2 | `migrations/003_profile_media.sql` | Después de la 002 |

`schema.sql` es solo para proyectos **nuevos** (equivale a 0 + 002 + 003). No lo
ejecutes sobre el proyecto existente.

La 003 **no depende** de que la 002 esté aplicada. Por sí sola deja los permisos
del perfil cerrados (ver «Permisos»). Aun así, conviene aplicar antes la 002,
porque corrige otras cosas: el trigger de alta de usuarios y los permisos de
`anon` y de `games`/`user_settings`.

### Comprobar antes (solo lectura)

```sql
select privilege_type from information_schema.role_table_grants
 where table_schema = 'public' and table_name = 'profiles'
   and grantee = 'authenticated';
```

- Si aparece `UPDATE` (o `INSERT`, `DELETE`, `TRUNCATE`…), la 002 **no** está
  aplicada: aplícala primero.
- Si solo aparece `SELECT`, la 002 ya está aplicada.

```sql
select allowed_mime_types from storage.buckets where id = 'avilon-media';
```

Debe ser NULL o incluir `image/webp`.

### Aplicar

1. Haz una copia de seguridad o confirma que existe una reciente (Database → Backups).
2. Si hace falta, aplica la 002: SQL Editor → New query → pega el fichero
   **completo** → *Run*.
3. Aplica la 003 de la misma forma. Ambas son repetibles: si una falla a medias,
   se puede volver a ejecutar entera. Para aplicarlo todo o nada, rodea el
   contenido con `begin;` … `commit;`.
4. Comprueba:
   ```sql
   select column_name from information_schema.columns
    where table_schema = 'public' and table_name = 'profiles';
   -- id, username, created_at, avatar_path, banner_path, media_updated_at
   select column_name from information_schema.column_privileges
    where table_schema = 'public' and table_name = 'profiles'
      and grantee = 'authenticated' and privilege_type = 'UPDATE';
   -- avatar_path, banner_path, username (nunca media_updated_at)
   select count(*), count(avatar_path), count(banner_path) from public.profiles;
   -- n, 0, 0
   ```
5. Si AVILON sigue diciendo que el servidor no admite imágenes, ejecuta
   `notify pgrst, 'reload schema';`.
6. Prueba con **dos cuentas de prueba**:
   - pon foto y portada con una;
   - comprueba en Storage que los ficheros están en `<uuid>/profile/`;
   - comprueba que la otra cuenta no puede verlos.

La 003 **no borra ni modifica** ningún dato. Añade tres columnas opcionales
(NULL en todos los perfiles existentes), dos restricciones, un trigger y los
permisos de columna.

## Modelo de datos

### `public.profiles` (columnas nuevas)

| Columna | Tipo | Quién la escribe | Contenido |
|---|---|---|---|
| `avatar_path` | `text` NULL | el usuario (solo su fila) | Ruta en Storage de la foto, o NULL (imagen predeterminada: iniciales). |
| `banner_path` | `text` NULL | el usuario (solo su fila) | Ruta en Storage de la portada, o NULL (sin portada). |
| `media_updated_at` | `timestamptz` NULL | **solo el servidor** (trigger) | Fecha del último cambio de foto o portada. |

Reglas en la base de datos:

- **RLS** (ya existente): cada usuario solo puede leer y actualizar su propia fila.
- **Permisos**: la 003 ejecuta `revoke update on table public.profiles from
  authenticated` y `grant update (username, avatar_path, banner_path)`.
  - **Con la 002 aplicada**, el resultado es el mismo que antes más las dos
    rutas: la 002 ya dejaba solo `update (username)`. En PostgreSQL, revocar a
    nivel de tabla también quita los permisos de columna; por eso se vuelve a
    conceder `username`.
  - **Sin la 002**, Supabase concede por defecto UPDATE sobre toda la tabla. La
    003 lo reduce a esas tres columnas, para que nadie pueda tocar
    `media_updated_at`, `created_at` ni `id`.
  - No toca SELECT, INSERT, DELETE ni nada de `anon`. Esos permisos son cosa de
    la 002; además, sin políticas de INSERT y DELETE, RLS ya los deniega.
- **`media_updated_at`** lo pone el trigger `profiles_touch_media` cuando cambia
  alguna ruta. Si un UPDATE no cambia las rutas, el trigger conserva el valor
  anterior aunque alguien intentara cambiarlo. Es una segunda barrera aparte de
  los permisos, que también afecta al rol de servicio.
- **Restricciones** `profiles_avatar_path_own` / `profiles_banner_path_own`: la
  ruta debe ser NULL o tener la forma
  `<id de la fila>/profile/avatar-<nombre>.<webp|png|jpg|jpeg>` (o `banner-…`).
  Nadie puede apuntar su perfil a ficheros de otra cuenta.
- En la base de datos **nunca** se guarda la imagen (ni Base64): solo la ruta.

### Storage: `avilon-media` (privado)

```
avilon-media/<uuid>/profile/avatar-<sha256[:24]>.webp   512 × 512
avilon-media/<uuid>/profile/banner-<sha256[:24]>.webp   1500 × 500 (3:1)
```

- Las políticas existentes (`avilon_media_*_own`) ya limitan cada cuenta a su
  carpeta `<uuid>/`: nadie puede leer, subir ni borrar imágenes de otra cuenta.
- El nombre depende del contenido (SHA-256): la misma imagen siempre tiene la
  misma ruta, así que no se duplican ficheros. Al sustituir una imagen cambia la
  ruta, lo que además invalida cualquier caché (los ficheros se suben con
  `cache-control: max-age=31536000`).
- AVILON guarda las imágenes ya recortadas y reescaladas (WebP; la foto
  conserva la transparencia). La web debe hacer lo mismo para que ambos clientes
  vean lo mismo.

### Orden de las operaciones (lo que debe hacer cualquier cliente)

**Cambiar** la foto o la portada:
1. Subir el fichero nuevo a `<uuid>/profile/<tipo>-<hash>.<ext>`.
2. `PATCH profiles` con la ruta nueva (`update … set avatar_path = … where id = auth.uid()`).
   - Si falla, borrar el fichero recién subido. El perfil sigue con la imagen anterior.
3. Borrar el fichero anterior (si era distinto). Si falla, solo queda un fichero
   huérfano dentro de la carpeta del usuario. Se elimina al borrar la cuenta.

**Quitar**: `PATCH` a NULL y después borrar el fichero.

Así, un corte de conexión nunca deja el perfil apuntando a un fichero que no existe.

## Comportamiento en el escritorio

- **Al iniciar AVILON, al iniciar sesión y al abrir «Mi perfil»**:
  1. lee `avatar_path`, `banner_path` y `media_updated_at`;
  2. descarga las imágenes que no tenga, **cada una por separado**:
     - si la portada falla (el fichero no existe en Storage, error de red o del
       servidor), la foto se descarga igualmente, y al revés;
     - la que falla conserva su copia local anterior: no se borra ni se sustituye
       por la imagen predeterminada, y se reintenta en la siguiente consulta;
     - el motivo (`missing`, `temporary`, `rejected` o `local`) solo se
       registra en la consola, sin el token; al usuario no se le muestran
       mensajes internos;
     - una sesión caducada o un cambio de cuenta sí detienen la descarga entera.

  Así los cambios hechos en la web o en otro equipo aparecen en el escritorio.
- **Copia local** en `accounts/<uuid>/profile/` y última fila conocida en
  `cloud/profile_<uuid>.json`. Sirven para verlas sin conexión y al reiniciar.
  Se borran con el resto de datos locales si se elimina la cuenta.
  Las rutas que no sean de la cuenta abierta se ignoran.
- **Validación antes de subir**:
  - formatos PNG, JPG, WebP, GIF (primer fotograma) y BMP;
  - como máximo 20 MB y 40 megapíxeles;
  - como mínimo 128 × 128 px para la foto y 600 × 200 px para la portada;
  - se aplica la orientación EXIF.
- **Editor con vista previa**:
  - el usuario encuadra la imagen (arrastrar) y ajusta el zoom antes de guardar;
  - si la subida falla, la ventana se queda abierta con el mensaje y el perfil no cambia.

## Comportamiento en la web (`/cuenta/`, pestaña «Perfil»)

Implementado en `cuenta/cuenta.js` de la web, con los mismos datos y reglas que el escritorio:

1. **Lectura:** `select username, created_at, avatar_path, banner_path, media_updated_at`
   de la fila propia. Solo se muestran rutas de la carpeta de la propia cuenta y del tipo
   correcto (la misma comprobación que `valid_profile_media_key`).
2. **Imágenes:** URL firmadas de 1 hora (`createSignedUrls`), que se renuevan solas
   mientras la página sigue abierta. Si una imagen no carga, la web muestra las
   iniciales (hasta dos, como `initials()`) o la portada predeterminada, nunca un icono roto.
3. **Caché:** la ruta incluye el SHA-256 del contenido, así que una imagen nueva siempre
   tiene otra ruta y otra URL firmada. Nunca se muestra la anterior desde caché.
4. **Refresco:** se vuelve a leer la fila al abrir la pestaña «Perfil», al volver a la
   pestaña del navegador (pasado un minuto) y al recargar la página. Así aparecen los
   cambios hechos en el escritorio.
5. **Edición:**
   - validación idéntica: PNG, JPG, WebP, GIF y BMP; 20 MB; 40 MP, comprobados antes de
     decodificar; mínimos de 128 × 128 y 600 × 200; orientación EXIF;
   - editor con arrastre, zoom de 1 a 4× (rueda, pellizco o teclado) y vista previa;
   - salida de 512 × 512 o 1500 × 500 en WebP, con calidad 0,88 para la foto y 0,85 para
     la portada. La foto conserva la transparencia y la portada se aplana sobre negro.
     Si el navegador no sabe codificar WebP, usa PNG para la foto o JPEG para la
     portada; ambos formatos los admiten la base de datos y el escritorio;
   - mismo orden de operaciones que `_change_profile_image`: subir, `PATCH` (si falla,
     se retira lo subido) y borrar la anterior.
6. **Nombre:** se guarda en `profiles.username` y en `user_metadata.username`. Este
   último es el que muestra el escritorio, que lo lee de Auth al abrir «Mi perfil».
7. **Sin clave de servicio:** todo funciona con la sesión del usuario, RLS y los
   permisos por columna.
