"""Pruebas de la ventana de acceso REAL (AuthWindow) con un GoTrue SIMULADO.

No hay red ni correos reales: ``FakeAuthServer`` (tests/test_cloud_auth.py)
registra los "correos" en ``server.mails``.  Necesitan una pantalla (Tk); si
no la hay, se omiten.
"""
import gc
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkinter as tk  # noqa: E402

import avilon_cloud as ac  # noqa: E402
from avilon_auth import AuthWindow  # noqa: E402
from test_cloud_auth import EMAIL, OLD_PASSWORD, FakeAuthClient, FakeAuthServer  # noqa: E402

TYPO = "plyer@example.com"        # correo mal escrito
GOOD = "newplayer@example.com"    # correo correcto


class AuthWindowTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
        except tk.TclError as error:
            raise unittest.SkipTest(f"sin pantalla para Tk: {error}")
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.cancel_timers()
        gc.collect()
        cls.root.destroy()
        gc.collect()

    @classmethod
    def cancel_timers(cls):
        """Cancelar los temporizadores de Tk pendientes (animaciones, sondeo)."""
        for timer in cls.root.tk.splitlist(cls.root.tk.call("after", "info")):
            try:
                cls.root.after_cancel(timer)
            except tk.TclError:
                pass

    def setUp(self):
        self.server = FakeAuthServer()
        self.data = tempfile.mkdtemp(prefix="avilon_window_test_")
        self.cloud = ac.CloudService(self.data)
        self.cloud.client = FakeAuthClient(self.server)
        self.outcome = []
        self.w = AuthWindow(self.root, self.cloud, language="es",
                            on_success=lambda: self.outcome.append("success"),
                            on_offline=lambda: self.outcome.append("offline"),
                            on_close=lambda: self.outcome.append("close"))
        self.pump()

    def tearDown(self):
        if not self.w.closed:
            try:
                self.w.window.destroy()
            except tk.TclError:
                pass
        self.cancel_timers()
        self.pump()
        # Las imágenes de Tk (PhotoImage) de la ventana cerrada forman ciclos de
        # referencias.  Se recogen AQUÍ, en el hilo principal: si lo hiciera el
        # recolector desde un hilo de sincronización de otra prueba, Tk esperaría
        # al hilo principal y ambas pruebas quedarían bloqueadas.
        self.w = None
        gc.collect()
        shutil.rmtree(self.data, ignore_errors=True)

    # -- utilidades ----------------------------------------------------------
    def pump(self, seconds=0.05):
        end = time.time() + seconds
        while time.time() < end:
            self.root.update()
            time.sleep(0.005)

    def run_action(self, action):
        """Ejecutar una acción de la ventana y esperar a que termine la petición."""
        action()
        deadline = time.time() + 5
        self.pump(0.02)
        while time.time() < deadline and not self.outcome and not self.w.closed and self.w.busy:
            self.pump(0.02)
        self.pump(0.05)

    def fill(self, **values):
        for name, value in values.items():
            getattr(self.w, name).var.set(value)

    def message(self):
        return self.w.message.cget("text").strip()

    def calls(self, route):
        return [c for c in self.server.calls if c[1].split("?")[0] == route]

    def visible(self, widget):
        self.pump()
        return bool(widget.winfo_ismapped())


# ---------------------------------------------------------------------------
# Cuenta sin confirmar
# ---------------------------------------------------------------------------
class UnconfirmedAccountTests(AuthWindowTestCase):
    def setUp(self):
        super().setUp()
        self.server.users[GOOD] = {"id": "u-9", "email": GOOD, "password": "pass-word-1", "user_metadata": {}}
        self.server.unconfirmed.add(GOOD)

    def test_login_explains_code_may_have_expired_and_sends_nothing(self):
        self.fill(email=GOOD, password="pass-word-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.w.mode, "verify")
        self.assertEqual(self.message(), ac.cloud_text("es", "err_email_not_confirmed_code"))
        self.assertIn("caducado", self.message())
        self.assertIn("Reenviar código", self.message())
        self.assertIn(GOOD, self.w.subtitle_label.cget("text"))
        self.assertEqual(self.server.mails, [], "no se envía ningún correo sin que el usuario lo pida")
        self.assertEqual(self.calls("/auth/v1/resend"), [])
        self.assertTrue(self.visible(self.w.resend_link))
        self.assertFalse(self.cloud.logged_in)

    def test_user_requests_new_code_and_confirms(self):
        self.fill(email=GOOD, password="pass-word-1")
        self.run_action(self.w._submit)
        self.run_action(self.w._resend_code)
        self.assertEqual(self.server.mails, [("signup", GOOD)])
        self.assertEqual(self.message(), ac.cloud_text("es", "code_resent"))
        self.fill(code=self.server.issue_signup_code(GOOD))
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])
        self.assertTrue(self.cloud.logged_in)


# ---------------------------------------------------------------------------
# Corregir el correo desde las pantallas de código
# ---------------------------------------------------------------------------
class ChangeEmailTests(AuthWindowTestCase):
    def register(self, email):
        self.w._switch_mode("register", animate=False)
        self.fill(username="NuevoJugador", email=email, password="pass-word-1", confirm="pass-word-1")
        self.run_action(self.w._submit)

    def test_register_with_typo_then_fix_email(self):
        self.register(TYPO)
        self.assertEqual(self.w.mode, "verify")
        self.assertIn(TYPO, self.w.subtitle_label.cget("text"))
        self.assertTrue(self.visible(self.w.change_email_link))
        self.fill(code="12345678")

        self.w._change_email()
        self.pump()
        self.assertEqual(self.w.mode, "register", "vuelve a la pantalla de registro")
        self.assertEqual(self.w.username.get(), "NuevoJugador", "conserva el nombre")
        self.assertEqual(self.w.email.get(), TYPO, "conserva el correo para corregirlo")
        self.assertEqual(self.w.code.get(), "", "el código de la dirección anterior se borra")
        self.assertEqual(self.server.mails, [("signup", TYPO)], "no se envía nada al volver")

        self.register(GOOD)
        self.assertEqual(self.w.mode, "verify")
        self.assertIn(GOOD, self.w.subtitle_label.cget("text"))
        # El código enviado a la dirección errónea no sirve para la correcta.
        self.fill(code=self.server.issue_signup_code(TYPO))
        self.run_action(self.w._submit)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_code_invalid"))
        self.assertFalse(self.cloud.logged_in)
        self.fill(code=self.server.issue_signup_code(GOOD))
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])
        self.assertIn(TYPO, self.server.unconfirmed, "la cuenta del correo erróneo no se confirma")

    def test_code_screen_is_bound_to_the_address_the_code_was_sent_to(self):
        self.register(GOOD)
        self.w.email.var.set(TYPO)   # aunque el campo (oculto) cambie, se usa la dirección del código
        self.run_action(self.w._resend_code)
        self.assertEqual(self.server.mails[-1], ("signup", GOOD))
        self.fill(code=self.server.issue_signup_code(GOOD))
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])

    def test_reset_change_email_returns_to_login(self):
        self.fill(email=TYPO)
        self.run_action(self.w._forgot_password)
        self.assertEqual(self.w.mode, "reset")
        self.assertIn(TYPO, self.w.subtitle_label.cget("text"))
        self.fill(code="11111111")
        self.w._change_email()
        self.pump()
        self.assertEqual(self.w.mode, "login")
        self.assertEqual(self.w.email.get(), TYPO)
        self.assertEqual(self.message(), ac.cloud_text("es", "change_email_reset_hint"))
        self.assertEqual(self.w.code.get(), "")

        self.fill(email=EMAIL)
        self.run_action(self.w._forgot_password)
        self.assertEqual(self.w.mode, "reset")
        self.assertIn(EMAIL, self.w.subtitle_label.cget("text"))
        self.assertEqual(self.server.mails, [("recovery", TYPO), ("recovery", EMAIL)])
        code = self.server.issue_code(EMAIL)
        self.fill(code=code, password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(self.server.users[EMAIL]["password"], "nueva-clave-1")

    def test_back_link_still_returns_to_login(self):
        self.register(GOOD)
        self.w._switch_mode("login")
        self.pump()
        self.assertEqual(self.w.mode, "login")
        self.assertEqual(self.w.email.get(), GOOD)


# ---------------------------------------------------------------------------
# Reenvío fallido durante la recuperación y errores de correo en la ventana
# ---------------------------------------------------------------------------
class RecoveryResendWindowTests(AuthWindowTestCase):
    def start_reset(self):
        self.fill(email=EMAIL)
        self.run_action(self.w._forgot_password)
        self.code = self.server.issue_code(EMAIL)
        self.fill(code=self.code, password=OLD_PASSWORD, confirm=OLD_PASSWORD)
        self.run_action(self.w._submit)   # misma contraseña: rechazada, recuperación validada
        self.assertEqual(self.message(), ac.cloud_text("es", "err_same_password"))

    def test_rate_limited_resend_does_not_break_recovery(self):
        self.start_reset()
        self.server.fail_next["/auth/v1/recover"] = ac.CloudError(
            "over_email_send_rate_limit", "For security purposes, you can only request this after 45 seconds.", 429)
        self.run_action(self.w._resend_code)
        self.assertEqual(self.message(), "Por seguridad, espera 45 segundos antes de pedir otro código.")
        self.assertEqual(self.w.mode, "reset")
        self.assertEqual(self.w._clean_code(), self.code, "el código escrito se conserva")
        self.fill(password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(len(self.calls("/auth/v1/verify")), 1)

    def test_network_error_on_resend_does_not_break_recovery(self):
        self.start_reset()
        self.server.fail_next["/auth/v1/recover"] = ac.CloudError("network", "sin red")
        self.run_action(self.w._resend_code)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_network"))
        self.fill(password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])

    def test_signup_mail_failure_shows_clear_message_and_keeps_form(self):
        self.server.fail_next["/auth/v1/signup"] = ac.CloudError(
            "unexpected_failure", "Error sending confirmation email", 500)
        self.w._switch_mode("register", animate=False)
        self.fill(username="NuevoJugador", email=GOOD, password="pass-word-1", confirm="pass-word-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_email_send_failed"))
        self.assertNotIn("Error sending", self.message())
        self.assertEqual(self.w.mode, "register")
        self.assertEqual((self.w.username.get(), self.w.email.get()), ("NuevoJugador", GOOD))
        self.assertFalse(self.cloud.logged_in)

    def test_unauthorized_address_message(self):
        self.server.fail_next["/auth/v1/recover"] = ac.CloudError(
            "email_address_not_authorized", f'Email address "{GOOD}" cannot be used as it is not authorized', 400)
        self.fill(email=GOOD)
        self.run_action(self.w._forgot_password)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_email_not_authorized"))
        self.assertEqual(self.w.mode, "login", "no se pasa a la pantalla del código")


# ---------------------------------------------------------------------------
# Recuperación con el ENLACE del correo de Supabase
# ---------------------------------------------------------------------------
class RecoveryLinkWindowTests(AuthWindowTestCase):
    def open_reset(self):
        self.fill(email=EMAIL)
        self.run_action(self.w._forgot_password)
        self.assertEqual(self.w.mode, "reset")

    def test_reset_screen_explains_the_link(self):
        self.open_reset()
        self.assertEqual(self.w.code.label.cget("text"), ac.cloud_text("es", "code_or_link"))
        self.assertEqual(self.w.resend_link.cget("text"), ac.cloud_text("es", "resend_email"))
        self.assertTrue(self.visible(self.w.reset_hint))
        self.assertIn("Restablecer contraseña", self.w.subtitle_label.cget("text"))
        self.assertIn(EMAIL, self.w.subtitle_label.cget("text"))
        self.w._switch_mode("verify")
        self.pump()
        self.assertEqual(self.w.code.label.cget("text"), ac.cloud_text("es", "code"))
        self.assertEqual(self.w.resend_link.cget("text"), ac.cloud_text("es", "resend_code"))
        self.assertFalse(self.visible(self.w.reset_hint))

    def test_paste_email_link_and_new_password(self):
        self.open_reset()
        self.fill(code=self.server.issue_recovery_link(EMAIL), password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])
        self.assertTrue(self.cloud.logged_in)
        self.assertEqual(self.server.users[EMAIL]["password"], "nueva-clave-1")

    def test_paste_browser_address(self):
        self.open_reset()
        address = self.server.open_in_browser(self.server.issue_recovery_link(EMAIL))
        self.fill(code=address, password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])

    def test_unrecognized_text_is_rejected_locally(self):
        self.open_reset()
        calls = len(self.server.calls)
        self.fill(code="esto no es un enlace", password="nueva-clave-1", confirm="nueva-clave-1")
        self.w._submit()
        self.pump()
        self.assertEqual(self.message(), ac.cloud_text("es", "err_recovery_link_unrecognized"))
        self.assertEqual(len(self.server.calls), calls, "no se envía nada")
        self.fill(code="")
        self.w._submit()
        self.pump()
        self.assertEqual(self.message(), ac.cloud_text("es", "err_code_or_link"))

    def test_expired_link_message_and_no_session(self):
        self.open_reset()
        link = self.server.issue_recovery_link(EMAIL)
        self.server.expire_link(link)
        self.fill(code=link, password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_recovery_link_invalid"))
        self.assertEqual(self.w.mode, "reset")
        self.assertFalse(self.cloud.logged_in)
        self.assertEqual(self.outcome, [])

    def test_rejected_password_then_retry_with_same_link(self):
        self.open_reset()
        link = self.server.issue_recovery_link(EMAIL)
        self.fill(code=link, password=OLD_PASSWORD, confirm=OLD_PASSWORD)
        self.run_action(self.w._submit)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_same_password"))
        self.assertFalse(self.cloud.logged_in)
        self.assertEqual(self.w.code.get(), link, "el enlace sigue escrito para reintentar")
        self.fill(password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(len([c for c in self.server.calls if c[1] == "/auth/v1/verify"]), 1)


# ---------------------------------------------------------------------------
# Apertura automática: enlace avilon://auth/recovery recibido del navegador
# ---------------------------------------------------------------------------
class AppLinkWindowTests(AuthWindowTestCase):
    def app_address(self, email=EMAIL):
        self.server.allowed_redirects.add(ac.RECOVERY_REDIRECT_URL)
        link = self.server.issue_recovery_link(email, redirect_to=ac.RECOVERY_REDIRECT_URL)
        return self.server.open_in_browser(link)

    def request_recovery(self):
        self.fill(email=EMAIL)
        self.run_action(self.w._forgot_password)
        self.assertEqual(self.cloud.pending_recovery_email(), EMAIL)

    def test_link_after_request_asks_only_for_the_new_password(self):
        self.request_recovery()
        self.w.open_recovery_link(self.app_address())
        self.pump()
        self.assertEqual(self.w.mode, "reset")
        self.assertFalse(self.visible(self.w.code.frame), "no hay que pegar nada")
        self.assertFalse(self.visible(self.w.email.frame))
        self.assertTrue(self.visible(self.w.password.frame))
        self.assertTrue(self.visible(self.w.confirm.frame))
        self.assertIn(EMAIL, self.w.subtitle_label.cget("text"))
        self.assertIn("Enlace de recuperación recibido", self.w.subtitle_label.cget("text"))
        self.assertEqual(self.w.window.focus_get(), self.w.password.entry)
        self.fill(password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(self.server.users[EMAIL]["password"], "nueva-clave-1")
        self.assertTrue(self.cloud.logged_in)

    def test_link_while_the_old_paste_screen_is_open(self):
        self.request_recovery()
        self.fill(code="algo a medio pegar")
        self.w.open_recovery_link(self.app_address())
        self.pump()
        self.assertEqual(self.w.code.get(), "", "lo pegado a medias no se usa")
        self.fill(password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])

    def test_link_without_request_from_this_computer_asks_for_the_email(self):
        self.w.open_recovery_link(self.app_address())
        self.pump()
        self.assertTrue(self.visible(self.w.email.frame))
        self.assertFalse(self.visible(self.w.code.frame))
        self.assertIn("Escribe el correo", self.w.subtitle_label.cget("text"))
        self.fill(email="", password="nueva-clave-1", confirm="nueva-clave-1")
        self.w._submit()
        self.pump()
        self.assertEqual(self.message(), ac.cloud_text("es", "err_email"))
        self.assertEqual(self.calls("/auth/v1/user"), [], "sin correo no se envía nada")
        self.fill(email=EMAIL)
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])

    def test_link_of_another_account_falls_back_and_changes_nothing(self):
        other = "other@example.com"
        self.server.users[other] = {"id": "u-2", "email": other, "password": "other-pass-1", "user_metadata": {}}
        self.w.open_recovery_link(self.app_address(other))
        self.pump()
        self.fill(email=EMAIL, password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_recovery_link_other_email"))
        self.assertEqual(self.outcome, [])
        self.assertFalse(self.cloud.logged_in)
        self.assertEqual(self.server.users[other]["password"], "other-pass-1")
        self.assertEqual(self.server.users[EMAIL]["password"], OLD_PASSWORD)
        self.assertTrue(self.visible(self.w.code.frame), "vuelve la pantalla de pegar o reenviar")
        self.assertIn(EMAIL, self.w.subtitle_label.cget("text"))

    def test_used_link_shows_message_and_paste_screen(self):
        self.request_recovery()
        self.server.allowed_redirects.add(ac.RECOVERY_REDIRECT_URL)
        link = self.server.issue_recovery_link(EMAIL, redirect_to=ac.RECOVERY_REDIRECT_URL)
        self.server.open_in_browser(link)
        error_address = self.server.open_in_browser(link)
        calls = len(self.server.calls)
        self.w.open_recovery_link(error_address)
        self.fill(password="nueva-clave-1", confirm="nueva-clave-1")
        self.w._submit()
        self.pump()
        self.assertEqual(self.message(), ac.cloud_text("es", "err_recovery_link_invalid"))
        self.assertEqual(len(self.server.calls), calls, "error detectado sin red")
        self.assertTrue(self.visible(self.w.code.frame))
        self.assertTrue(self.visible(self.w.reset_hint))
        self.assertTrue(self.visible(self.w.resend_link))

    def test_expired_tokens_fall_back_with_message(self):
        self.request_recovery()
        address = self.app_address()
        access = address.split("access_token=")[1].split("&")[0]
        self.server.expired_access.add(access)
        self.w.open_recovery_link(address)
        self.fill(password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_recovery_link_invalid"))
        self.assertTrue(self.visible(self.w.code.frame))
        self.assertFalse(self.cloud.logged_in)

    def test_rejected_password_stays_on_link_screen_and_retry_works(self):
        self.request_recovery()
        self.w.open_recovery_link(self.app_address())
        self.fill(password=OLD_PASSWORD, confirm=OLD_PASSWORD)
        self.run_action(self.w._submit)
        self.assertEqual(self.message(), ac.cloud_text("es", "err_same_password"))
        self.assertFalse(self.visible(self.w.code.frame), "el enlace sigue sirviendo")
        self.assertFalse(self.cloud.logged_in)
        self.fill(password="nueva-clave-1", confirm="nueva-clave-1")
        self.run_action(self.w._submit)
        self.assertEqual(self.outcome, ["success"])
        gets = [c for c in self.calls("/auth/v1/user") if c[0] == "GET"]
        self.assertEqual(len(gets), 1, "el enlace se valida una sola vez; el reintento reutiliza la sesión")

    def test_resend_from_link_screen_returns_to_normal_recovery(self):
        self.request_recovery()
        self.w.open_recovery_link(self.app_address())
        self.run_action(self.w._resend_code)
        self.assertEqual(self.message(), ac.cloud_text("es", "code_resent"))
        self.assertTrue(self.visible(self.w.code.frame))
        self.assertEqual(self.server.mails, [("recovery", EMAIL), ("recovery", EMAIL)])

    def test_link_arriving_during_a_request_waits(self):
        self.w.busy = True
        self.w.open_recovery_link(self.app_address())
        self.pump()
        self.assertEqual(self.w.mode, "login")
        self.w.busy = False
        self.pump(0.5)
        self.assertEqual(self.w.mode, "reset")
        self.assertTrue(self.w._recovery_link)

    def test_leaving_the_link_screen_restores_normal_flows(self):
        self.request_recovery()
        self.w.open_recovery_link(self.app_address())
        self.w._switch_mode("login")
        self.pump()
        self.assertEqual(self.w._recovery_link, "")
        self.fill(email=EMAIL)
        self.run_action(self.w._forgot_password)
        self.assertTrue(self.visible(self.w.code.frame), "recuperación normal: se puede pegar")
        self.assertTrue(self.visible(self.w.reset_hint))


if __name__ == "__main__":
    unittest.main()
