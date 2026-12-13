"""Pendientes de sincronización: subida, fallos y «Sincronizar ahora».

Caso real reproducido (11/12/2026): el programa tenía abierta la sesión de
una cuenta que ya no existía en Supabase (su token seguía siendo válido hasta
caducar).  Cada subida se rechazaba con
    insert or update on table "games" violates foreign key constraint "games_user_id_fkey"
y el juego quedaba como «1 pendiente» para siempre, sin explicar el motivo.

Supabase simulado con varias cuentas (imita RLS y la clave foránea con
auth.users); sin red y sin cuentas reales.

Ejecutar desde la raíz del proyecto:
    python -m unittest tests.test_sync_pending -v
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import avilon_cloud as ac  # noqa: E402
from test_account_libraries import A, B, MultiClient, MultiServer, login  # noqa: E402

try:
    import Avilon_clean  # noqa: E402
except Exception:  # pragma: no cover - entorno sin dependencias de la app
    Avilon_clean = None

FK_MESSAGE = 'insert or update on table "games" violates foreign key constraint "games_user_id_fkey"'


class AuthServer(MultiServer):
    """Añade auth.users: cuentas borradas, caídas de red y rechazos de filas."""

    def __init__(self):
        super().__init__()
        self.deleted_users = set()
        self.down = False
        self.row_error = None      # f(row) -> CloudError | None
        self.user_checks = 0


class AuthClient(MultiClient):
    def request(self, method, path, token=None, body=None, raw=None, headers=None,
                content_type=None, timeout=0, expect_json=True):
        server = self.server
        if server.down:
            raise ac.CloudError("network", "Connection refused")
        if path.startswith("/auth/v1/user") and method == "GET":
            server.user_checks += 1
            uid = self.uid_of(token)
            if uid in server.deleted_users:
                # Respuesta de GoTrue cuando el usuario del token ya no existe.
                raise ac.CloudError("user_not_found", "User from sub claim in JWT does not exist", 403)
            return {"id": uid}
        if path.startswith("/rest/v1/games") and method == "POST":
            uid = self.uid_of(token)
            for row in body:
                if uid in server.deleted_users:
                    raise ac.CloudError("23503", FK_MESSAGE, 409)
                error = server.row_error and server.row_error(row)
                if error:
                    raise error
        if path.startswith("/rest/v1/user_settings") and method == "POST":
            if self.uid_of(token) in server.deleted_users:
                raise ac.CloudError("23503", FK_MESSAGE.replace('"games"', '"user_settings"')
                                    .replace("games_user_id_fkey", "user_settings_user_id_fkey"), 409)
        return super().request(method, path, token, body, raw, headers, content_type, timeout, expect_json)


def new_game(name):
    game = {"name": name, "image_path": "", "map_type": "url", "map_content": "https://example.invalid/map",
            "favorite": False, "tasks": [], "description": "", "date_added": "2026-12-11",
            "total_play_time": 0, "last_opened_at": None}
    ac.ensure_game_ids([game])
    return game


@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class PendingSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_pending_")
        self.server = AuthServer()
        self.cloud = ac.CloudService(self.tmp)
        self.cloud.client = AuthClient(self.server)
        patcher = mock.patch.object(Avilon_clean, "messagebox")
        self.messagebox = patcher.start()
        self.addCleanup(patcher.stop)
        self.messagebox.askyesno.return_value = False
        self.login_windows = 0
        self.app = self.make_app()

    def tearDown(self):
        self.cloud.wait_idle(5)
        if self.cloud._retry_timer:
            self.cloud._retry_timer.cancel()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_app(self):
        manager = Avilon_clean.AvalonGameManager
        app = manager.__new__(manager)
        app.root = None
        app.cloud = self.cloud
        app.base_dir = self.tmp
        app.current_language = "es"
        app.current_theme = "slate"
        app.keybinds = {}
        app.cloud_ready = False
        app.colors = {}
        app.get_text = lambda key: key
        for name in ("refresh_games_display", "update_account_chip", "save_config"):
            setattr(app, name, lambda *a, **k: None)

        def show_login_window():
            self.login_windows += 1
        app.show_login_window = show_login_window
        self.cloud.prepare_libraries()
        app.library_user = app._session_account()
        app.games_file, app.images_dir = self.cloud.library_paths(app.library_user)
        os.makedirs(app.images_dir, exist_ok=True)
        app.games = app.load_games()
        return app

    # -- utilidades -----------------------------------------------------------
    def pump(self):
        for _ in range(4):
            self.assertTrue(self.cloud.wait_idle(10))
            self.cloud.process_events(self.app._handle_cloud_event)
        if self.cloud._retry_timer:
            self.cloud._retry_timer.cancel()

    def login(self, uid):
        login(self.cloud, uid)
        self.app._on_login_success()
        self.pump()

    def add(self, name):
        game = new_game(name)
        self.app.games.append(game)
        self.app.save_games()
        self.pump()
        return game

    def sync_now(self):
        self.app.sync_now()
        self.pump()

    def pending(self):
        """Lo que ve el usuario: texto del indicador y número de pendientes."""
        text, _ = self.app._cloud_status()
        return text, len(self.cloud.issues)

    def cloud_names(self, uid):
        return sorted(row["name"] for row in self.server.rows(uid).values())

    def local_names(self, uid):
        path, _ = ac.library_paths(self.tmp, uid)
        with open(path, encoding="utf-8") as handle:
            return sorted(game["name"] for game in json.load(handle))

    def issues_text(self):
        self.messagebox.showwarning.reset_mock()
        self.app.show_sync_issues()
        self.assertTrue(self.messagebox.showwarning.called, "debe mostrarse la lista de pendientes")
        return self.messagebox.showwarning.call_args[0][1]

    # -- casos ----------------------------------------------------------------
    def test_new_game_uploads_and_pending_disappears(self):
        self.login(A)
        self.add("Hollow Knight")
        self.assertEqual(self.cloud_names(A), ["Hollow Knight"])
        self.assertEqual(self.pending(), ("Sincronizado", 0))
        self.assertEqual(self.cloud.status, "synced")

    def test_network_failure_keeps_pending_and_sync_now_recovers_without_restart(self):
        self.login(A)
        self.server.down = True
        self.add("Celeste")
        self.assertEqual(self.cloud_names(A), [])
        self.assertEqual(self.cloud.status, "error")
        self.assertEqual(self.local_names(A), ["Celeste"], "el juego se conserva en local")
        text, _ = self.pending()
        self.assertEqual(text, ac.cloud_text("es", "status_error"))
        self.server.down = False
        self.sync_now()                                  # mismo programa, sin reiniciar
        self.assertEqual(self.cloud_names(A), ["Celeste"])
        self.assertEqual(self.pending(), ("Sincronizado", 0))

    def test_rejected_game_keeps_pending_with_understandable_reason_and_is_retried(self):
        self.login(A)
        self.server.row_error = lambda row: ac.CloudError(
            "23514", 'new row for relation "games" violates check constraint "games_name_check"', 400)
        self.add("Nombre rechazado")
        self.assertEqual(self.cloud_names(A), [])
        self.assertEqual(len(self.cloud.issues), 1, "el pendiente se conserva")
        self.assertEqual(self.cloud.issues[0]["reason"], "invalid_data")
        message = self.issues_text()
        self.assertIn("Nombre rechazado", message)
        self.assertIn(ac.cloud_text("es", "reason_invalid_data"), message)
        self.server.row_error = None
        self.sync_now()                                  # «Sincronizar ahora» lo vuelve a intentar
        self.assertEqual(self.cloud_names(A), ["Nombre rechazado"])
        self.assertEqual(self.pending(), ("Sincronizado", 0))

    def test_unknown_rejection_shows_server_detail(self):
        self.login(A)
        self.server.row_error = lambda row: ac.CloudError("XX000", "algo inesperado del servidor", 400)
        self.add("Raro")
        self.assertIn("algo inesperado del servidor", self.issues_text())

    def test_session_of_deleted_account_is_detected_not_left_pending(self):
        """El caso real: la cuenta del token ya no existe en auth.users."""
        self.login(A)
        self.add("Elden")
        self.server.deleted_users.add(A)                 # la cuenta se elimina en Supabase
        self.add("tetas")
        self.assertFalse(self.cloud.logged_in, "la sesión de una cuenta inexistente se cierra")
        self.assertEqual(self.cloud.status, "local")
        self.assertIsNone(self.app.library_user, "se vuelve a la biblioteca sin cuenta")
        warning = self.messagebox.showwarning.call_args[0][1]
        self.assertEqual(warning, ac.cloud_text("es", "account_missing"))
        self.assertEqual(self.login_windows, 1, "se pide iniciar sesión de nuevo")
        self.assertEqual(self.server.deletes, [], "nunca se borra nada")
        self.assertEqual(self.local_names(A), ["Elden", "tetas"], "los juegos quedan en la biblioteca de esa cuenta")
        # El pendiente no se borra para ocultarlo: «tetas» sigue sin marcar como
        # sincronizado y se volverá a subir si esa cuenta vuelve a entrar.
        synced = self.cloud.load_state(A)["games"]
        tetas = next(g for g in json.load(open(ac.library_paths(self.tmp, A)[0], encoding="utf-8"))
                     if g["name"] == "tetas")
        self.assertNotIn(tetas["id"], synced)
        self.assertEqual(len(synced), 1, "solo «Elden» llegó a la nube")

    def test_pending_game_of_one_account_never_uploads_to_another(self):
        self.login(A)
        self.server.down = True
        self.add("Solo de A")
        self.server.down = False
        self.messagebox.askyesno.return_value = True     # confirmar «Cerrar sesión»
        self.server.down = True                          # sin red al cerrar sesión: queda pendiente
        self.app.logout_cloud()
        self.server.down = False
        self.messagebox.askyesno.return_value = False
        self.login(B)
        self.add("Juego de B")
        self.sync_now()
        self.assertEqual(self.cloud_names(B), ["Juego de B"])
        self.assertEqual(self.cloud_names(A), [])
        self.assertEqual(self.local_names(A), ["Solo de A"])
        # Al volver a A se sube a A (y solo a A).
        self.messagebox.askyesno.return_value = True
        self.app.logout_cloud()
        self.messagebox.askyesno.return_value = False
        self.login(A)
        self.assertEqual(self.cloud_names(A), ["Solo de A"])
        self.assertEqual(self.cloud_names(B), ["Juego de B"])
        self.assertEqual(self.server.deletes, [])

    def test_existing_user_with_foreign_key_error_is_not_signed_out(self):
        """Si el usuario existe, un 23503 se queda como pendiente con su motivo (no se cierra sesión)."""
        self.login(A)
        self.server.row_error = lambda row: ac.CloudError("23503", FK_MESSAGE, 409)
        self.add("Uno")
        self.assertTrue(self.cloud.logged_in)
        self.assertEqual(len(self.cloud.issues), 1)
        self.assertIn(FK_MESSAGE, self.issues_text())


if __name__ == "__main__":
    unittest.main()
