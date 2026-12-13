"""Pruebas de la ventana de acceso renovada: tecla Enter, envíos duplicados,
botones, cambio de pestañas, «Continuar sin cuenta» y distribución adaptable.

Usan la ventana REAL (AuthWindow) con un GoTrue SIMULADO: no hay red, ni
correos, ni cuentas reales.  Necesitan una pantalla (Tk); si no la hay, se omiten.
"""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkinter as tk  # noqa: E402

import avilon_cloud as ac  # noqa: E402
from test_auth_window import AuthWindowTestCase  # noqa: E402
from test_cloud_auth import EMAIL, OLD_PASSWORD, FakeAuthClient  # noqa: E402

NEW_EMAIL = "nuevo@example.com"
NEW_PASSWORD = "pass-word-1"


class GatedClient(FakeAuthClient):
    """Cliente simulado que puede dejar las peticiones «en vuelo» hasta abrir la puerta."""

    def __init__(self, server):
        super().__init__(server)
        self.gate = threading.Event()
        self.gate.set()

    def request(self, method, path, token=None, body=None, **kwargs):
        self.gate.wait(5)
        return super().request(method, path, token, body, **kwargs)


class AuthUITestCase(AuthWindowTestCase):
    def setUp(self):
        super().setUp()
        self.client = GatedClient(self.server)
        self.cloud.client = self.client

    # -- utilidades ----------------------------------------------------------
    def press(self, widget, key="Return"):
        """Pulsar una tecla con el foco en ``widget`` (como haría el usuario)."""
        widget.focus_force()
        self.pump(0.03)
        widget.event_generate(f"<{key}>")
        self.root.update()

    def wait_idle(self, seconds=5):
        deadline = time.time() + seconds
        self.pump(0.03)
        while time.time() < deadline and not self.w.closed and self.w.busy:
            self.pump(0.02)
        self.pump(0.05)

    def after_debounce(self):
        self.pump(self.w.RETURN_DEBOUNCE + 0.05)

    def click_button(self):
        canvas = self.w.button.canvas
        canvas.event_generate("<ButtonPress-1>", x=20, y=20)
        canvas.event_generate("<ButtonRelease-1>", x=20, y=20)
        self.root.update()

    def logins(self):
        return [c for c in self.server.calls if c[1].startswith("/auth/v1/token?grant_type=password")]

    def signups(self):
        return self.calls("/auth/v1/signup")

    def register_mode(self):
        self.w._switch_mode("register", animate=False)
        self.pump()


# ---------------------------------------------------------------------------
# Inicio de sesión con Enter
# ---------------------------------------------------------------------------
class LoginEnterTests(AuthUITestCase):
    def test_enter_in_password_signs_in_like_the_button(self):
        self.fill(email=EMAIL, password=OLD_PASSWORD)
        self.press(self.w.password.entry)
        self.wait_idle()
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(len(self.logins()), 1)

    def test_enter_in_email_signs_in(self):
        self.fill(email=EMAIL, password=OLD_PASSWORD)
        self.press(self.w.email.entry)
        self.wait_idle()
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(len(self.logins()), 1)

    def test_keypad_enter_signs_in(self):
        self.fill(email=EMAIL, password=OLD_PASSWORD)
        self.press(self.w.password.entry, "KP_Enter")
        self.wait_idle()
        self.assertEqual(self.outcome, ["success"])

    def test_button_click_signs_in(self):
        self.fill(email=EMAIL, password=OLD_PASSWORD)
        self.click_button()
        self.wait_idle()
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(len(self.logins()), 1)

    def test_releasing_the_mouse_outside_the_button_does_nothing(self):
        self.fill(email=EMAIL, password=OLD_PASSWORD)
        canvas = self.w.button.canvas
        canvas.event_generate("<ButtonPress-1>", x=20, y=20)
        canvas.event_generate("<ButtonRelease-1>", x=20, y=self.w.button.height + 30)
        self.pump()
        self.assertEqual(self.logins(), [])
        self.assertFalse(self.w.busy)

    def test_held_or_repeated_enter_sends_only_once(self):
        self.client.gate.clear()            # la petición queda en vuelo
        self.fill(email=EMAIL, password=OLD_PASSWORD)
        for _ in range(6):                  # tecla mantenida (repetición automática)
            self.press(self.w.password.entry)
        self.assertTrue(self.w.busy)
        self.after_debounce()
        self.press(self.w.password.entry)   # nueva pulsación con la petición en curso
        self.click_button()                 # y un clic en el botón
        self.client.gate.set()
        self.wait_idle()
        self.assertEqual(len(self.logins()), 1, "un solo envío")
        self.assertEqual(self.outcome, ["success"])

    def test_wrong_password_then_enter_again_retries(self):
        self.fill(email=EMAIL, password="incorrecta-1")
        self.press(self.w.password.entry)
        self.wait_idle()
        self.assertEqual(self.message(), ac.error_text("es", ac.CloudError("invalid_credentials", "", 400)))
        self.after_debounce()
        self.fill(password=OLD_PASSWORD)
        self.press(self.w.password.entry)
        self.wait_idle()
        self.assertEqual(len(self.logins()), 2)
        self.assertEqual(self.outcome, ["success"])


# ---------------------------------------------------------------------------
# Validaciones: Enter muestra lo mismo que el botón
# ---------------------------------------------------------------------------
class ValidationParityTests(AuthUITestCase):
    CASES = [
        ("login", {"email": "", "password": ""}, "err_email", "email"),
        ("login", {"email": "no-es-un-correo", "password": "x"}, "err_email", "email"),
        ("login", {"email": EMAIL, "password": ""}, "err_invalid_credentials", "password"),
        ("register", {"username": "", "email": NEW_EMAIL, "password": NEW_PASSWORD,
                      "confirm": NEW_PASSWORD}, "err_username", "username"),
        ("register", {"username": "ab", "email": NEW_EMAIL, "password": NEW_PASSWORD,
                      "confirm": NEW_PASSWORD}, "err_username", "username"),
        ("register", {"username": "Jugador", "email": "malo@", "password": NEW_PASSWORD,
                      "confirm": NEW_PASSWORD}, "err_email", "email"),
        ("register", {"username": "Jugador", "email": NEW_EMAIL, "password": "corta",
                      "confirm": "corta"}, "err_password_short", "password"),
        ("register", {"username": "Jugador", "email": NEW_EMAIL, "password": NEW_PASSWORD,
                      "confirm": "otra-cosa-1"}, "err_password_match", "confirm"),
    ]

    def outcome_of(self, mode, values, trigger):
        self.w._switch_mode(mode, animate=False)
        for name in ("username", "email", "password", "confirm"):
            getattr(self.w, name).clear()
        self.fill(**values)
        self.w._hide_message()
        if trigger == "enter":
            self.after_debounce()
            self.press(self.w.password.entry if mode == "login" else self.w.confirm.entry)
        else:
            self.click_button()
        self.pump()
        errors = [name for name in ("username", "email", "password", "confirm")
                  if getattr(self.w, name).has_error]
        return self.message(), errors, self.visible(self.w.message)

    def test_enter_and_button_show_the_same_messages(self):
        for mode, values, key, field in self.CASES:
            with self.subTest(mode=mode, values=values):
                by_button = self.outcome_of(mode, values, "button")
                by_enter = self.outcome_of(mode, values, "enter")
                self.assertEqual(by_button, by_enter)
                self.assertEqual(by_enter[0], ac.cloud_text("es", key))
                self.assertEqual(by_enter[1], [field], "se marca el campo con el problema")
                self.assertTrue(by_enter[2], "el aviso se ve")
        self.assertEqual(self.signups(), [], "con errores no se envía nada")
        self.assertEqual(self.logins(), [])

    def test_typing_clears_the_error_state(self):
        self.press(self.w.password.entry)
        self.assertTrue(self.w.email.has_error)
        self.fill(email="a")
        self.assertFalse(self.w.email.has_error)


# ---------------------------------------------------------------------------
# Registro con Enter
# ---------------------------------------------------------------------------
class RegisterEnterTests(AuthUITestCase):
    def fill_register(self, email):
        self.fill(username="NuevoJugador", email=email, password=NEW_PASSWORD, confirm=NEW_PASSWORD)

    def test_enter_in_any_field_creates_the_account(self):
        for index, name in enumerate(("username", "email", "password", "confirm")):
            with self.subTest(field=name):
                email = f"nuevo{index}@example.com"
                self.register_mode()
                self.fill_register(email)
                self.after_debounce()
                self.press(getattr(self.w, name).entry)
                self.wait_idle()
                self.assertEqual(self.w.mode, "verify")
                self.assertEqual(self.message(), ac.cloud_text("es", "confirm_email_sent"))
                self.assertEqual(self.server.mails[-1], ("signup", email))
        self.assertEqual(len(self.signups()), 4, "una cuenta por formulario")

    def test_button_creates_the_account(self):
        self.register_mode()
        self.fill_register(NEW_EMAIL)
        self.click_button()
        self.wait_idle()
        self.assertEqual(self.w.mode, "verify")
        self.assertEqual(len(self.signups()), 1)

    def test_repeated_enter_and_clicks_do_not_duplicate_the_account(self):
        self.register_mode()
        self.fill_register(NEW_EMAIL)
        self.client.gate.clear()
        for _ in range(5):
            self.press(self.w.confirm.entry)
        self.after_debounce()
        self.press(self.w.confirm.entry)
        self.click_button()
        self.client.gate.set()
        self.wait_idle()
        self.assertEqual(len(self.signups()), 1)
        self.assertEqual(self.server.mails, [("signup", NEW_EMAIL)])
        self.assertEqual(self.w.mode, "verify")

    def test_held_enter_does_not_spill_into_the_code_screen(self):
        """Si se mantiene Enter, al pasar a la pantalla del código no se envía nada más."""
        self.register_mode()
        self.fill_register(NEW_EMAIL)
        self.press(self.w.confirm.entry)
        self.wait_idle()
        self.assertEqual(self.w.mode, "verify")
        self.press(self.w.code.entry)       # repetición de la misma pulsación
        self.assertEqual(self.message(), ac.cloud_text("es", "confirm_email_sent"))
        self.assertEqual(self.calls("/auth/v1/verify"), [])

    def test_tab_navigation_then_enter(self):
        self.pump(0.2)
        self.register_mode()
        self.fill_register(NEW_EMAIL)
        self.w.username.entry.focus_force()
        self.pump()
        order = []
        for _ in range(3):
            self.root.focus_get().event_generate("<Tab>")
            self.pump()
            order.append(self.root.focus_get())
        self.assertEqual(order, [self.w.email.entry, self.w.password.entry, self.w.confirm.entry],
                         "Tab recorre los campos en orden")
        self.root.focus_get().event_generate("<Return>")
        self.wait_idle()
        self.assertEqual(self.w.mode, "verify")
        self.assertEqual(len(self.signups()), 1)

    def test_login_tab_order(self):
        self.pump(0.2)                      # pasa el foco inicial de la ventana
        self.w.email.entry.focus_force()
        self.pump()
        self.root.focus_get().event_generate("<Tab>")
        self.pump()
        self.assertIs(self.root.focus_get(), self.w.password.entry)


# ---------------------------------------------------------------------------
# Pestañas, recuperación y «Continuar sin cuenta»
# ---------------------------------------------------------------------------
class NavigationTests(AuthUITestCase):
    def click_tab(self, register):
        tabs = self.w.tabs
        x = tabs.winfo_reqwidth() * (3 if register else 1) // 4
        tabs.event_generate("<Button-1>", x=x, y=20)
        self.pump()

    def test_switching_tabs_keeps_typed_data_and_enter_follows_the_mode(self):
        self.fill(email=EMAIL)
        self.click_tab(register=True)
        self.assertEqual(self.w.mode, "register")
        self.assertTrue(self.visible(self.w.username.frame))
        self.assertTrue(self.visible(self.w.confirm.frame))
        self.assertFalse(self.visible(self.w.forgot))
        self.assertEqual(self.w.email.get(), EMAIL)
        self.click_tab(register=False)
        self.assertEqual(self.w.mode, "login")
        self.assertFalse(self.visible(self.w.username.frame))
        self.assertTrue(self.visible(self.w.forgot))
        self.fill(password=OLD_PASSWORD)
        self.press(self.w.password.entry)
        self.wait_idle()
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(self.signups(), [], "Enter en login nunca registra")

    def test_forgot_password_link_then_enter_on_the_reset_screen(self):
        self.fill(email=EMAIL)
        self.w.forgot.event_generate("<Button-1>")
        self.wait_idle()
        self.assertEqual(self.w.mode, "reset")
        self.assertEqual(self.server.mails, [("recovery", EMAIL)])
        self.after_debounce()
        self.press(self.w.code.entry)       # sin enlace: el mismo aviso que el botón
        self.assertEqual(self.message(), ac.cloud_text("es", "err_code_or_link"))
        code = self.server.issue_code(EMAIL)
        self.fill(code=code, password="nueva-clave-1", confirm="nueva-clave-1")
        self.after_debounce()
        self.press(self.w.confirm.entry)
        self.wait_idle()
        self.assertEqual(self.outcome, ["success"])
        self.assertEqual(self.server.users[EMAIL]["password"], "nueva-clave-1")

    def footer_point(self):
        stage = self.w.stage
        items = stage.find_withtag("offline_text")
        self.assertTrue(items, "«Continuar sin cuenta» está dibujado")
        x1, y1, x2, y2 = stage.bbox(items[0])
        return (x1 + x2) // 2 - int(stage.canvasx(0)), (y1 + y2) // 2 - int(stage.canvasy(0))

    def test_continue_without_account(self):
        self.pump(0.2)
        x, y = self.footer_point()
        stage = self.w.stage
        stage.event_generate("<Motion>", x=x, y=y)
        self.pump()
        self.assertTrue(self.w._offline_hover, "se resalta al pasar el ratón")
        stage.event_generate("<ButtonRelease-1>", x=x, y=y)
        self.pump()
        self.assertEqual(self.outcome, ["offline"])
        self.assertTrue(self.cloud.offline_mode)
        self.assertTrue(self.w.closed)
        self.assertEqual(self.server.calls, [], "no se contacta con Supabase")

    def test_offline_option_only_on_login_and_register(self):
        self.pump(0.2)
        self.assertTrue(self.w.stage.find_withtag("offline"))
        self.w._code_email = EMAIL
        self.w._switch_mode("verify", animate=False)
        self.pump()
        self.assertFalse(self.w.stage.find_withtag("offline"))
        self.w._switch_mode("register", animate=False)
        self.pump()
        self.assertTrue(self.w.stage.find_withtag("offline"))


# ---------------------------------------------------------------------------
# Distribución: sin panel lateral, AVILON centrado, adaptable al tamaño
# ---------------------------------------------------------------------------
class LayoutTests(AuthUITestCase):
    def layout_at(self, width, height, mode="login"):
        self.w._stage_size = lambda: (width, height)
        self.w._switch_mode(mode, animate=False)
        self.w._relayout()
        self.pump()
        stage = self.w.stage
        header = stage.bbox("header")
        card_x, card_y = stage.coords(self.w._form_item)
        card_w = self.w.FORM_WIDTH
        card_h = self.w.container.winfo_reqheight()
        footer = stage.bbox("footer")
        return header, (card_x, card_y, card_x + card_w, card_y + card_h), footer

    def test_no_side_panel(self):
        self.assertEqual(self.w.window.winfo_children(), [self.w.stage],
                         "un único lienzo: ni panel lateral ni huecos")
        self.assertFalse(hasattr(self.w, "hero"))

    def test_header_reads_avilon_and_is_centered_above_the_form(self):
        for width, height in ((560, 860), (1200, 1000), (900, 700)):
            for mode in ("login", "register"):
                with self.subTest(size=(width, height), mode=mode):
                    header, card, footer = self.layout_at(width, height, mode)
                    letters = [self.w.stage.itemcget(i, "text") for i in self.w.stage.find_withtag("header")
                               if self.w.stage.type(i) == "text"]
                    self.assertEqual("".join(letters[:6]), "AVILON")
                    self.assertLessEqual(abs((header[0] + header[2]) / 2 - width / 2), 3, "AVILON centrado")
                    self.assertLessEqual(abs((card[0] + card[2]) / 2 - width / 2), 2, "formulario centrado")
                    self.assertLess(header[3], card[1], "AVILON encima del formulario")
                    self.assertLess(card[3], footer[1], "el pie debajo de la tarjeta")
                    self.assertGreaterEqual(header[1], 0)

    def test_fits_without_scrolling_in_normal_sizes(self):
        for size in ((560, 860), (1200, 1000), (500, 760)):
            for mode in ("login", "register"):
                with self.subTest(size=size, mode=mode):
                    _header, _card, footer = self.layout_at(*size, mode)
                    self.assertFalse(self.w._scrollable)
                    self.assertLessEqual(footer[3], size[1])

    def test_short_window_uses_compact_layout(self):
        self.layout_at(560, 860, "register")
        self.assertFalse(self.w._dense)
        self.assertTrue(self.w.title_label.winfo_ismapped())
        self.layout_at(520, 680, "register")
        self.assertTrue(self.w._dense, "ventana baja: versión densa")
        self.assertFalse(self.w.title_label.winfo_ismapped(), "sin el título repetido")
        self.assertFalse(self.w._scrollable, "el registro cabe entero")
        self.layout_at(560, 900, "register")
        self.assertFalse(self.w._dense, "vuelve a la normal al agrandar")

    def test_tiny_window_scrolls_instead_of_cutting(self):
        self.layout_at(500, 480, "register")
        self.assertTrue(self.w._scrollable)
        top, bottom = self.w.stage.cget("scrollregion").split()[1::2]
        self.assertGreater(float(bottom), 480)

    def test_header_does_not_change_when_switching_tabs(self):
        for height in (860, 720):
            with self.subTest(height=height):
                login_header = self.layout_at(560, height, "login")[0]
                register_header = self.layout_at(560, height, "register")[0]
                self.assertEqual(login_header[3] - login_header[1], register_header[3] - register_header[1])

    def test_resizing_releases_old_images(self):
        def images():
            return set(self.root.tk.splitlist(self.root.tk.call("image", "names")))
        self.layout_at(560, 860)
        before = len(images())
        for size in ((600, 900), (700, 760), (520, 700), (1100, 950), (560, 860)):
            self.layout_at(*size, "register")
            self.layout_at(*size, "login")
        self.assertEqual(len(images()), before, "los fondos sustituidos se borran de Tk")

    def test_field_states(self):
        self.pump(0.2)                      # pasa el foco inicial de la ventana
        field = self.w.email
        field.entry.focus_force()
        self.pump()
        self.assertEqual(field._current_state(), "focus")
        self.w.password.entry.focus_force()
        self.pump()
        self.assertEqual(field._current_state(), "normal")
        field.var.set("a@b.c")
        self.assertEqual(field._current_state(), "filled")
        field.set_error()
        self.assertEqual(field._current_state(), "error")
        self.assertEqual(field.label.cget("fg"), "#ff6b81")


if __name__ == "__main__":
    unittest.main()
