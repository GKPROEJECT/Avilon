"""Sección «Mi perfil» de la ventana principal de AVILON.

Usa la aplicación real (AvalonGameManager con Tk) contra un Supabase simulado:
sin red, sin cuentas reales y sin tocar Supabase.  Los datos se guardan en una
carpeta temporal (XDG_DATA_HOME).

Ejecutar desde la raíz del proyecto:
    python -m unittest tests.test_profile -v
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
import types
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS_DIR))
sys.path.insert(0, TESTS_DIR)

import avilon_cloud as ac  # noqa: E402
import avilon_profile as ap  # noqa: E402
from test_periodic_sync import A, B, Client, Server, login, new_game  # noqa: E402

try:
    import Avilon_clean  # noqa: E402
except Exception as error:  # pragma: no cover - entorno sin dependencias de la app
    Avilon_clean = None
    IMPORT_ERROR = error

ACCOUNTS = {
    A: {"id": A, "email": "ana@example.invalid", "user_metadata": {"username": "Ana López"},
        "created_at": "2026-11-03T18:42:10.123456Z", "email_confirmed_at": "2026-11-03T18:45:00Z"},
    B: {"id": B, "email": "bruno@example.invalid", "user_metadata": {"username": "Bruno"},
        "created_at": "2025-02-01T09:00:00Z", "email_confirmed_at": None},
}


class ProfileClient(Client):
    """Supabase simulado con /auth/v1/user (datos reales de la cuenta del token)."""

    def __init__(self, server):
        super().__init__(server)
        self.user_gate = None       # threading.Event: retiene la próxima consulta de usuario
        self.user_entered = threading.Event()
        self.user_error = None
        self.user_calls = []

    def get_user(self, token):
        uid = self.uid_of(token)
        self.user_calls.append(uid)
        if self.user_gate is not None:
            gate, self.user_gate = self.user_gate, None
            self.user_entered.set()
            gate.wait(10)
        if self.user_error is not None:
            raise self.user_error
        return json.loads(json.dumps(ACCOUNTS[uid]))


def session_login(cloud, uid, with_profile_fields=False):
    """Sesión como la deja el inicio de sesión (por defecto, sin fecha ni verificación)."""
    login(cloud, uid)
    user = cloud.prefs["session"]["user"]
    user["email"] = ACCOUNTS[uid]["email"]
    user["user_metadata"] = dict(ACCOUNTS[uid]["user_metadata"])
    if with_profile_fields:
        for field in ("created_at", "email_confirmed_at"):
            user[field] = ACCOUNTS[uid][field]


def widget_texts(widget):
    """Todos los textos visibles bajo un widget (etiquetas y textos de lienzos)."""
    texts = []
    try:
        if isinstance(widget, (tk.Label, tk.Button)):
            texts.append(str(widget.cget("text")))
        if isinstance(widget, tk.Canvas):
            for item in widget.find_all():
                if widget.type(item) == "text":
                    texts.append(widget.itemcget(item, "text"))
        for child in widget.winfo_children():
            texts.extend(widget_texts(child))
    except tk.TclError:
        pass
    return texts


@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class ProfileAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_profile_")
        env = mock.patch.dict(os.environ, {"XDG_DATA_HOME": self.tmp})
        env.start()
        self.addCleanup(env.stop)
        patcher = mock.patch.object(Avilon_clean, "messagebox")
        self.messagebox = patcher.start()
        self.addCleanup(patcher.stop)
        self.messagebox.askyesno.return_value = False
        self.data_dir = Avilon_clean.prepare_app_data_dir()
        self.assertTrue(self.data_dir.startswith(self.tmp))
        with open(os.path.join(self.data_dir, "avilon_config.json"), "w", encoding="utf-8") as handle:
            json.dump({"language": "es", "theme": "slate", "startup": False, "tutorial_completed": True}, handle)
        self.server = Server()
        self.cloud = ac.CloudService(self.data_dir)
        self.client = ProfileClient(self.server)
        self.cloud.client = self.client
        self.cloud.prefs["libraries_version"] = ac.LIBRARIES_VERSION
        self.root = None
        self.app = None
        self.logouts = []

    def tearDown(self):
        if self.client.user_gate is not None:
            self.client.user_gate.set()
        if self.app is not None and not getattr(self.app, "_closing", False):
            try:
                self.app.stop_periodic_sync()
            except Exception:  # noqa: BLE001
                pass
        self.cloud.wait_idle(5)
        self.cloud.shutdown(timeout=1)
        if self.root is not None:
            try:
                for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                    self.root.after_cancel(timer)
                self.root.destroy()
            except tk.TclError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- utilidades -----------------------------------------------------------
    def open_app(self, uid=None, games=(), on_logout=True, with_profile_fields=False):
        if uid:
            session_login(self.cloud, uid, with_profile_fields)
        self.cloud._save_prefs()
        if games:
            path, _ = ac.library_paths(self.data_dir, uid)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump([new_game(name) for name in games], handle)
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"sin pantalla para Tk: {error}")
        self.root.geometry("1200x800")
        def cancel_timers(event, root=self.root):
            # Como run_account_session: los temporizadores no sobreviven a la ventana.
            if event.widget is root:
                for timer in root.tk.splitlist(root.tk.call("after", "info")):
                    root.after_cancel(timer)
        self.root.bind("<Destroy>", cancel_timers, add="+")
        self.app = Avilon_clean.AvalonGameManager(
            self.root, cloud=self.cloud, on_logout=(lambda: self.logouts.append(True)) if on_logout else None)
        self.pump(0.8)
        return self.app

    def pump(self, seconds=0.3):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.cloud.wait_idle(0.02)
            try:
                self.root.update()
            except tk.TclError:
                return
            time.sleep(0.01)

    def click(self, widget):
        widget.event_generate("<Button-1>", x=24, y=24)
        self.pump(0.3)

    def view(self):
        return self.app.profile_view

    def all_texts(self):
        return widget_texts(self.root)

    def library_sha(self, uid=None):
        path, _ = ac.library_paths(self.data_dir, uid)
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()

    # -- 1. barra lateral ---------------------------------------------------------
    def test_profile_button_sits_just_above_library_with_tooltip(self):
        app = self.open_app(A)
        children = app.filter_frame.pack_slaves()
        self.assertEqual(children[0], app.profile_button)
        self.assertLess(children.index(app.profile_button), children.index(app.all_button))
        between = children[children.index(app.profile_button) + 1:children.index(app.all_button)]
        self.assertEqual(between, [app.sidebar_separator], "solo un separador entre perfil y biblioteca")
        self.assertEqual(int(app.profile_button.cget("width")), int(app.all_button.cget("width")))
        tip = next(t for t in app._sidebar_tooltips if t.widget is app.profile_button)
        self.assertEqual(tip.text, "Mi perfil")
        tip.show()
        self.assertTrue(tip.window.winfo_exists())
        self.assertIn("Mi perfil", widget_texts(tip.window))
        tip.hide()
        self.assertIsNone(tip.window)
        # Los demás iconos también tienen su nombre.
        self.assertEqual(sorted(t.text for t in app._sidebar_tooltips if t.widget is not app.profile_button),
                         sorted([app.get_text("all_games"), app.get_text("favorites"), app.get_text("recent")]))

    def test_sidebar_avatar_shows_initials_of_active_account(self):
        app = self.open_app(A)
        self.assertIn("AL", widget_texts(app.profile_button))
        self.assertEqual(ap.initials("Ana López"), "AL")

    def test_click_opens_profile_and_library_comes_back_unchanged(self):
        app = self.open_app(A, games=("Hades", "Celeste"))
        before = self.library_sha(A)
        games_before = json.dumps(app.games, sort_keys=True)
        self.click(app.profile_button)
        self.assertEqual(app.active_view, "profile")
        view = self.view()
        self.assertTrue(view.frame.winfo_ismapped())
        self.assertFalse(app.canvas.winfo_ismapped(), "la biblioteca se oculta mientras se ve el perfil")
        # Activo: el perfil; la biblioteca deja de aparecer seleccionada.
        self.assertIn(app.colors["accent"], [app.profile_button.itemcget(i, "fill")
                                             for i in app.profile_button.find_all()
                                             if app.profile_button.type(i) == "rectangle"])
        # Pulsar otra vez no crea otro perfil.
        self.click(app.profile_button)
        self.assertIs(self.view(), view)
        profiles = [w for w in app.workspace_frame.winfo_children() if w is view.frame]
        self.assertEqual(len(profiles), 1)
        self.assertEqual(len(app.workspace_frame.winfo_children()), 3)   # cabecera, juegos y perfil
        # Volver a la biblioteca.
        self.click(app.all_button)
        self.assertEqual(app.active_view, "library")
        self.assertIsNone(self.view())
        self.assertTrue(app.canvas.winfo_ismapped())
        self.assertTrue(app.header_frame.winfo_ismapped())
        self.assertEqual(json.dumps(app.games, sort_keys=True), games_before)
        self.assertEqual(self.library_sha(A), before, "abrir y cerrar el perfil no toca la biblioteca")
        self.assertEqual(len(app.scrollable_frame.winfo_children()), 2)
        # Cambiar a favoritos desde el perfil también vuelve a la biblioteca con ese filtro.
        self.click(app.profile_button)
        self.click(app.favorites_button)
        self.assertEqual((app.active_view, app.favorites_filter), ("library", "favorites"))

    # -- 2. datos de la cuenta activa -----------------------------------------------
    def test_shows_real_account_data_from_supabase(self):
        app = self.open_app(A)
        app.show_profile_view()
        self.pump(0.5)
        values = self.view().values
        self.assertEqual(values["display_name"], "Ana López")
        self.assertEqual(values["username"], "Ana López")
        self.assertEqual(values["email"], "ana@example.invalid")
        self.assertEqual(values["verification"], "✓ Verificado")
        self.assertEqual(values["created"], "3 de noviembre de 2026")
        self.assertEqual(values["session"], "Cuenta AVILON conectada")
        self.assertEqual(values["badge"], "Cuenta AVILON")
        self.assertEqual(self.client.user_calls, [A])
        # Se guarda con la sesión: no se vuelve a pedir al reabrir.
        self.assertEqual(self.cloud.prefs["session"]["user"]["created_at"], ACCOUNTS[A]["created_at"])
        app.show_library_view()
        app.show_profile_view()
        self.pump(0.3)
        self.assertEqual(self.client.user_calls, [A])
        self.assertEqual(self.view().values["created"], "3 de noviembre de 2026")

    def test_unverified_email_is_reported(self):
        self.open_app(B)
        self.app.show_profile_view()
        self.pump(0.5)
        self.assertEqual(self.view().values["verification"], "Pendiente de verificar")
        self.assertEqual(self.view().values["created"], "1 de febrero de 2025")

    def test_missing_data_is_never_invented(self):
        self.client.user_error = ac.CloudError("network", "sin conexión")
        self.cloud.prefs["session"] = None
        login(self.cloud, A)   # sesión sin nombre de usuario, sin fecha y sin verificación
        self.cloud.prefs["session"]["user"]["email"] = "ana@example.invalid"
        app = self.open_app()
        app.show_profile_view()
        self.pump(0.5)
        values = self.view().values
        self.assertEqual(values["username"], "No disponible")
        self.assertEqual(values["verification"], "No disponible")
        self.assertEqual(values["created"], "No disponible")
        self.assertTrue(self.cloud.logged_in, "un fallo al consultar el perfil no cierra la sesión")

    def test_profile_reflects_library_changes(self):
        app = self.open_app(A, games=("Hades",))
        app.show_profile_view()
        self.pump(0.3)
        self.assertEqual(self.view().values["games"], "1")
        app.games.append(new_game("Celeste"))
        app.games[-1]["favorite"] = True
        app.save_games()
        app.refresh_games_display()
        self.pump(0.3)
        self.assertEqual((self.view().values["games"], self.view().values["favorites"]), ("2", "1"))

    # -- 3. modo sin cuenta -------------------------------------------------------------
    def test_guest_mode_shows_local_mode_without_account_data(self):
        self.cloud.prefs["offline_mode"] = True
        guest_games = ("Hades", "Celeste")
        app = self.open_app(None, games=guest_games)
        before = self.library_sha(None)
        login_calls = []
        app.show_login_window = lambda: login_calls.append(True)
        self.click(app.profile_button)
        view = self.view()
        self.assertEqual(view.values["display_name"], "Modo sin cuenta")
        self.assertEqual(view.values["session"], "Local, sin cuenta")
        self.assertNotIn("sync", view.values, "sin estado de sincronización en el perfil")
        self.assertEqual(view.values["badge"], "Modo local")
        self.assertNotIn("logout", view.buttons, "sin cuenta no se ofrece cerrar sesión")
        self.assertNotIn("sync", view.buttons)
        texts = " ".join(self.all_texts())
        self.assertNotIn("@", texts, "no se inventa ningún correo")
        self.assertNotIn("Cuenta AVILON conectada", texts)
        self.assertNotIn("Verific", texts)
        self.assertEqual(self.client.user_calls, [], "sin cuenta no se consulta Supabase")
        self.assertEqual(self.server.requests, [])
        view.buttons["login"].invoke()
        self.assertEqual(login_calls, [True], "abre la ventana de cuenta existente")
        self.assertEqual(self.library_sha(None), before)
        self.assertEqual(sorted(g["name"] for g in app.games), sorted(guest_games))

    def test_login_from_guest_profile_switches_to_that_account(self):
        self.cloud.prefs["offline_mode"] = True
        app = self.open_app(None, games=("Local",))
        app.show_profile_view()
        session_login(self.cloud, A)
        app._on_login_success()      # lo que hace la ventana de cuenta al iniciar sesión
        self.pump(0.6)
        self.assertEqual(self.view().values["email"], "ana@example.invalid")
        self.assertIn("logout", self.view().buttons)

    # -- 4. cierre de sesión ----------------------------------------------------------------
    def test_logout_button_uses_existing_logout_with_confirmation(self):
        app = self.open_app(A, games=("Hades",))
        app.show_profile_view()
        self.pump(0.3)
        waits = []
        real_wait = app._wait_cloud_before_exit
        app._wait_cloud_before_exit = lambda timeout: (waits.append(timeout), real_wait(timeout))[1]
        signouts = []
        real_sign_out = self.cloud.sign_out
        self.cloud.sign_out = lambda: (signouts.append(True), real_sign_out())[1]
        library_before = self.library_sha(A)

        # Cancelar: no pasa nada.
        self.messagebox.askyesno.return_value = False
        self.view().buttons["logout"].invoke()
        self.assertEqual(self.messagebox.askyesno.call_args[0][1], self.cloud_text("logout_confirm"))
        self.assertTrue(self.cloud.logged_in)
        self.assertEqual((waits, signouts, self.logouts), ([], [], []))

        # Confirmar: espera las subidas (con su límite), cierra sesión y vuelve al login.
        self.messagebox.askyesno.return_value = True
        app._cloud_pulls()[999] = A     # una tarea pendiente de la sesión
        self.view().buttons["logout"].invoke()
        self.assertEqual(waits, [app.CLOUD_LOGOUT_TIMEOUT])
        self.assertEqual(signouts, [True])
        self.assertFalse(self.cloud.logged_in)
        self.assertEqual(app._cloud_pulls(), {}, "tareas de la sesión anterior invalidadas")
        self.assertEqual(self.logouts, [True], "vuelve a la ventana de inicio de sesión")
        self.assertTrue(app._closing)
        self.assertEqual(self.library_sha(A), library_before, "la biblioteca local de la cuenta se conserva")
        self.root = None    # la ventana principal ya se ha cerrado (como antes)

    def cloud_text(self, key):
        return ac.cloud_text("es", key)

    def test_logout_without_session_loop_turns_profile_into_guest(self):
        app = self.open_app(A, games=("Hades",), on_logout=False)
        app.show_profile_view()
        self.pump(0.3)
        self.messagebox.askyesno.return_value = True
        self.view().buttons["logout"].invoke()
        self.pump(0.3)
        self.assertIsNone(app.library_user)
        self.assertEqual(self.view().values["session"], "Local, sin cuenta")
        texts = " ".join(self.all_texts())
        self.assertNotIn("ana@example.invalid", texts)
        self.assertNotIn("Ana López", texts)
        self.assertNotIn("AL", widget_texts(app.profile_button))

    # -- 5. cambio de cuenta -------------------------------------------------------------------
    def test_switching_account_updates_profile_and_never_shows_previous_user(self):
        app = self.open_app(A, on_logout=False)
        app.show_profile_view()
        self.pump(0.5)
        self.assertEqual(self.view().values["email"], "ana@example.invalid")
        self.messagebox.askyesno.return_value = True
        app.logout_cloud()
        session_login(self.cloud, B)
        app._on_login_success()
        self.pump(0.6)
        values = self.view().values
        self.assertEqual(values["email"], "bruno@example.invalid")
        self.assertEqual(values["username"], "Bruno")
        self.assertEqual(values["verification"], "Pendiente de verificar")
        texts = " ".join(self.all_texts())
        for old in ("ana@example.invalid", "Ana López", "3 de noviembre de 2026"):
            self.assertNotIn(old, texts)
        self.assertIn("B", widget_texts(app.profile_button))
        self.assertEqual(self.client.user_calls, [A, B])

    def test_late_answer_for_previous_account_is_discarded(self):
        app = self.open_app(A, on_logout=False)
        self.client.user_gate = threading.Event()
        gate = self.client.user_gate
        app.show_profile_view()
        self.assertTrue(self.client.user_entered.wait(5))
        self.assertEqual(self.view().values["created"], "Comprobando…")
        # Cambia a B mientras la respuesta de A sigue en camino.
        self.messagebox.askyesno.return_value = True
        app.logout_cloud()
        session_login(self.cloud, B)
        app._on_login_success()
        gate.set()
        self.pump(0.8)
        self.assertEqual(self.cloud.prefs["session"]["user"]["id"], B)
        self.assertEqual(self.cloud.prefs["session"]["user"].get("created_at"), ACCOUNTS[B]["created_at"])
        self.assertEqual(self.view().values["created"], "1 de febrero de 2025")
        self.assertNotIn("3 de noviembre de 2026", " ".join(self.all_texts()))

    # -- 6. indicador de sincronización -----------------------------------------------------------
    def test_sync_indicator_removed_from_library_but_sync_still_works(self):
        app = self.open_app(A, games=("Hades",))
        self.pump(0.5)
        self.assertFalse(hasattr(app, "account_chip"))
        texts = self.all_texts()
        statuses = [ac.cloud_text("es", key).split(" ")[0].split("·")[0]
                    for key in ("status_synced", "status_syncing", "status_error", "status_partial")]
        for status in statuses:
            self.assertFalse(any(status in text for text in texts), f"«{status}» no debe verse en la biblioteca")
        self.assertNotIn("Ana López", texts)
        # La sincronización real sigue igual: la descarga inicial, las subidas y el estado.
        self.assertTrue(app.cloud_ready)
        self.assertEqual(self.server.names(A), ["Hades"])
        app.games.append(new_game("Celeste"))
        app.save_games()
        self.pump(0.5)
        self.assertEqual(self.server.names(A), ["Celeste", "Hades"])
        self.assertEqual(self.cloud.status, "synced")
        self.assertEqual(app._cloud_status()[0], "Sincronizado")   # el estado interno sigue existiendo
        # El perfil ya no tiene «Sincronizar ahora»; la sincronización interna sigue igual.
        app.show_profile_view()
        self.pump(0.3)
        self.assertNotIn("sync", self.view().buttons)
        app.sync_now()
        self.pump(0.5)
        self.assertGreaterEqual(len(self.server.full_pulls(A)), 2, "la sincronización manual interna funciona")
        self.assertTrue(app._periodic_sync_job, "la sincronización periódica sigue programada")

    def sync_texts(self):
        """Todos los textos que revelarían el estado interno de la sincronización."""
        keys = ("status_synced", "status_syncing", "status_error", "status_expired", "status_partial",
                "status_local", "menu_sync_issues", "issues_title", "issues_intro", "reason_temporary")
        texts = [ac.cloud_text("es", key).replace("{n}", "").split("(")[0].strip(" ·…—") for key in keys]
        return [text for text in texts if text] + ["Pendiente", "pendiente", "●", "Desactivada", "Sincronización"]

    def assert_no_sync_state(self, texts):
        joined = "\n".join(texts)
        for text in self.sync_texts():
            self.assertNotIn(text, joined, f"el perfil no debe mostrar «{text}»")

    def test_profile_shows_no_sync_state_counters_or_lists(self):
        app = self.open_app(A, games=("Hades", "Celeste"))
        app.show_profile_view()
        self.pump(0.4)
        texts = widget_texts(self.view().frame)
        self.assert_no_sync_state([t for t in texts if t not in ("Pendiente de verificar",)])
        # Solo acciones de la cuenta y de edición de la foto/portada; nada de sincronización.
        self.assertEqual(sorted(self.view().buttons), ["change_banner", "change_photo", "delete_account", "logout"])
        # Aunque haya errores y pendientes internos, el perfil no los muestra.
        for status in ("error", "partial", "syncing", "expired"):
            self.cloud.issues = [{"kind": "cover", "direction": "upload", "game": "Hades", "reason": "temporary"}] * 3
            self.cloud.status = status
            app.update_account_chip()
            self.pump(0.1)
            texts = widget_texts(self.view().frame)
            self.assert_no_sync_state(texts)
            self.assertNotIn("3", [t for t in texts if t.isdigit() and t not in ("2", "0")])
            self.assertNotIn("issues", self.view().buttons)
        # El resto del perfil sigue igual.
        values = self.view().values
        self.assertEqual((values["email"], values["games"], values["storage"]),
                         ("ana@example.invalid", "2", "Este equipo y tu cuenta"))
        self.assertEqual(values["verification"], "✓ Verificado")

    def test_guest_profile_shows_no_sync_state(self):
        self.cloud.prefs["offline_mode"] = True
        app = self.open_app(None, games=("Local",))
        app.show_profile_view()
        self.pump(0.3)
        self.assert_no_sync_state(widget_texts(self.view().frame))
        self.assertEqual(self.view().values["storage"], "Solo en este equipo")

    def web_edit(self, uid, name, new_values):
        """Simula una edición en la web: UPDATE de la fila con nueva fecha (disparador)."""
        row = next(r for r in self.server.rows(uid).values() if r["name"] == name)
        row.update(new_values)
        row["updated_at"] = self.server.touch()

    def wait_for(self, condition, seconds=6.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if condition():
                return True
            self.pump(0.05)
        return condition()

    def test_web_change_arrives_automatically_in_library_and_with_profile(self):
        with mock.patch.object(Avilon_clean.AvalonGameManager, "PERIODIC_SYNC_MS", 400):
            app = self.open_app(A, games=("Hades", "Celeste"))
            self.assertTrue(self.wait_for(lambda: self.server.names(A) == ["Celeste", "Hades"]))
            # 1) En la biblioteca.
            self.web_edit(A, "Hades", {"name": "Hades II", "favorite": True})
            self.assertTrue(self.wait_for(lambda: "Hades II" in [g["name"] for g in app.games]),
                            "el cambio de la web debe llegar solo")
            cards = " ".join(widget_texts(app.scrollable_frame))
            self.assertIn("Hades II", cards, "la biblioteca se redibuja con el cambio")
            # 2) Con el perfil abierto.
            app.show_profile_view()
            self.web_edit(A, "Celeste", {"description": "desde la web"})
            self.assertTrue(self.wait_for(lambda: any(g.get("description") == "desde la web" for g in app.games)))
            # 3) Tras cerrar el perfil (volver a la biblioteca).
            app.set_favorites_filter("all")
            self.web_edit(A, "Hades II", {"favorite": False})
            self.assertTrue(self.wait_for(lambda: not next(g for g in app.games if g["name"] == "Hades II")["favorite"]))
            self.assertEqual(len(app.root.tk.splitlist(app.root.tk.call("after", "info"))) >= 1, True)
            self.assertIsNotNone(app._periodic_sync_job, "el ciclo periódico sigue programado")
            # Escritorio → web sigue funcionando.
            app.games.append(new_game("Nuevo en AVILON"))
            app.save_games()
            self.assertTrue(self.wait_for(lambda: "Nuevo en AVILON" in self.server.names(A)))
            self.assertEqual(self.server.max_active, 1, "nunca dos sincronizaciones a la vez")

    def test_opening_a_game_never_overwrites_a_web_change(self):
        """Causa del fallo: abrir el juego en AVILON subía su versión y pisaba la de la web."""
        app = self.open_app(A, games=("Hades",))
        self.assertTrue(self.wait_for(lambda: self.server.names(A) == ["Hades"]))
        self.web_edit(A, "Hades", {"name": "Hades II", "favorite": True})
        app.record_game_opened(app.games[0])          # antes del siguiente ciclo
        self.assertTrue(self.wait_for(lambda: [g["name"] for g in app.games] == ["Hades II"]))
        self.assertTrue(self.wait_for(lambda: self.server.names(A) == ["Hades II"]))
        row = next(iter(self.server.rows(A).values()))
        self.assertTrue(row["favorite"], "el cambio de la web se conserva en la nube")
        self.assertIsNotNone(row["last_opened_at"], "y la apertura en AVILON también llega a la nube")
        self.assertTrue(app.games[0]["favorite"])

    # -- 7. integración -----------------------------------------------------------------------------
    def test_theme_or_language_change_keeps_a_single_profile(self):
        app = self.open_app(A)
        app.show_profile_view()
        self.pump(0.3)
        app.refresh_interface()
        self.pump(0.3)
        self.assertEqual(app.active_view, "profile")
        frames = [w for w in app.workspace_frame.winfo_children() if w is app.profile_view.frame]
        self.assertEqual(len(frames), 1)
        self.assertTrue(app.profile_view.frame.winfo_ismapped())
        self.assertFalse(app.canvas.winfo_ismapped())

    def test_layout_adapts_to_window_width(self):
        app = self.open_app(A)
        view = app.show_profile_view()
        self.pump(0.3)
        view._on_resize(types.SimpleNamespace(width=560))
        self.assertFalse(view._wide)
        self.assertEqual(int(view.library_card.grid_info()["row"]), 1)
        view._on_resize(types.SimpleNamespace(width=1100))
        self.assertTrue(view._wide)
        self.assertEqual(int(view.library_card.grid_info()["column"]), 1)
        self.assertLessEqual(int(float(view.canvas.itemcget(view.window_item, "width"))), ap.MAX_WIDTH)

    def test_closing_with_profile_open_releases_everything(self):
        app = self.open_app(A)
        app.show_profile_view()
        self.pump(0.3)
        app.on_closing()
        self.assertFalse(self.cloud._worker.is_alive())
        self.root = None


class ProfileDataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_profile_data_")
        self.cloud = ac.CloudService(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def payload(self, user):
        return {"access_token": "t", "refresh_token": "r", "expires_in": 3600, "user": user}

    def test_session_keeps_verification_and_creation_dates(self):
        self.cloud._store_session(self.payload(dict(ACCOUNTS[A])))
        profile = self.cloud.profile()
        self.assertEqual(profile["email_verified"], True)
        self.assertEqual(profile["created_at"], ACCOUNTS[A]["created_at"])
        # Una renovación sin esos campos conserva los de la MISMA cuenta...
        self.cloud._store_session(self.payload({"id": A, "email": ACCOUNTS[A]["email"]}))
        self.assertEqual(self.cloud.profile()["created_at"], ACCOUNTS[A]["created_at"])
        # ...pero nunca los pasa a otra cuenta.
        self.cloud._store_session(self.payload({"id": B, "email": ACCOUNTS[B]["email"]}))
        profile = self.cloud.profile()
        self.assertIsNone(profile["created_at"])
        self.assertIsNone(profile["email_verified"], "sin datos: desconocido, no «no verificado»")

    def test_unverified_and_unknown_are_different(self):
        self.cloud._store_session(self.payload(dict(ACCOUNTS[B])))
        self.assertIs(self.cloud.profile()["email_verified"], False)
        self.assertIsNone(ac.CloudService(os.path.join(self.tmp, "x")).profile(), "sin sesión no hay perfil")

    def test_username_is_not_derived_from_email(self):
        self.cloud._store_session(self.payload({"id": A, "email": "nombre@example.invalid"}))
        profile = self.cloud.profile()
        self.assertIsNone(profile["username"])
        self.assertEqual(profile["display_name"], "nombre")   # solo para el avatar, como antes

    def test_date_formatting(self):
        self.assertEqual(ap.format_date("2026-11-03T18:42:10.123456789Z", "es")[-4:], "2026")
        self.assertEqual(ap.format_date("2025-02-01T09:00:00Z", "en"), "February 1, 2025")
        self.assertEqual(ap.format_date("2025-02-01", "de"), "2025-02-01")
        self.assertIsNone(ap.format_date(None, "es"))
        self.assertIsNone(ap.format_date("no es una fecha", "es"))

    def test_initials(self):
        self.assertEqual(ap.initials("gabriel"), "G")
        self.assertEqual(ap.initials("ana_lopez"), "AL")
        self.assertEqual(ap.initials(""), "?")

    def test_profile_texts_exist_in_both_languages(self):
        keys = [key for key in ac.TEXTS["es"] if key.startswith("profile_")]
        self.assertGreater(len(keys), 20)
        self.assertEqual(sorted(keys), sorted(k for k in ac.TEXTS["en"] if k.startswith("profile_")))


if __name__ == "__main__":
    unittest.main()
