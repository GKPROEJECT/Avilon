"""Sincronización en la nube de AVILON con Supabase.

Solo usa la biblioteca estándar (urllib) para hablar con las APIs REST de
Supabase: Auth (GoTrue), base de datos (PostgREST) y Storage.

Modelo de sincronización
------------------------
La biblioteca local (avilon_games.json + imágenes) sigue siendo la copia de
trabajo, de modo que Avilon funciona igual sin conexión.  Para cada usuario se
guarda un "estado de sincronización" con el hash de cada juego tal y como se
subió por última vez.  Con ese estado se hace una fusión de tres vías
(local / nube / último estado común) que permite saber qué cambió en este
equipo, qué cambió en otro equipo y qué se borró en cada lado.
"""

import copy
import hashlib
import itertools
import json
import mimetypes
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


# ---------------------------------------------------------------------------
# Configuración del proyecto Supabase
# ---------------------------------------------------------------------------
# La "anon key" (publishable key) es pública por diseño: la seguridad la dan
# las políticas RLS definidas en supabase/schema.sql.
SUPABASE_URL = os.environ.get(
    "AVILON_SUPABASE_URL", "https://erhreflhzfdkxmpihihs.supabase.co"
)
SUPABASE_ANON_KEY = os.environ.get(
    "AVILON_SUPABASE_ANON_KEY", "sb_publishable_t0Z7YpE-ST7gMVj3WcPoKw_-v-rZAwL"
)

STORAGE_BUCKET = "avilon-media"
GAMES_TABLE = "games"
SETTINGS_TABLE = "user_settings"
PROFILES_TABLE = "profiles"
# Imágenes del perfil (foto y portada).  Se guardan en el mismo bucket que las
# portadas de los juegos, dentro de la carpeta de la cuenta:
#     avilon-media/<uuid>/profile/<tipo>-<sha256[:24]>.<ext>
# y la tabla profiles guarda solo la ruta (avatar_path / banner_path).  Ver
# supabase/PROFILE_MEDIA.md: la web usa exactamente los mismos campos.
PROFILE_MEDIA_KINDS = ("avatar", "banner")
PROFILE_MEDIA_FOLDER = "profile"
PROFILE_MEDIA_TYPES = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
PROFILE_MEDIA_MAX_BYTES = 5 * 1024 * 1024     # imagen ya procesada (≈ 50–400 KB en la práctica)
PROFILE_MEDIA_KEY_RE = re.compile(
    r"^(?P<uid>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/profile/"
    r"(?P<kind>avatar|banner)-(?P<name>[A-Za-z0-9_-]{1,64})\.(?P<ext>webp|png|jpe?g)$")
SYNCED_SETTINGS = ("language", "theme", "keybinds")
# Debe coincidir con file_size_limit del bucket (supabase/schema.sql).
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# Reintentos ante errores temporales: 45 s, 90 s, 180 s... hasta 15 min.
RETRY_BASE_SECONDS = 45
RETRY_MAX_SECONDS = 15 * 60
# Datos de la cuenta (Supabase Auth) que se guardan con la sesión para el perfil.
PROFILE_FIELDS = ("created_at", "email_confirmed_at", "confirmed_at")
# Sincronización automática mientras AVILON está abierto (segundos).
PERIODIC_SYNC_SECONDS = 60
# Estados HTTP que indican un problema pasajero: se reintenta más tarde.
TRANSIENT_STATUSES = {408, 425, 429}
# Estados HTTP con los que repetir la misma petición no va a funcionar.
PERMANENT_STATUSES = {400, 403, 404, 409, 410, 413, 415, 422}
USER_AGENT = "Avilon-Desktop"
# Bibliotecas locales: la de "sin cuenta" sigue en la raíz de los datos y cada
# cuenta tiene la suya en accounts/<uid>/.  Nunca se mezclan automáticamente.
LIBRARY_FILE = "avilon_games.json"
LIBRARY_IMAGES = "game_images"
ACCOUNTS_DIR = "accounts"
LIBRARIES_VERSION = 1
# Protección contra borrados masivos: más de estos borrados en una sola subida
# se retienen hasta que el usuario pulse «Sincronizar ahora».
MASS_DELETE_LIMIT = 10
# Juegos que la nube ha perdido de golpe: si faltan al menos estos y son al
# menos la mitad de los sincronizados, no se quitan de este equipo.
MASS_MISSING_MIN = 2
# Recuperación de contraseña con apertura automática de AVILON:
# /recover pide a Supabase que, tras validar el enlace del correo, redirija el
# navegador a esta dirección (que abre AVILON).  Supabase SOLO lo hace si la
# dirección está en Authentication → URL Configuration → Redirect URLs; si no,
# redirige a la Site URL y la recuperación sigue funcionando pegando el enlace.
APP_LINK_SCHEME = "avilon"
RECOVERY_REDIRECT_URL = "avilon://auth/recovery"
MAX_APP_LINK_LENGTH = 8192
# Una petición de recuperación hecha desde este equipo vale lo que el enlace
# del correo (1 hora en el proyecto).  Solo se guarda el correo y la hora.
RECOVERY_REQUEST_TTL = 3600
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Eliminación de la cuenta: la hace la Edge Function supabase/functions/delete-account
# (con privilegios de administrador SOLO en el servidor).  AVILON solo envía el
# token de la sesión; nunca tiene la clave de servicio.
DELETE_ACCOUNT_FUNCTION = "delete-account"
DELETE_ACCOUNT_CONFIRM = "DELETE_MY_ACCOUNT"
# Errores de la función tras los que puede faltar algo en la nube (no se vuelve
# a sincronizar esa cuenta hasta repetir la eliminación).
DELETION_PARTIAL_CODES = {"auth_failed", "cleanup_failed", "still_exists"}


def _load_external_config(data_dir):
    """Permite configurar Supabase sin tocar el código (cloud_config.json)."""
    url, key = SUPABASE_URL, SUPABASE_ANON_KEY
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "cloud_config.json"),
        os.path.join(data_dir, "cloud_config.json"),
    ]
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        url = url or data.get("supabase_url", "")
        key = key or data.get("supabase_anon_key", "")
    return url.rstrip("/"), key


# ---------------------------------------------------------------------------
# Textos de la interfaz de cuenta
# ---------------------------------------------------------------------------
TEXTS = {
    "es": {
        "tab_login": "Iniciar sesión",
        "tab_register": "Crear cuenta",
        "login_title": "Bienvenido de nuevo",
        "login_subtitle": "Inicia sesión para sincronizar tu biblioteca.",
        "register_title": "Crea tu cuenta",
        "register_subtitle": "Guarda tus juegos, mapas y objetivos en la nube.",
        "username": "NOMBRE DE USUARIO",
        "email": "CORREO ELECTRÓNICO",
        "password": "CONTRASEÑA",
        "confirm_password": "CONFIRMAR CONTRASEÑA",
        "show": "Mostrar",
        "hide": "Ocultar",
        "login_button": "Iniciar sesión",
        "register_button": "Crear cuenta",
        "forgot_password": "¿Olvidaste tu contraseña?",
        "continue_offline": "Continuar sin cuenta",
        "offline_hint": "Podrás iniciar sesión más tarde desde el menú Cuenta.",
        "connecting": "Conectando",
        "hero_tagline": "Tu biblioteca de mapas y guías,\nsincronizada en todos tus equipos.",
        "feature_sync": "Sincronización automática en la nube",
        "feature_maps": "Mapas, guías y carátulas siempre contigo",
        "feature_goals": "Objetivos y favoritos en cualquier PC",
        "err_email": "Introduce un correo electrónico válido.",
        "err_password_short": "La contraseña debe tener al menos 8 caracteres.",
        "err_password_match": "Las contraseñas no coinciden.",
        "err_username": "El nombre de usuario debe tener entre 3 y 24 caracteres.",
        "err_invalid_credentials": "Correo o contraseña incorrectos.",
        "err_email_not_confirmed": "Confirma tu correo antes de iniciar sesión. Revisa tu bandeja de entrada.",
        "err_user_exists": "Ya existe una cuenta con ese correo.",
        "err_weak_password": "La contraseña es demasiado débil.",
        "err_rate_limit": "Demasiados intentos. Espera unos minutos y vuelve a probar.",
        "err_network": "No se pudo conectar con el servidor. Comprueba tu conexión.",
        "err_not_configured": "La nube de Avilon no está configurada en esta instalación.",
        "err_signup_disabled": "El registro de cuentas está desactivado temporalmente.",
        "err_generic": "Ha ocurrido un error inesperado. Inténtalo de nuevo en unos minutos.",
        "confirm_email_sent": "¡Cuenta creada! Te hemos enviado un código de verificación por correo.",
        "reset_sent": "Si el correo está registrado, te llegará un mensaje para restablecer la contraseña.",
        "verify_title": "Confirma tu correo",
        "verify_subtitle": "Escribe el código que hemos enviado a {email} para activar tu cuenta.",
        "verify_button": "Verificar y entrar",
        "reset_title": "Nueva contraseña",
        "reset_subtitle": "Hemos enviado un correo a {email}. Pulsa «Restablecer contraseña» en ese correo desde "
                          "este equipo. Si AVILON no se abre solo, copia el enlace del botón (clic derecho → "
                          "Copiar dirección del enlace) y pégalo aquí.",
        "recovery_link_subtitle": "Enlace de recuperación recibido. Elige una contraseña nueva para {email}.",
        "recovery_link_need_email": "Enlace de recuperación recibido. Escribe el correo de tu cuenta y elige "
                                    "una contraseña nueva.",
        "recovery_link_logged_in": "Ya has iniciado sesión como {email}. Para usar un enlace de recuperación, "
                                   "cierra antes la sesión desde el menú Cuenta.",
        "reset_button": "Cambiar contraseña y entrar",
        "code": "CÓDIGO DE VERIFICACIÓN",
        "new_password": "NUEVA CONTRASEÑA",
        "resend_code": "Reenviar código",
        "back_to_login": "← Volver",
        "code_resent": "Te hemos enviado un código nuevo.",
        "link_hint": "¿Te ha llegado un enlace en lugar de un código? Ábrelo para confirmar la cuenta y después vuelve e inicia sesión.",
        "err_code": "Introduce el código numérico que te hemos enviado por correo.",
        "code_or_link": "ENLACE O CÓDIGO DEL CORREO",
        "resend_email": "Reenviar correo",
        "reset_link_hint": "¿Ya abriste el enlace en el navegador? Copia la dirección completa de la página que "
                           "se abrió y pégala aquí. No compartas ese enlace con nadie.",
        "err_code_or_link": "Pega el enlace del correo de recuperación o escribe el código que te hemos enviado.",
        "err_recovery_link_invalid": "El enlace no es válido, ha caducado o ya se ha usado. "
                                     "Pulsa «Reenviar correo» para recibir uno nuevo.",
        "err_recovery_link_unrecognized": "No reconocemos ese enlace. Copia el enlace del botón «Restablecer "
                                          "contraseña» del correo (clic derecho → Copiar dirección del enlace).",
        "err_recovery_link_foreign": "Por seguridad, solo se aceptan enlaces del correo de recuperación de AVILON.",
        "err_recovery_link_wrong_type": "Ese enlace no es de recuperación de contraseña. "
                                        "Usa el del correo «Restablecer contraseña».",
        "err_recovery_link_other_email": "Ese enlace pertenece a otra dirección de correo. "
                                         "Usa el enlace que hemos enviado a tu correo.",
        "err_code_invalid": "El código no es válido o ha caducado. Pide uno nuevo.",
        "err_same_password": "La nueva contraseña debe ser distinta de la anterior.",
        "err_email_not_authorized": "El servidor de correo de Avilon aún no puede enviar a esta dirección.",
        "err_email_rejected": "El servidor no acepta esta dirección de correo. Revisa que esté bien escrita o usa otra.",
        "err_email_send_failed": "No hemos podido enviar el correo. Espera unos minutos y vuelve a intentarlo.",
        "err_rate_limit_wait": "Por seguridad, espera {seconds} segundos antes de pedir otro código.",
        "err_email_not_confirmed_code": "Tu cuenta aún no está confirmada. Escribe el código que te enviamos por correo. "
                                        "Si ha caducado o no lo encuentras, pulsa «Reenviar código» para recibir uno nuevo.",
        "change_email": "Cambiar correo",
        "change_email_reset_hint": "Corrige tu correo y vuelve a pulsar «¿Olvidaste tu contraseña?».",
        "reset_need_email": "Escribe tu correo arriba y vuelve a pulsar el enlace.",
        "account_menu": "Cuenta",
        "menu_login": "Iniciar sesión / Registrarse…",
        "menu_sync_now": "Sincronizar ahora",
        "menu_logout": "Cerrar sesión",
        "chip_guest": "Invitado",
        "chip_login": "Iniciar sesión",
        "status_synced": "Sincronizado",
        "status_syncing": "Sincronizando…",
        "status_error": "Sin conexión — se reintentará",
        "status_expired": "Sesión caducada",
        "status_local": "Solo local",
        "status_partial": "Sincronizado · {n} pendientes",
        "menu_sync_issues": "Elementos sin sincronizar ({n})…",
        "issues_title": "Elementos sin sincronizar",
        "issues_intro": "Estos elementos no se han podido sincronizar. El resto de tu biblioteca está al día y las imágenes que ya tenías en este equipo se conservan.",
        "issues_footer": "Los errores temporales se reintentan solos. El resto se volverá a intentar cuando el archivo cambie o pulses «Sincronizar ahora».",
        "issue_download": "descarga",
        "issue_upload": "subida",
        "reason_missing": "no existe en la nube",
        "reason_corrupt": "el archivo recibido está dañado",
        "reason_local_write": "no se puede guardar en este equipo",
        "reason_temporary": "error temporal, se reintentará",
        "issue_cover": "Carátula",
        "issue_map": "Mapa/guía",
        "issue_row": "Datos del juego",
        "issue_settings": "Ajustes",
        "reason_too_large": "supera el límite de 50 MB",
        "reason_unreadable": "no se puede leer el archivo",
        "reason_rejected": "el servidor lo ha rechazado",
        "logout_confirm": "¿Cerrar sesión? Tus juegos seguirán disponibles en este equipo, pero dejarán de sincronizarse.",
        "session_expired": "Tu sesión ha caducado. Vuelve a iniciar sesión para seguir sincronizando.",
        "issue_missing": "Falta en la nube",
        "reason_invalid_data": "el servidor no acepta estos datos (revisa el nombre y los campos del juego)",
        "reason_permission": "tu cuenta no tiene permiso para guardarlo; cierra sesión y vuelve a entrar",
        "account_missing": "La cuenta con la que estaba abierta la sesión ya no existe en el servidor (puede haberse eliminado).\n\nSe ha cerrado la sesión en este equipo. Los juegos de esa cuenta siguen guardados aquí y no se ha borrado nada.\n\nInicia sesión con tu cuenta actual.",
        "reason_cloud_missing": "la nube ya no tiene este juego; se conserva en este equipo y no se ha borrado",
        "issue_deletion": "Borrado pendiente",
        "reason_mass_delete": "por seguridad no se borran tantos juegos de la nube a la vez; pulsa «Sincronizar ahora» para confirmarlo",
        "copy_guest_prompt": "Esta cuenta todavía no tiene juegos.\n\n¿Quieres copiar a esta cuenta los {n} juegos de la biblioteca sin cuenta?\n\nLa biblioteca sin cuenta no cambia: los juegos se copian, no se mueven.",
        "other_owner": "La biblioteca de este equipo pertenece a otra cuenta de Avilon.\n\n¿Quieres sustituirla por la biblioteca de esta cuenta?\n\nSí: usar solo los juegos de esta cuenta.\nNo: añadir también los juegos locales a esta cuenta.",
        "first_sync_done": "Biblioteca sincronizada con tu cuenta.",
        "signed_in_as": "Conectado como",
        "profile_tooltip": "Mi perfil",
        "profile_title": "Mi perfil",
        "profile_account_section": "Información de la cuenta",
        "profile_library_section": "Biblioteca",
        "profile_actions_section": "Acciones",
        "profile_username": "Nombre de usuario",
        "profile_email": "Correo electrónico",
        "profile_verification": "Verificación del correo",
        "profile_verified": "Verificado",
        "profile_unverified": "Pendiente de verificar",
        "profile_checking": "Comprobando…",
        "profile_unavailable": "No disponible",
        "profile_created": "Cuenta creada",
        "profile_session_type": "Tipo de sesión",
        "profile_session_account": "Cuenta AVILON conectada",
        "profile_badge_account": "Cuenta AVILON",
        "profile_guest_title": "Modo sin cuenta",
        "profile_guest_subtitle": "Tu biblioteca se guarda solo en este equipo.",
        "profile_badge_guest": "Modo local",
        "profile_session_guest": "Local, sin cuenta",
        "profile_account_label": "Cuenta AVILON",
        "profile_no_account": "No has iniciado sesión",
        "profile_storage": "Almacenamiento",
        "profile_storage_local": "Solo en este equipo",
        "profile_storage_cloud": "Este equipo y tu cuenta",
        "profile_games": "Juegos",
        "profile_favorites": "Favoritos",
        "profile_login": "Iniciar sesión o crear cuenta",
        "profile_login_hint": "Con una cuenta AVILON tus juegos se sincronizan entre tus equipos. La biblioteca de este modo no se modifica.",
        "profile_logout_hint": "Al cerrar sesión, tus juegos siguen guardados en este equipo y volverás a la pantalla de inicio de sesión.",
    },
    "en": {
        "tab_login": "Sign in",
        "tab_register": "Create account",
        "login_title": "Welcome back",
        "login_subtitle": "Sign in to sync your library.",
        "register_title": "Create your account",
        "register_subtitle": "Keep your games, maps and goals in the cloud.",
        "username": "USERNAME",
        "email": "EMAIL",
        "password": "PASSWORD",
        "confirm_password": "CONFIRM PASSWORD",
        "show": "Show",
        "hide": "Hide",
        "login_button": "Sign in",
        "register_button": "Create account",
        "forgot_password": "Forgot your password?",
        "continue_offline": "Continue without an account",
        "offline_hint": "You can sign in later from the Account menu.",
        "connecting": "Connecting",
        "hero_tagline": "Your library of maps and guides,\nsynced across all your devices.",
        "feature_sync": "Automatic cloud sync",
        "feature_maps": "Maps, guides and covers always with you",
        "feature_goals": "Goals and favorites on any PC",
        "err_email": "Enter a valid email address.",
        "err_password_short": "Password must be at least 8 characters long.",
        "err_password_match": "Passwords do not match.",
        "err_username": "Username must be between 3 and 24 characters.",
        "err_invalid_credentials": "Incorrect email or password.",
        "err_email_not_confirmed": "Confirm your email before signing in. Check your inbox.",
        "err_user_exists": "An account with that email already exists.",
        "err_weak_password": "That password is too weak.",
        "err_rate_limit": "Too many attempts. Wait a few minutes and try again.",
        "err_network": "Could not reach the server. Check your connection.",
        "err_not_configured": "Avilon cloud is not configured in this installation.",
        "err_signup_disabled": "Sign-ups are temporarily disabled.",
        "err_generic": "Something went wrong. Please try again in a few minutes.",
        "confirm_email_sent": "Account created! We emailed you a verification code.",
        "reset_sent": "If that email is registered, you will receive a message to reset your password.",
        "verify_title": "Confirm your email",
        "verify_subtitle": "Enter the code we sent to {email} to activate your account.",
        "verify_button": "Verify and sign in",
        "reset_title": "New password",
        "reset_subtitle": "We sent an email to {email}. Click \"Reset password\" in that email on this "
                          "computer. If AVILON doesn't open by itself, copy the button's link (right-click → "
                          "Copy link address) and paste it here.",
        "recovery_link_subtitle": "Recovery link received. Choose a new password for {email}.",
        "recovery_link_need_email": "Recovery link received. Enter your account email and choose a new password.",
        "recovery_link_logged_in": "You're already signed in as {email}. To use a recovery link, sign out "
                                   "first from the Account menu.",
        "reset_button": "Change password and sign in",
        "code": "VERIFICATION CODE",
        "new_password": "NEW PASSWORD",
        "resend_code": "Resend code",
        "back_to_login": "← Back",
        "code_resent": "We sent you a new code.",
        "link_hint": "Got a link instead of a code? Open it to confirm your account, then come back and sign in.",
        "err_code": "Enter the numeric code we emailed you.",
        "code_or_link": "LINK OR CODE FROM THE EMAIL",
        "resend_email": "Resend email",
        "reset_link_hint": "Already opened the link in your browser? Copy the full address of the page that "
                           "opened and paste it here. Don't share that link with anyone.",
        "err_code_or_link": "Paste the link from the recovery email or enter the code we sent you.",
        "err_recovery_link_invalid": "That link is invalid, has expired or has already been used. "
                                     "Click \"Resend email\" to get a new one.",
        "err_recovery_link_unrecognized": "We don't recognise that link. Copy the link of the \"Reset password\" "
                                          "button in the email (right-click → Copy link address).",
        "err_recovery_link_foreign": "For security reasons, only links from AVILON's recovery email are accepted.",
        "err_recovery_link_wrong_type": "That link is not a password recovery link. "
                                        "Use the one from the \"Reset password\" email.",
        "err_recovery_link_other_email": "That link belongs to a different email address. "
                                         "Use the link we sent to your email.",
        "err_code_invalid": "That code is invalid or has expired. Request a new one.",
        "err_same_password": "The new password must be different from the old one.",
        "err_email_not_authorized": "Avilon's mail server cannot send to this address yet.",
        "err_email_rejected": "The server does not accept this email address. Check it is spelled correctly or use another one.",
        "err_email_send_failed": "We couldn't send the email. Wait a few minutes and try again.",
        "err_rate_limit_wait": "For security reasons, wait {seconds} seconds before requesting another code.",
        "err_email_not_confirmed_code": "Your account is not confirmed yet. Enter the code we emailed you. "
                                        "If it has expired or you can't find it, click \"Resend code\" to get a new one.",
        "change_email": "Change email",
        "change_email_reset_hint": "Fix your email and click \"Forgot your password?\" again.",
        "reset_need_email": "Type your email above and click the link again.",
        "account_menu": "Account",
        "menu_login": "Sign in / Register…",
        "menu_sync_now": "Sync now",
        "menu_logout": "Sign out",
        "chip_guest": "Guest",
        "chip_login": "Sign in",
        "status_synced": "Synced",
        "status_syncing": "Syncing…",
        "status_error": "Offline — will retry",
        "status_expired": "Session expired",
        "status_local": "Local only",
        "status_partial": "Synced · {n} pending",
        "menu_sync_issues": "Items not synced ({n})…",
        "issues_title": "Items not synced",
        "issues_intro": "These items could not be synced. The rest of your library is up to date and the images already on this computer are kept.",
        "issues_footer": "Temporary errors are retried automatically. The rest will be retried when the file changes or you click “Sync now”.",
        "issue_download": "download",
        "issue_upload": "upload",
        "reason_missing": "not found in the cloud",
        "reason_corrupt": "the received file is damaged",
        "reason_local_write": "cannot be saved on this computer",
        "reason_temporary": "temporary error, will retry",
        "issue_cover": "Cover",
        "issue_map": "Map/guide",
        "issue_row": "Game data",
        "issue_settings": "Settings",
        "reason_too_large": "exceeds the 50 MB limit",
        "reason_unreadable": "the file cannot be read",
        "reason_rejected": "rejected by the server",
        "logout_confirm": "Sign out? Your games stay on this computer but will stop syncing.",
        "session_expired": "Your session has expired. Sign in again to keep syncing.",
        "issue_missing": "Missing from the cloud",
        "reason_invalid_data": "the server does not accept this data (check the game's name and fields)",
        "reason_permission": "your account is not allowed to save it; sign out and sign in again",
        "account_missing": "The account this session belonged to no longer exists on the server (it may have been deleted).\n\nYou have been signed out on this computer. That account's games are still stored here and nothing has been deleted.\n\nSign in with your current account.",
        "reason_cloud_missing": "the cloud no longer has this game; it is kept on this computer and has not been deleted",
        "issue_deletion": "Pending deletion",
        "reason_mass_delete": "for safety, this many games are not deleted from the cloud at once; press «Sync now» to confirm",
        "copy_guest_prompt": "This account has no games yet.\n\nCopy the {n} games from the no-account library to this account?\n\nThe no-account library does not change: the games are copied, not moved.",
        "other_owner": "The library on this computer belongs to another Avilon account.\n\nReplace it with this account's library?\n\nYes: use only this account's games.\nNo: also add the local games to this account.",
        "first_sync_done": "Library synced with your account.",
        "signed_in_as": "Signed in as",
        "profile_tooltip": "My profile",
        "profile_title": "My profile",
        "profile_account_section": "Account information",
        "profile_library_section": "Library",
        "profile_actions_section": "Actions",
        "profile_username": "Username",
        "profile_email": "Email",
        "profile_verification": "Email verification",
        "profile_verified": "Verified",
        "profile_unverified": "Pending verification",
        "profile_checking": "Checking…",
        "profile_unavailable": "Not available",
        "profile_created": "Account created",
        "profile_session_type": "Session type",
        "profile_session_account": "AVILON account connected",
        "profile_badge_account": "AVILON account",
        "profile_guest_title": "No account",
        "profile_guest_subtitle": "Your library is stored on this computer only.",
        "profile_badge_guest": "Local mode",
        "profile_session_guest": "Local, no account",
        "profile_account_label": "AVILON account",
        "profile_no_account": "Not signed in",
        "profile_storage": "Storage",
        "profile_storage_local": "This computer only",
        "profile_storage_cloud": "This computer and your account",
        "profile_games": "Games",
        "profile_favorites": "Favorites",
        "profile_login": "Sign in or create account",
        "profile_login_hint": "With an AVILON account your games sync across your computers. The library of this mode is not changed.",
        "profile_logout_hint": "When you sign out, your games stay on this computer and you return to the sign-in screen.",
    },
}


# Textos de la eliminación de cuenta (los diez idiomas de AVILON).  Se añaden a
# TEXTS; las claves que falten en un idioma usan el inglés.
ACCOUNT_DELETION_TEXTS = {
    "es": {
        "profile_danger_section": "Zona de peligro",
        "delete_account": "Eliminar cuenta",
        "delete_account_hint": "Borra para siempre tu cuenta de AVILON y todos sus datos en la nube: juegos, imágenes y ajustes. No se puede deshacer.",
        "delete_account_deleting": "Eliminando cuenta…",
        "delete_account_incomplete": "La eliminación anterior no terminó y esta cuenta no se sincroniza. Pulsa «Eliminar cuenta» para completarla.",
        "delete_account_confirm_title": "¿Eliminar tu cuenta?",
        "delete_account_confirm": "Se eliminarán permanentemente tu cuenta ({email}) y todos los datos asociados: los juegos, imágenes y ajustes guardados en la nube y la biblioteca de esta cuenta en este equipo.\n\nNo podrás recuperar la cuenta ni sus datos.\n\n¿Quieres continuar?",
        "delete_account_type_title": "Confirmación final",
        "delete_account_type": "Esta acción es irreversible. Para confirmarla, escribe el correo electrónico de tu cuenta:",
        "delete_account_type_button": "Eliminar definitivamente",
        "delete_account_cancel": "Cancelar",
        "delete_account_done": "Tu cuenta y todos sus datos se han eliminado definitivamente.\n\nTu biblioteca sin cuenta de este equipo no se ha modificado.",
        "delete_account_failed_title": "No se pudo eliminar la cuenta",
        "delete_account_failed": "No se ha borrado nada de este equipo: la biblioteca de tu cuenta sigue intacta.\n\n{reason}",
        "delete_reason_function_missing": "El servidor de AVILON todavía no tiene activada la eliminación de cuentas. Inténtalo más adelante.",
        "delete_reason_network": "No se pudo contactar con el servidor. Comprueba tu conexión e inténtalo de nuevo.",
        "delete_reason_auth_expired": "Tu sesión ha caducado. Inicia sesión de nuevo e inténtalo otra vez.",
        "delete_reason_partial": "La eliminación empezó pero no terminó. Vuelve a intentarlo para completarla; mientras tanto, esta cuenta no se sincroniza.",
        "delete_reason_other": "El servidor no pudo completar la eliminación. Inténtalo de nuevo más tarde.",
        "mass_delete_title": "¿Borrar juegos de tu cuenta?",
        "mass_delete_confirm": "Has eliminado {n} juegos de esta biblioteca. Por seguridad, AVILON no borra tantos juegos de tu cuenta en la nube sin tu confirmación.\n\n¿Quieres borrarlos también de la nube?",
    },
    "en": {
        "profile_danger_section": "Danger zone",
        "delete_account": "Delete account",
        "delete_account_hint": "Permanently deletes your AVILON account and all of its cloud data: games, images and settings. This cannot be undone.",
        "delete_account_deleting": "Deleting account…",
        "delete_account_incomplete": "The previous deletion did not finish and this account is not syncing. Press «Delete account» to complete it.",
        "delete_account_confirm_title": "Delete your account?",
        "delete_account_confirm": "Your account ({email}) and all associated data will be permanently deleted: the games, images and settings stored in the cloud and this account's library on this computer.\n\nYou will not be able to recover the account or its data.\n\nDo you want to continue?",
        "delete_account_type_title": "Final confirmation",
        "delete_account_type": "This action cannot be undone. To confirm it, type your account's email address:",
        "delete_account_type_button": "Delete permanently",
        "delete_account_cancel": "Cancel",
        "delete_account_done": "Your account and all of its data have been permanently deleted.\n\nThe no-account library on this computer has not been changed.",
        "delete_account_failed_title": "The account could not be deleted",
        "delete_account_failed": "Nothing has been removed from this computer: your account's library is intact.\n\n{reason}",
        "delete_reason_function_missing": "The AVILON server does not support account deletion yet. Please try again later.",
        "delete_reason_network": "Could not reach the server. Check your connection and try again.",
        "delete_reason_auth_expired": "Your session has expired. Sign in again and retry.",
        "delete_reason_partial": "The deletion started but did not finish. Try again to complete it; meanwhile this account is not synced.",
        "delete_reason_other": "The server could not complete the deletion. Please try again later.",
        "mass_delete_title": "Delete games from your account?",
        "mass_delete_confirm": "You have removed {n} games from this library. For safety, AVILON does not delete that many games from your cloud account without your confirmation.\n\nDelete them from the cloud too?",
    },
    "fr": {
        "profile_danger_section": "Zone de danger",
        "delete_account": "Supprimer le compte",
        "delete_account_hint": "Supprime définitivement votre compte AVILON et toutes ses données dans le cloud : jeux, images et paramètres. Action irréversible.",
        "delete_account_deleting": "Suppression du compte…",
        "delete_account_incomplete": "La suppression précédente n'a pas abouti et ce compte n'est plus synchronisé. Appuyez sur « Supprimer le compte » pour la terminer.",
        "delete_account_confirm_title": "Supprimer votre compte ?",
        "delete_account_confirm": "Votre compte ({email}) et toutes les données associées seront supprimés définitivement : les jeux, images et paramètres enregistrés dans le cloud et la bibliothèque de ce compte sur cet ordinateur.\n\nVous ne pourrez récupérer ni le compte ni ses données.\n\nVoulez-vous continuer ?",
        "delete_account_type_title": "Confirmation finale",
        "delete_account_type": "Cette action est irréversible. Pour la confirmer, saisissez l'adresse e-mail de votre compte :",
        "delete_account_type_button": "Supprimer définitivement",
        "delete_account_cancel": "Annuler",
        "delete_account_done": "Votre compte et toutes ses données ont été supprimés définitivement.\n\nLa bibliothèque sans compte de cet ordinateur n'a pas été modifiée.",
        "delete_account_failed_title": "Impossible de supprimer le compte",
        "delete_account_failed": "Rien n'a été supprimé de cet ordinateur : la bibliothèque de votre compte est intacte.\n\n{reason}",
        "delete_reason_function_missing": "Le serveur AVILON ne permet pas encore la suppression des comptes. Réessayez plus tard.",
        "delete_reason_network": "Impossible de joindre le serveur. Vérifiez votre connexion et réessayez.",
        "delete_reason_auth_expired": "Votre session a expiré. Reconnectez-vous puis réessayez.",
        "delete_reason_partial": "La suppression a commencé mais n'a pas abouti. Réessayez pour la terminer ; en attendant, ce compte n'est pas synchronisé.",
        "delete_reason_other": "Le serveur n'a pas pu terminer la suppression. Réessayez plus tard.",
        "mass_delete_title": "Supprimer des jeux de votre compte ?",
        "mass_delete_confirm": "Vous avez retiré {n} jeux de cette bibliothèque. Par sécurité, AVILON ne supprime pas autant de jeux de votre compte cloud sans votre confirmation.\n\nLes supprimer aussi du cloud ?",
    },
    "de": {
        "profile_danger_section": "Gefahrenbereich",
        "delete_account": "Konto löschen",
        "delete_account_hint": "Löscht dein AVILON-Konto und alle seine Cloud-Daten dauerhaft: Spiele, Bilder und Einstellungen. Dies kann nicht rückgängig gemacht werden.",
        "delete_account_deleting": "Konto wird gelöscht…",
        "delete_account_incomplete": "Die vorherige Löschung wurde nicht abgeschlossen und dieses Konto wird nicht synchronisiert. Klicke auf „Konto löschen“, um sie abzuschließen.",
        "delete_account_confirm_title": "Konto löschen?",
        "delete_account_confirm": "Dein Konto ({email}) und alle zugehörigen Daten werden dauerhaft gelöscht: die in der Cloud gespeicherten Spiele, Bilder und Einstellungen sowie die Bibliothek dieses Kontos auf diesem Computer.\n\nDu kannst weder das Konto noch seine Daten wiederherstellen.\n\nMöchtest du fortfahren?",
        "delete_account_type_title": "Letzte Bestätigung",
        "delete_account_type": "Diese Aktion ist endgültig. Gib zur Bestätigung die E-Mail-Adresse deines Kontos ein:",
        "delete_account_type_button": "Endgültig löschen",
        "delete_account_cancel": "Abbrechen",
        "delete_account_done": "Dein Konto und alle seine Daten wurden dauerhaft gelöscht.\n\nDie Bibliothek ohne Konto auf diesem Computer wurde nicht verändert.",
        "delete_account_failed_title": "Das Konto konnte nicht gelöscht werden",
        "delete_account_failed": "Auf diesem Computer wurde nichts gelöscht: Die Bibliothek deines Kontos ist unverändert.\n\n{reason}",
        "delete_reason_function_missing": "Der AVILON-Server unterstützt das Löschen von Konten noch nicht. Bitte versuche es später erneut.",
        "delete_reason_network": "Der Server ist nicht erreichbar. Prüfe deine Verbindung und versuche es erneut.",
        "delete_reason_auth_expired": "Deine Sitzung ist abgelaufen. Melde dich erneut an und versuche es noch einmal.",
        "delete_reason_partial": "Die Löschung wurde begonnen, aber nicht abgeschlossen. Versuche es erneut; bis dahin wird dieses Konto nicht synchronisiert.",
        "delete_reason_other": "Der Server konnte die Löschung nicht abschließen. Bitte versuche es später erneut.",
        "mass_delete_title": "Spiele aus deinem Konto löschen?",
        "mass_delete_confirm": "Du hast {n} Spiele aus dieser Bibliothek entfernt. Aus Sicherheitsgründen löscht AVILON so viele Spiele nicht ohne deine Bestätigung aus deinem Cloud-Konto.\n\nAuch aus der Cloud löschen?",
    },
    "it": {
        "profile_danger_section": "Zona pericolosa",
        "delete_account": "Elimina account",
        "delete_account_hint": "Elimina per sempre il tuo account AVILON e tutti i suoi dati nel cloud: giochi, immagini e impostazioni. Non si può annullare.",
        "delete_account_deleting": "Eliminazione dell'account…",
        "delete_account_incomplete": "L'eliminazione precedente non è terminata e questo account non viene sincronizzato. Premi «Elimina account» per completarla.",
        "delete_account_confirm_title": "Eliminare il tuo account?",
        "delete_account_confirm": "Il tuo account ({email}) e tutti i dati associati verranno eliminati in modo permanente: giochi, immagini e impostazioni salvati nel cloud e la libreria di questo account su questo computer.\n\nNon potrai recuperare l'account né i suoi dati.\n\nVuoi continuare?",
        "delete_account_type_title": "Conferma finale",
        "delete_account_type": "Questa azione è irreversibile. Per confermarla, scrivi l'indirizzo e-mail del tuo account:",
        "delete_account_type_button": "Elimina definitivamente",
        "delete_account_cancel": "Annulla",
        "delete_account_done": "Il tuo account e tutti i suoi dati sono stati eliminati definitivamente.\n\nLa libreria senza account di questo computer non è stata modificata.",
        "delete_account_failed_title": "Impossibile eliminare l'account",
        "delete_account_failed": "Non è stato eliminato nulla da questo computer: la libreria del tuo account è intatta.\n\n{reason}",
        "delete_reason_function_missing": "Il server di AVILON non supporta ancora l'eliminazione degli account. Riprova più tardi.",
        "delete_reason_network": "Impossibile contattare il server. Controlla la connessione e riprova.",
        "delete_reason_auth_expired": "La sessione è scaduta. Accedi di nuovo e riprova.",
        "delete_reason_partial": "L'eliminazione è iniziata ma non è terminata. Riprova per completarla; nel frattempo questo account non viene sincronizzato.",
        "delete_reason_other": "Il server non è riuscito a completare l'eliminazione. Riprova più tardi.",
        "mass_delete_title": "Eliminare giochi dal tuo account?",
        "mass_delete_confirm": "Hai rimosso {n} giochi da questa libreria. Per sicurezza, AVILON non elimina così tanti giochi dal tuo account cloud senza la tua conferma.\n\nEliminarli anche dal cloud?",
    },
    "pt": {
        "profile_danger_section": "Zona de perigo",
        "delete_account": "Excluir conta",
        "delete_account_hint": "Exclui para sempre a sua conta AVILON e todos os seus dados na nuvem: jogos, imagens e configurações. Não pode ser desfeito.",
        "delete_account_deleting": "Excluindo conta…",
        "delete_account_incomplete": "A exclusão anterior não terminou e esta conta não está sendo sincronizada. Clique em «Excluir conta» para concluí-la.",
        "delete_account_confirm_title": "Excluir a sua conta?",
        "delete_account_confirm": "A sua conta ({email}) e todos os dados associados serão excluídos permanentemente: os jogos, imagens e configurações guardados na nuvem e a biblioteca desta conta neste computador.\n\nVocê não poderá recuperar a conta nem os seus dados.\n\nDeseja continuar?",
        "delete_account_type_title": "Confirmação final",
        "delete_account_type": "Esta ação é irreversível. Para confirmá-la, digite o e-mail da sua conta:",
        "delete_account_type_button": "Excluir definitivamente",
        "delete_account_cancel": "Cancelar",
        "delete_account_done": "A sua conta e todos os seus dados foram excluídos definitivamente.\n\nA biblioteca sem conta deste computador não foi alterada.",
        "delete_account_failed_title": "Não foi possível excluir a conta",
        "delete_account_failed": "Nada foi apagado deste computador: a biblioteca da sua conta continua intacta.\n\n{reason}",
        "delete_reason_function_missing": "O servidor do AVILON ainda não permite excluir contas. Tente novamente mais tarde.",
        "delete_reason_network": "Não foi possível contactar o servidor. Verifique a sua conexão e tente novamente.",
        "delete_reason_auth_expired": "A sua sessão expirou. Entre novamente e tente outra vez.",
        "delete_reason_partial": "A exclusão começou mas não terminou. Tente novamente para concluí-la; enquanto isso, esta conta não é sincronizada.",
        "delete_reason_other": "O servidor não conseguiu concluir a exclusão. Tente novamente mais tarde.",
        "mass_delete_title": "Excluir jogos da sua conta?",
        "mass_delete_confirm": "Você removeu {n} jogos desta biblioteca. Por segurança, o AVILON não exclui tantos jogos da sua conta na nuvem sem a sua confirmação.\n\nExcluí-los também da nuvem?",
    },
    "nl": {
        "profile_danger_section": "Gevarenzone",
        "delete_account": "Account verwijderen",
        "delete_account_hint": "Verwijdert je AVILON-account en al zijn gegevens in de cloud definitief: games, afbeeldingen en instellingen. Dit kan niet ongedaan worden gemaakt.",
        "delete_account_deleting": "Account wordt verwijderd…",
        "delete_account_incomplete": "De vorige verwijdering is niet voltooid en dit account wordt niet gesynchroniseerd. Klik op ‘Account verwijderen’ om haar te voltooien.",
        "delete_account_confirm_title": "Je account verwijderen?",
        "delete_account_confirm": "Je account ({email}) en alle bijbehorende gegevens worden definitief verwijderd: de games, afbeeldingen en instellingen in de cloud en de bibliotheek van dit account op deze computer.\n\nJe kunt het account en de gegevens niet herstellen.\n\nWil je doorgaan?",
        "delete_account_type_title": "Laatste bevestiging",
        "delete_account_type": "Deze actie is onomkeerbaar. Typ ter bevestiging het e-mailadres van je account:",
        "delete_account_type_button": "Definitief verwijderen",
        "delete_account_cancel": "Annuleren",
        "delete_account_done": "Je account en al zijn gegevens zijn definitief verwijderd.\n\nDe bibliotheek zonder account op deze computer is niet gewijzigd.",
        "delete_account_failed_title": "Het account kon niet worden verwijderd",
        "delete_account_failed": "Er is niets van deze computer verwijderd: de bibliotheek van je account is intact.\n\n{reason}",
        "delete_reason_function_missing": "De AVILON-server ondersteunt het verwijderen van accounts nog niet. Probeer het later opnieuw.",
        "delete_reason_network": "Kan de server niet bereiken. Controleer je verbinding en probeer het opnieuw.",
        "delete_reason_auth_expired": "Je sessie is verlopen. Meld je opnieuw aan en probeer het nog eens.",
        "delete_reason_partial": "De verwijdering is begonnen maar niet voltooid. Probeer het opnieuw om haar te voltooien; tot die tijd wordt dit account niet gesynchroniseerd.",
        "delete_reason_other": "De server kon de verwijdering niet voltooien. Probeer het later opnieuw.",
        "mass_delete_title": "Games uit je account verwijderen?",
        "mass_delete_confirm": "Je hebt {n} games uit deze bibliotheek verwijderd. Voor de veiligheid verwijdert AVILON niet zoveel games uit je cloudaccount zonder je bevestiging.\n\nOok uit de cloud verwijderen?",
    },
    "ru": {
        "profile_danger_section": "Опасная зона",
        "delete_account": "Удалить аккаунт",
        "delete_account_hint": "Навсегда удаляет ваш аккаунт AVILON и все его данные в облаке: игры, изображения и настройки. Это действие нельзя отменить.",
        "delete_account_deleting": "Удаление аккаунта…",
        "delete_account_incomplete": "Предыдущее удаление не завершилось, и этот аккаунт не синхронизируется. Нажмите «Удалить аккаунт», чтобы завершить его.",
        "delete_account_confirm_title": "Удалить аккаунт?",
        "delete_account_confirm": "Ваш аккаунт ({email}) и все связанные с ним данные будут удалены навсегда: игры, изображения и настройки в облаке, а также библиотека этого аккаунта на этом компьютере.\n\nВосстановить аккаунт и его данные будет невозможно.\n\nПродолжить?",
        "delete_account_type_title": "Последнее подтверждение",
        "delete_account_type": "Это действие необратимо. Для подтверждения введите адрес электронной почты вашего аккаунта:",
        "delete_account_type_button": "Удалить навсегда",
        "delete_account_cancel": "Отмена",
        "delete_account_done": "Ваш аккаунт и все его данные удалены навсегда.\n\nБиблиотека без аккаунта на этом компьютере не изменилась.",
        "delete_account_failed_title": "Не удалось удалить аккаунт",
        "delete_account_failed": "С этого компьютера ничего не удалено: библиотека вашего аккаунта не тронута.\n\n{reason}",
        "delete_reason_function_missing": "Сервер AVILON пока не поддерживает удаление аккаунтов. Попробуйте позже.",
        "delete_reason_network": "Не удалось связаться с сервером. Проверьте подключение и повторите попытку.",
        "delete_reason_auth_expired": "Срок действия сеанса истёк. Войдите снова и повторите попытку.",
        "delete_reason_partial": "Удаление началось, но не завершилось. Повторите попытку, чтобы завершить его; до тех пор этот аккаунт не синхронизируется.",
        "delete_reason_other": "Серверу не удалось завершить удаление. Попробуйте позже.",
        "mass_delete_title": "Удалить игры из аккаунта?",
        "mass_delete_confirm": "Вы удалили из этой библиотеки игр: {n}. Ради безопасности AVILON не удаляет столько игр из облачного аккаунта без вашего подтверждения.\n\nУдалить их и из облака?",
    },
    "ja": {
        "profile_danger_section": "危険な操作",
        "delete_account": "アカウントを削除",
        "delete_account_hint": "AVILON アカウントとクラウド上のすべてのデータ（ゲーム、画像、設定）を完全に削除します。元に戻すことはできません。",
        "delete_account_deleting": "アカウントを削除しています…",
        "delete_account_incomplete": "前回の削除が完了しておらず、このアカウントは同期されていません。「アカウントを削除」を押して完了してください。",
        "delete_account_confirm_title": "アカウントを削除しますか？",
        "delete_account_confirm": "アカウント（{email}）と関連するすべてのデータが完全に削除されます。クラウドに保存されたゲーム、画像、設定、およびこのコンピューター上のこのアカウントのライブラリが対象です。\n\nアカウントとデータは復元できません。\n\n続行しますか？",
        "delete_account_type_title": "最終確認",
        "delete_account_type": "この操作は取り消せません。確認のため、アカウントのメールアドレスを入力してください：",
        "delete_account_type_button": "完全に削除",
        "delete_account_cancel": "キャンセル",
        "delete_account_done": "アカウントとすべてのデータを完全に削除しました。\n\nこのコンピューターのアカウントなしのライブラリは変更されていません。",
        "delete_account_failed_title": "アカウントを削除できませんでした",
        "delete_account_failed": "このコンピューターからは何も削除されていません。アカウントのライブラリはそのままです。\n\n{reason}",
        "delete_reason_function_missing": "AVILON サーバーはまだアカウント削除に対応していません。後でもう一度お試しください。",
        "delete_reason_network": "サーバーに接続できませんでした。接続を確認して、もう一度お試しください。",
        "delete_reason_auth_expired": "セッションの有効期限が切れました。もう一度ログインしてからお試しください。",
        "delete_reason_partial": "削除は開始されましたが完了していません。もう一度実行して完了してください。それまでこのアカウントは同期されません。",
        "delete_reason_other": "サーバーで削除を完了できませんでした。後でもう一度お試しください。",
        "mass_delete_title": "アカウントからゲームを削除しますか？",
        "mass_delete_confirm": "このライブラリから {n} 本のゲームを削除しました。安全のため、AVILON は確認なしにこれほど多くのゲームをクラウドアカウントから削除しません。\n\nクラウドからも削除しますか？",
    },
    "zh": {
        "profile_danger_section": "危险操作",
        "delete_account": "删除账户",
        "delete_account_hint": "永久删除你的 AVILON 账户及其在云端的所有数据：游戏、图片和设置。此操作无法撤销。",
        "delete_account_deleting": "正在删除账户…",
        "delete_account_incomplete": "上一次删除未完成，此账户目前不会同步。请点击“删除账户”以完成删除。",
        "delete_account_confirm_title": "删除你的账户？",
        "delete_account_confirm": "你的账户（{email}）及所有相关数据将被永久删除：保存在云端的游戏、图片和设置，以及此账户在这台电脑上的游戏库。\n\n你将无法恢复该账户及其数据。\n\n要继续吗？",
        "delete_account_type_title": "最终确认",
        "delete_account_type": "此操作无法撤销。请输入你的账户电子邮箱以确认：",
        "delete_account_type_button": "永久删除",
        "delete_account_cancel": "取消",
        "delete_account_done": "你的账户及其所有数据已被永久删除。\n\n这台电脑上的无账户游戏库未被修改。",
        "delete_account_failed_title": "无法删除账户",
        "delete_account_failed": "这台电脑上没有删除任何内容：你账户的游戏库完好无损。\n\n{reason}",
        "delete_reason_function_missing": "AVILON 服务器尚不支持删除账户。请稍后再试。",
        "delete_reason_network": "无法连接服务器。请检查网络连接后重试。",
        "delete_reason_auth_expired": "你的会话已过期。请重新登录后再试。",
        "delete_reason_partial": "删除已开始但未完成。请重试以完成删除；在此之前，此账户不会同步。",
        "delete_reason_other": "服务器无法完成删除。请稍后再试。",
        "mass_delete_title": "从你的账户中删除游戏？",
        "mass_delete_confirm": "你已从此游戏库中移除 {n} 款游戏。为安全起见，未经你确认，AVILON 不会从云端账户中删除这么多游戏。\n\n也从云端删除它们吗？",
    },
}
for _language, _texts in ACCOUNT_DELETION_TEXTS.items():
    TEXTS.setdefault(_language, {}).update(_texts)

# Textos de «Mi perfil»: claves nuevas (foto y portada) en los 10 idiomas y las
# existentes del perfil en los 8 idiomas que solo tenían el inglés de reserva.
PROFILE_TEXTS = {
    "es": {
        "profile_logout": "Cerrar sesión",
        "profile_add_photo": "Añadir foto",
        "profile_change_photo": "Cambiar foto",
        "profile_remove_photo": "Quitar foto",
        "profile_add_banner": "Añadir portada",
        "profile_change_banner": "Cambiar portada",
        "profile_remove_banner": "Quitar portada",
        "profile_editor_photo_title": "Foto de perfil",
        "profile_editor_banner_title": "Portada del perfil",
        "profile_editor_hint": "Arrastra la imagen para encuadrarla. Usa la rueda del ratón o el control deslizante para acercarla.",
        "profile_editor_zoom": "Zoom",
        "profile_editor_preview": "Vista previa",
        "profile_editor_other": "Elegir otra imagen",
        "profile_save": "Guardar",
        "profile_cancel": "Cancelar",
        "profile_saving": "Guardando…",
        "profile_choose_image": "Elegir imagen",
        "profile_image_files": "Imágenes",
        "profile_all_files": "Todos los archivos",
        "profile_remove_photo_confirm": "¿Quitar tu foto de perfil? Volverás a ver tus iniciales.",
        "profile_remove_banner_confirm": "¿Quitar la portada de tu perfil?",
        "profile_err_format": "Formato no admitido. Usa una imagen PNG, JPG, WebP, GIF o BMP.",
        "profile_err_too_big": "El archivo es demasiado grande (máximo {mb} MB).",
        "profile_err_too_small": "La imagen es demasiado pequeña (mínimo {w} × {h} píxeles).",
        "profile_err_too_many_pixels": "La imagen tiene demasiados píxeles (máximo {mp} megapíxeles).",
        "profile_err_unreadable": "No se pudo abrir la imagen. Puede que el archivo esté dañado.",
        "profile_err_save": "No se pudo guardar el cambio. Tu perfil no se ha modificado.",
        "profile_err_unsupported": "El servidor de AVILON todavía no admite fotos ni portadas de perfil.",
    },
    "en": {
        "profile_logout": "Log out",
        "profile_add_photo": "Add photo",
        "profile_change_photo": "Change photo",
        "profile_remove_photo": "Remove photo",
        "profile_add_banner": "Add banner",
        "profile_change_banner": "Change banner",
        "profile_remove_banner": "Remove banner",
        "profile_editor_photo_title": "Profile photo",
        "profile_editor_banner_title": "Profile banner",
        "profile_editor_hint": "Drag the image to frame it. Use the mouse wheel or the slider to zoom in.",
        "profile_editor_zoom": "Zoom",
        "profile_editor_preview": "Preview",
        "profile_editor_other": "Choose another image",
        "profile_save": "Save",
        "profile_cancel": "Cancel",
        "profile_saving": "Saving…",
        "profile_choose_image": "Choose image",
        "profile_image_files": "Images",
        "profile_all_files": "All files",
        "profile_remove_photo_confirm": "Remove your profile photo? Your initials will be shown again.",
        "profile_remove_banner_confirm": "Remove your profile banner?",
        "profile_err_format": "Unsupported format. Use a PNG, JPG, WebP, GIF or BMP image.",
        "profile_err_too_big": "The file is too large ({mb} MB maximum).",
        "profile_err_too_small": "The image is too small (at least {w} × {h} pixels).",
        "profile_err_too_many_pixels": "The image has too many pixels ({mp} megapixels maximum).",
        "profile_err_unreadable": "The image could not be opened. The file may be damaged.",
        "profile_err_save": "The change could not be saved. Your profile has not been modified.",
        "profile_err_unsupported": "The AVILON server does not support profile photos and banners yet.",
    },
    "fr": {
        "profile_tooltip": "Mon profil",
        "profile_title": "Mon profil",
        "profile_account_section": "Informations du compte",
        "profile_library_section": "Bibliothèque",
        "profile_actions_section": "Actions",
        "profile_username": "Nom d'utilisateur",
        "profile_email": "Adresse e-mail",
        "profile_verification": "Vérification de l'e-mail",
        "profile_verified": "Vérifiée",
        "profile_unverified": "En attente de vérification",
        "profile_checking": "Vérification…",
        "profile_unavailable": "Non disponible",
        "profile_created": "Compte créé",
        "profile_session_type": "Type de session",
        "profile_session_account": "Compte AVILON connecté",
        "profile_badge_account": "Compte AVILON",
        "profile_guest_title": "Mode sans compte",
        "profile_guest_subtitle": "Ta bibliothèque est enregistrée uniquement sur cet ordinateur.",
        "profile_badge_guest": "Mode local",
        "profile_session_guest": "Local, sans compte",
        "profile_account_label": "Compte AVILON",
        "profile_no_account": "Tu n'es pas connecté",
        "profile_storage": "Stockage",
        "profile_storage_local": "Uniquement sur cet ordinateur",
        "profile_storage_cloud": "Cet ordinateur et ton compte",
        "profile_games": "Jeux",
        "profile_favorites": "Favoris",
        "profile_login": "Se connecter ou créer un compte",
        "profile_login_hint": "Avec un compte AVILON, tes jeux se synchronisent entre tes ordinateurs. La bibliothèque de ce mode n'est pas modifiée.",
        "profile_logout_hint": "En te déconnectant, tes jeux restent enregistrés sur cet ordinateur et tu reviendras à l'écran de connexion.",
        "profile_logout": "Se déconnecter",
        "profile_add_photo": "Ajouter une photo",
        "profile_change_photo": "Changer la photo",
        "profile_remove_photo": "Retirer la photo",
        "profile_add_banner": "Ajouter une bannière",
        "profile_change_banner": "Changer la bannière",
        "profile_remove_banner": "Retirer la bannière",
        "profile_editor_photo_title": "Photo de profil",
        "profile_editor_banner_title": "Bannière du profil",
        "profile_editor_hint": "Fais glisser l'image pour la cadrer. Utilise la molette de la souris ou le curseur pour zoomer.",
        "profile_editor_zoom": "Zoom",
        "profile_editor_preview": "Aperçu",
        "profile_editor_other": "Choisir une autre image",
        "profile_save": "Enregistrer",
        "profile_cancel": "Annuler",
        "profile_saving": "Enregistrement…",
        "profile_choose_image": "Choisir une image",
        "profile_image_files": "Images",
        "profile_all_files": "Tous les fichiers",
        "profile_remove_photo_confirm": "Retirer ta photo de profil ? Tes initiales s'afficheront de nouveau.",
        "profile_remove_banner_confirm": "Retirer la bannière de ton profil ?",
        "profile_err_format": "Format non pris en charge. Utilise une image PNG, JPG, WebP, GIF ou BMP.",
        "profile_err_too_big": "Le fichier est trop volumineux ({mb} Mo maximum).",
        "profile_err_too_small": "L'image est trop petite (au moins {w} × {h} pixels).",
        "profile_err_too_many_pixels": "L'image contient trop de pixels ({mp} mégapixels maximum).",
        "profile_err_unreadable": "Impossible d'ouvrir l'image. Le fichier est peut-être endommagé.",
        "profile_err_save": "La modification n'a pas pu être enregistrée. Ton profil n'a pas changé.",
        "profile_err_unsupported": "Le serveur AVILON ne prend pas encore en charge les photos et bannières de profil.",
    },
    "de": {
        "profile_tooltip": "Mein Profil",
        "profile_title": "Mein Profil",
        "profile_account_section": "Kontoinformationen",
        "profile_library_section": "Bibliothek",
        "profile_actions_section": "Aktionen",
        "profile_username": "Benutzername",
        "profile_email": "E-Mail-Adresse",
        "profile_verification": "E-Mail-Bestätigung",
        "profile_verified": "Bestätigt",
        "profile_unverified": "Bestätigung ausstehend",
        "profile_checking": "Wird geprüft…",
        "profile_unavailable": "Nicht verfügbar",
        "profile_created": "Konto erstellt",
        "profile_session_type": "Sitzungstyp",
        "profile_session_account": "AVILON-Konto verbunden",
        "profile_badge_account": "AVILON-Konto",
        "profile_guest_title": "Ohne Konto",
        "profile_guest_subtitle": "Deine Bibliothek wird nur auf diesem Computer gespeichert.",
        "profile_badge_guest": "Lokaler Modus",
        "profile_session_guest": "Lokal, ohne Konto",
        "profile_account_label": "AVILON-Konto",
        "profile_no_account": "Du bist nicht angemeldet",
        "profile_storage": "Speicherort",
        "profile_storage_local": "Nur auf diesem Computer",
        "profile_storage_cloud": "Dieser Computer und dein Konto",
        "profile_games": "Spiele",
        "profile_favorites": "Favoriten",
        "profile_login": "Anmelden oder Konto erstellen",
        "profile_login_hint": "Mit einem AVILON-Konto werden deine Spiele zwischen deinen Computern synchronisiert. Die Bibliothek dieses Modus wird nicht verändert.",
        "profile_logout_hint": "Nach dem Abmelden bleiben deine Spiele auf diesem Computer gespeichert und du kehrst zum Anmeldebildschirm zurück.",
        "profile_logout": "Abmelden",
        "profile_add_photo": "Foto hinzufügen",
        "profile_change_photo": "Foto ändern",
        "profile_remove_photo": "Foto entfernen",
        "profile_add_banner": "Banner hinzufügen",
        "profile_change_banner": "Banner ändern",
        "profile_remove_banner": "Banner entfernen",
        "profile_editor_photo_title": "Profilfoto",
        "profile_editor_banner_title": "Profilbanner",
        "profile_editor_hint": "Ziehe das Bild, um den Ausschnitt festzulegen. Mit dem Mausrad oder dem Schieberegler vergrößerst du es.",
        "profile_editor_zoom": "Zoom",
        "profile_editor_preview": "Vorschau",
        "profile_editor_other": "Anderes Bild wählen",
        "profile_save": "Speichern",
        "profile_cancel": "Abbrechen",
        "profile_saving": "Wird gespeichert…",
        "profile_choose_image": "Bild auswählen",
        "profile_image_files": "Bilder",
        "profile_all_files": "Alle Dateien",
        "profile_remove_photo_confirm": "Profilfoto entfernen? Dann werden wieder deine Initialen angezeigt.",
        "profile_remove_banner_confirm": "Profilbanner entfernen?",
        "profile_err_format": "Format nicht unterstützt. Verwende ein PNG-, JPG-, WebP-, GIF- oder BMP-Bild.",
        "profile_err_too_big": "Die Datei ist zu groß (höchstens {mb} MB).",
        "profile_err_too_small": "Das Bild ist zu klein (mindestens {w} × {h} Pixel).",
        "profile_err_too_many_pixels": "Das Bild hat zu viele Pixel (höchstens {mp} Megapixel).",
        "profile_err_unreadable": "Das Bild konnte nicht geöffnet werden. Die Datei ist möglicherweise beschädigt.",
        "profile_err_save": "Die Änderung konnte nicht gespeichert werden. Dein Profil wurde nicht verändert.",
        "profile_err_unsupported": "Der AVILON-Server unterstützt noch keine Profilfotos und -banner.",
    },
    "it": {
        "profile_tooltip": "Il mio profilo",
        "profile_title": "Il mio profilo",
        "profile_account_section": "Informazioni account",
        "profile_library_section": "Libreria",
        "profile_actions_section": "Azioni",
        "profile_username": "Nome utente",
        "profile_email": "Email",
        "profile_verification": "Verifica email",
        "profile_verified": "Verificata",
        "profile_unverified": "In attesa di verifica",
        "profile_checking": "Verifica in corso…",
        "profile_unavailable": "Non disponibile",
        "profile_created": "Account creato",
        "profile_session_type": "Tipo di sessione",
        "profile_session_account": "Account AVILON connesso",
        "profile_badge_account": "Account AVILON",
        "profile_guest_title": "Senza account",
        "profile_guest_subtitle": "La tua libreria è salvata solo su questo computer.",
        "profile_badge_guest": "Modalità locale",
        "profile_session_guest": "Locale, senza account",
        "profile_account_label": "Account AVILON",
        "profile_no_account": "Non hai effettuato l'accesso",
        "profile_storage": "Archiviazione",
        "profile_storage_local": "Solo su questo computer",
        "profile_storage_cloud": "Questo computer e il tuo account",
        "profile_games": "Giochi",
        "profile_favorites": "Preferiti",
        "profile_login": "Accedi o crea un account",
        "profile_login_hint": "Con un account AVILON i tuoi giochi si sincronizzano tra i tuoi computer. La libreria di questa modalità non viene modificata.",
        "profile_logout_hint": "Uscendo, i tuoi giochi restano salvati su questo computer e tornerai alla schermata di accesso.",
        "profile_logout": "Esci",
        "profile_add_photo": "Aggiungi foto",
        "profile_change_photo": "Cambia foto",
        "profile_remove_photo": "Rimuovi foto",
        "profile_add_banner": "Aggiungi copertina",
        "profile_change_banner": "Cambia copertina",
        "profile_remove_banner": "Rimuovi copertina",
        "profile_editor_photo_title": "Foto del profilo",
        "profile_editor_banner_title": "Copertina del profilo",
        "profile_editor_hint": "Trascina l'immagine per inquadrarla. Usa la rotella del mouse o il cursore per ingrandirla.",
        "profile_editor_zoom": "Zoom",
        "profile_editor_preview": "Anteprima",
        "profile_editor_other": "Scegli un'altra immagine",
        "profile_save": "Salva",
        "profile_cancel": "Annulla",
        "profile_saving": "Salvataggio…",
        "profile_choose_image": "Scegli immagine",
        "profile_image_files": "Immagini",
        "profile_all_files": "Tutti i file",
        "profile_remove_photo_confirm": "Rimuovere la foto del profilo? Verranno mostrate di nuovo le tue iniziali.",
        "profile_remove_banner_confirm": "Rimuovere la copertina del profilo?",
        "profile_err_format": "Formato non supportato. Usa un'immagine PNG, JPG, WebP, GIF o BMP.",
        "profile_err_too_big": "Il file è troppo grande (massimo {mb} MB).",
        "profile_err_too_small": "L'immagine è troppo piccola (almeno {w} × {h} pixel).",
        "profile_err_too_many_pixels": "L'immagine ha troppi pixel (massimo {mp} megapixel).",
        "profile_err_unreadable": "Impossibile aprire l'immagine. Il file potrebbe essere danneggiato.",
        "profile_err_save": "Impossibile salvare la modifica. Il tuo profilo non è cambiato.",
        "profile_err_unsupported": "Il server AVILON non supporta ancora foto e copertine del profilo.",
    },
    "pt": {
        "profile_tooltip": "Meu perfil",
        "profile_title": "Meu perfil",
        "profile_account_section": "Informações da conta",
        "profile_library_section": "Biblioteca",
        "profile_actions_section": "Ações",
        "profile_username": "Nome de usuário",
        "profile_email": "E-mail",
        "profile_verification": "Verificação do e-mail",
        "profile_verified": "Verificado",
        "profile_unverified": "Verificação pendente",
        "profile_checking": "Verificando…",
        "profile_unavailable": "Não disponível",
        "profile_created": "Conta criada",
        "profile_session_type": "Tipo de sessão",
        "profile_session_account": "Conta AVILON conectada",
        "profile_badge_account": "Conta AVILON",
        "profile_guest_title": "Sem conta",
        "profile_guest_subtitle": "Sua biblioteca é salva apenas neste computador.",
        "profile_badge_guest": "Modo local",
        "profile_session_guest": "Local, sem conta",
        "profile_account_label": "Conta AVILON",
        "profile_no_account": "Você não iniciou sessão",
        "profile_storage": "Armazenamento",
        "profile_storage_local": "Apenas neste computador",
        "profile_storage_cloud": "Este computador e sua conta",
        "profile_games": "Jogos",
        "profile_favorites": "Favoritos",
        "profile_login": "Entrar ou criar conta",
        "profile_login_hint": "Com uma conta AVILON, seus jogos são sincronizados entre seus computadores. A biblioteca deste modo não é alterada.",
        "profile_logout_hint": "Ao sair, seus jogos continuam salvos neste computador e você voltará à tela de login.",
        "profile_logout": "Sair",
        "profile_add_photo": "Adicionar foto",
        "profile_change_photo": "Alterar foto",
        "profile_remove_photo": "Remover foto",
        "profile_add_banner": "Adicionar capa",
        "profile_change_banner": "Alterar capa",
        "profile_remove_banner": "Remover capa",
        "profile_editor_photo_title": "Foto do perfil",
        "profile_editor_banner_title": "Capa do perfil",
        "profile_editor_hint": "Arraste a imagem para enquadrá-la. Use a roda do mouse ou o controle deslizante para aproximar.",
        "profile_editor_zoom": "Zoom",
        "profile_editor_preview": "Pré-visualização",
        "profile_editor_other": "Escolher outra imagem",
        "profile_save": "Salvar",
        "profile_cancel": "Cancelar",
        "profile_saving": "Salvando…",
        "profile_choose_image": "Escolher imagem",
        "profile_image_files": "Imagens",
        "profile_all_files": "Todos os arquivos",
        "profile_remove_photo_confirm": "Remover sua foto de perfil? Suas iniciais voltarão a aparecer.",
        "profile_remove_banner_confirm": "Remover a capa do seu perfil?",
        "profile_err_format": "Formato não suportado. Use uma imagem PNG, JPG, WebP, GIF ou BMP.",
        "profile_err_too_big": "O arquivo é grande demais (máximo de {mb} MB).",
        "profile_err_too_small": "A imagem é pequena demais (mínimo de {w} × {h} pixels).",
        "profile_err_too_many_pixels": "A imagem tem pixels demais (máximo de {mp} megapixels).",
        "profile_err_unreadable": "Não foi possível abrir a imagem. O arquivo pode estar danificado.",
        "profile_err_save": "Não foi possível salvar a alteração. Seu perfil não foi modificado.",
        "profile_err_unsupported": "O servidor do AVILON ainda não suporta fotos e capas de perfil.",
    },
    "nl": {
        "profile_tooltip": "Mijn profiel",
        "profile_title": "Mijn profiel",
        "profile_account_section": "Accountgegevens",
        "profile_library_section": "Bibliotheek",
        "profile_actions_section": "Acties",
        "profile_username": "Gebruikersnaam",
        "profile_email": "E-mailadres",
        "profile_verification": "E-mailverificatie",
        "profile_verified": "Geverifieerd",
        "profile_unverified": "Wacht op verificatie",
        "profile_checking": "Controleren…",
        "profile_unavailable": "Niet beschikbaar",
        "profile_created": "Account aangemaakt",
        "profile_session_type": "Sessietype",
        "profile_session_account": "AVILON-account verbonden",
        "profile_badge_account": "AVILON-account",
        "profile_guest_title": "Zonder account",
        "profile_guest_subtitle": "Je bibliotheek wordt alleen op deze computer bewaard.",
        "profile_badge_guest": "Lokale modus",
        "profile_session_guest": "Lokaal, zonder account",
        "profile_account_label": "AVILON-account",
        "profile_no_account": "Je bent niet aangemeld",
        "profile_storage": "Opslag",
        "profile_storage_local": "Alleen op deze computer",
        "profile_storage_cloud": "Deze computer en je account",
        "profile_games": "Games",
        "profile_favorites": "Favorieten",
        "profile_login": "Aanmelden of account aanmaken",
        "profile_login_hint": "Met een AVILON-account worden je games tussen je computers gesynchroniseerd. De bibliotheek van deze modus wordt niet gewijzigd.",
        "profile_logout_hint": "Na het afmelden blijven je games op deze computer bewaard en keer je terug naar het aanmeldscherm.",
        "profile_logout": "Afmelden",
        "profile_add_photo": "Foto toevoegen",
        "profile_change_photo": "Foto wijzigen",
        "profile_remove_photo": "Foto verwijderen",
        "profile_add_banner": "Banner toevoegen",
        "profile_change_banner": "Banner wijzigen",
        "profile_remove_banner": "Banner verwijderen",
        "profile_editor_photo_title": "Profielfoto",
        "profile_editor_banner_title": "Profielbanner",
        "profile_editor_hint": "Sleep de afbeelding om de uitsnede te kiezen. Gebruik het muiswiel of de schuifregelaar om in te zoomen.",
        "profile_editor_zoom": "Zoom",
        "profile_editor_preview": "Voorbeeld",
        "profile_editor_other": "Andere afbeelding kiezen",
        "profile_save": "Opslaan",
        "profile_cancel": "Annuleren",
        "profile_saving": "Opslaan…",
        "profile_choose_image": "Afbeelding kiezen",
        "profile_image_files": "Afbeeldingen",
        "profile_all_files": "Alle bestanden",
        "profile_remove_photo_confirm": "Profielfoto verwijderen? Dan worden je initialen weer getoond.",
        "profile_remove_banner_confirm": "Profielbanner verwijderen?",
        "profile_err_format": "Formaat niet ondersteund. Gebruik een PNG-, JPG-, WebP-, GIF- of BMP-afbeelding.",
        "profile_err_too_big": "Het bestand is te groot (maximaal {mb} MB).",
        "profile_err_too_small": "De afbeelding is te klein (minimaal {w} × {h} pixels).",
        "profile_err_too_many_pixels": "De afbeelding heeft te veel pixels (maximaal {mp} megapixel).",
        "profile_err_unreadable": "De afbeelding kon niet worden geopend. Het bestand is mogelijk beschadigd.",
        "profile_err_save": "De wijziging kon niet worden opgeslagen. Je profiel is niet gewijzigd.",
        "profile_err_unsupported": "De AVILON-server ondersteunt nog geen profielfoto's en -banners.",
    },
    "ru": {
        "profile_tooltip": "Мой профиль",
        "profile_title": "Мой профиль",
        "profile_account_section": "Данные аккаунта",
        "profile_library_section": "Библиотека",
        "profile_actions_section": "Действия",
        "profile_username": "Имя пользователя",
        "profile_email": "Электронная почта",
        "profile_verification": "Подтверждение почты",
        "profile_verified": "Подтверждена",
        "profile_unverified": "Ожидает подтверждения",
        "profile_checking": "Проверка…",
        "profile_unavailable": "Нет данных",
        "profile_created": "Аккаунт создан",
        "profile_session_type": "Тип сеанса",
        "profile_session_account": "Аккаунт AVILON подключён",
        "profile_badge_account": "Аккаунт AVILON",
        "profile_guest_title": "Без аккаунта",
        "profile_guest_subtitle": "Ваша библиотека хранится только на этом компьютере.",
        "profile_badge_guest": "Локальный режим",
        "profile_session_guest": "Локально, без аккаунта",
        "profile_account_label": "Аккаунт AVILON",
        "profile_no_account": "Вы не вошли в аккаунт",
        "profile_storage": "Хранение",
        "profile_storage_local": "Только на этом компьютере",
        "profile_storage_cloud": "Этот компьютер и ваш аккаунт",
        "profile_games": "Игры",
        "profile_favorites": "Избранное",
        "profile_login": "Войти или создать аккаунт",
        "profile_login_hint": "С аккаунтом AVILON ваши игры синхронизируются между компьютерами. Библиотека этого режима не изменяется.",
        "profile_logout_hint": "После выхода ваши игры останутся на этом компьютере, и вы вернётесь к экрану входа.",
        "profile_logout": "Выйти",
        "profile_add_photo": "Добавить фото",
        "profile_change_photo": "Сменить фото",
        "profile_remove_photo": "Удалить фото",
        "profile_add_banner": "Добавить обложку",
        "profile_change_banner": "Сменить обложку",
        "profile_remove_banner": "Удалить обложку",
        "profile_editor_photo_title": "Фото профиля",
        "profile_editor_banner_title": "Обложка профиля",
        "profile_editor_hint": "Перетащите изображение, чтобы выбрать кадр. Колесо мыши или ползунок меняют масштаб.",
        "profile_editor_zoom": "Масштаб",
        "profile_editor_preview": "Предпросмотр",
        "profile_editor_other": "Выбрать другое изображение",
        "profile_save": "Сохранить",
        "profile_cancel": "Отмена",
        "profile_saving": "Сохранение…",
        "profile_choose_image": "Выбрать изображение",
        "profile_image_files": "Изображения",
        "profile_all_files": "Все файлы",
        "profile_remove_photo_confirm": "Удалить фото профиля? Снова будут показаны ваши инициалы.",
        "profile_remove_banner_confirm": "Удалить обложку профиля?",
        "profile_err_format": "Формат не поддерживается. Используйте изображение PNG, JPG, WebP, GIF или BMP.",
        "profile_err_too_big": "Файл слишком большой (не более {mb} МБ).",
        "profile_err_too_small": "Изображение слишком маленькое (не менее {w} × {h} пикселей).",
        "profile_err_too_many_pixels": "В изображении слишком много пикселей (не более {mp} мегапикселей).",
        "profile_err_unreadable": "Не удалось открыть изображение. Возможно, файл повреждён.",
        "profile_err_save": "Не удалось сохранить изменение. Профиль не изменён.",
        "profile_err_unsupported": "Сервер AVILON пока не поддерживает фото и обложки профиля.",
    },
    "ja": {
        "profile_tooltip": "マイプロフィール",
        "profile_title": "マイプロフィール",
        "profile_account_section": "アカウント情報",
        "profile_library_section": "ライブラリ",
        "profile_actions_section": "操作",
        "profile_username": "ユーザー名",
        "profile_email": "メールアドレス",
        "profile_verification": "メールの確認",
        "profile_verified": "確認済み",
        "profile_unverified": "確認待ち",
        "profile_checking": "確認中…",
        "profile_unavailable": "利用できません",
        "profile_created": "アカウント作成日",
        "profile_session_type": "セッションの種類",
        "profile_session_account": "AVILON アカウントに接続中",
        "profile_badge_account": "AVILON アカウント",
        "profile_guest_title": "アカウントなし",
        "profile_guest_subtitle": "ライブラリはこのコンピューターにのみ保存されます。",
        "profile_badge_guest": "ローカルモード",
        "profile_session_guest": "ローカル（アカウントなし）",
        "profile_account_label": "AVILON アカウント",
        "profile_no_account": "ログインしていません",
        "profile_storage": "保存場所",
        "profile_storage_local": "このコンピューターのみ",
        "profile_storage_cloud": "このコンピューターとアカウント",
        "profile_games": "ゲーム",
        "profile_favorites": "お気に入り",
        "profile_login": "ログインまたはアカウント作成",
        "profile_login_hint": "AVILON アカウントがあれば、ゲームがコンピューター間で同期されます。このモードのライブラリは変更されません。",
        "profile_logout_hint": "ログアウトしても、ゲームはこのコンピューターに保存されたままで、ログイン画面に戻ります。",
        "profile_logout": "ログアウト",
        "profile_add_photo": "写真を追加",
        "profile_change_photo": "写真を変更",
        "profile_remove_photo": "写真を削除",
        "profile_add_banner": "バナーを追加",
        "profile_change_banner": "バナーを変更",
        "profile_remove_banner": "バナーを削除",
        "profile_editor_photo_title": "プロフィール写真",
        "profile_editor_banner_title": "プロフィールバナー",
        "profile_editor_hint": "画像をドラッグして位置を合わせます。マウスホイールまたはスライダーで拡大できます。",
        "profile_editor_zoom": "ズーム",
        "profile_editor_preview": "プレビュー",
        "profile_editor_other": "別の画像を選ぶ",
        "profile_save": "保存",
        "profile_cancel": "キャンセル",
        "profile_saving": "保存中…",
        "profile_choose_image": "画像を選択",
        "profile_image_files": "画像",
        "profile_all_files": "すべてのファイル",
        "profile_remove_photo_confirm": "プロフィール写真を削除しますか？イニシャルの表示に戻ります。",
        "profile_remove_banner_confirm": "プロフィールバナーを削除しますか？",
        "profile_err_format": "対応していない形式です。PNG、JPG、WebP、GIF、BMP の画像を使用してください。",
        "profile_err_too_big": "ファイルが大きすぎます（最大 {mb} MB）。",
        "profile_err_too_small": "画像が小さすぎます（{w} × {h} ピクセル以上）。",
        "profile_err_too_many_pixels": "画像のピクセル数が多すぎます（最大 {mp} メガピクセル）。",
        "profile_err_unreadable": "画像を開けませんでした。ファイルが破損している可能性があります。",
        "profile_err_save": "変更を保存できませんでした。プロフィールは変更されていません。",
        "profile_err_unsupported": "AVILON サーバーはまだプロフィール写真とバナーに対応していません。",
    },
    "zh": {
        "profile_tooltip": "我的资料",
        "profile_title": "我的资料",
        "profile_account_section": "账户信息",
        "profile_library_section": "游戏库",
        "profile_actions_section": "操作",
        "profile_username": "用户名",
        "profile_email": "电子邮箱",
        "profile_verification": "邮箱验证",
        "profile_verified": "已验证",
        "profile_unverified": "待验证",
        "profile_checking": "正在检查…",
        "profile_unavailable": "不可用",
        "profile_created": "账户创建时间",
        "profile_session_type": "会话类型",
        "profile_session_account": "已连接 AVILON 账户",
        "profile_badge_account": "AVILON 账户",
        "profile_guest_title": "无账户模式",
        "profile_guest_subtitle": "你的游戏库仅保存在这台电脑上。",
        "profile_badge_guest": "本地模式",
        "profile_session_guest": "本地，无账户",
        "profile_account_label": "AVILON 账户",
        "profile_no_account": "你尚未登录",
        "profile_storage": "存储位置",
        "profile_storage_local": "仅在这台电脑上",
        "profile_storage_cloud": "这台电脑和你的账户",
        "profile_games": "游戏",
        "profile_favorites": "收藏",
        "profile_login": "登录或创建账户",
        "profile_login_hint": "使用 AVILON 账户，你的游戏会在多台电脑之间同步。此模式下的游戏库不会被修改。",
        "profile_logout_hint": "退出登录后，你的游戏仍保存在这台电脑上，并会返回登录界面。",
        "profile_logout": "退出登录",
        "profile_add_photo": "添加头像",
        "profile_change_photo": "更换头像",
        "profile_remove_photo": "移除头像",
        "profile_add_banner": "添加横幅",
        "profile_change_banner": "更换横幅",
        "profile_remove_banner": "移除横幅",
        "profile_editor_photo_title": "头像",
        "profile_editor_banner_title": "资料横幅",
        "profile_editor_hint": "拖动图片调整取景，使用鼠标滚轮或滑块进行缩放。",
        "profile_editor_zoom": "缩放",
        "profile_editor_preview": "预览",
        "profile_editor_other": "选择其他图片",
        "profile_save": "保存",
        "profile_cancel": "取消",
        "profile_saving": "正在保存…",
        "profile_choose_image": "选择图片",
        "profile_image_files": "图片",
        "profile_all_files": "所有文件",
        "profile_remove_photo_confirm": "要移除头像吗？将重新显示你的姓名首字母。",
        "profile_remove_banner_confirm": "要移除资料横幅吗？",
        "profile_err_format": "不支持的格式。请使用 PNG、JPG、WebP、GIF 或 BMP 图片。",
        "profile_err_too_big": "文件过大（最大 {mb} MB）。",
        "profile_err_too_small": "图片太小（至少 {w} × {h} 像素）。",
        "profile_err_too_many_pixels": "图片像素过多（最多 {mp} 百万像素）。",
        "profile_err_unreadable": "无法打开图片，文件可能已损坏。",
        "profile_err_save": "无法保存更改。你的资料未被修改。",
        "profile_err_unsupported": "AVILON 服务器暂不支持头像和资料横幅。",
    },
}
for _language, _texts in PROFILE_TEXTS.items():
    TEXTS.setdefault(_language, {}).update(_texts)



def cloud_text(language, key):
    table = TEXTS.get(language) or TEXTS["en"]
    return table.get(key) or TEXTS["en"].get(key, key)


# ---------------------------------------------------------------------------
# Errores y utilidades
# ---------------------------------------------------------------------------
class CloudError(Exception):
    def __init__(self, code, message="", status=0, retry_after=None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status
        self.retry_after = retry_after


class AuthExpiredError(CloudError):
    def __init__(self, message="session expired"):
        super().__init__("session_expired", message, 401)


class AccountMissingError(CloudError):
    """La cuenta de la sesión ya no existe en Supabase (p. ej. se eliminó).

    Su token puede seguir siendo válido hasta caducar, pero cada escritura se
    rechaza por la clave foránea con auth.users: no tiene sentido reintentar.
    """

    def __init__(self, message="account not found"):
        super().__init__("account_missing", message, 403)


class AccountDeletionError(CloudError):
    """La eliminación de la cuenta no se completó (los datos locales se conservan).

    ``data_removed``: es posible que parte de los datos de la nube ya se hayan
    borrado.  ``account_deleted``: Supabase Auth confirma que la cuenta ya no
    existe aunque haya fallado algún paso posterior.
    """

    def __init__(self, code, message="", status=0, data_removed=False, account_deleted=False):
        super().__init__(code, message, status)
        self.data_removed = data_removed
        self.account_deleted = account_deleted


class AccountChangedError(Exception):
    """La sesión de este equipo cambió de cuenta mientras se ejecutaba una tarea.

    La tarea se abandona sin enviar nada: sus datos pertenecen a la cuenta que
    la encargó y nunca se envían con el token de otra.
    """


class DownloadFailed(Exception):
    """Una imagen de la nube no se pudo descargar por un motivo permanente (ya anotado)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def is_transient_error(error):
    """Error pasajero (red, 429, 5xx...): conservar la sesión y reintentar más tarde."""
    if isinstance(error, AuthExpiredError) or not isinstance(error, CloudError):
        return False
    status = error.status or 0
    return error.code == "network" or status in TRANSIENT_STATUSES or status >= 500


def is_permanent_error(error):
    """Error que se repetiría igual al reintentar (fichero demasiado grande, datos rechazados...)."""
    if isinstance(error, (AuthExpiredError, AccountMissingError)) or not isinstance(error, CloudError):
        return False
    return (error.status or 0) in PERMANENT_STATUSES


def _parse_retry_after(value):
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return None


def error_text(language, error):
    """Traducir un CloudError a un mensaje para el usuario."""
    code = getattr(error, "code", "") or ""
    message = (getattr(error, "message", "") or str(error)).lower()
    if code in ("over_email_send_rate_limit", "over_request_rate_limit") or "rate limit" in message:
        # "For security purposes, you can only request this after 52 seconds."
        wait = re.search(r"after (\d+) seconds?", message)
        if wait:
            return cloud_text(language, "err_rate_limit_wait").replace("{seconds}", wait.group(1))
        return cloud_text(language, "err_rate_limit")
    mapping = [
        ("invalid_credentials", "err_invalid_credentials"),
        ("invalid_grant", "err_invalid_credentials"),
        ("email_not_confirmed", "err_email_not_confirmed"),
        ("user_already_exists", "err_user_exists"),
        ("email_exists", "err_user_exists"),
        ("weak_password", "err_weak_password"),
        ("over_email_send_rate_limit", "err_rate_limit"),
        ("over_request_rate_limit", "err_rate_limit"),
        ("signup_disabled", "err_signup_disabled"),
        ("otp_expired", "err_code_invalid"),
        ("invalid_otp", "err_code_invalid"),
        ("same_password", "err_same_password"),
        ("email_address_not_authorized", "err_email_not_authorized"),
        ("recovery_link_invalid", "err_recovery_link_invalid"),
        ("recovery_link_unrecognized", "err_recovery_link_unrecognized"),
        ("recovery_link_foreign", "err_recovery_link_foreign"),
        ("recovery_link_wrong_type", "err_recovery_link_wrong_type"),
        ("recovery_link_other_email", "err_recovery_link_other_email"),
        ("email_address_invalid", "err_email_rejected"),
        ("network", "err_network"),
        ("not_configured", "err_not_configured"),
    ]
    for needle, key in mapping:
        if code == needle:
            return cloud_text(language, key)
    if "invalid login credentials" in message:
        return cloud_text(language, "err_invalid_credentials")
    if "email not confirmed" in message:
        return cloud_text(language, "err_email_not_confirmed")
    if "already registered" in message:
        return cloud_text(language, "err_user_exists")
    if "token has expired" in message or "otp" in message:
        return cloud_text(language, "err_code_invalid")
    if "not authorized" in message and "email" in message:
        return cloud_text(language, "err_email_not_authorized")
    if "rate limit" in message:
        return cloud_text(language, "err_rate_limit")
    if "password" in message and ("weak" in message or "least" in message):
        return cloud_text(language, "err_weak_password")
    if "error sending" in message and "email" in message:
        # 500 "Error sending confirmation/recovery email": fallo del servicio de correo.
        return cloud_text(language, "err_email_send_failed")
    if "email" in message and ("invalid" in message or "validate" in message):
        return cloud_text(language, "err_email_rejected")
    # Nunca se muestra al usuario el texto técnico del servidor (en inglés).
    return cloud_text(language, "err_generic")


def _write_private_json(path, data):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    temporary = f"{path}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


_ACCOUNT_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def valid_account_id(user_id):
    return isinstance(user_id, str) and bool(_ACCOUNT_ID_RE.match(user_id))


def library_paths(data_dir, user_id=None):
    """(fichero de juegos, carpeta de imágenes) de una biblioteca local.

    ``user_id=None`` es la biblioteca sin cuenta (la de siempre, en la raíz).
    """
    if user_id is None:
        return os.path.join(data_dir, LIBRARY_FILE), os.path.join(data_dir, LIBRARY_IMAGES)
    if not valid_account_id(user_id):
        raise ValueError("identificador de cuenta no válido")
    base = os.path.join(data_dir, ACCOUNTS_DIR, user_id.lower())
    return os.path.join(base, LIBRARY_FILE), os.path.join(base, LIBRARY_IMAGES)


def _copy_if_exists(source, destination):
    import shutil
    if os.path.isdir(source):
        shutil.copytree(source, destination, symlinks=True)
        return True
    if os.path.isfile(source):
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        shutil.copy2(source, destination)
        return True
    return False


def migrate_shared_library(data_dir, prefs, now=None):
    """Separar la biblioteca compartida en bibliotecas por cuenta (una sola vez).

    Antes de tocar nada se hace una copia de seguridad completa en
    ``backups/<fecha>-bibliotecas-por-cuenta/``.  Los ficheros originales no se
    modifican ni se borran: la biblioteca de la raíz pasa a ser la de "sin
    cuenta" y, si pertenecía a una cuenta (``library_owner``), se COPIA a la
    carpeta de esa cuenta.  Para deshacerlo basta con borrar ``accounts/`` y
    la marca ``libraries_version`` de avilon_cloud.json (o restaurar la copia).

    Devuelve un informe (dict) o None si ya estaba migrado.
    """
    if prefs.get("libraries_version", 0) >= LIBRARIES_VERSION:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now or time.time()))
    guest_file, guest_images = library_paths(data_dir)
    owner = prefs.get("library_owner")
    owner = owner.lower() if valid_account_id(owner) else None
    report = {"owner": owner, "backup": None, "copied_to": None, "games": 0}

    has_data = any(os.path.exists(path) for path in (
        guest_file, guest_images, os.path.join(data_dir, "cloud"),
        os.path.join(data_dir, "avilon_cloud.json")))
    if has_data:
        backup = os.path.join(data_dir, "backups", f"{stamp}-bibliotecas-por-cuenta")
        suffix = 1
        while os.path.exists(backup):
            suffix += 1
            backup = os.path.join(data_dir, "backups", f"{stamp}-bibliotecas-por-cuenta-{suffix}")
        os.makedirs(backup)
        os.chmod(backup, 0o700)  # contiene la sesión (tokens)
        copied = [name for name in (LIBRARY_FILE, LIBRARY_IMAGES, "cloud", "avilon_cloud.json")
                  if _copy_if_exists(os.path.join(data_dir, name), os.path.join(backup, name))]
        _write_private_json(os.path.join(backup, "LEEME.json"), {
            "motivo": "Copia previa a separar la biblioteca por cuentas (AVILON).",
            "fecha": stamp,
            "ficheros": copied,
            "propietario_anterior": owner,
            "deshacer": "Cierra AVILON, borra la carpeta 'accounts' y la clave 'libraries_version' "
                        "de avilon_cloud.json, o restaura estos ficheros en la carpeta de datos.",
        })
        report["backup"] = backup

    if owner:
        owner_file, _ = library_paths(data_dir, owner)
        games = _read_json(guest_file, None)
        if isinstance(games, list) and not os.path.exists(owner_file):
            # Copia exacta; las imágenes se copian a la carpeta de la cuenta la
            # primera vez que se abre esa biblioteca (las originales no se tocan).
            _write_private_json(owner_file, games)
            report["copied_to"] = owner_file
            report["games"] = len(games)

    prefs["libraries_version"] = LIBRARIES_VERSION
    prefs["libraries_migrated_at"] = stamp
    if report["backup"]:
        prefs["libraries_backup"] = report["backup"]
    return report


def _stable_hash(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class FileHasher:
    """sha256 de ficheros con caché por (mtime, tamaño)."""

    def __init__(self):
        self._cache = {}
        self._lock = threading.Lock()

    def sha(self, path):
        if not path or not os.path.isfile(path):
            return None
        try:
            stat = os.stat(path)
        except OSError:
            return None
        key = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            cached = self._cache.get(path)
            if cached and cached[0] == key:
                return cached[1]
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            return None
        value = digest.hexdigest()
        with self._lock:
            self._cache[path] = (key, value)
        return value


# ---------------------------------------------------------------------------
# Normalización de juegos
# ---------------------------------------------------------------------------
def _clean_objectives(tasks):
    clean = []
    for task in tasks or []:
        if isinstance(task, dict):
            clean.append({"text": str(task.get("text", "")), "done": bool(task.get("done", False))})
        elif isinstance(task, str):
            clean.append({"text": task, "done": False})
    return clean


def _int(value):
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _opt_str(value):
    return str(value) if value not in (None, "") else None


def game_canonical(game, cover_sha, map_sha):
    """Representación estable de un juego local (lo que se compara y se sube)."""
    map_type = game.get("map_type") or "image"
    return {
        "name": str(game.get("name", "")),
        "description": str(game.get("description") or ""),
        "map_type": map_type,
        "map_url": "" if map_type == "image" else str(game.get("map_content") or ""),
        "favorite": bool(game.get("favorite", False)),
        "objectives": _clean_objectives(game.get("tasks")),
        "date_added": _opt_str(game.get("date_added")),
        "last_opened_at": _opt_str(game.get("last_opened_at")),
        "total_play_time": _int(game.get("total_play_time")),
        "cover_sha": cover_sha,
        "map_sha": map_sha if map_type == "image" else None,
    }


def row_canonical(row):
    """Representación estable de una fila de la tabla games."""
    map_type = row.get("map_type") or "image"
    return {
        "name": str(row.get("name") or ""),
        "description": str(row.get("description") or ""),
        "map_type": map_type,
        "map_url": "" if map_type == "image" else str(row.get("map_url") or ""),
        "favorite": bool(row.get("favorite", False)),
        "objectives": _clean_objectives(row.get("objectives")),
        "date_added": _opt_str(row.get("date_added")),
        "last_opened_at": _opt_str(row.get("last_opened_at")),
        "total_play_time": _int(row.get("total_play_time")),
        "cover_sha": row.get("cover_sha") or None,
        "map_sha": (row.get("map_sha") or None) if map_type == "image" else None,
    }


def settings_canonical(settings):
    return {
        "language": settings.get("language") or "es",
        "theme": settings.get("theme") or "slate",
        "keybinds": dict(settings.get("keybinds") or {}),
    }


def ensure_game_ids(games):
    """Asignar un id estable a los juegos que no lo tengan. Devuelve True si cambió algo."""
    changed = False
    seen = set()
    for game in games:
        game_id = game.get("id")
        valid = False
        if isinstance(game_id, str):
            try:
                uuid.UUID(game_id)
                valid = True
            except ValueError:
                valid = False
        if not valid or game_id in seen:
            game["id"] = str(uuid.uuid4())
            changed = True
        seen.add(game["id"])
    return changed


# ---------------------------------------------------------------------------
# Cliente REST de Supabase
# ---------------------------------------------------------------------------
class SupabaseClient:
    def __init__(self, url, anon_key):
        self.url = url.rstrip("/")
        self.anon_key = anon_key

    @property
    def configured(self):
        return bool(self.url and self.anon_key)

    def request(self, method, path, token=None, body=None, raw=None, headers=None,
                content_type="application/json", timeout=25, expect_json=True):
        if not self.configured:
            raise CloudError("not_configured")
        all_headers = {
            "apikey": self.anon_key,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if token:
            # Las claves nuevas (sb_publishable_...) no son JWT: solo van en "apikey".
            all_headers["Authorization"] = f"Bearer {token}"
        elif self.anon_key.count(".") == 2:
            all_headers["Authorization"] = f"Bearer {self.anon_key}"  # anon key clásica (JWT)
        data = None
        if raw is not None:
            data = raw
            all_headers["Content-Type"] = content_type
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            all_headers["Content-Type"] = "application/json"
        if headers:
            all_headers.update(headers)
        request = urllib.request.Request(f"{self.url}{path}", data=data, method=method, headers=all_headers)
        retry_after = None
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = response.status
                payload = response.read()
        except urllib.error.HTTPError as error:
            status = error.code
            payload = error.read()
            retry_after = _parse_retry_after(error.headers.get("Retry-After") if error.headers else None)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise CloudError("network", str(getattr(error, "reason", error)))

        if status >= 400:
            parsed = {}
            try:
                parsed = json.loads(payload.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                pass
            if not isinstance(parsed, dict):
                parsed = {}
            code = str(parsed.get("error_code") or parsed.get("error") or parsed.get("code") or status)
            message = str(
                parsed.get("msg") or parsed.get("message") or parsed.get("error_description")
                or parsed.get("error") or f"HTTP {status}"
            )
            raise CloudError(code, message, status, retry_after)

        if not expect_json:
            return payload
        if not payload:
            return None
        try:
            return json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    # -- Auth --------------------------------------------------------------
    def sign_in(self, email, password):
        return self.request("POST", "/auth/v1/token?grant_type=password",
                            body={"email": email, "password": password})

    def sign_up(self, email, password, username):
        return self.request("POST", "/auth/v1/signup",
                            body={"email": email, "password": password, "data": {"username": username}})

    def refresh(self, refresh_token):
        return self.request("POST", "/auth/v1/token?grant_type=refresh_token",
                            body={"refresh_token": refresh_token})

    def sign_out(self, token, scope="local"):
        # Sin "scope", Supabase usa "global" y cierra la sesión en TODOS los
        # dispositivos de la cuenta.  Avilon solo cierra la de este equipo.
        return self.request("POST", f"/auth/v1/logout?scope={scope}", token=token)

    def recover(self, email, redirect_to=None):
        path = "/auth/v1/recover"
        if redirect_to:
            # GoTrue lee redirect_to de la URL y solo lo usa si está en la lista
            # de redirecciones permitidas (si no, usa la Site URL).
            path += "?" + urllib.parse.urlencode({"redirect_to": redirect_to})
        return self.request("POST", path, body={"email": email})

    def verify_otp(self, email, token, otp_type):
        return self.request("POST", "/auth/v1/verify",
                            body={"type": otp_type, "email": email, "token": token})

    def verify_token_hash(self, token_hash, otp_type):
        # Con token_hash, Supabase exige que NO se envíen email ni redirect_to.
        return self.request("POST", "/auth/v1/verify", body={"type": otp_type, "token_hash": token_hash})

    def get_user(self, token):
        return self.request("GET", "/auth/v1/user", token=token)

    def resend(self, email, otp_type="signup"):
        return self.request("POST", "/auth/v1/resend", body={"type": otp_type, "email": email})

    def update_user(self, token, attributes):
        return self.request("PUT", "/auth/v1/user", token=token, body=attributes)

    def delete_account(self, token, user_id):
        """Pedir a la Edge Function que elimine la cuenta del token (y solo esa)."""
        return self.request("POST", f"/functions/v1/{DELETE_ACCOUNT_FUNCTION}", token=token,
                            body={"user_id": user_id, "confirm": DELETE_ACCOUNT_CONFIRM}, timeout=90)

    # -- Perfil (tabla profiles) --------------------------------------------
    def get_profile_media(self, token, user_id):
        """Rutas de la foto y la portada del perfil (solo la fila de la cuenta)."""
        rows = self.request(
            "GET", f"/rest/v1/{PROFILES_TABLE}?select=id,avatar_path,banner_path,media_updated_at"
                   f"&id=eq.{user_id}", token=token)
        return rows[0] if isinstance(rows, list) and rows else None

    def update_profile_media(self, token, user_id, fields):
        """Cambiar avatar_path / banner_path de la fila propia; devuelve la fila resultante."""
        rows = self.request(
            "PATCH", f"/rest/v1/{PROFILES_TABLE}?id=eq.{user_id}"
                     f"&select=id,avatar_path,banner_path,media_updated_at",
            token=token, body=fields, headers={"Prefer": "return=representation"})
        if not isinstance(rows, list) or not rows:
            # RLS filtra la fila (no es de esta cuenta) o la fila no existe.
            raise CloudError("profile_not_found", "profile row not updated", 404)
        return rows[0]

    # -- Storage -----------------------------------------------------------
    @staticmethod
    def _object_path(key):
        return urllib.parse.quote(key, safe="/")

    def upload(self, token, key, data, content_type):
        return self.request(
            "POST", f"/storage/v1/object/{STORAGE_BUCKET}/{self._object_path(key)}",
            token=token, raw=data, content_type=content_type,
            headers={"x-upsert": "true", "cache-control": "max-age=31536000"}, timeout=120,
        )

    def download(self, token, key):
        return self.request(
            "GET", f"/storage/v1/object/authenticated/{STORAGE_BUCKET}/{self._object_path(key)}",
            token=token, timeout=120, expect_json=False,
        )

    def remove_objects(self, token, keys):
        if keys:
            self.request("DELETE", f"/storage/v1/object/{STORAGE_BUCKET}", token=token,
                         body={"prefixes": list(keys)})


# ---------------------------------------------------------------------------
# Servicio de cuenta + motor de sincronización
# ---------------------------------------------------------------------------
class CloudService:
    """Gestiona la sesión del usuario y la sincronización en segundo plano.

    Todas las llamadas de red se ejecutan en un único hilo de trabajo; los
    resultados se entregan al hilo de Tk mediante ``self.events`` (una cola
    que la interfaz consulta con ``after``).
    """

    def __init__(self, data_dir):
        self.data_dir = data_dir
        url, key = _load_external_config(data_dir)
        self.client = SupabaseClient(url, key)
        self.prefs_file = os.path.join(data_dir, "avilon_cloud.json")
        self.prefs = _read_json(self.prefs_file, {})
        self.hasher = FileHasher()
        self.events = queue.Queue()
        self._backlog = []
        self._jobs = queue.Queue()
        self._pending_push = None
        self._pending_lock = threading.Lock()
        self._token_lock = threading.Lock()
        # Sesión temporal de recuperación de contraseña: solo en memoria y
        # solo hasta que Supabase acepta la nueva contraseña.
        self._recovery = None
        self._recovery_lock = threading.Lock()
        self._worker = None
        self._retry_timer = None
        self._consecutive_failures = 0
        self._pull_failures = 0
        self.last_retry_delay = None
        self.issues = []
        self.pending_downloads = []  # descargas con error temporal en el último pull
        self.pull_pending = False    # hay que volver a descargar (no solo subir)
        self._idle = threading.Event()
        self._idle.set()
        self.status = "local"
        # Cuenta para la que trabaja la tarea en curso del hilo de sincronización.
        # Si la sesión cambia de cuenta, la tarea se abandona (AccountChangedError).
        self._job_user = None
        self._tombstone_lock = threading.Lock()
        # Cuenta que se está eliminando: mientras tanto no se sincroniza nada.
        self._deleting_account = None
        self._confirm_mass_delete = False
        # Huella (cuenta, huella) de la nube en la última descarga completa: la
        # sincronización periódica solo descarga todo si la nube ha cambiado.
        self._remote_marks = None
        self._pull_tickets = itertools.count(1)
        # Tras un 429 o un error del servidor no se hacen comprobaciones
        # periódicas hasta que pase la espera (los cortes de red no frenan).
        self._throttled_until = 0.0
        self._stopped = False

    # -- Preferencias / sesión --------------------------------------------
    @property
    def configured(self):
        return self.client.configured

    @property
    def session(self):
        return self.prefs.get("session")

    @property
    def user(self):
        session = self.session or {}
        return session.get("user") or {}

    @property
    def logged_in(self):
        return bool(self.configured and self.session and self.user.get("id"))

    @property
    def user_id(self):
        return self.user.get("id")

    @property
    def display_name(self):
        user = self.user
        metadata = user.get("user_metadata") or {}
        return metadata.get("username") or (user.get("email") or "").split("@")[0] or "Player"

    @property
    def email(self):
        return self.user.get("email") or ""

    @property
    def offline_mode(self):
        return bool(self.prefs.get("offline_mode"))

    def set_offline_mode(self, value):
        self.prefs["offline_mode"] = bool(value)
        self._save_prefs()

    def _save_prefs(self):
        try:
            _write_private_json(self.prefs_file, self.prefs)
        except OSError as error:
            print(f"No se pudo guardar la sesión de la nube: {error}")

    def _store_session(self, payload):
        user = payload.get("user") or {}
        expires_at = payload.get("expires_at")
        if not expires_at:
            expires_at = int(time.time()) + int(payload.get("expires_in") or 3600)
        self.prefs["session"] = {
            "access_token": payload["access_token"],
            "refresh_token": payload["refresh_token"],
            "expires_at": int(expires_at),
            "user": self._user_record(user, self.user),
        }
        self.prefs["offline_mode"] = False
        self._save_prefs()

    @staticmethod
    def _user_record(user, previous=None):
        """Datos de la cuenta que se guardan con la sesión.

        Además del id, el correo y el nombre se conservan la fecha de creación
        y la de confirmación del correo tal y como las da Supabase Auth.  Si la
        respuesta no las trae, se mantienen las ya conocidas de la MISMA cuenta.
        """
        record = {
            "id": user.get("id"),
            "email": user.get("email"),
            "user_metadata": user.get("user_metadata") or {},
        }
        previous = previous or {}
        same_account = previous.get("id") and previous.get("id") == record["id"]
        for field in PROFILE_FIELDS:
            if field in user:
                record[field] = user.get(field)
            elif same_account and field in previous:
                record[field] = previous[field]
        return record

    def profile(self):
        """Datos reales de la cuenta con la sesión abierta (None sin sesión).

        ``email_verified`` es True/False si Supabase lo ha indicado y None si
        aún no se sabe.  ``username`` es None si la cuenta no tiene nombre.
        """
        if not self.logged_in:
            return None
        user = self.user
        metadata = user.get("user_metadata") or {}
        if "email_confirmed_at" in user or "confirmed_at" in user:
            verified = bool(user.get("email_confirmed_at") or user.get("confirmed_at"))
        else:
            verified = None
        return {
            "id": user.get("id"),
            "username": (metadata.get("username") or "").strip() or None,
            "display_name": self.display_name,
            "email": user.get("email") or "",
            "email_verified": verified,
            "created_at": user.get("created_at") or None,
        }

    def refresh_profile(self, on_done):
        """Pedir a Supabase Auth los datos actuales de la cuenta (en segundo plano).

        ``on_done(perfil, error)`` se llama en el hilo de Tk.  Si mientras tanto
        se cierra la sesión o cambia la cuenta, la respuesta se descarta y se
        entrega ``(None, AccountChangedError())``: nunca se mezclan cuentas.
        Un error al consultar no cierra la sesión (eso lo decide la sincronización).
        """
        if not self.logged_in:
            return False
        user_id = self.user_id

        def fetch():
            return self._authed(self.client.get_user)

        def done(result, error):
            if self.user_id != user_id:
                on_done(None, AccountChangedError())
                return
            if error is None and isinstance(result, dict) and result.get("id") == user_id:
                session = self.prefs.get("session") or {}
                session["user"] = self._user_record(result, session.get("user"))
                self._save_prefs()
            on_done(self.profile(), error)

        self.run_async(fetch, done)
        return True

    # -- Foto y portada del perfil -------------------------------------------
    # La nube es la fuente de verdad: la fila de profiles guarda la ruta de
    # cada imagen y Storage el fichero.  En el equipo se guarda una copia en
    # accounts/<uuid>/profile/ (para verla sin conexión) y la última fila
    # conocida en cloud/profile_<uuid>.json.  Al eliminar la cuenta, ambas se
    # borran con el resto de datos locales de esa cuenta.
    def _profile_media_dir(self, user_id):
        if not valid_account_id(user_id):
            raise ValueError("identificador de cuenta no válido")
        return os.path.join(self.data_dir, ACCOUNTS_DIR, user_id.lower(), PROFILE_MEDIA_FOLDER)

    def _profile_media_file(self, user_id):
        return os.path.join(self.data_dir, "cloud", f"profile_{user_id.lower()}.json")

    @staticmethod
    def valid_profile_media_key(key, user_id, kind):
        """Solo se aceptan rutas de la carpeta de ESTA cuenta y del tipo indicado."""
        match = PROFILE_MEDIA_KEY_RE.match(key or "")
        return bool(match and match["uid"] == str(user_id).lower() and match["kind"] == kind)

    def profile_media_key(self, user_id, kind, data, extension):
        """Nombre por contenido: la misma imagen siempre tiene la misma ruta (sin duplicados)."""
        digest = hashlib.sha256(data).hexdigest()[:24]
        return f"{user_id.lower()}/{PROFILE_MEDIA_FOLDER}/{kind}-{digest}{extension}"

    def profile_media(self, user_id=None):
        """Estado local de las imágenes del perfil de la cuenta (sin red).

        ``{"avatar": ruta local o None, "banner": ..., "avatar_path": clave en la
        nube o None, "banner_path": ..., "supported": bool|None, "updated_at": ...}``.
        ``supported`` es False si el servidor todavía no tiene la migración 003.
        """
        user_id = (user_id or self.user_id or "").lower()
        result = {"avatar": None, "banner": None, "avatar_path": None, "banner_path": None,
                  "supported": None, "updated_at": None}
        if not valid_account_id(user_id):
            return result
        stored = _read_json(self._profile_media_file(user_id), {})
        result["supported"] = stored.get("supported")
        result["updated_at"] = stored.get("media_updated_at")
        folder = self._profile_media_dir(user_id)
        for kind in PROFILE_MEDIA_KINDS:
            key = stored.get(f"{kind}_path")
            if not self.valid_profile_media_key(key, user_id, kind):
                continue
            result[f"{kind}_path"] = key
            local = os.path.join(folder, key.rsplit("/", 1)[1])
            if os.path.isfile(local):
                result[kind] = local
        return result

    def _store_profile_media(self, user_id, row, supported=True):
        record = {"supported": supported}
        if row:
            for kind in PROFILE_MEDIA_KINDS:
                key = row.get(f"{kind}_path")
                record[f"{kind}_path"] = key if self.valid_profile_media_key(key, user_id, kind) else None
            record["media_updated_at"] = row.get("media_updated_at")
        _write_private_json(self._profile_media_file(user_id), record)

    def _cache_profile_file(self, user_id, key, data):
        folder = self._profile_media_dir(user_id)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, key.rsplit("/", 1)[1])
        temporary = f"{path}.part"
        with open(temporary, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
        return path

    def _prune_profile_cache(self, user_id):
        """Borrar del equipo las copias que ya no usa el perfil de esta cuenta."""
        stored = _read_json(self._profile_media_file(user_id), {})
        keep = {key.rsplit("/", 1)[1] for key in (stored.get("avatar_path"), stored.get("banner_path")) if key}
        folder = self._profile_media_dir(user_id)
        try:
            names = os.listdir(folder)
        except OSError:
            return
        for name in names:
            if name not in keep:
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass

    @staticmethod
    def _media_unsupported(error):
        """El servidor aún no tiene las columnas de la migración 003."""
        return isinstance(error, CloudError) and (
            error.code in ("42703", "PGRST204")
            or ("column" in error.message.lower() and ("avatar_path" in error.message or "banner_path" in error.message
                                                       or "media_updated_at" in error.message)))

    def _download_profile_files(self, user_id, row):
        """Descargar las imágenes que falten en el equipo, cada una por separado.

        Devuelve ``{tipo: motivo}`` de las que no se pudieron descargar
        (``missing``: el fichero no existe en la nube; ``temporary``: red o
        servidor; ``rejected``: otro rechazo).  Un fallo en una imagen no impide
        descargar la otra.  Las rutas ajenas a la cuenta se ignoran.  La sesión
        caducada o el cambio de cuenta sí interrumpen todo.
        """
        failed = {}
        folder = self._profile_media_dir(user_id)
        for kind in PROFILE_MEDIA_KINDS:
            key = (row or {}).get(f"{kind}_path")
            if not self.valid_profile_media_key(key, user_id, kind):
                continue
            if os.path.isfile(os.path.join(folder, key.rsplit("/", 1)[1])):
                continue
            if (self.user_id or "").lower() != user_id:
                raise AccountChangedError()
            try:
                data = self._authed(self.client.download, key)
                if not data or len(data) > PROFILE_MEDIA_MAX_BYTES:
                    raise CloudError("invalid_media", "empty or oversized profile image", 422)
                self._cache_profile_file(user_id, key, data)
            except (AuthExpiredError, AccountChangedError, AccountMissingError):
                raise
            except CloudError as error:
                if error.status == 404 or error.code in ("not_found", "NoSuchKey", "404"):
                    reason = "missing"
                elif is_transient_error(error) or error.code == "network":
                    reason = "temporary"
                else:
                    reason = "rejected"
                failed[kind] = reason
                print(f"No se pudo descargar la imagen del perfil ({kind}, {reason}): "
                      f"{error.code} {error.status or ''}".rstrip())
            except OSError as error:
                failed[kind] = "local"
                print(f"No se pudo guardar la imagen del perfil ({kind}) en el equipo: {error}")
        return failed

    def _merge_failed_downloads(self, user_id, row, failed):
        """Fila a guardar: para las imágenes que no se pudieron descargar se conserva
        la referencia anterior (y con ella su copia local, que no se borra)."""
        row = dict(row or {})
        if not failed:
            return row
        stored = _read_json(self._profile_media_file(user_id), {})
        folder = self._profile_media_dir(user_id)
        for kind in failed:
            previous = stored.get(f"{kind}_path")
            if self.valid_profile_media_key(previous, user_id, kind) and \
                    os.path.isfile(os.path.join(folder, previous.rsplit("/", 1)[1])):
                row[f"{kind}_path"] = previous
        return row

    def refresh_profile_media(self, on_done):
        """Leer de Supabase las imágenes del perfil y traer las que falten (en segundo plano).

        ``on_done(media, error)`` en el hilo de Tk, con ``media`` como en
        ``profile_media()``.  Si cambia la cuenta mientras tanto, se descarta
        (``AccountChangedError``).  Un error de red conserva lo que ya había.
        """
        if not self.logged_in or not valid_account_id(self.user_id):
            return False
        user_id = self.user_id.lower()

        def fetch():
            try:
                row = self._authed(self.client.get_profile_media, user_id)
            except CloudError as error:
                if self._media_unsupported(error):
                    return {"supported": False}
                raise
            if self.user_id is None or self.user_id.lower() != user_id:
                raise AccountChangedError()
            failed = self._download_profile_files(user_id, row)
            return {"supported": True, "row": row or {}, "failed": failed}

        def done(result, error):
            if (self.user_id or "").lower() != user_id:
                on_done(None, AccountChangedError())
                return
            failed = {}
            if error is None:
                if result.get("supported"):
                    failed = result.get("failed") or {}
                    self._store_profile_media(user_id, self._merge_failed_downloads(user_id, result["row"], failed))
                    self._prune_profile_cache(user_id)
                else:
                    stored = _read_json(self._profile_media_file(user_id), {})
                    stored["supported"] = False
                    _write_private_json(self._profile_media_file(user_id), stored)
            media = self.profile_media(user_id)
            # Solo para registro y pruebas: la interfaz no muestra estos motivos.
            media["download_failed"] = dict(failed)
            on_done(media, error)

        self.run_async(fetch, done)
        return True

    def set_profile_image(self, kind, data, extension, on_done):
        """Subir una imagen ya procesada y ponerla como foto o portada del perfil.

        Orden seguro: 1) subir el fichero nuevo, 2) cambiar la ruta en profiles,
        3) borrar el fichero anterior.  Si falla 1 o 2, el perfil sigue con la
        imagen anterior (y el fichero nuevo, si se subió, se retira).  Si falla
        3 solo queda un fichero huérfano en la carpeta de la cuenta.
        """
        return self._change_profile_image(kind, data, extension, on_done)

    def remove_profile_image(self, kind, on_done):
        """Quitar la foto o la portada (la ruta pasa a NULL y se borra el fichero)."""
        return self._change_profile_image(kind, None, None, on_done)

    def _change_profile_image(self, kind, data, extension, on_done):
        if kind not in PROFILE_MEDIA_KINDS:
            raise ValueError("tipo de imagen no válido")
        if not self.logged_in or not valid_account_id(self.user_id):
            return False
        user_id = self.user_id.lower()
        if data is not None:
            extension = (extension or "").lower()
            if extension not in PROFILE_MEDIA_TYPES:
                raise ValueError("formato no admitido")
            if not data or len(data) > PROFILE_MEDIA_MAX_BYTES:
                raise ValueError("tamaño no admitido")
        column = f"{kind}_path"

        def job():
            try:
                current = self._authed(self.client.get_profile_media, user_id) or {}
            except CloudError as error:
                if self._media_unsupported(error):
                    raise CloudError("profile_media_unsupported", error.message, error.status)
                raise
            previous = current.get(column)
            new_key = None
            if data is not None:
                new_key = self.profile_media_key(user_id, kind, data, extension)
                if new_key != previous:
                    self._authed(self.client.upload, new_key, data, PROFILE_MEDIA_TYPES[extension])
            if (self.user_id or "").lower() != user_id:
                raise AccountChangedError()
            if new_key == previous:
                row = current          # la misma imagen: nada que cambiar
            else:
                try:
                    row = self._authed(self.client.update_profile_media, user_id, {column: new_key})
                except CloudError as error:
                    if new_key and new_key != previous:
                        try:   # no dejar el fichero nuevo huérfano
                            self._authed(self.client.remove_objects, [new_key])
                        except CloudError:
                            pass
                    if self._media_unsupported(error):
                        raise CloudError("profile_media_unsupported", error.message, error.status)
                    raise
            if previous and previous != new_key and self.valid_profile_media_key(previous, user_id, kind):
                try:
                    self._authed(self.client.remove_objects, [previous])
                except CloudError as error:
                    print(f"No se pudo borrar la imagen anterior del perfil: {error}")
            if new_key:
                self._cache_profile_file(user_id, new_key, data)
            return row

        def done(row, error):
            if (self.user_id or "").lower() != user_id:
                on_done(None, AccountChangedError())
                return
            if error is None:
                self._store_profile_media(user_id, row)
                self._prune_profile_cache(user_id)
            on_done(self.profile_media(user_id), error)

        self.run_async(job, done)
        return True

    def _access_token(self, force_refresh=False):
        with self._token_lock:
            session = self.session
            job_user = self._job_user
            if job_user and (not session or (session.get("user") or {}).get("id") != job_user):
                raise AccountChangedError()  # sesión cerrada o de otra cuenta
            if not session:
                raise AuthExpiredError()
            if force_refresh or session.get("expires_at", 0) - 90 <= time.time():
                try:
                    payload = self.client.refresh(session["refresh_token"])
                except CloudError as error:
                    if is_transient_error(error):
                        # Problema pasajero (429, red, 5xx): la sesión sigue siendo válida.
                        # Si el token actual aún no ha caducado, se sigue usando.
                        if not force_refresh and session.get("expires_at", 0) - 5 > time.time():
                            return session["access_token"]
                        raise
                    raise AuthExpiredError(error.message)
                if not payload or "access_token" not in payload:
                    raise AuthExpiredError()
                payload.setdefault("user", session.get("user"))
                if job_user and (self.session or {}).get("user", {}).get("id") != job_user:
                    raise AccountChangedError()
                self._store_session(payload)
            return self.session["access_token"]

    def _authed(self, func, *args, **kwargs):
        """Ejecutar una llamada autenticada; refresca el token si el servidor lo rechaza."""
        token = self._access_token()
        try:
            return func(token, *args, **kwargs)
        except CloudError as error:
            if error.status in (401, 403) and error.code not in ("42501",):
                token = self._access_token(force_refresh=True)
                return func(token, *args, **kwargs)
            raise

    # Códigos de PostgreSQL de datos que no cumplen las reglas de la tabla.
    _INVALID_DATA_CODES = {"22001", "22007", "22023", "22P02", "23502", "23514"}

    def _rejection_reason(self, error):
        """Motivo comprensible de un rechazo permanente del servidor.

        Una clave foránea rota (23503) suele significar que la cuenta de la
        sesión ya no existe: se comprueba con Supabase Auth y, si es así, se
        lanza AccountMissingError en vez de dejar el juego pendiente para siempre.
        """
        if error.code == "23503":
            if self._account_missing():
                raise AccountMissingError(error.message)
            return "rejected"
        if error.code == "42501":
            return "permission"
        if error.code in self._INVALID_DATA_CODES:
            return "invalid_data"
        if error.status == 413:
            return "too_large"
        return "rejected"

    def _account_missing(self):
        """True si Supabase Auth confirma que el usuario del token ya no existe."""
        token = self._access_token()
        try:
            self.client.get_user(token)
        except CloudError as error:
            if error.code == "user_not_found" or error.status == 404:
                return True
            if error.code == "session_not_found":
                raise AuthExpiredError(error.message)
            return False   # red u otro problema: no se concluye nada
        return False

    # -- Autenticación (bloqueantes: llamar desde un hilo) -----------------
    def sign_in(self, email, password):
        payload = self.client.sign_in(email, password)
        if not payload or "access_token" not in payload:
            raise CloudError("invalid_credentials")
        self._discard_recovery()
        self._store_session(payload)
        return payload

    def sign_up(self, email, password, username):
        """Devuelve True si la cuenta queda iniciada, False si requiere confirmar el correo."""
        payload = self.client.sign_up(email, password, username) or {}
        if "access_token" in payload:
            self._discard_recovery()
            self._store_session(payload)
            return True
        user = payload.get("user") or payload
        if isinstance(user.get("identities"), list) and not user["identities"]:
            # Supabase devuelve un usuario sin identidades si el correo ya existe.
            raise CloudError("user_already_exists")
        return False

    def recover(self, email):
        """Enviar el correo de recuperación (con código de un solo uso).

        La recuperación en curso solo se sustituye si Supabase acepta el envío:
        si se rechaza (límite de correos, red...), la sesión de recuperación
        que ya estaba validada se conserva y el usuario puede terminar con
        el código que ya había usado.
        """
        self.client.recover(email, redirect_to=RECOVERY_REDIRECT_URL)
        self._discard_recovery()   # código nuevo enviado: sustituye al proceso anterior
        # Recordar (sin secretos) que ESTE equipo pidió la recuperación: un enlace
        # avilon:// solo se acepta directamente si coincide con esta petición.
        self.prefs["recovery_request"] = {"email": (email or "").strip().lower(), "at": int(time.time())}
        self._save_prefs()

    def pending_recovery_email(self):
        """Correo de la recuperación pedida desde este equipo en la última hora ("" si no hay)."""
        request = self.prefs.get("recovery_request")
        if not isinstance(request, dict):
            return ""
        email, at = request.get("email"), request.get("at")
        if not isinstance(email, str) or not valid_email(email) or not isinstance(at, (int, float)):
            return ""
        if not 0 <= time.time() - at <= RECOVERY_REQUEST_TTL:
            return ""
        return email

    def resend_signup(self, email):
        self.client.resend(email, "signup")

    def verify_signup(self, email, code):
        """Confirmar la cuenta con el código del correo; deja la sesión iniciada."""
        payload = self.client.verify_otp(email, code, "signup")
        if not payload or "access_token" not in payload:
            raise CloudError("otp_expired")
        self._discard_recovery()
        self._store_session(payload)
        return payload

    def reset_password(self, email, code, new_password):
        """Validar el enlace (o código) de recuperación y fijar la nueva contraseña.

        ``code`` puede ser el enlace del correo, la dirección del navegador tras
        abrirlo, o un código numérico (ver ``parse_recovery_input``).

        La sesión que devuelve Supabase al validarlo solo se guarda en disco
        cuando la nueva contraseña ha sido aceptada.  Si se rechaza (débil,
        igual a la anterior, sin conexión...), no queda ninguna sesión iniciada
        y el usuario puede corregir la contraseña y reintentar con el mismo
        enlace o código: como son de un solo uso, se reutiliza la sesión de
        recuperación que se conserva en memoria.
        """
        email_key = (email or "").strip().lower()
        code = (code or "").strip()
        kind, data = parse_recovery_input(code, self.client.url)   # sin red: falla antes de tocar nada
        with self._recovery_lock:
            recovery = self._recovery
            if not (recovery and recovery["email"] == email_key and recovery["code"] == code):
                payload = self._open_recovery(email, email_key, kind, data)
                # Código válido: sustituye a una recuperación anterior (si la había).
                self._discard_recovery_locked()
                recovery = self._recovery = {"email": email_key, "code": code, "kind": kind,
                                             "payload": self._with_expiry(payload)}
            token = self._recovery_token(recovery)
            try:
                user = self.client.update_user(token, {"password": new_password})
            except CloudError as error:
                if error.status == 401:
                    # La sesión de recuperación ya no sirve: hay que pedir otro código.
                    self._discard_recovery_locked()
                    raise CloudError("otp_expired", error.message, error.status) from error
                raise   # contraseña rechazada o error temporal: se puede reintentar
            if not isinstance(user, dict) or not user.get("id"):
                raise CloudError("unexpected_response", "password update not confirmed")
            payload = dict(recovery["payload"])
            payload["user"] = user
            self._recovery = None
            self.prefs.pop("recovery_request", None)
            self._store_session(payload)   # solo ahora la sesión pasa a ser persistente
        if recovery.get("kind") == "session":
            # Estos tokens pasaron por el navegador (historial, dirección):
            # se renuevan ya para que el refresh token que vio no sirva.
            try:
                self._access_token(force_refresh=True)
            except CloudError:
                pass   # la contraseña ya está cambiada; se renovará más adelante
        return True

    def _open_recovery(self, email, email_key, kind, data):
        """Obtener de Supabase la sesión de recuperación (sin guardarla)."""
        if kind == "otp":
            payload = self.client.verify_otp(email, data, "recovery")
            if not payload or "access_token" not in payload:
                raise CloudError("otp_expired")
            return payload
        if kind == "error":
            raise CloudError("recovery_link_invalid")
        try:
            if kind == "token_hash":
                payload = self.client.verify_token_hash(data, "recovery")
            else:   # "session": tokens de la dirección del navegador; se validan contra Supabase
                payload = dict(data)
                payload["user"] = self.client.get_user(payload["access_token"])
        except CloudError as error:
            if is_transient_error(error):
                raise     # red, 429, 5xx: se puede reintentar con el mismo enlace
            raise CloudError("recovery_link_invalid", error.message, error.status) from error
        user = (payload or {}).get("user") or {}
        if not payload or "access_token" not in payload or not user.get("id"):
            raise CloudError("recovery_link_invalid")
        if (user.get("email") or "").strip().lower() != email_key:
            # Enlace válido pero de otra cuenta: se revoca esa sesión y no se usa.
            self._revoke_remote_session(self._with_expiry(payload))
            raise CloudError("recovery_link_other_email")
        return payload

    @staticmethod
    def _with_expiry(payload):
        payload = dict(payload)
        if not payload.get("expires_at"):
            payload["expires_at"] = int(time.time()) + int(payload.get("expires_in") or 3600)
        return payload

    def _recovery_token(self, recovery):
        """Token de la sesión de recuperación (renovado si ha caducado)."""
        payload = recovery["payload"]
        if payload.get("expires_at", 0) - 30 > time.time():
            return payload["access_token"]
        try:
            renewed = self.client.refresh(payload.get("refresh_token"))
        except CloudError as error:
            if is_transient_error(error):
                raise
            self._discard_recovery_locked(revoke=False)
            raise CloudError("otp_expired", error.message, error.status) from error
        if not renewed or "access_token" not in renewed:
            self._discard_recovery_locked(revoke=False)
            raise CloudError("otp_expired")
        renewed.setdefault("user", payload.get("user"))
        recovery["payload"] = self._with_expiry(renewed)
        return recovery["payload"]["access_token"]

    def _discard_recovery(self):
        with self._recovery_lock:
            self._discard_recovery_locked()

    def _discard_recovery_locked(self, revoke=True):
        """Olvidar la recuperación en curso y revocar su sesión en el servidor."""
        recovery, self._recovery = self._recovery, None
        if recovery and revoke:
            self._revoke_remote_session(recovery["payload"])

    def _revoke_remote_session(self, session):
        """Revocar en el servidor SOLO esta sesión (scope=local), en segundo plano.

        Si el token de acceso ya ha caducado, el servidor rechazaría el cierre:
        se renueva primero con el refresh token para poder revocar la sesión.
        Si el refresh token tampoco es válido, la sesión ya está cerrada en el
        servidor y no hay nada más que hacer.  Los errores se ignoran: la
        sesión local ya se ha borrado.
        """
        def revoke():
            token = session.get("access_token")
            try:
                if not token or session.get("expires_at", 0) - 30 <= time.time():
                    token = None
                    if session.get("refresh_token"):
                        renewed = self.client.refresh(session["refresh_token"]) or {}
                        token = renewed.get("access_token")
                if token:
                    self.client.sign_out(token, scope="local")
            except CloudError:
                pass
        thread = threading.Thread(target=revoke, daemon=True)
        thread.start()
        return thread

    def sign_out(self):
        """Cerrar la sesión de ESTE dispositivo (los demás siguen conectados).

        La sesión local se borra siempre, aunque no haya conexión o la sesión
        ya haya caducado; la revocación en el servidor es en segundo plano.
        """
        session = self.session
        self.prefs.pop("session", None)
        self._save_prefs()
        with self._pending_lock:
            self._pending_push = None
        self.status = "local"
        self._discard_recovery()
        self._forget_account_activity()
        if session:
            return self._revoke_remote_session(session)
        return None

    def _forget_account_activity(self):
        """Invalidar lo que quedaba pendiente de la cuenta que cierra sesión.

        La subida en cola ya se ha descartado; la tarea que esté en marcha se
        abandona en su siguiente petición (AccountChangedError).  Aquí se cancela
        el reintento programado y se descartan los eventos aún no entregados
        (estado, datos descargados...) para que no los reciba la siguiente
        sesión.  Las respuestas de la ventana de cuenta (callbacks) se conservan.
        """
        timer, self._retry_timer = self._retry_timer, None
        if timer is not None:
            timer.cancel()
        self._consecutive_failures = 0
        self._pull_failures = 0
        self.pull_pending = False
        self.last_retry_delay = None
        self._confirm_mass_delete = False
        self._remote_marks = None
        self._throttled_until = 0.0
        self.issues = []
        self.pending_downloads = []
        kept = []
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event[0] == "callback":
                kept.append(event)
        for event in kept:
            self.events.put(event)
        self._backlog = [event for event in self._backlog if event[0] == "callback"]

    # -- Eliminación de la cuenta -------------------------------------------
    def sync_blocked(self, user_id=None):
        """No sincronizar durante una eliminación ni tras una eliminación incompleta."""
        if self._deleting_account:
            return True
        return self.deletion_incomplete(user_id)

    def deletion_incomplete(self, user_id=None):
        """True si una eliminación anterior de esta cuenta pudo borrar datos sin terminar."""
        user_id = (user_id or self.user_id or "").lower()
        return bool(user_id) and user_id in (self.prefs.get("deletion_incomplete") or [])

    def delete_account(self, on_done):
        """Eliminar DEFINITIVAMENTE la cuenta de la sesión y sus datos de la nube.

        Lo hace la Edge Function ``delete-account`` (servidor).  Aquí se detiene
        la sincronización de la cuenta, la petición va por la misma cola que las
        sincronizaciones (nunca a la vez que una), se llama a la función y se
        comprueba con Supabase Auth que la cuenta ya no existe.
        ``on_done(resultado, error)`` se llama en el hilo de Tk.

        No borra NADA local: eso lo hace ``finish_account_deletion`` cuando la
        eliminación remota está confirmada.
        """
        if not self.logged_in:
            raise CloudError("not_logged_in")
        user_id = self.user_id.lower()
        self._deleting_account = user_id
        with self._pending_lock:
            self._pending_push = None
        timer, self._retry_timer = self._retry_timer, None
        if timer is not None:
            timer.cancel()

        def done(result, error):
            if self._deleting_account == user_id:
                self._deleting_account = None
            if error is not None and getattr(error, "data_removed", False) \
                    and not getattr(error, "account_deleted", False):
                incomplete = self.prefs.setdefault("deletion_incomplete", [])
                if user_id not in incomplete:
                    incomplete.append(user_id)
                    self._save_prefs()
            on_done(result, error)

        def job():
            self._job_user = user_id
            try:
                result, error = self._delete_account_remote(user_id), None
            except AccountChangedError:
                result, error = None, AccountDeletionError("account_changed")
            except AccountDeletionError as failure:
                result, error = None, failure
            except Exception as failure:  # noqa: BLE001 - se informa a la interfaz
                result, error = None, AccountDeletionError("unexpected", str(failure), data_removed=True)
            self._emit("callback", done, result, error)

        if not self._enqueue(job):
            self._deleting_account = None
            raise CloudError("stopped")
        return True

    def _auth_user_state(self, user_id, token):
        """'exists', 'deleted' o 'unknown' según Supabase Auth (con el token dado)."""
        try:
            user = self.client.get_user(token)
        except CloudError as error:
            if error.code == "user_not_found":
                return "deleted"
            return "unknown"
        if isinstance(user, dict) and str(user.get("id", "")).lower() == user_id:
            return "exists"
        return "unknown"

    # Respuestas de la función que garantizan que no se ha borrado nada.
    _DELETION_NOTHING_DONE = {"function_missing", "not_owner", "invalid_token", "no_token",
                              "not_confirmed", "bad_request", "method_not_allowed", "not_configured"}

    def _delete_account_remote(self, user_id):
        token = (self.session or {}).get("access_token")
        try:
            answer = self._authed(lambda access: self.client.delete_account(access, user_id))
            token = (self.session or {}).get("access_token") or token
        except AuthExpiredError as error:
            raise AccountDeletionError("auth_expired", error.message, 401)
        except CloudError as error:
            token = (self.session or {}).get("access_token") or token
            code = error.code
            if error.status == 404 and code in ("404", "NOT_FOUND", "not_found"):
                code = "function_missing"   # la función aún no está desplegada en Supabase
            state = self._auth_user_state(user_id, token) if token else "unknown"
            if state == "deleted":
                # El servidor completó la eliminación (p. ej. se cortó la red al responder).
                return {"user_id": user_id, "removed_files": None, "warning": code}
            # ¿Puede faltar algo en la nube?  storage_failed solo borra archivos (las
            # filas siguen); "network" casi siempre es que no llegó al servidor.
            partial = code in DELETION_PARTIAL_CODES or (
                code not in self._DELETION_NOTHING_DONE and code not in ("storage_failed", "network")
                and state != "exists")
            raise AccountDeletionError(code, error.message, error.status, data_removed=partial)
        if not (isinstance(answer, dict) and answer.get("deleted") is True
                and str(answer.get("user_id", "")).lower() == user_id):
            raise AccountDeletionError("bad_answer", "respuesta inesperada del servidor", data_removed=True)
        # Comprobación independiente: Supabase Auth ya no debe reconocer la cuenta.
        if token and self._auth_user_state(user_id, token) == "exists":
            raise AccountDeletionError("still_exists", "la cuenta sigue existiendo", data_removed=True)
        return {"user_id": user_id, "removed_files": answer.get("removed_files")}

    def finish_account_deletion(self, user_id):
        """Tras CONFIRMAR la eliminación remota: invalidar la sesión y borrar SOLO
        los datos locales de esa cuenta.  Devuelve las rutas borradas.

        No se toca la biblioteca sin cuenta (raíz de los datos) ni la carpeta de
        ninguna otra cuenta.  Las copias de seguridad de la migración
        (``backups/``) mezclan varias bibliotecas y no se borran.
        """
        import shutil
        if not valid_account_id(user_id):
            raise ValueError("identificador de cuenta no válido")
        user_id = user_id.lower()
        session_user = (self.session or {}).get("user") or {}
        email = (session_user.get("email") or "").strip().lower()
        if str(session_user.get("id", "")).lower() == user_id:
            # La cuenta ya no existe y sus sesiones se borraron con ella en el
            # servidor: solo queda olvidar la sesión local (nada que revocar).
            self.prefs.pop("session", None)
            with self._pending_lock:
                self._pending_push = None
            self.status = "local"
            self._discard_recovery()
            self._forget_account_activity()
        if self._deleting_account == user_id:
            self._deleting_account = None

        removed = []
        accounts_root = os.path.realpath(os.path.join(self.data_dir, ACCOUNTS_DIR))
        folder = os.path.join(accounts_root, user_id)
        if os.path.islink(folder):
            os.unlink(folder)                    # nunca seguir un enlace fuera de accounts/
            removed.append(folder)
        elif os.path.isdir(folder):
            if os.path.dirname(os.path.realpath(folder)) != accounts_root:
                raise ValueError("carpeta de cuenta fuera de accounts/")
            shutil.rmtree(folder)
            removed.append(folder)
        cloud_dir = os.path.join(self.data_dir, "cloud")
        try:
            names = sorted(os.listdir(cloud_dir))
        except OSError:
            names = []
        for name in names:
            # sync_<uid>.json, deleted_<uid>.json y cualquier otro fichero de esa cuenta.
            stem = os.path.splitext(name)[0].lower()
            if stem == user_id or stem.endswith("_" + user_id):
                path = os.path.join(cloud_dir, name)
                if os.path.isfile(path) or os.path.islink(path):
                    os.remove(path)
                    removed.append(path)

        offered = self.prefs.get("guest_copy_offered")
        if isinstance(offered, list):
            self.prefs["guest_copy_offered"] = [uid for uid in offered if str(uid).lower() != user_id]
        if str(self.prefs.get("library_owner") or "").lower() == user_id:
            self.prefs.pop("library_owner", None)
        incomplete = [uid for uid in self.prefs.get("deletion_incomplete") or [] if uid != user_id]
        if incomplete:
            self.prefs["deletion_incomplete"] = incomplete
        else:
            self.prefs.pop("deletion_incomplete", None)
        request = self.prefs.get("recovery_request")
        if email and isinstance(request, dict) and request.get("email") == email:
            self.prefs.pop("recovery_request", None)
        self._save_prefs()
        return removed


    # -- Estado de sincronización -----------------------------------------
    def _state_file(self, user_id=None):
        return os.path.join(self.data_dir, "cloud", f"sync_{user_id or self.user_id}.json")

    def load_state(self, user_id=None):
        state = _read_json(self._state_file(user_id), {})
        state.setdefault("games", {})
        return state

    def save_state(self, state, user_id=None):
        if user_id or self.user_id:
            _write_private_json(self._state_file(user_id), state)

    # -- Bibliotecas por cuenta ------------------------------------------------
    def prepare_libraries(self):
        """Migración única a bibliotecas por cuenta (con copia previa)."""
        report = migrate_shared_library(self.data_dir, self.prefs)
        if report is not None:
            self._save_prefs()
        return report

    def library_paths(self, user_id=None):
        return library_paths(self.data_dir, user_id)

    # -- Borrados explícitos (marcas) --------------------------------------------
    # Un juego solo se borra de la nube si el usuario lo eliminó en esta cuenta.
    # Que falte en la lista local no significa nada: puede ser otra biblioteca.
    def _tombstone_file(self, user_id):
        return os.path.join(self.data_dir, "cloud", f"deleted_{user_id}.json")

    def tombstones(self, user_id=None):
        user_id = user_id or self.user_id
        if not user_id:
            return {}
        with self._tombstone_lock:
            data = _read_json(self._tombstone_file(user_id), {})
        return data if isinstance(data, dict) else {}

    def mark_deleted(self, game, user_id=None):
        """Anotar que el usuario ha eliminado este juego de la biblioteca de su cuenta."""
        user_id = user_id or self.user_id
        game_id = (game or {}).get("id")
        if not user_id or not game_id:
            return False
        with self._tombstone_lock:
            path = self._tombstone_file(user_id)
            data = _read_json(path, {})
            if not isinstance(data, dict):
                data = {}
            data[game_id] = {"name": game.get("name") or "", "at": int(time.time())}
            _write_private_json(path, data)
        return True

    def unmark_deleted(self, game_ids, user_id=None):
        user_id = user_id or self.user_id
        if not user_id or not game_ids:
            return
        with self._tombstone_lock:
            path = self._tombstone_file(user_id)
            data = _read_json(path, {})
            if not isinstance(data, dict):
                return
            changed = False
            for game_id in game_ids:
                if data.pop(game_id, None) is not None:
                    changed = True
            if changed:
                _write_private_json(path, data)

    @property
    def library_owner(self):
        return self.prefs.get("library_owner")

    def set_library_owner(self, user_id):
        self.prefs["library_owner"] = user_id
        self._save_prefs()

    # -- Hilo de trabajo ---------------------------------------------------
    def _ensure_worker(self):
        if self._worker and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._run, name="avilon-cloud", daemon=True)
        self._worker.start()

    def _emit(self, *event):
        self.events.put(event)

    def _set_status(self, status):
        self.status = status
        self._emit("status", status)

    def _run(self):
        while True:
            job = self._jobs.get()
            if job is None:
                # Cierre de AVILON: no queda nada en cola (se comprueba en shutdown).
                if self._jobs.empty():
                    self._idle.set()
                    return
                continue
            self._idle.clear()
            try:
                job()
                self._consecutive_failures = 0
            except AccountChangedError:
                # La sesión cambió de cuenta: los datos de la tarea no se envían.
                pass
            except AccountMissingError:
                self._set_status("expired")
                self._emit("account_missing")
            except AuthExpiredError:
                self._set_status("expired")
                self._emit("auth_expired")
            except Exception as error:  # noqa: BLE001 - se informa a la interfaz
                print(f"Error de sincronización: {error}")
                self._consecutive_failures += 1
                self._set_status("error")
                delay = self._retry_delay(error)
                self._note_throttle(error, delay)
                self._schedule_retry(delay)
            finally:
                self._job_user = None
                if self._jobs.empty():
                    self._idle.set()

    def _retry_delay(self, error=None, attempt=None):
        """Espera creciente entre reintentos; respeta Retry-After si el servidor lo indica."""
        attempt = max(1, self._consecutive_failures if attempt is None else attempt)
        delay = min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** (attempt - 1))
        retry_after = getattr(error, "retry_after", None)
        if retry_after:
            delay = max(delay, min(retry_after, RETRY_MAX_SECONDS))
        return delay

    def _note_throttle(self, error, delay):
        """Límite de peticiones o servidor con problemas: frenar las comprobaciones periódicas."""
        status = getattr(error, "status", 0) or 0
        if status == 429 or status >= 500 or getattr(error, "retry_after", None):
            self._throttled_until = time.monotonic() + delay

    @property
    def throttled(self):
        return time.monotonic() < self._throttled_until

    @property
    def busy(self):
        """Hay una tarea de sincronización en curso o en cola."""
        return not self._idle.is_set()

    def shutdown(self, timeout=2.0):
        """Detener el hilo de sincronización y los reintentos (al cerrar AVILON).

        No interrumpe una petición en curso: la tarea termina o se abandona
        cuando acabe su tiempo máximo; el hilo es «daemon» y no retrasa la salida.
        """
        self._stopped = True
        timer, self._retry_timer = self._retry_timer, None
        if timer is not None:
            timer.cancel()
        worker = self._worker
        if worker is not None and worker.is_alive():
            self._jobs.put(None)
            worker.join(timeout)
        return not (worker is not None and worker.is_alive())

    def _enqueue(self, job):
        if self._stopped:
            return False
        self._idle.clear()
        self._ensure_worker()
        self._jobs.put(job)
        return True

    def _schedule_retry(self, delay=RETRY_BASE_SECONDS):
        if self._stopped:
            return
        if self._retry_timer and self._retry_timer.is_alive():
            return
        self.last_retry_delay = delay

        def retry():
            if self.logged_in and not self._stopped:
                self._emit("retry")

        self._retry_timer = threading.Timer(delay, retry)
        self._retry_timer.daemon = True
        self._retry_timer.start()

    def run_async(self, func, on_done):
        """Ejecuta func() en un hilo aparte y entrega (resultado, error) a on_done en el hilo de Tk."""
        def target():
            try:
                result = func()
                self._emit("callback", on_done, result, None)
            except Exception as error:  # noqa: BLE001
                self._emit("callback", on_done, None, error)
        threading.Thread(target=target, daemon=True).start()

    def process_events(self, handler=None):
        """Ejecutar en el hilo de Tk los resultados pendientes de los hilos de red.

        Los callbacks se ejecutan siempre.  El resto de eventos (estado de la
        sincronización, datos descargados...) se entregan a ``handler``; si no
        hay handler se guardan hasta que alguien los reclame.
        """
        if handler is not None and self._backlog:
            backlog, self._backlog = self._backlog, []
            for event in backlog:
                handler(event)
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                return
            if event[0] == "callback":
                _, callback, result, error = event
                try:
                    callback(result, error)
                except Exception as callback_error:  # noqa: BLE001
                    print(f"Error en callback de la nube: {callback_error}")
            elif handler is not None:
                handler(event)
            else:
                self._backlog.append(event)

    def wait_idle(self, timeout=6.0):
        return self._idle.wait(timeout)

    # -- Pull ----------------------------------------------------------------
    @staticmethod
    def remote_fingerprint(rows, settings_rows):
        """Huella de la nube: identificador y ``updated_at`` de cada fila.

        Cambia si se añade, modifica o borra cualquier juego o los ajustes
        (el disparador ``touch_updated_at`` actualiza la fecha en cada cambio).
        """
        def mark(row):
            return str(row.get("updated_at") or _stable_hash(row))
        games = sorted([str(row.get("id")), mark(row)] for row in rows or [] if isinstance(row, dict))
        settings = sorted(mark(row) for row in settings_rows or [] if isinstance(row, dict))
        return _stable_hash({"games": games, "settings": settings})

    def _remote_unchanged(self, user_id):
        """Comprobación ligera (solo id + fecha) de si la nube cambió desde la última descarga."""
        marks = self._remote_marks
        if not marks or marks[0] != user_id or self.pull_pending or self.pending_downloads:
            return False
        rows = self._authed(lambda token: self.client.request(
            "GET", f"/rest/v1/{GAMES_TABLE}?select=id,updated_at", token=token)) or []
        settings_rows = self._authed(lambda token: self.client.request(
            "GET", f"/rest/v1/{SETTINGS_TABLE}?select=updated_at", token=token)) or []
        if self.user_id != user_id:
            raise AccountChangedError()
        return self.remote_fingerprint(rows, settings_rows) == marks[1]

    def invalidate_remote_marks(self):
        """La próxima comprobación periódica descargará la biblioteca completa."""
        self._remote_marks = None

    def request_pull(self, images_dir, retry_failed=False, only_if_changed=False, quiet=False):
        """Descargar la biblioteca de la nube (filas + imágenes que falten).

        Cada imagen se descarga por separado: un fallo no impide recibir el
        resto de juegos, imágenes y ajustes.  Los fallos permanentes se anotan
        y no se reintentan hasta que la imagen cambie en la nube; los
        temporales se reintentan con espera creciente.

        Con ``retry_failed`` ("Sincronizar ahora") se olvidan los fallos
        permanentes anotados, de subida y de descarga, y se vuelven a intentar.

        Con ``only_if_changed`` (sincronización periódica) primero se pide a la
        nube solo el identificador y la fecha de cada fila; si nada ha cambiado
        desde la última descarga, no se descarga nada más.  ``quiet`` no marca
        el estado como «sincronizando».

        Devuelve un número de tarea (o None si no se ha programado).  Al
        terminar, con éxito o no, se emite ``("pull_finished", cuenta, número,
        resultado)`` con resultado ``applied``, ``unchanged`` o ``failed``.
        """
        if not self.logged_in or self._stopped or self.sync_blocked():
            return None
        user_id = self.user_id
        ticket = next(self._pull_tickets)
        if not quiet:
            self._set_status("syncing")
        if retry_failed:
            # «Sincronizar ahora»: el usuario confirma también los borrados retenidos.
            self._confirm_mass_delete = True

        def job():
            outcome = "failed"
            try:
                outcome = pull(only_if_changed)
            finally:
                self._emit("pull_finished", user_id, ticket, outcome)

        def pull(check_first):
            if self.user_id != user_id:
                return "failed"  # la sesión cambió de cuenta antes de empezar
            self._job_user = user_id
            if check_first and self._remote_unchanged(user_id):
                return "unchanged"
            state = self.load_state(user_id)
            failed = state.setdefault("failed", {})
            if retry_failed:
                failed.clear()
                self.issues = []
            rows = self._authed(lambda token: self.client.request(
                "GET", f"/rest/v1/{GAMES_TABLE}?select=*&order=date_added.asc.nullslast", token=token)) or []
            settings_rows = self._authed(lambda token: self.client.request(
                "GET", f"/rest/v1/{SETTINGS_TABLE}?select=*", token=token)) or []

            # Olvidar fallos de descarga de imágenes que ya no existen o han cambiado.
            current = {(row["id"], kind): row.get(f"{kind}_sha") for row in rows for kind in ("cover", "map")}
            for key in list(failed):
                if key.startswith("download:"):
                    _, kind, game_id = key.split(":", 2)
                    if failed[key].get("sha") != current.get((game_id, kind)):
                        failed.pop(key)

            files, pending, transient_error, stop = {}, [], None, False
            for row in rows:
                info = {"cover": None, "map": None, "failed": {}}
                kinds = ["cover"] + (["map"] if (row.get("map_type") or "image") == "image" else [])
                for kind in kinds:
                    if stop:
                        # Sin red o con límite de peticiones: solo lo que ya está en caché.
                        cached = self._cached_file(row, kind, images_dir)
                        if cached or not row.get(f"{kind}_sha"):
                            info[kind] = cached
                            continue
                        info["failed"][kind] = "temporary"
                    else:
                        try:
                            info[kind] = self._fetch_file(row, kind, images_dir, failed)
                            continue
                        except DownloadFailed as failure:
                            info["failed"][kind] = failure.reason
                            continue
                        except AuthExpiredError:
                            raise
                        except CloudError as error:
                            transient_error = transient_error or error
                            info["failed"][kind] = "temporary"
                            if error.code == "network" or error.status == 429:
                                stop = True
                    pending.append({"kind": kind, "direction": "download",
                                    "game": row.get("name") or "", "reason": "temporary"})
                files[row["id"]] = info

            if self.user_id != user_id:
                raise AccountChangedError()
            self.save_state(state, user_id)
            self.pending_downloads = pending
            settings = settings_rows[0] if settings_rows else None
            self._remote_marks = (user_id, self.remote_fingerprint(rows, settings_rows))
            self._emit("pulled", user_id, rows, files, settings)
            if transient_error is not None:
                self._pull_failures += 1
                self.pull_pending = True
                delay = self._retry_delay(transient_error, self._pull_failures)
                self._note_throttle(transient_error, delay)
                self._schedule_retry(delay)
            else:
                self._pull_failures = 0
                self.pull_pending = False
            return "applied"

        if not self._enqueue(job):
            return None
        return ticket

    @staticmethod
    def _cloud_file_path(row, kind, images_dir):
        key = row.get(f"{kind}_path") or ""
        sha = row.get(f"{kind}_sha") or ""
        ext = os.path.splitext(key)[1].lower() or ".png"
        return os.path.join(images_dir, f"cloud_{row['id'][:8]}_{kind}_{sha[:16]}{ext}")

    def _cached_file(self, row, kind, images_dir):
        sha = row.get(f"{kind}_sha")
        if not row.get(f"{kind}_path") or not sha:
            return None
        local_path = self._cloud_file_path(row, kind, images_dir)
        return local_path if self.hasher.sha(local_path) == sha else None

    def _fetch_file(self, row, kind, images_dir, failed):
        """Descargar una imagen de la nube a la caché local.

        Devuelve la ruta local (o None si el juego no tiene esa imagen).  Lanza
        ``DownloadFailed`` ante un fallo permanente (que queda anotado en
        ``failed``) y ``CloudError`` ante un error temporal.
        """
        key = row.get(f"{kind}_path")
        sha = row.get(f"{kind}_sha")
        if not key or not sha:
            return None
        cached = self._cached_file(row, kind, images_dir)
        if cached:
            return cached
        local_path = self._cloud_file_path(row, kind, images_dir)
        record_key = f"download:{kind}:{row['id']}"
        record = failed.get(record_key)
        if record and record.get("sha") == sha:
            raise DownloadFailed(record.get("reason") or "rejected")  # no reintentar

        def give_up(reason, detail=""):
            failed[record_key] = {"kind": kind, "direction": "download", "game": row.get("name") or "",
                                  "sha": sha, "reason": reason, "detail": detail}
            raise DownloadFailed(reason)

        try:
            data = self._authed(self.client.download, key)
        except CloudError as error:
            if is_permanent_error(error):
                missing = error.status == 404 or "not found" in error.message.lower()
                give_up("missing" if missing else "rejected", error.message)
            raise
        if hashlib.sha256(data).hexdigest() != sha:
            give_up("corrupt", key)
        temporary = f"{local_path}.part"
        try:
            os.makedirs(images_dir, exist_ok=True)
            with open(temporary, "wb") as handle:
                handle.write(data)
            os.replace(temporary, local_path)
        except (OSError, ValueError) as error:
            try:
                os.remove(temporary)
            except (OSError, ValueError):
                pass
            give_up("local_write", str(error))
        failed.pop(record_key, None)
        return local_path

    # -- Fusión (hilo de Tk) -----------------------------------------------
    def _local_shas(self, game):
        map_type = game.get("map_type") or "image"
        cover_sha = self.hasher.sha(game.get("image_path"))
        map_sha = self.hasher.sha(game.get("map_content")) if map_type == "image" else None
        return cover_sha, map_sha

    def effective_canonical(self, game, entry=None):
        """Canonical del juego local.

        Si la descarga de una imagen está pendiente y el usuario no la ha
        cambiado, cuenta como la versión de la nube: así la imagen local que se
        conserva como respaldo nunca se sube encima de la buena.  Devuelve
        ``(canonical, tipos_sustituidos)``.
        """
        cover_sha, map_sha = self._local_shas(game)
        substituted = set()
        pending = (entry or {}).get("pending_files") or {}
        if "cover" in pending and cover_sha == pending["cover"]:
            cover_sha = entry.get("cover_sha")
            substituted.add("cover")
        if "map" in pending and (game.get("map_type") or "image") == "image" and map_sha == pending["map"]:
            map_sha = entry.get("map_sha")
            substituted.add("map")
        return game_canonical(game, cover_sha, map_sha), substituted

    def local_hash(self, game, entry=None):
        return _stable_hash(self.effective_canonical(game, entry)[0])

    @staticmethod
    def game_from_row(row, files):
        map_type = row.get("map_type") or "image"
        file_info = files.get(row["id"]) or {}
        return {
            "id": row["id"],
            "name": row.get("name") or "",
            "image_path": file_info.get("cover") or "",
            "map_type": map_type,
            "map_content": (file_info.get("map") or "") if map_type == "image" else (row.get("map_url") or ""),
            "favorite": bool(row.get("favorite", False)),
            "tasks": _clean_objectives(row.get("objectives")),
            "description": row.get("description") or "",
            "date_added": row.get("date_added") or None,
            "total_play_time": _int(row.get("total_play_time")),
            "last_opened_at": row.get("last_opened_at") or None,
        }

    def _adopt(self, row, files, fallback=None):
        """Juego local a partir de la nube.  Si una imagen no se pudo descargar se
        conserva la del juego local (si la había) y queda pendiente de descarga.
        Devuelve ``(juego, pendientes)``."""
        game = self.game_from_row(row, files)
        pending = {}
        for kind in (files.get(row["id"]) or {}).get("failed", {}):
            path = ""
            if fallback:
                if kind == "cover":
                    candidate = fallback.get("image_path")
                elif (fallback.get("map_type") or "image") == "image":
                    candidate = fallback.get("map_content")
                else:
                    candidate = ""
                if candidate and os.path.isfile(candidate):
                    path = candidate
            game["image_path" if kind == "cover" else "map_content"] = path
            pending[kind] = self.hasher.sha(path) if path else None
        return game, pending

    def _resolve_pending(self, game, entry, files):
        """Sustituir las imágenes de respaldo por las de la nube cuando ya se han descargado."""
        pending = dict(entry.get("pending_files") or {})
        if not pending:
            return
        info = files.get(game.get("id")) or {}
        cover_sha, map_sha = self._local_shas(game)
        for kind in list(pending):
            local_sha = cover_sha if kind == "cover" else map_sha
            if local_sha != pending[kind]:
                pending.pop(kind)  # el usuario la cambió: su versión manda
                continue
            if kind in info.get("failed", {}):
                continue  # sigue sin poder descargarse
            downloaded = info.get(kind)
            if downloaded and self.hasher.sha(downloaded) == entry.get(f"{kind}_sha"):
                game["image_path" if kind == "cover" else "map_content"] = downloaded
                pending.pop(kind)
        if pending:
            entry["pending_files"] = pending
        else:
            entry.pop("pending_files", None)

    @staticmethod
    def _state_entry(row, pending=None):
        canonical = row_canonical(row)
        entry = {
            "hash": _stable_hash(canonical),
            "cover_path": row.get("cover_path"),
            "map_path": row.get("map_path"),
            "cover_sha": canonical["cover_sha"],
            "map_sha": canonical["map_sha"],
            # Versión común (para fusionar por campos) y fecha de la fila en la nube
            # (para no sobrescribir cambios hechos en la web o en otro equipo).
            "base": canonical,
        }
        if row.get("updated_at"):
            entry["updated_at"] = row["updated_at"]
        if pending:
            entry["pending_files"] = dict(pending)
        return entry

    # Grupos de campos que se fusionan juntos cuando un juego cambia a la vez en
    # este equipo y en la nube.  Un grupo cambiado solo en un lado se conserva.
    MERGE_GROUPS = (
        ("name",), ("description",), ("favorite",), ("objectives",), ("date_added",),
        ("last_opened_at",), ("total_play_time",), ("cover_sha",), ("map_type", "map_url", "map_sha"),
    )

    def _merge_fields(self, game, adopted, pending, local, cloud, base):
        """Fusión por campos de un juego cambiado en ambos lados.

        Parte de la versión de la nube y recupera los grupos de campos que solo
        cambiaron en este equipo.  Si un mismo campo cambió en ambos lados manda
        la nube (como antes), salvo las estadísticas de uso: la última apertura
        más reciente y el mayor tiempo de juego.
        """
        merged = dict(adopted)
        pending = dict(pending)
        for group in self.MERGE_GROUPS:
            local_values = [local.get(field) for field in group]
            cloud_values = [cloud.get(field) for field in group]
            base_values = [base.get(field) for field in group]
            if local_values == cloud_values or local_values == base_values:
                continue  # sin cambio local en este grupo
            if cloud_values != base_values:
                if group == ("last_opened_at",):
                    merged["last_opened_at"] = max(local["last_opened_at"] or "", cloud["last_opened_at"] or "") or None
                elif group == ("total_play_time",):
                    merged["total_play_time"] = max(local["total_play_time"], cloud["total_play_time"])
                continue  # cambió en los dos lados: manda la nube
            field = group[0]
            if field == "objectives":
                merged["tasks"] = copy.deepcopy(game.get("tasks") or [])
            elif field == "cover_sha":
                merged["image_path"] = game.get("image_path") or ""
                pending.pop("cover", None)
            elif field == "map_type":
                merged["map_type"] = game.get("map_type") or "image"
                merged["map_content"] = game.get("map_content") or ""
                pending.pop("map", None)
            else:
                merged[field] = copy.deepcopy(game.get(field))
        return merged, pending

    def merge(self, local_games, rows, files, replace_local=False, user_id=None):
        """Fusión de tres vías. Devuelve la nueva lista de juegos locales.

        ``local_games`` debe ser la biblioteca local de ESTA cuenta.  Un juego
        de la nube que falta en local solo se da por borrado si el usuario lo
        eliminó aquí (marca de borrado); si no, se recupera de la nube.
        """
        user_id = user_id or self.user_id
        state = self.load_state(user_id)
        synced = state["games"]
        failed = state.setdefault("failed", {})
        for key in [key for key in failed if key.startswith("missing:")]:
            failed.pop(key)
        deleted_here = self.tombstones(user_id)
        cloud = {row["id"]: row for row in rows}
        consumed = set()
        result = []
        vanished = {}  # juegos sincronizados que ya no están en la nube
        local_games = [] if replace_local else local_games
        synced_local = sum(1 for game in local_games if game.get("id") in synced)
        cloud_names = {}
        for row in rows:
            cloud_names.setdefault((row.get("name") or "").strip().lower(), row["id"])
        local_ids = {game.get("id") for game in local_games}

        for game in local_games:
            game_id = game.get("id")
            entry = synced.get(game_id) or {}
            local_hash = self.local_hash(game, entry)
            base = entry.get("hash")
            row = cloud.get(game_id)
            if row is None and game_id not in synced:
                # Juego nuevo en este equipo: ¿ya existe uno con el mismo nombre en la nube?
                match = cloud_names.get(game.get("name", "").strip().lower())
                if match and match not in local_ids and match not in consumed and match not in synced:
                    row = cloud[match]
                    adopted, pending = self._adopt(row, files, fallback=game)
                    known = {task["text"] for task in adopted["tasks"]}
                    adopted["tasks"] += [t for t in _clean_objectives(game.get("tasks")) if t["text"] not in known]
                    adopted["favorite"] = adopted["favorite"] or bool(game.get("favorite"))
                    consumed.add(match)
                    synced[match] = self._state_entry(row, pending)
                    result.append(adopted)
                    continue
                result.append(game)  # se subirá en el próximo push
                continue
            if row is None:
                # Se borró en otro equipo.  Solo se conserva si aquí cambió después.
                # "local_hash" es la versión local de un juego subido a medias (una
                # imagen falló): no cuenta como cambio pendiente.
                if local_hash not in (base, entry.get("local_hash")):
                    synced.pop(game_id, None)
                    result.append(game)
                else:
                    vanished[game_id] = game
                    result.append(game)
                continue
            consumed.add(game_id)
            cloud_hash = _stable_hash(row_canonical(row))
            if local_hash == cloud_hash:
                new_entry = self._state_entry(row, entry.get("pending_files"))
                self._resolve_pending(game, new_entry, files)
                synced[game_id] = new_entry
                result.append(game)
            elif base is not None and cloud_hash == base:
                self._resolve_pending(game, entry, files)
                if row.get("updated_at"):
                    entry["updated_at"] = row["updated_at"]  # la nube no cambió de contenido
                result.append(game)  # solo cambió en local: se subirá
            else:
                adopted, pending = self._adopt(row, files, fallback=game)
                common = entry.get("base")
                if common is not None and base is not None and local_hash != base:
                    # Cambió aquí y en la nube: se conservan los cambios de ambos lados.
                    local_canonical = self.effective_canonical(game, entry)[0]
                    adopted, pending = self._merge_fields(game, adopted, pending, local_canonical,
                                                          row_canonical(row), common)
                synced[game_id] = self._state_entry(row, pending)
                result.append(adopted)

        for row in rows:
            game_id = row["id"]
            if game_id in consumed:
                continue
            entry = synced.get(game_id)
            if game_id in deleted_here and not replace_local:
                if entry and entry.get("hash") and _stable_hash(row_canonical(row)) != entry["hash"]:
                    # Se borró aquí, pero después cambió en la web o en otro equipo:
                    # se recupera en lugar de borrar ese cambio (nada se pierde).
                    self.unmark_deleted([game_id], user_id)
                else:
                    if entry is not None and row.get("updated_at"):
                        entry["updated_at"] = row["updated_at"]
                    continue  # el usuario lo borró aquí sin conexión: el push lo eliminará de la nube
            adopted, pending = self._adopt(row, files)
            synced[game_id] = self._state_entry(row, pending)
            result.append(adopted)

        if vanished:
            mass = len(vanished) >= MASS_MISSING_MIN and len(vanished) * 2 >= synced_local
            if mass:
                # La nube ha perdido de golpe muchos juegos: no se quitan de este
                # equipo ni se vuelven a subir solos (su entrada sigue igual).
                for game_id, game in vanished.items():
                    failed[f"missing:{game_id}"] = {"kind": "missing", "game": game.get("name", ""),
                                                    "reason": "cloud_missing"}
            else:
                # Se borraron en otro equipo o en la web.
                result = [game for game in result if game.get("id") not in vanished]
                for game_id in vanished:
                    synced.pop(game_id, None)

        self.save_state(state, user_id)
        return result

    def merge_settings(self, local_settings, cloud_settings):
        """Devuelve los ajustes a aplicar en local (o None si no hay que cambiar nada)."""
        state = self.load_state()
        local_hash = _stable_hash(settings_canonical(local_settings))
        if not cloud_settings:
            return None
        cloud_hash = _stable_hash(settings_canonical(cloud_settings))
        base = state.get("settings_hash")
        if cloud_hash == local_hash:
            state["settings_hash"] = cloud_hash
            self.save_state(state)
            return None
        if base is not None and base == cloud_hash:
            return None  # cambió en local: lo subirá el push
        state["settings_hash"] = cloud_hash
        self.save_state(state)
        return settings_canonical(cloud_settings)

    # -- Push ----------------------------------------------------------------
    def request_push(self, games, settings, quiet=False):
        """Programar la subida de la biblioteca (las peticiones se agrupan).

        Si nada ha cambiado desde la última subida, la tarea no hace ninguna
        petición a Supabase.  ``quiet`` no marca el estado como «sincronizando».
        """
        if not self.logged_in or self._stopped or self.sync_blocked():
            return
        with self._pending_lock:
            first = self._pending_push is None
            self._pending_push = (copy.deepcopy(games), settings_canonical(settings), self.user_id)
        if first:
            if not quiet:
                self._set_status("syncing")
            self._enqueue(self._push_job)

    def _push_job(self):
        with self._pending_lock:
            pending, self._pending_push = self._pending_push, None
        if not pending:
            return
        games, settings, user_id = pending
        if user_id != self.user_id:
            return
        self._job_user = user_id
        state = self.load_state(user_id)
        synced = state["games"]
        failed = state.setdefault("failed", {})
        current_ids = {game["id"] for game in games}
        for key in list(failed):
            kind, _, game_id = key.partition(":")
            if kind in ("cover", "map", "row") and game_id not in current_ids:
                failed.pop(key)  # el juego ya no existe
            elif kind == "deletion":
                failed.pop(key)  # se vuelve a calcular abajo

        prepared = []
        remote_dates = None   # id → updated_at actual en la nube (se pide solo si hace falta)
        conflicts = []
        for game in games:
            game_id = game["id"]
            map_type = game.get("map_type") or "image"
            cover_path = game.get("image_path")
            map_path = game.get("map_content") if map_type == "image" else None
            previous = synced.get(game_id) or {}
            # Las imágenes pendientes de descarga cuentan como la versión de la nube.
            canonical, substituted = self.effective_canonical(game, previous)
            cover_sha, map_sha = canonical["cover_sha"], canonical["map_sha"]
            game_hash = _stable_hash(canonical)
            if game_hash == previous.get("hash"):
                continue  # ya está en la nube
            if game_hash == previous.get("local_hash") and \
                    any(f"{kind}:{game_id}" in failed for kind in ("cover", "map")):
                continue  # se subió todo lo posible; la imagen fallida espera a cambiar
            row_failure = failed.get(f"row:{game_id}")
            if row_failure and row_failure.get("hash") == game_hash:
                continue  # el servidor ya rechazó estos mismos datos
            if previous.get("updated_at"):
                # Ya está en la nube: comprobar que nadie la ha cambiado desde la
                # última sincronización (la web hace lo mismo con updated_at).
                if remote_dates is None:
                    remote_dates = {row["id"]: row.get("updated_at") for row in (self._authed(
                        lambda token: self.client.request(
                            "GET", f"/rest/v1/{GAMES_TABLE}?select=id,updated_at", token=token)) or [])}
                if remote_dates.get(game_id) != previous["updated_at"]:
                    conflicts.append(game_id)
                    continue  # se descarga y fusiona antes de subir: no se pisa el cambio remoto
            failed.pop(f"row:{game_id}", None)

            row = dict(canonical)
            keys, failed_kinds = {}, set()
            for kind, path, sha in (("cover", cover_path, cover_sha), ("map", map_path, map_sha)):
                if kind in substituted:
                    keys[kind] = previous.get(f"{kind}_path")  # no subir la imagen de respaldo
                    continue
                key, ok = self._sync_file(user_id, game, kind, path, sha, previous, failed)
                keys[kind] = key
                if not ok:
                    # Fallo permanente: la nube conserva la versión anterior del fichero.
                    failed_kinds.add(kind)
                    row[f"{kind}_sha"] = previous.get(f"{kind}_sha") if key else None
            uploaded_hash = _stable_hash({field: row[field] for field in canonical})
            row.update({"user_id": user_id, "id": game_id,
                        "cover_path": keys["cover"], "map_path": keys["map"]})
            entry = {
                "hash": uploaded_hash,
                "cover_path": keys["cover"], "map_path": keys["map"],
                "cover_sha": row["cover_sha"], "map_sha": row["map_sha"],
            }
            if uploaded_hash != game_hash:
                entry["local_hash"] = game_hash
            still_pending = {kind: sha for kind, sha in (previous.get("pending_files") or {}).items()
                             if kind in substituted}
            if still_pending:
                entry["pending_files"] = still_pending
            prepared.append({"game": game, "row": row, "entry": entry, "previous": previous,
                             "failed_kinds": failed_kinds, "hash": game_hash,
                             "canonical_fields": tuple(canonical)})

        accepted = self._upsert_games(prepared, failed)
        stale_keys = []
        for item in accepted:
            game_id = item["game"]["id"]
            item["entry"]["base"] = {field: item["row"][field] for field in item["canonical_fields"]}
            if item.get("updated_at"):
                item["entry"]["updated_at"] = item["updated_at"]
            synced[game_id] = item["entry"]
            for kind in ("cover", "map"):
                old_key = item["previous"].get(f"{kind}_path")
                new_key = item["entry"][f"{kind}_path"]
                if old_key and old_key != new_key and kind not in item["failed_kinds"]:
                    stale_keys.append(old_key)

        # Solo se borra de la nube lo que el usuario eliminó en esta cuenta.  Los
        # juegos que simplemente no están en la lista local se conservan.
        deleted_here = self.tombstones(user_id)
        removed = [game_id for game_id in deleted_here
                   if game_id in synced and game_id not in current_ids]
        if removed and any(synced[game_id].get("updated_at") for game_id in removed):
            if remote_dates is None:
                remote_dates = {row["id"]: row.get("updated_at") for row in (self._authed(
                    lambda token: self.client.request(
                        "GET", f"/rest/v1/{GAMES_TABLE}?select=id,updated_at", token=token)) or [])}
            changed = [game_id for game_id in removed if synced[game_id].get("updated_at")
                       and game_id in remote_dates and remote_dates[game_id] != synced[game_id]["updated_at"]]
            conflicts += changed
            removed = [game_id for game_id in removed if game_id not in changed]
        obsolete = [game_id for game_id in deleted_here
                    if game_id not in synced or game_id in current_ids]
        if obsolete:
            self.unmark_deleted(obsolete, user_id)  # nunca llegó a la nube (o ha vuelto)
        if len(removed) > MASS_DELETE_LIMIT and not self._confirm_mass_delete:
            for game_id in removed:
                failed[f"deletion:{game_id}"] = {
                    "kind": "deletion", "game": (deleted_here.get(game_id) or {}).get("name", ""),
                    "reason": "mass_delete", "detail": str(len(removed))}
            removed = []
        self._confirm_mass_delete = False
        if removed:
            for start in range(0, len(removed), 50):
                chunk = removed[start:start + 50]
                id_list = ",".join(chunk)
                self._authed(lambda token: self.client.request(
                    "DELETE", f"/rest/v1/{GAMES_TABLE}?user_id=eq.{user_id}&id=in.({id_list})", token=token,
                    headers={"Prefer": "return=minimal"}))
            for game_id in removed:
                entry = synced.pop(game_id, {})
                stale_keys += [key for key in (entry.get("cover_path"), entry.get("map_path")) if key]
            self.unmark_deleted(removed, user_id)

        settings_hash = _stable_hash(settings)
        settings_failure = failed.get("settings")
        if state.get("settings_hash") != settings_hash and \
                not (settings_failure and settings_failure.get("hash") == settings_hash):
            failed.pop("settings", None)
            row = dict(settings)
            row["user_id"] = user_id
            try:
                self._authed(lambda token: self.client.request(
                    "POST", f"/rest/v1/{SETTINGS_TABLE}?on_conflict=user_id", token=token, body=row,
                    headers={"Prefer": "resolution=merge-duplicates,return=minimal"}))
                state["settings_hash"] = settings_hash
            except CloudError as error:
                if not is_permanent_error(error):
                    raise
                failed["settings"] = {"kind": "settings", "hash": settings_hash,
                                      "reason": self._rejection_reason(error), "detail": error.message,
                                      "code": error.code}

        if self.user_id != user_id:
            raise AccountChangedError()
        self.save_state(state, user_id)
        if stale_keys:
            try:
                self._authed(self.client.remove_objects, stale_keys)
            except CloudError as error:
                print(f"No se pudieron borrar ficheros antiguos de la nube: {error}")
        self.issues = [dict(value) for value in failed.values()] + [dict(p) for p in self.pending_downloads]
        with self._pending_lock:
            more_pending = self._pending_push is not None
        if conflicts:
            # La nube tiene cambios que aún no están aquí: descargar, fusionar y
            # subir después (lo hace la app al recibir «retry» con pull_pending).
            self.pull_pending = True
            self._remote_marks = None
            self._emit("retry")
        if not more_pending:
            self._set_status("partial" if self.issues else "synced")

    def _upsert_games(self, prepared, failed):
        """Subir las filas.  Si el servidor rechaza el lote, se suben una a una para
        que una fila con problemas no bloquee al resto.  Devuelve las aceptadas."""
        if not prepared:
            return []

        def upsert(items):
            # Se pide solo id + updated_at de vuelta: la nueva fecha de cada fila.
            answer = self._authed(lambda token: self.client.request(
                "POST", f"/rest/v1/{GAMES_TABLE}?on_conflict=user_id,id&select=id,updated_at", token=token,
                body=[item["row"] for item in items],
                headers={"Prefer": "resolution=merge-duplicates,return=representation"}))
            dates = {row.get("id"): row.get("updated_at") for row in answer or [] if isinstance(row, dict)}
            for item in items:
                item["updated_at"] = dates.get(item["game"]["id"])

        try:
            upsert(prepared)
            return prepared
        except CloudError as error:
            if not is_permanent_error(error):
                raise
        accepted = []
        for item in prepared:
            try:
                upsert([item])
                accepted.append(item)
            except CloudError as error:
                if not is_permanent_error(error):
                    raise
                game = item["game"]
                failed[f"row:{game['id']}"] = {
                    "kind": "row", "game": game.get("name", ""), "hash": item["hash"],
                    "reason": self._rejection_reason(error), "detail": error.message,
                    "code": error.code,
                }
                # Los ficheros fallidos de este juego se reintentarán con la fila.
                failed.pop(f"cover:{game['id']}", None)
                failed.pop(f"map:{game['id']}", None)
        return accepted

    def _sync_file(self, user_id, game, kind, path, sha, previous, failed):
        """Subir un fichero del juego.

        Devuelve ``(clave, ok)``.  Ante un fallo permanente devuelve la clave que
        la nube ya tenía (o None) y ``ok=False``; el fallo queda anotado en
        ``failed`` y no se reintenta hasta que el fichero cambie.  Los errores
        temporales se propagan para reintentar la subida completa más tarde.
        """
        game_id = game["id"]
        failure_key = f"{kind}:{game_id}"
        previous_key = previous.get(f"{kind}_path")
        fallback = previous_key if previous.get(f"{kind}_sha") else None
        if not sha:
            failed.pop(failure_key, None)
            return None, True
        ext = os.path.splitext(path)[1].lower() or ".png"
        key = f"{user_id}/{game_id}/{kind}-{sha[:24]}{ext}"
        if key == previous_key:
            failed.pop(failure_key, None)
            return key, True
        record = failed.get(failure_key)
        if record and record.get("sha") == sha:
            return fallback, False  # ya falló con este mismo fichero

        def give_up(reason, detail=""):
            failed[failure_key] = {"kind": kind, "game": game.get("name", ""), "sha": sha,
                                   "reason": reason, "detail": detail}
            return fallback, False

        try:
            size = os.path.getsize(path)
            if size > MAX_UPLOAD_BYTES:
                return give_up("too_large", f"{size / (1024 * 1024):.1f} MB")
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError as error:
            return give_up("unreadable", str(error))
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        try:
            self._authed(self.client.upload, key, data, content_type)
        except CloudError as error:
            if not is_permanent_error(error):
                raise
            reason = "too_large" if error.status == 413 or "size" in error.message.lower() else "rejected"
            return give_up(reason, error.message)
        failed.pop(failure_key, None)
        return key, True


# ---------------------------------------------------------------------------
# Enlace de recuperación de contraseña
# ---------------------------------------------------------------------------
# Supabase envía en el correo un enlace a su propio servidor:
#     https://<proyecto>.supabase.co/auth/v1/verify?token=<hash>&type=recovery&redirect_to=<Site URL>
# El parámetro "token" de ese enlace es un *token hash*: la app lo canjea
# directamente con POST /auth/v1/verify {type, token_hash} y recibe la sesión
# de recuperación, sin abrir el navegador ni depender de la Site URL.
# Si el usuario ya abrió el enlace, el navegador acaba en
#     <Site URL>#access_token=...&refresh_token=...&type=recovery
# y también se acepta esa dirección (los tokens se validan contra Supabase).
_LINK_WRAPPER_PARAMS = ("url", "u", "q", "target")   # Outlook SafeLinks, Google, etc.


def _link_params(parsed):
    params = {}
    for part in (parsed.query, parsed.fragment):
        for key, values in urllib.parse.parse_qs(part, keep_blank_values=True).items():
            params.setdefault(key, values[0])
    return params


def _recovery_from_params(params):
    """Resultado para un enlace con error, tokens o token_hash (None si no trae nada de eso)."""
    link_type = params.get("type")
    if params.get("error_code") or params.get("error"):
        return "error", params.get("error_code") or params.get("error")
    if params.get("access_token"):
        if link_type != "recovery":
            raise CloudError("recovery_link_wrong_type")
        if not params.get("refresh_token"):
            raise CloudError("recovery_link_unrecognized")
        session = {"access_token": params["access_token"], "refresh_token": params["refresh_token"],
                   "token_type": params.get("token_type") or "bearer"}
        for key in ("expires_in", "expires_at"):
            if (params.get(key) or "").isdigit():
                session[key] = int(params[key])
        return "session", session
    if params.get("token_hash"):
        if link_type not in (None, "", "recovery"):
            raise CloudError("recovery_link_wrong_type")
        return "token_hash", params["token_hash"]
    return None


def is_app_recovery_link(value):
    """¿Es una dirección avilon://auth/recovery bien formada? (sin mirar su contenido)."""
    if not isinstance(value, str) or not value or len(value) > MAX_APP_LINK_LENGTH:
        return False
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in value):
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return False
    return (parsed.scheme.lower() == APP_LINK_SCHEME and parsed.netloc.lower() == "auth"
            and parsed.path.rstrip("/") == "/recovery")


def parse_recovery_input(value, supabase_url):
    """Interpretar lo que el usuario pega en la pantalla de recuperación.

    Devuelve una tupla (tipo, dato) SIN hacer ninguna petición:
      ("otp", "12345678")          código numérico (plantilla con {{ .Token }})
      ("token_hash", "...")        enlace del correo (o enlace con token_hash)
      ("session", {...})           dirección del navegador tras abrir el enlace
      ("error", "otp_expired")     el navegador mostró un error (enlace caducado/usado)
    También acepta avilon://auth/recovery#... (apertura automática de AVILON).
    Lanza CloudError("recovery_link_*") si no es reconocible o no es seguro.
    """
    text = (value or "").strip().strip("<>\"'").strip()
    digits = re.sub(r"[\s-]", "", text)
    if digits.isdigit() and 6 <= len(digits) <= 10:
        return "otp", digits
    own = urllib.parse.urlsplit(supabase_url or "")
    if text.lower().startswith(APP_LINK_SCHEME + ":"):
        # avilon://auth/recovery#access_token=... (Supabase redirige aquí tras
        # validar el enlace).  Solo esa dirección exacta; nunca se desenvuelve.
        if not is_app_recovery_link(text):
            raise CloudError("recovery_link_unrecognized")
        result = _recovery_from_params(_link_params(urllib.parse.urlsplit(text)))
        if result is None:
            raise CloudError("recovery_link_unrecognized")
        return result
    candidate = text
    for _ in range(3):   # deshacer como mucho dos envoltorios de redirección
        parsed = urllib.parse.urlsplit(candidate)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise CloudError("recovery_link_unrecognized")
        params = _link_params(parsed)
        link_type = params.get("type")
        result = _recovery_from_params(params)
        if result is not None:
            return result
        if parsed.path.rstrip("/").endswith("/auth/v1/verify") and params.get("token"):
            # El token solo se enviará a NUESTRO proyecto de Supabase.
            if (parsed.scheme, parsed.netloc.lower()) != (own.scheme, own.netloc.lower()):
                raise CloudError("recovery_link_foreign")
            if link_type != "recovery":
                raise CloudError("recovery_link_wrong_type")
            return "token_hash", params["token"]
        inner = next((params[key] for key in _LINK_WRAPPER_PARAMS
                      if params.get(key, "").startswith(("http://", "https://"))), None)
        if not inner:
            break
        candidate = inner
    raise CloudError("recovery_link_unrecognized")


def valid_email(value):
    return bool(EMAIL_PATTERN.match(value or ""))
