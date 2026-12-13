"""Pruebas del cierre de sesión y de la recuperación de contraseña.

Todas usan un GoTrue SIMULADO en memoria (``FakeAuthServer``); no hay
conexiones de red.  El simulador reproduce el comportamiento de Supabase que
importa aquí:

* ``/logout`` sin ``scope`` es ``global`` (cierra todos los dispositivos);
  ``scope=local`` cierra solo la sesión del token usado.
* Los refresh tokens rotan y dejan de valer al cerrar la sesión.
* Los tokens de acceso caducan; con uno caducado ``/logout`` responde 401.
* Los códigos de recuperación son de un solo uso.
* ``PUT /user`` rechaza contraseñas débiles (422 weak_password) o iguales a
  la anterior (422 same_password).
"""
import itertools
import json
import secrets
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import avilon_cloud as ac  # noqa: E402

EMAIL = "player@example.com"
OLD_PASSWORD = "old-password-1"


class FakeAuthServer:
    def __init__(self):
        self.users = {EMAIL: {"id": "u-1", "email": EMAIL, "password": OLD_PASSWORD,
                              "user_metadata": {"username": "Player"}}}
        self.unconfirmed = set()      # correos registrados sin confirmar
        self.signup_codes = {}        # código de registro -> email (un solo uso)
        self.mails = []               # (tipo, email) de cada correo "enviado"
        self.link_hashes = {}         # token hash de enlaces -> (email, tipo) (un solo uso)
        self.bodies = []              # (ruta, cuerpo) de cada petición
        self.recover_redirects = []   # redirect_to de cada /recover
        # Authentication → URL Configuration → Redirect URLs del proyecto simulado.
        # Vacío = configuración actual: GoTrue redirige a la Site URL.
        self.allowed_redirects = set()
        self.sessions = {}            # sid -> {"email", "revoked"}
        self.access = {}              # access token -> sid
        self.refresh_tokens = {}      # refresh token -> sid (solo el vigente)
        self.expired_access = set()
        self.codes = {}               # código de recuperación -> email (un solo uso)
        self.calls = []
        self.fail_next = {}           # ruta -> CloudError a lanzar una vez
        self._ids = itertools.count(1)

    # -- utilidades para las pruebas ------------------------------------
    def issue_code(self, email=EMAIL):
        code = f"{next(self._ids):06d}"
        self.codes[code] = email
        return code

    def issue_recovery_link(self, email=EMAIL, link_type="recovery", host="https://example.invalid",
                            redirect_to="https://avilon.es"):
        """Enlace como el de {{ .ConfirmationURL }}: token = token hash, en el servidor de Supabase."""
        token_hash = secrets.token_hex(28)
        self.link_hashes[token_hash] = (email, link_type)
        redirect = urllib.parse.quote(redirect_to, safe="")
        return f"{host}/auth/v1/verify?token={token_hash}&type={link_type}&redirect_to={redirect}"

    def expire_link(self, link):
        self.link_hashes.pop(self._hash_of(link), None)

    @staticmethod
    def _hash_of(link):
        return urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)["token"][0]

    def open_in_browser(self, link):
        """GET /verify del navegador: consume el token y devuelve la URL final (Site URL + fragmento)."""
        found = self.link_hashes.pop(self._hash_of(link), None)
        # Como GoTrue: redirect_to solo se respeta si está en la lista permitida.
        redirect = (urllib.parse.parse_qs(urllib.parse.urlsplit(link).query).get("redirect_to") or [""])[0]
        target = redirect if redirect in self.allowed_redirects else "https://avilon.es/"
        if not found:
            error = urllib.parse.urlencode({"error": "access_denied", "error_code": "otp_expired",
                                            "error_description": "Email link is invalid or has expired",
                                            "sb": ""})
            return f"{target}#{error}"
        email, link_type = found
        tokens = self._new_session(email)
        fragment = urllib.parse.urlencode(sorted({
            "access_token": tokens["access_token"], "expires_at": str(tokens["expires_at"]),
            "expires_in": "3600", "refresh_token": tokens["refresh_token"], "sb": "",
            "token_type": "bearer", "type": link_type}.items()))
        return f"{target}#{fragment}"

    def issue_signup_code(self, email):
        code = f"{next(self._ids):08d}"          # 8 dígitos, como el proyecto real
        self.signup_codes[code] = email
        return code

    def active_sessions(self, email=EMAIL):
        return [sid for sid, s in self.sessions.items() if s["email"] == email and not s["revoked"]]

    def _new_session(self, email):
        sid = f"s{next(self._ids)}"
        self.sessions[sid] = {"email": email, "revoked": False}
        return self._tokens(sid)

    def _tokens(self, sid):
        n = next(self._ids)
        access, refresh = f"at-{sid}-{n}", f"rt-{sid}-{n}"
        for token, owner in list(self.refresh_tokens.items()):
            if owner == sid:
                del self.refresh_tokens[token]     # rotación
        self.access[access] = sid
        self.refresh_tokens[refresh] = sid
        user = self.users[self.sessions[sid]["email"]]
        return {"access_token": access, "refresh_token": refresh, "expires_in": 3600,
                "expires_at": int(time.time()) + 3600,
                "user": {k: v for k, v in user.items() if k != "password"}}

    def _session_for(self, token):
        sid = self.access.get(token)
        if not sid or self.sessions[sid]["revoked"]:
            raise ac.CloudError("bad_jwt", "invalid JWT", 401)
        if token in self.expired_access:
            raise ac.CloudError("bad_jwt", "token is expired", 401)
        return sid

    # -- endpoints --------------------------------------------------------
    def handle(self, method, path, token, body):
        route = path.split("?")[0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        self.calls.append((method, path))
        self.bodies.append((route, dict(body) if isinstance(body, dict) else body))
        if route in self.fail_next:
            raise self.fail_next.pop(route)
        if route == "/auth/v1/token" and query.get("grant_type") == ["password"]:
            user = self.users.get(body["email"])
            if not user or user["password"] != body["password"]:
                raise ac.CloudError("invalid_credentials", "Invalid login credentials", 400)
            if body["email"] in self.unconfirmed:
                raise ac.CloudError("email_not_confirmed", "Email not confirmed", 400)
            return self._new_session(body["email"])
        if route == "/auth/v1/token" and query.get("grant_type") == ["refresh_token"]:
            sid = self.refresh_tokens.get(body.get("refresh_token"))
            if not sid or self.sessions[sid]["revoked"]:
                raise ac.CloudError("refresh_token_not_found", "Invalid Refresh Token", 400)
            return self._tokens(sid)
        if route == "/auth/v1/logout":
            sid = self._session_for(token)
            scope = query.get("scope", ["global"])[0]       # GoTrue: global por defecto
            email = self.sessions[sid]["email"]
            targets = [sid] if scope == "local" else self.active_sessions(email)
            for target in targets:
                self.sessions[target]["revoked"] = True
            return None
        if route == "/auth/v1/verify" and "token_hash" in body:
            # Igual que GoTrue: con token_hash no se admite email, phone ni redirect_to.
            if any(body.get(key) for key in ("email", "phone", "redirect_to", "token")):
                raise ac.CloudError("validation_failed", "Only the token_hash and type should be provided", 400)
            found = self.link_hashes.pop(body["token_hash"], None)
            if not found or found[1] != body["type"]:
                raise ac.CloudError("otp_expired", "Email link is invalid or has expired", 403)
            return self._new_session(found[0])
        if route == "/auth/v1/user" and method == "GET":
            sid = self._session_for(token)
            user = self.users[self.sessions[sid]["email"]]
            return {k: v for k, v in user.items() if k != "password"}
        if route == "/auth/v1/verify" and body["type"] == "signup":
            email = self.signup_codes.pop(body["token"], None)
            if email != body["email"]:
                raise ac.CloudError("otp_expired", "Token has expired or is invalid", 403)
            self.unconfirmed.discard(email)
            return self._new_session(email)
        if route == "/auth/v1/verify":
            email = self.codes.pop(body["token"], None)     # un solo uso
            if body["type"] != "recovery" or email != body["email"]:
                raise ac.CloudError("otp_expired", "Token has expired or is invalid", 403)
            return self._new_session(email)
        if route == "/auth/v1/signup":
            email = body["email"]
            if email in self.users and email not in self.unconfirmed:
                return {"id": "obfuscated", "email": email, "identities": []}
            self.users[email] = {"id": f"u-{next(self._ids)}", "email": email, "password": body["password"],
                                 "user_metadata": dict(body.get("data") or {})}
            self.unconfirmed.add(email)
            self.mails.append(("signup", email))
            return {"id": self.users[email]["id"], "email": email, "identities": [{"provider": "email"}]}
        if route == "/auth/v1/resend":
            self.mails.append((body["type"], body["email"]))
            return {}
        if route == "/auth/v1/user" and method == "PUT":
            sid = self._session_for(token)
            user = self.users[self.sessions[sid]["email"]]
            password = body.get("password", "")
            if len(password) < 8:
                raise ac.CloudError("weak_password", "Password should be at least 8 characters.", 422)
            if password == user["password"]:
                raise ac.CloudError("same_password", "New password should be different from the old password.", 422)
            user["password"] = password
            return {k: v for k, v in user.items() if k != "password"}
        if route == "/auth/v1/recover":
            self.recover_redirects.append((query.get("redirect_to") or [None])[0])
            self.mails.append(("recovery", body["email"]))
            return {}
        if route.startswith("/rest/v1/"):
            self._session_for(token)
            return []
        raise AssertionError(f"ruta no simulada: {method} {path}")


class FakeAuthClient(ac.SupabaseClient):
    """SupabaseClient real (mismas rutas y parámetros) con el transporte simulado."""

    def __init__(self, server):
        super().__init__("https://example.invalid", "sb_publishable_test")
        self.server = server

    def request(self, method, path, token=None, body=None, **_kwargs):
        return self.server.handle(method, path, token, body)


class AuthTestCase(unittest.TestCase):
    def setUp(self):
        self.server = FakeAuthServer()
        self.dirs = []

    def tearDown(self):
        for directory in self.dirs:
            shutil.rmtree(directory, ignore_errors=True)

    def device(self):
        directory = tempfile.mkdtemp(prefix="avilon_auth_test_")
        self.dirs.append(directory)
        cloud = ac.CloudService(directory)
        cloud.client = FakeAuthClient(self.server)
        return cloud

    def reopen(self, cloud):
        """Simula reiniciar la app: un CloudService nuevo leyendo el mismo disco."""
        again = ac.CloudService(cloud.data_dir)
        again.client = FakeAuthClient(self.server)
        return again

    @staticmethod
    def persisted_session(cloud):
        """Sesión guardada en disco (None si no hay ninguna o no existe el archivo)."""
        if not os.path.exists(cloud.prefs_file):
            return None
        with open(cloud.prefs_file, encoding="utf-8") as handle:
            return json.load(handle).get("session")

    def wait(self, thread):
        if thread is not None:
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def can_use(self, cloud):
        """¿Puede este dispositivo seguir trabajando con la nube (incluida la renovación)?"""
        try:
            cloud._access_token(force_refresh=True)
            cloud._authed(lambda token: cloud.client.request("GET", "/rest/v1/games", token=token))
            return True
        except (ac.AuthExpiredError, ac.CloudError):
            return False


# ---------------------------------------------------------------------------
# 1. Cierre de sesión: solo el dispositivo actual
# ---------------------------------------------------------------------------
class LogoutTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.pc_a, self.pc_b = self.device(), self.device()
        self.pc_a.sign_in(EMAIL, OLD_PASSWORD)
        self.pc_b.sign_in(EMAIL, OLD_PASSWORD)
        self.sid_a = self.server.access[self.pc_a.session["access_token"]]
        self.sid_b = self.server.access[self.pc_b.session["access_token"]]

    def assert_only_a_closed(self):
        self.assertFalse(self.pc_a.logged_in)
        self.assertIsNone(self.persisted_session(self.pc_a))
        self.assertFalse(self.reopen(self.pc_a).logged_in, "tras reiniciar sigue sin sesión")
        self.assertTrue(self.server.sessions[self.sid_a]["revoked"], "la sesión de A se revoca en el servidor")
        self.assertFalse(self.server.sessions[self.sid_b]["revoked"], "la sesión de B sigue activa")
        self.assertTrue(self.can_use(self.pc_b), "B sigue pudiendo sincronizar y renovar")

    def test_client_always_sends_scope_local(self):
        self.pc_a.client.sign_out(self.pc_a.session["access_token"])
        self.assertEqual(self.server.calls[-1], ("POST", "/auth/v1/logout?scope=local"))
        self.assertFalse(self.server.sessions[self.sid_b]["revoked"])

    def test_logout_closes_only_this_device(self):
        self.wait(self.pc_a.sign_out())
        self.assert_only_a_closed()

    def test_without_scope_supabase_would_close_every_device(self):
        """Control: demuestra que el simulador reproduce el riesgo corregido."""
        self.server.handle("POST", "/auth/v1/logout", self.pc_a.session["access_token"], None)
        self.assertTrue(self.server.sessions[self.sid_b]["revoked"])

    def test_logout_with_expired_access_token_still_revokes_this_session(self):
        self.server.expired_access.add(self.pc_a.session["access_token"])
        self.pc_a.prefs["session"]["expires_at"] = int(time.time()) - 60
        self.wait(self.pc_a.sign_out())
        self.assert_only_a_closed()
        logout = [c for c in self.server.calls if c[1].startswith("/auth/v1/logout")]
        self.assertEqual(logout, [("POST", "/auth/v1/logout?scope=local")])

    def test_session_expired_with_invalid_refresh_token(self):
        """Caso de _on_cloud_session_expired: el refresh token ya no es válido."""
        self.server.sessions[self.sid_a]["revoked"] = True   # p. ej. revocada desde el panel
        self.server.expired_access.add(self.pc_a.session["access_token"])
        self.pc_a.prefs["session"]["expires_at"] = int(time.time()) - 60
        with self.assertRaises(ac.AuthExpiredError):
            self.pc_a._access_token()
        self.wait(self.pc_a.sign_out())        # no lanza nada
        self.assertFalse(self.pc_a.logged_in)
        self.assertIsNone(self.persisted_session(self.pc_a))
        self.assertTrue(self.can_use(self.pc_b))
        self.assertFalse(any(c[1].startswith("/auth/v1/logout") for c in self.server.calls),
                         "sin token válido no se intenta ningún cierre en el servidor")

    def test_session_expired_after_rejected_token_still_valid_access(self):
        """El servidor rechaza el refresh pero el access token aún vale: se revoca solo A."""
        refresh = self.pc_a.session["refresh_token"]
        del self.server.refresh_tokens[refresh]
        with self.assertRaises(ac.AuthExpiredError):
            self.pc_a._access_token(force_refresh=True)
        self.wait(self.pc_a.sign_out())
        self.assert_only_a_closed()

    def test_logout_offline_clears_local_session(self):
        self.server.fail_next["/auth/v1/logout"] = ac.CloudError("network", "sin red")
        self.wait(self.pc_a.sign_out())
        self.assertFalse(self.pc_a.logged_in)
        self.assertIsNone(self.persisted_session(self.pc_a))
        self.assertFalse(self.server.sessions[self.sid_b]["revoked"])

    def test_logout_when_not_logged_in_is_harmless(self):
        fresh = self.device()
        self.assertIsNone(fresh.sign_out())
        self.assertFalse(fresh.logged_in)

    def test_app_closes_sessions_only_through_cloud_sign_out(self):
        """Todos los puntos de la app que cierran sesión pasan por CloudService.sign_out."""
        with open(os.path.join(ROOT, "Avilon_clean.py"), encoding="utf-8") as handle:
            app = handle.read()
        for method in ("logout_cloud", "_on_cloud_session_expired"):
            body = re.search(rf"    def {method}\(self\):\n(.*?)\n    def ", app, re.S).group(1)
            self.assertIn("self.cloud.sign_out()", body, method)
        for name in ("Avilon_clean.py", "avilon_auth.py", "avilon_cloud.py"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as handle:
                source = handle.read()
            for match in re.finditer(r"/auth/v1/logout[^\"']*", source):
                self.assertIn("scope=", match.group(0), f"{name}: logout sin scope")


# ---------------------------------------------------------------------------
# 2. Recuperación de contraseña
# ---------------------------------------------------------------------------
class ResetPasswordTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.cloud = self.device()
        self.code = self.server.issue_code()

    def assert_no_session(self):
        self.assertFalse(self.cloud.logged_in)
        self.assertIsNone(self.persisted_session(self.cloud))
        self.assertFalse(self.reopen(self.cloud).logged_in,
                         "al reiniciar la app (o pulsar 'sin conexión') no hay sesión")

    def assert_rejected(self, password, code, message_key):
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, self.code, password)
        self.assertEqual(caught.exception.code, code)
        for language in ("es", "en"):
            self.assertEqual(ac.error_text(language, caught.exception), ac.cloud_text(language, message_key))
        self.assert_no_session()
        self.assertEqual(self.server.users[EMAIL]["password"], OLD_PASSWORD)

    def verify_calls(self):
        return sum(1 for c in self.server.calls if c[1] == "/auth/v1/verify")

    def test_success_persists_session_and_changes_password(self):
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-1"))
        self.assertTrue(self.cloud.logged_in)
        self.assertIsNotNone(self.persisted_session(self.cloud))
        self.assertTrue(self.reopen(self.cloud).logged_in)
        self.assertEqual(self.cloud.display_name, "Player")
        self.assertIsNone(self.cloud._recovery)
        self.assertTrue(self.can_use(self.cloud))
        other = self.device()
        with self.assertRaises(ac.CloudError):
            other.sign_in(EMAIL, OLD_PASSWORD)
        other.sign_in(EMAIL, "new-password-1")

    def test_weak_password_then_retry_with_same_code(self):
        self.assert_rejected("short", "weak_password", "err_weak_password")
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-1"))
        self.assertTrue(self.cloud.logged_in)
        self.assertEqual(self.verify_calls(), 1, "el código de un solo uso se valida una sola vez")
        self.assertEqual(self.server.users[EMAIL]["password"], "new-password-1")

    def test_same_password_then_retry(self):
        self.assert_rejected(OLD_PASSWORD, "same_password", "err_same_password")
        self.assert_rejected("tiny", "weak_password", "err_weak_password")
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-2"))
        self.assertEqual(self.verify_calls(), 1)

    def test_invalid_code_stores_nothing(self):
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, "999999", "new-password-1")
        self.assertEqual(ac.error_text("es", caught.exception), ac.cloud_text("es", "err_code_invalid"))
        self.assert_no_session()
        self.assertIsNone(self.cloud._recovery)

    def test_wrong_code_typed_after_failure_keeps_valid_recovery(self):
        self.assert_rejected("short", "weak_password", "err_weak_password")
        with self.assertRaises(ac.CloudError):
            self.cloud.reset_password(EMAIL, "999999", "new-password-1")
        self.assert_no_session()
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-1"))

    def test_network_error_during_update_can_be_retried(self):
        self.server.fail_next["/auth/v1/user"] = ac.CloudError("network", "sin red")
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, self.code, "new-password-1")
        self.assertEqual(ac.error_text("es", caught.exception), ac.cloud_text("es", "err_network"))
        self.assert_no_session()
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-1"))
        self.assertEqual(self.verify_calls(), 1)

    def test_expired_recovery_token_is_renewed_on_retry(self):
        self.assert_rejected("short", "weak_password", "err_weak_password")
        payload = self.cloud._recovery["payload"]
        self.server.expired_access.add(payload["access_token"])
        payload["expires_at"] = int(time.time()) - 60
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-1"))
        self.assertEqual(self.verify_calls(), 1)
        self.assertTrue(self.can_use(self.cloud))

    def test_recovery_session_rejected_asks_for_new_code(self):
        self.assert_rejected("short", "weak_password", "err_weak_password")
        sid = self.server.access[self.cloud._recovery["payload"]["access_token"]]
        self.server.sessions[sid]["revoked"] = True
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, self.code, "new-password-1")
        self.assertEqual(ac.error_text("es", caught.exception), ac.cloud_text("es", "err_code_invalid"))
        self.assert_no_session()
        self.assertIsNone(self.cloud._recovery)
        # Con un código nuevo el flujo vuelve a funcionar.
        self.code = self.server.issue_code()
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-1"))

    def test_requesting_new_code_discards_and_revokes_previous_recovery(self):
        self.assert_rejected("short", "weak_password", "err_weak_password")
        sid = self.server.access[self.cloud._recovery["payload"]["access_token"]]
        self.cloud.recover(EMAIL)
        self.assertIsNone(self.cloud._recovery)
        self._wait_revoked(sid)
        self.code = self.server.issue_code()
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-1"))

    def test_abandoned_recovery_is_revoked_on_login(self):
        """El usuario abandona la recuperación y entra con su contraseña de siempre."""
        self.assert_rejected("short", "weak_password", "err_weak_password")
        sid = self.server.access[self.cloud._recovery["payload"]["access_token"]]
        self.cloud.sign_in(EMAIL, OLD_PASSWORD)
        self.assertIsNone(self.cloud._recovery)
        self._wait_revoked(sid)
        self.assertTrue(self.can_use(self.cloud), "la sesión normal no se ve afectada")

    def test_unconfirmed_update_does_not_persist(self):
        original = self.server.handle

        def empty_update(method, path, token, body):
            result = original(method, path, token, body)
            return None if path == "/auth/v1/user" else result
        self.server.handle = empty_update
        with self.assertRaises(ac.CloudError):
            self.cloud.reset_password(EMAIL, self.code, "new-password-1")
        self.assert_no_session()

    def _wait_revoked(self, sid):
        deadline = time.time() + 5
        while time.time() < deadline and not self.server.sessions[sid]["revoked"]:
            time.sleep(0.01)
        self.assertTrue(self.server.sessions[sid]["revoked"], "la sesión de recuperación se revoca")


# ---------------------------------------------------------------------------
# 3. Reenvío de código durante la recuperación
# ---------------------------------------------------------------------------
class ResendDuringRecoveryTests(ResetPasswordTests.__base__):
    def setUp(self):
        super().setUp()
        self.cloud = self.device()
        self.code = self.server.issue_code()
        # Primer intento con una contraseña rechazada: queda una recuperación válida.
        with self.assertRaises(ac.CloudError):
            self.cloud.reset_password(EMAIL, self.code, "short")
        self.recovery_sid = self.server.access[self.cloud._recovery["payload"]["access_token"]]

    def recover_fails_with(self, error, message_key):
        self.server.fail_next["/auth/v1/recover"] = error
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.recover(EMAIL)
        self.assertEqual(ac.error_text("es", caught.exception), ac.cloud_text("es", message_key))
        self.assertIsNotNone(self.cloud._recovery, "la recuperación válida se conserva")
        self.assertFalse(self.server.sessions[self.recovery_sid]["revoked"])
        self.assertFalse(self.cloud.logged_in)

    def finish_with_same_code(self, verifications=1):
        self.assertTrue(self.cloud.reset_password(EMAIL, self.code, "new-password-1"))
        self.assertTrue(self.cloud.logged_in)
        self.assertEqual(sum(1 for c in self.server.calls if c[1] == "/auth/v1/verify"), verifications,
                         "el código ya validado no se vuelve a enviar a Supabase")

    def test_rate_limited_resend_keeps_recovery(self):
        self.recover_fails_with(ac.CloudError("over_email_send_rate_limit", "email rate limit exceeded", 429),
                                "err_rate_limit")
        self.finish_with_same_code()

    def test_security_wait_resend_keeps_recovery(self):
        error = ac.CloudError("over_email_send_rate_limit",
                              "For security purposes, you can only request this after 52 seconds.", 429)
        self.server.fail_next["/auth/v1/recover"] = error
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.recover(EMAIL)
        self.assertEqual(ac.error_text("es", caught.exception),
                         "Por seguridad, espera 52 segundos antes de pedir otro código.")
        self.assertIsNotNone(self.cloud._recovery)
        self.finish_with_same_code()

    def test_network_error_on_resend_keeps_recovery(self):
        self.recover_fails_with(ac.CloudError("network", "sin red"), "err_network")
        self.finish_with_same_code()

    def test_send_failure_on_resend_keeps_recovery(self):
        self.recover_fails_with(ac.CloudError("unexpected_failure", "Error sending recovery email", 500),
                                "err_email_send_failed")
        self.finish_with_same_code()

    def test_repeated_failed_resends_then_success(self):
        for _ in range(3):
            self.recover_fails_with(ac.CloudError("over_email_send_rate_limit", "email rate limit exceeded", 429),
                                    "err_rate_limit")
        self.cloud.recover(EMAIL)                       # por fin se envía
        self.assertIsNone(self.cloud._recovery, "solo ahora se sustituye")
        deadline = time.time() + 5
        while time.time() < deadline and not self.server.sessions[self.recovery_sid]["revoked"]:
            time.sleep(0.01)
        self.assertTrue(self.server.sessions[self.recovery_sid]["revoked"])
        with self.assertRaises(ac.CloudError):           # el código anterior ya no sirve
            self.cloud.reset_password(EMAIL, self.code, "new-password-1")
        new_code = self.server.issue_code()
        self.assertTrue(self.cloud.reset_password(EMAIL, new_code, "new-password-1"))

    def test_recovery_of_one_address_is_never_used_for_another(self):
        other = "other@example.com"
        self.server.users[other] = {"id": "u-2", "email": other, "password": "other-pass-1", "user_metadata": {}}
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(other, self.code, "new-password-1")
        self.assertEqual(ac.error_text("es", caught.exception), ac.cloud_text("es", "err_code_invalid"))
        self.assertEqual(self.server.users[other]["password"], "other-pass-1")
        self.assertEqual(self.server.users[EMAIL]["password"], OLD_PASSWORD)
        self.assertFalse(self.cloud.logged_in)
        # La otra dirección se verificó aparte (y fue rechazada); la recuperación
        # de la primera sigue sirviendo solo para ella.
        self.finish_with_same_code(verifications=2)


# ---------------------------------------------------------------------------
# 3b. Recuperación mediante el ENLACE del correo de Supabase
# ---------------------------------------------------------------------------
class RecoveryLinkTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.cloud = self.device()
        self.link = self.server.issue_recovery_link(EMAIL)

    def reject(self, value, code, message_key, cloud=None):
        cloud = cloud or self.cloud
        with self.assertRaises(ac.CloudError) as caught:
            cloud.reset_password(EMAIL, value, "new-password-1")
        self.assertEqual(caught.exception.code, code)
        for language in ("es", "en"):
            text = ac.error_text(language, caught.exception)
            self.assertEqual(text, ac.cloud_text(language, message_key))
        self.assertFalse(cloud.logged_in)
        self.assertIsNone(self.persisted_session(cloud))
        self.assertEqual(self.server.users[EMAIL]["password"], OLD_PASSWORD)
        return caught.exception

    def verify_bodies(self):
        return [b for route, b in self.server.bodies if route == "/auth/v1/verify"]

    def test_email_link_changes_password(self):
        self.assertTrue(self.cloud.reset_password(EMAIL, self.link, "new-password-1"))
        self.assertTrue(self.cloud.logged_in)
        self.assertIsNotNone(self.persisted_session(self.cloud))
        self.assertTrue(self.reopen(self.cloud).logged_in)
        self.assertEqual(self.server.users[EMAIL]["password"], "new-password-1")
        token_hash = self.server._hash_of(self.link)
        self.assertEqual(self.verify_bodies(), [{"type": "recovery", "token_hash": token_hash}],
                         "solo type y token_hash (sin email ni redirect_to)")
        self.assertTrue(all(c[1].startswith("/auth/v1/") for c in self.server.calls),
                        "solo se habla con Supabase; nunca con la Site URL")
        self.assertTrue(self.can_use(self.cloud))

    def test_browser_address_after_opening_the_link(self):
        address = self.server.open_in_browser(self.link)
        self.assertTrue(self.cloud.reset_password(EMAIL, address, "new-password-1"))
        self.assertTrue(self.cloud.logged_in)
        self.assertEqual(self.server.users[EMAIL]["password"], "new-password-1")
        self.assertIn(("GET", "/auth/v1/user"), self.server.calls, "los tokens pegados se validan con Supabase")

    def test_reused_link_is_rejected(self):
        self.assertTrue(self.cloud.reset_password(EMAIL, self.link, "new-password-1"))
        other_device = self.device()
        with self.assertRaises(ac.CloudError) as caught:
            other_device.reset_password(EMAIL, self.link, "another-pass-1")
        self.assertEqual(caught.exception.code, "recovery_link_invalid")
        self.assertFalse(other_device.logged_in)
        self.assertIsNone(self.persisted_session(other_device))
        self.assertEqual(self.server.users[EMAIL]["password"], "new-password-1")

    def test_link_already_opened_in_browser_then_pasted(self):
        self.server.open_in_browser(self.link)          # el navegador ya lo consumió
        self.reject(self.link, "recovery_link_invalid", "err_recovery_link_invalid")

    def test_expired_link(self):
        self.server.expire_link(self.link)
        self.reject(self.link, "recovery_link_invalid", "err_recovery_link_invalid")

    def test_browser_error_page_is_rejected_without_network(self):
        self.server.open_in_browser(self.link)
        error_address = self.server.open_in_browser(self.link)   # segunda apertura: error otp_expired
        self.assertIn("error_code=otp_expired", error_address)
        calls = len(self.server.calls)
        self.reject(error_address, "recovery_link_invalid", "err_recovery_link_invalid")
        self.assertEqual(len(self.server.calls), calls, "no se hace ninguna petición")

    def test_foreign_wrong_type_and_garbage_send_nothing(self):
        cases = [
            (self.server.issue_recovery_link(EMAIL, host="https://evil.example"),
             "recovery_link_foreign", "err_recovery_link_foreign"),
            (self.server.issue_recovery_link(EMAIL, link_type="signup"),
             "recovery_link_wrong_type", "err_recovery_link_wrong_type"),
            ("https://avilon.es/#access_token=x&refresh_token=y&type=signup",
             "recovery_link_wrong_type", "err_recovery_link_wrong_type"),
            ("hola, esto no es un enlace", "recovery_link_unrecognized", "err_recovery_link_unrecognized"),
            ("https://avilon.es/", "recovery_link_unrecognized", "err_recovery_link_unrecognized"),
            ("http://example.invalid/auth/v1/verify?token=abc&type=recovery",
             "recovery_link_foreign", "err_recovery_link_foreign"),     # http en lugar de https
        ]
        calls = len(self.server.calls)
        for value, code, key in cases:
            with self.subTest(value=value[:40]):
                self.reject(value, code, key)
        self.assertEqual(len(self.server.calls), calls, "ninguna petición para enlaces no válidos")

    def test_link_of_another_account_is_revoked_and_not_used(self):
        other = "other@example.com"
        self.server.users[other] = {"id": "u-2", "email": other, "password": "other-pass-1", "user_metadata": {}}
        link = self.server.issue_recovery_link(other)
        self.reject(link, "recovery_link_other_email", "err_recovery_link_other_email")
        self.assertEqual(self.server.users[other]["password"], "other-pass-1")
        deadline = time.time() + 5
        while time.time() < deadline and self.server.active_sessions(other):
            time.sleep(0.01)
        self.assertEqual(self.server.active_sessions(other), [], "la sesión de la otra cuenta se revoca")

    def test_rejected_password_keeps_recovery_and_retry_works(self):
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, self.link, OLD_PASSWORD)
        self.assertEqual(caught.exception.code, "same_password")
        self.assertFalse(self.cloud.logged_in)
        self.assertIsNone(self.persisted_session(self.cloud))
        self.assertFalse(self.reopen(self.cloud).logged_in)
        with self.assertRaises(ac.CloudError):
            self.cloud.reset_password(EMAIL, self.link, "short")
        self.assertTrue(self.cloud.reset_password(EMAIL, self.link, "new-password-1"))
        self.assertEqual(len(self.verify_bodies()), 1, "el enlace de un solo uso se canjea una sola vez")

    def test_network_error_on_verify_then_retry(self):
        self.server.fail_next["/auth/v1/verify"] = ac.CloudError("network", "sin red")
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, self.link, "new-password-1")
        self.assertEqual(ac.error_text("es", caught.exception), ac.cloud_text("es", "err_network"))
        self.assertIsNone(self.persisted_session(self.cloud))
        self.assertTrue(self.cloud.reset_password(EMAIL, self.link, "new-password-1"))

    def test_server_error_on_verify_then_retry(self):
        self.server.fail_next["/auth/v1/verify"] = ac.CloudError("unexpected_failure", "Internal error", 503)
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, self.link, "new-password-1")
        self.assertEqual(ac.error_text("es", caught.exception), ac.cloud_text("es", "err_generic"))
        self.assertIsNone(self.persisted_session(self.cloud))
        self.assertTrue(self.cloud.reset_password(EMAIL, self.link, "new-password-1"))

    def test_network_error_on_password_update_keeps_recovery(self):
        self.server.fail_next["/auth/v1/user"] = ac.CloudError("network", "sin red")
        with self.assertRaises(ac.CloudError):
            self.cloud.reset_password(EMAIL, self.link, "new-password-1")
        self.assertFalse(self.cloud.logged_in)
        self.assertIsNone(self.persisted_session(self.cloud))
        self.assertTrue(self.cloud.reset_password(EMAIL, self.link, "new-password-1"))
        self.assertEqual(len(self.verify_bodies()), 1)

    def test_expired_tokens_from_browser_address(self):
        address = self.server.open_in_browser(self.link)
        access = urllib.parse.parse_qs(urllib.parse.urlsplit(address).fragment)["access_token"][0]
        self.server.expired_access.add(access)
        self.reject(address, "recovery_link_invalid", "err_recovery_link_invalid")

    def test_link_wrapped_by_mail_client(self):
        wrapped = ("https://eur01.safelinks.protection.outlook.com/?url="
                   + urllib.parse.quote(self.link, safe="") + "&data=05%7C01")
        self.assertTrue(self.cloud.reset_password(EMAIL, wrapped, "new-password-1"))

    def test_messages_never_contain_tokens(self):
        token_hash = self.server._hash_of(self.link)
        self.server.expire_link(self.link)
        error = self.reject(self.link, "recovery_link_invalid", "err_recovery_link_invalid")
        for language in ("es", "en"):
            self.assertNotIn(token_hash, ac.error_text(language, error))
        self.assertNotIn(token_hash, str(error))

    def test_numeric_code_flow_still_works(self):
        code = self.server.issue_code(EMAIL)
        spaced = f"{code[:3]} {code[3:]}"
        self.assertTrue(self.cloud.reset_password(EMAIL, spaced, "new-password-1"))
        self.assertEqual(self.server.bodies[[r for r, _ in self.server.bodies].index("/auth/v1/verify")][1],
                         {"type": "recovery", "email": EMAIL, "token": code})


# ---------------------------------------------------------------------------
# 3c. Apertura automática: enlace avilon://auth/recovery
# ---------------------------------------------------------------------------
class AppLinkRecoveryTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.cloud = self.device()

    def app_address(self, email=EMAIL):
        """Lo que recibe AVILON tras pulsar el botón del correo (redirección permitida)."""
        self.server.allowed_redirects.add(ac.RECOVERY_REDIRECT_URL)
        link = self.server.issue_recovery_link(email, redirect_to=ac.RECOVERY_REDIRECT_URL)
        address = self.server.open_in_browser(link)
        self.assertTrue(address.startswith("avilon://auth/recovery#"), address)
        return address

    def test_recover_asks_supabase_to_redirect_to_the_app(self):
        self.cloud.recover(EMAIL)
        self.assertEqual(self.server.recover_redirects, [ac.RECOVERY_REDIRECT_URL])
        path = [p for m, p in self.server.calls if p.startswith("/auth/v1/recover")][0]
        self.assertEqual(path, "/auth/v1/recover?redirect_to=avilon%3A%2F%2Fauth%2Frecovery")
        self.assertEqual(self.server.bodies[-1][1], {"email": EMAIL}, "el cuerpo no cambia")
        self.assertEqual(self.cloud.pending_recovery_email(), EMAIL)
        self.assertEqual(self.reopen(self.cloud).pending_recovery_email(), EMAIL, "sobrevive a reiniciar")
        self.assertIsNone(self.persisted_session(self.cloud), "no se guarda ninguna sesión")

    def test_rejected_recover_records_nothing(self):
        self.server.fail_next["/auth/v1/recover"] = ac.CloudError("over_email_send_rate_limit", "rate", 429)
        with self.assertRaises(ac.CloudError):
            self.cloud.recover(EMAIL)
        self.assertEqual(self.cloud.pending_recovery_email(), "")

    def test_pending_request_expires_and_ignores_garbage(self):
        self.cloud.recover(EMAIL)
        self.cloud.prefs["recovery_request"]["at"] = int(time.time()) - ac.RECOVERY_REQUEST_TTL - 5
        self.assertEqual(self.cloud.pending_recovery_email(), "")
        for value in ({"email": "no-es-correo", "at": int(time.time())}, {"email": EMAIL, "at": "ayer"},
                      {"email": EMAIL, "at": int(time.time()) + 999}, "texto", None):
            self.cloud.prefs["recovery_request"] = value
            self.assertEqual(self.cloud.pending_recovery_email(), "", value)

    def test_app_link_changes_password_and_rotates_browser_tokens(self):
        self.cloud.recover(EMAIL)
        address = self.app_address()
        seen_refresh = urllib.parse.parse_qs(urllib.parse.urlsplit(address).fragment)["refresh_token"][0]
        self.assertTrue(self.cloud.reset_password(EMAIL, address, "new-password-1"))
        self.assertEqual(self.server.users[EMAIL]["password"], "new-password-1")
        self.assertTrue(self.reopen(self.cloud).logged_in)
        self.assertNotIn(seen_refresh, self.server.refresh_tokens,
                         "el refresh token que pasó por el navegador ya no sirve")
        self.assertNotEqual(self.cloud.session["refresh_token"], seen_refresh)
        self.assertTrue(self.can_use(self.cloud))
        self.assertEqual(self.cloud.pending_recovery_email(), "", "la petición queda resuelta")

    def test_rotation_failure_does_not_undo_the_change(self):
        address = self.app_address()
        self.server.fail_next["/auth/v1/token"] = ac.CloudError("network", "sin red")
        self.assertTrue(self.cloud.reset_password(EMAIL, address, "new-password-1"))
        self.assertTrue(self.cloud.logged_in)
        self.assertEqual(self.server.users[EMAIL]["password"], "new-password-1")

    def test_rejected_password_keeps_nothing_and_retry_works(self):
        address = self.app_address()
        with self.assertRaises(ac.CloudError):
            self.cloud.reset_password(EMAIL, address, OLD_PASSWORD)
        self.assertIsNone(self.persisted_session(self.cloud))
        self.assertTrue(self.cloud.reset_password(EMAIL, address, "new-password-1"))
        self.assertEqual(len([c for c in self.server.calls if c == ("GET", "/auth/v1/user")]), 1)

    def test_used_or_expired_link_arrives_as_error(self):
        self.server.allowed_redirects.add(ac.RECOVERY_REDIRECT_URL)
        link = self.server.issue_recovery_link(EMAIL, redirect_to=ac.RECOVERY_REDIRECT_URL)
        self.server.open_in_browser(link)
        address = self.server.open_in_browser(link)      # segunda vez: Supabase redirige con el error
        self.assertTrue(address.startswith("avilon://auth/recovery#error="))
        calls = len(self.server.calls)
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, address, "new-password-1")
        self.assertEqual(caught.exception.code, "recovery_link_invalid")
        self.assertEqual(len(self.server.calls), calls, "ninguna petición")
        self.assertIsNone(self.persisted_session(self.cloud))

    def test_link_of_another_account_is_revoked(self):
        other = "other@example.com"
        self.server.users[other] = {"id": "u-2", "email": other, "password": "other-pass-1", "user_metadata": {}}
        address = self.app_address(other)
        with self.assertRaises(ac.CloudError) as caught:
            self.cloud.reset_password(EMAIL, address, "new-password-1")
        self.assertEqual(caught.exception.code, "recovery_link_other_email")
        self.assertEqual(self.server.users[other]["password"], "other-pass-1")
        deadline = time.time() + 5
        while time.time() < deadline and self.server.active_sessions(other):
            time.sleep(0.01)
        self.assertEqual(self.server.active_sessions(other), [])

    def test_without_redirect_configuration_paste_flow_still_works(self):
        self.cloud.recover(EMAIL)
        link = self.server.issue_recovery_link(EMAIL, redirect_to=ac.RECOVERY_REDIRECT_URL)
        address = self.server.open_in_browser(link)       # lista vacía: Site URL
        self.assertTrue(address.startswith("https://avilon.es/#"))
        self.assertTrue(self.cloud.reset_password(EMAIL, address, "new-password-1"))

    def test_app_link_shapes(self):
        ok = "avilon://auth/recovery#access_token=a&refresh_token=r&type=recovery"
        self.assertTrue(ac.is_app_recovery_link(ok))
        self.assertTrue(ac.is_app_recovery_link("AVILON://AUTH/recovery/#x=1"))
        for bad in ("avilon://evil/recovery#access_token=a", "avilon://auth/other#a=1", "avilon:auth/recovery",
                    "https://auth/recovery", "avilon://auth/recovery#a=1 b", "avilon://auth/recovery\n",
                    "avilon://auth/recovery#" + "a" * ac.MAX_APP_LINK_LENGTH, "", None, 42):
            self.assertFalse(ac.is_app_recovery_link(bad), bad)
        url = "https://example.invalid"
        self.assertEqual(ac.parse_recovery_input(ok, url)[0], "session")
        self.assertEqual(ac.parse_recovery_input("avilon://auth/recovery?token_hash=h&type=recovery", url),
                         ("token_hash", "h"))
        cases = {
            "avilon://auth/recovery": "recovery_link_unrecognized",
            "avilon://auth/recovery#access_token=a&refresh_token=r&type=signup": "recovery_link_wrong_type",
            "avilon://evil/recovery#access_token=a&refresh_token=r&type=recovery": "recovery_link_unrecognized",
            "avilon://auth/recovery#url=https%3A%2F%2Fexample.invalid%2Fauth%2Fv1%2Fverify%3Ftoken%3Dh":
                "recovery_link_unrecognized",
        }
        for value, code in cases.items():
            with self.subTest(value=value):
                with self.assertRaises(ac.CloudError) as caught:
                    ac.parse_recovery_input(value, url)
                self.assertEqual(caught.exception.code, code)

    def test_new_texts_exist_in_both_languages(self):
        for key in ("recovery_link_subtitle", "recovery_link_need_email", "recovery_link_logged_in",
                    "reset_subtitle"):
            for language in ("es", "en"):
                self.assertIn(key, ac.TEXTS[language])
        self.assertIn("{email}", ac.TEXTS["es"]["recovery_link_logged_in"])
        self.assertIn("Restablecer contraseña", ac.TEXTS["es"]["reset_subtitle"])


class ParseRecoveryInputTests(unittest.TestCase):
    URL = "https://abc.supabase.co"

    def kind(self, value):
        try:
            return ac.parse_recovery_input(value, self.URL)[0]
        except ac.CloudError as error:
            return error.code

    def test_classification(self):
        cases = {
            "12345678": "otp",
            " 1234-5678 ": "otp",
            "https://abc.supabase.co/auth/v1/verify?token=h&type=recovery&redirect_to=https%3A%2F%2Favilon.es":
                "token_hash",
            "<https://abc.supabase.co/auth/v1/verify?token=h&type=recovery>": "token_hash",
            "https://avilon.es/reset?token_hash=h&type=recovery": "token_hash",
            "https://avilon.es/#access_token=a&refresh_token=r&type=recovery&expires_in=3600": "session",
            "https://avilon.es/?error=access_denied&error_code=otp_expired#error_code=otp_expired": "error",
            "https://other.supabase.co/auth/v1/verify?token=h&type=recovery": "recovery_link_foreign",
            "https://abc.supabase.co/auth/v1/verify?token=h&type=magiclink": "recovery_link_wrong_type",
            "https://avilon.es/reset?token_hash=h&type=signup": "recovery_link_wrong_type",
            "https://avilon.es/#access_token=a&type=recovery": "recovery_link_unrecognized",
            "https://avilon.es/?code=abc": "recovery_link_unrecognized",
            "ftp://abc.supabase.co/auth/v1/verify?token=h&type=recovery": "recovery_link_unrecognized",
            "12345": "recovery_link_unrecognized",
            "": "recovery_link_unrecognized",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.kind(value), expected)

    def test_session_values(self):
        kind, session = ac.parse_recovery_input(
            "https://avilon.es/#access_token=a&expires_at=99&expires_in=3600&refresh_token=r"
            "&sb=&token_type=bearer&type=recovery", self.URL)
        self.assertEqual(session, {"access_token": "a", "refresh_token": "r", "token_type": "bearer",
                                   "expires_in": 3600, "expires_at": 99})


# ---------------------------------------------------------------------------
# 4. Mensajes de error del servicio de correo
# ---------------------------------------------------------------------------
class MailErrorTextTests(unittest.TestCase):
    CASES = [
        (("over_email_send_rate_limit", "email rate limit exceeded", 429), "err_rate_limit"),
        (("over_request_rate_limit", "Request rate limit reached", 429), "err_rate_limit"),
        (("429", "Too many requests: rate limit exceeded", 429), "err_rate_limit"),
        (("email_address_not_authorized",
          'Email address "x@example.com" cannot be used as it is not authorized', 400), "err_email_not_authorized"),
        (("400", 'Email address "x@example.com" cannot be used as it is not authorized', 400),
         "err_email_not_authorized"),
        (("email_address_invalid", 'Email address "x@example.com" is invalid', 400), "err_email_rejected"),
        (("validation_failed", "Unable to validate email address: invalid format", 400), "err_email_rejected"),
        (("unexpected_failure", "Error sending confirmation email", 500), "err_email_send_failed"),
        (("unexpected_failure", "Error sending recovery email", 500), "err_email_send_failed"),
        (("500", "Error sending magic link email", 500), "err_email_send_failed"),
        (("unexpected_failure", "Database error saving new user", 500), "err_generic"),
        (("otp_expired", "Token has expired or is invalid", 403), "err_code_invalid"),
        (("email_not_confirmed", "Email not confirmed", 400), "err_email_not_confirmed"),
        (("weak_password", "Password should be at least 8 characters.", 422), "err_weak_password"),
    ]

    def test_each_error_has_its_own_translated_message(self):
        for args, key in self.CASES:
            for language in ("es", "en"):
                with self.subTest(error=args, language=language):
                    text = ac.error_text(language, ac.CloudError(*args))
                    self.assertEqual(text, ac.cloud_text(language, key))

    def test_security_wait_shows_seconds(self):
        error = ac.CloudError("over_email_send_rate_limit",
                              "For security purposes, you can only request this after 7 seconds.", 429)
        self.assertEqual(ac.error_text("es", error), "Por seguridad, espera 7 segundos antes de pedir otro código.")
        self.assertEqual(ac.error_text("en", error),
                         "For security reasons, wait 7 seconds before requesting another code.")

    def test_server_text_is_never_shown(self):
        for args, _key in self.CASES + [(("unknown_code", "Some internal GoTrue failure xyz", 500), None)]:
            text = ac.error_text("es", ac.CloudError(*args))
            self.assertNotIn(args[1], text)
            self.assertNotIn("xyz", text)

    def test_every_new_text_exists_in_both_languages(self):
        for key in ("err_email_rejected", "err_email_send_failed", "err_rate_limit_wait",
                    "err_email_not_confirmed_code", "change_email", "change_email_reset_hint",
                    "code_or_link", "resend_email", "reset_link_hint", "err_code_or_link",
                    "err_recovery_link_invalid", "err_recovery_link_unrecognized", "err_recovery_link_foreign",
                    "err_recovery_link_wrong_type", "err_recovery_link_other_email"):
            for language in ("es", "en"):
                self.assertTrue(ac.TEXTS[language].get(key), (language, key))


if __name__ == "__main__":
    unittest.main()
