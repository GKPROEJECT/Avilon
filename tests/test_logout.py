"""«Cerrar sesión»: se cierra la ventana principal y vuelve la ventana de cuenta.

Recorridos completos con Tk real y el AvalonGameManager de verdad, contra el
Supabase simulado con varias cuentas de test_account_libraries (imita RLS y
registra cada DELETE).  Sin red, sin cuentas reales.  Necesita pantalla.

Ejecutar desde la raíz del proyecto:
    python -m unittest tests.test_logout -v
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkinter as tk  # noqa: E402

import avilon_cloud as ac  # noqa: E402
import avilon_link  # noqa: E402
from test_account_libraries import A, B, SETTINGS, MultiClient, MultiServer, login  # noqa: E402

try:
    import Avilon_clean  # noqa: E402
except Exception as error:  # pragma: no cover - entorno sin dependencias de la app
    Avilon_clean = None


def has_display():
    try:
        root = tk.Tk()
    except tk.TclError:
        return False
    root.destroy()
    return True


class SignOutInvalidationTests(unittest.TestCase):
    """sign_out() invalida lo pendiente de la cuenta (sin Tk)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_logout_")
        self.cloud = ac.CloudService(self.tmp)
        self.cloud.client = MultiClient(MultiServer())
        login(self.cloud, A)

    def tearDown(self):
        self.cloud.wait_idle(5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cancels_retry_and_drops_queued_push(self):
        self.cloud._schedule_retry(600)
        timer = self.cloud._retry_timer
        with self.cloud._pending_lock:
            self.cloud._pending_push = ([], ac.settings_canonical(SETTINGS), A)
        self.cloud.sign_out()
        self.assertIsNone(self.cloud._retry_timer)
        self.assertFalse(timer.is_alive())
        self.assertIsNone(self.cloud._pending_push)

    def test_stale_events_are_dropped_but_callbacks_kept(self):
        self.cloud._emit("pulled", A, [], {}, None)
        self.cloud._emit("auth_expired")
        self.cloud._emit("callback", lambda result, error: None, "ok", None)
        self.cloud._backlog.append(("status", "synced"))
        self.cloud.issues = [{"kind": "row"}]
        self.cloud.sign_out()
        kinds = []
        while not self.cloud.events.empty():
            kinds.append(self.cloud.events.get_nowait()[0])
        self.assertEqual(kinds, ["callback"])
        self.assertEqual(self.cloud._backlog, [])
        self.assertEqual(self.cloud.issues, [])
        self.assertNotIn("session", self.cloud.prefs)


@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
@unittest.skipUnless(has_display(), "sin pantalla para Tk")
class LogoutFlowTests(unittest.TestCase):
    STEP_TIMEOUT = 25.0

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_logout_")
        patcher = mock.patch.dict(os.environ, {"XDG_DATA_HOME": self.tmp})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.data = Avilon_clean.prepare_app_data_dir()
        with open(os.path.join(self.data, "avilon_config.json"), "w", encoding="utf-8") as handle:
            json.dump({"language": "es", "theme": "slate", "tutorial_completed": True}, handle)
        self.server = MultiServer()
        self.seed()
        self.seeded = len(self.server.requests)   # lo anterior es del «otro equipo»
        guest = {"name": "Sin cuenta", "image_path": "", "map_type": "url", "map_content": "https://x",
                 "favorite": False, "tasks": [], "description": "", "date_added": "2026-01-01",
                 "total_play_time": 0, "last_opened_at": None}
        ac.ensure_game_ids([guest])
        with open(os.path.join(self.data, "avilon_games.json"), "w", encoding="utf-8") as handle:
            json.dump([guest], handle)
        self.cloud = ac.CloudService(self.data)
        self.cloud.client = MultiClient(self.server)
        self.router = avilon_link.RecoveryLinkRouter()
        patcher = mock.patch.object(Avilon_clean, "messagebox")
        self.messagebox = patcher.start()
        self.addCleanup(patcher.stop)
        self.messagebox.askyesno.return_value = True   # confirmar «Cerrar sesión»
        self.problems = []

    def tearDown(self):
        self.cloud.wait_idle(5)
        if self.cloud._retry_timer:
            self.cloud._retry_timer.cancel()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seed(self):
        """Juegos de A y de B en la nube, subidos desde otro equipo."""
        other = ac.CloudService(os.path.join(self.tmp, "otro-equipo"))
        other.client = MultiClient(self.server)
        for uid, name in ((A, "Elden"), (B, "Celeste")):
            login(other, uid)
            game = {"name": name, "image_path": "", "map_type": "url", "map_content": "https://x",
                    "favorite": False, "tasks": [], "description": "", "date_added": "2026-01-01",
                    "total_play_time": 0, "last_opened_at": None}
            ac.ensure_game_ids([game])
            other.request_push([game], SETTINGS)
            assert other.wait_idle(10)
            other.sign_out()
        assert other.wait_idle(10)

    # -- utilidades ---------------------------------------------------------
    def session(self, script, after_logout=False):
        """Ejecutar una sesión de ventanas; ``script(root)`` es un generador de pasos.

        Cada ``yield condición`` espera (sin bloquear Tk) a que la condición sea
        cierta.  Si algo falla o tarda demasiado, se anota y se cierra la sesión.
        """
        def on_root(root):
            steps = script(root)
            state = {"wait": None, "since": time.monotonic()}

            def advance():
                try:
                    if state["wait"] is not None:
                        if not state["wait"]():
                            if time.monotonic() - state["since"] > self.STEP_TIMEOUT:
                                raise AssertionError("tiempo de espera agotado")
                            root.after(50, advance)
                            return
                    state["wait"] = next(steps)
                    state["since"] = time.monotonic()
                    root.after(50, advance)
                except StopIteration:
                    pass
                except BaseException as error:  # noqa: BLE001
                    self.problems.append(error)
                    try:
                        root.destroy()
                    except tk.TclError:
                        pass
            root.after(50, advance)

        result = Avilon_clean.run_account_session(self.cloud, self.router, "es",
                                                  after_logout=after_logout, on_root=on_root)
        if self.problems:
            raise self.problems[0]
        return result

    def manager_ready(self, names):
        def check():
            manager = self.router.manager
            return (manager is not None and manager.cloud_ready and self.cloud.wait_idle(0)
                    and sorted(g["name"] for g in manager.games) == names)
        return check

    def only_auth_window(self, root):
        auth = self.router.auth_window
        self.assertIsNotNone(auth, "debe mostrarse la ventana de cuenta")
        self.assertIsNone(self.router.manager, "no debe quedar ninguna biblioteca abierta")
        self.assertEqual(root.state(), "withdrawn", "la ventana principal no se muestra")
        toplevels = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
        self.assertEqual(toplevels, [auth.window], "solo existe la ventana de cuenta")
        self.assertEqual(auth.window.state(), "normal")

    def local_library(self, uid):
        path, _ = ac.library_paths(self.data, uid)
        with open(path, encoding="utf-8") as handle:
            return sorted(game["name"] for game in json.load(handle))

    # -- casos ----------------------------------------------------------------
    def test_logout_shows_only_auth_then_other_account_sees_only_its_library(self):
        login(self.cloud, A)

        def as_a(root):
            yield self.manager_ready(["Elden"])
            self.router.manager.logout_cloud()
        self.assertTrue(self.session(as_a), "cerrar sesión debe volver a la ventana de cuenta")
        self.assertFalse(self.cloud.logged_in)
        self.assertNotIn("session", self.cloud.prefs, "credenciales borradas")
        self.assertEqual(self.local_library(A), ["Elden"], "la biblioteca de A queda guardada")

        def login_b(root):
            yield lambda: self.router.auth_window is not None
            self.only_auth_window(root)
            login(self.cloud, B)                      # lo que hace la ventana al iniciar sesión
            self.router.auth_window._finish(True)
            yield self.manager_ready(["Celeste"])
            self.assertEqual(root.state(), "normal")
            self.assertEqual(self.router.manager.library_user, B)
            self.router.manager.on_closing()
        self.assertFalse(self.session(login_b, after_logout=True))

        self.assertEqual(self.server.deletes, [], "cerrar sesión no envía ningún DELETE")
        self.assertEqual(self.server.file_deletes, [])
        self.assertEqual([r["name"] for r in self.server.rows(A).values()], ["Elden"])
        self.assertEqual([r["name"] for r in self.server.rows(B).values()], ["Celeste"])

    def test_logout_then_continue_without_account(self):
        login(self.cloud, A)

        def as_a(root):
            yield self.manager_ready(["Elden"])
            self.router.manager.logout_cloud()
        self.assertTrue(self.session(as_a))

        def offline(root):
            yield lambda: self.router.auth_window is not None
            self.only_auth_window(root)
            self.router.auth_window._continue_offline()
            yield lambda: self.router.manager is not None
            manager = self.router.manager
            self.assertIsNone(manager.library_user)
            self.assertEqual(sorted(g["name"] for g in manager.games), ["Sin cuenta"])
            self.assertEqual(root.state(), "normal")
            manager.on_closing()
        self.assertFalse(self.session(offline, after_logout=True))
        self.assertEqual(self.server.deletes, [])

    def test_closing_auth_window_after_logout_exits(self):
        login(self.cloud, A)

        def as_a(root):
            yield self.manager_ready(["Elden"])
            self.router.manager.logout_cloud()
        self.assertTrue(self.session(as_a))

        def close(root):
            yield lambda: self.router.auth_window is not None
            self.router.auth_window._close()
        self.assertFalse(self.session(close, after_logout=True), "cerrar la ventana de cuenta cierra AVILON")
        self.assertIsNone(self.router.manager)

    def test_cancelling_the_confirmation_keeps_the_session(self):
        login(self.cloud, A)
        self.messagebox.askyesno.return_value = False

        def as_a(root):
            yield self.manager_ready(["Elden"])
            self.router.manager.logout_cloud()
            self.assertTrue(self.cloud.logged_in)
            self.assertIsNotNone(self.router.manager)
            self.router.manager.on_closing()
        self.assertFalse(self.session(as_a))

    def test_logout_during_pending_sync_never_touches_the_other_account(self):
        login(self.cloud, A)
        gate = threading.Event()

        def as_a(root):
            yield self.manager_ready(["Elden"])
            manager = self.router.manager
            self.server.gate = gate                   # la próxima subida queda bloqueada
            game = {"name": "Nuevo de A", "image_path": "", "map_type": "url", "map_content": "https://x",
                    "favorite": False, "tasks": [], "description": "", "date_added": "2026-01-02",
                    "total_play_time": 0, "last_opened_at": None}
            manager.games.append(game)
            manager.save_games()                      # encarga la subida
            yield lambda: self.server.gate is None    # la subida ya está dentro de la petición
            threading.Timer(1.0, gate.set).start()    # termina DESPUÉS de cerrar sesión
            with mock.patch.object(manager, "CLOUD_LOGOUT_TIMEOUT", 0.2):
                manager.logout_cloud()
        self.assertTrue(self.session(as_a))
        worker = self.cloud._worker
        self.assertTrue(gate.wait(5))
        self.assertTrue(self.cloud.wait_idle(10))
        requests_by_b_before = [r for r in self.server.requests[self.seeded:] if r[0] == B]
        self.assertEqual(requests_by_b_before, [], "nada se ha enviado con otra cuenta")

        def login_b(root):
            yield lambda: self.router.auth_window is not None
            login(self.cloud, B)
            self.router.auth_window._finish(True)
            yield self.manager_ready(["Celeste"])
            self.router.manager.on_closing()
        self.assertFalse(self.session(login_b, after_logout=True))

        self.assertEqual(self.server.deletes, [])
        self.assertEqual([r["name"] for r in self.server.rows(B).values()], ["Celeste"],
                         "la tarea de A no llega nunca a la cuenta B")
        self.assertIn("Elden", [r["name"] for r in self.server.rows(A).values()])
        self.assertEqual(self.local_library(A), ["Elden", "Nuevo de A"], "el cambio de A queda en su biblioteca")
        self.assertEqual(self.local_library(B), ["Celeste"])
        self.assertIs(self.cloud._worker, worker, "un solo hilo de sincronización, reutilizado")


if __name__ == "__main__":
    unittest.main()
