"""Eliminación de cuenta: Edge Function, servicio de escritorio y ventana real.

Todo es local y con cuentas inventadas: no se usa Supabase real.

* EdgeFunctionTests ejecuta la función REAL (supabase/functions/delete-account/
  index.ts) con Node y un Supabase simulado (tests/edge/).  Se omite sin Node.
* CloudDeletionTests prueba CloudService contra un Supabase simulado que se
  comporta como la función (contrato comprobado en EdgeFunctionTests).
* AppDeletionTests usa la ventana real de AVILON (Tk).

    python -m unittest tests.test_account_deletion -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS_DIR)

import avilon_cloud as ac  # noqa: E402
from test_periodic_sync import A, B, SETTINGS, Server, login, new_game  # noqa: E402
import test_profile  # noqa: E402
from test_profile import ACCOUNTS, ProfileClient, widget_texts  # noqa: E402

try:
    import Avilon_clean  # noqa: E402
except Exception:  # pragma: no cover
    Avilon_clean = None

FUNCTION = os.path.join(ROOT, "supabase", "functions", "delete-account", "index.ts")
HARNESS = os.path.join(TESTS_DIR, "edge", "run_delete_account.mjs")
NODE = shutil.which("node")
C = "cccccccc-3333-4333-8333-333333333333"


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


# ---------------------------------------------------------------------------
# 1. La Edge Function real
# ---------------------------------------------------------------------------
def seed(**overrides):
    state = {
        "users": {A: {"id": A, "email": "ana@example.invalid"}, B: {"id": B, "email": "b@example.invalid"}},
        "tokens": {"tok-a": A, "tok-b": B},
        "tables": {
            "games": [{"user_id": A, "id": "g1"}, {"user_id": A, "id": "g2"}, {"user_id": B, "id": "g3"}],
            "user_settings": [{"user_id": A}, {"user_id": B}],
            "profiles": [{"id": A}, {"id": B}],
        },
        "objects": [f"{A}/g1/cover-1.png", f"{A}/g1/map-2.png", f"{A}/g2/cover-3.jpg", f"{A}/suelto.txt",
                    f"{B}/g3/cover-4.png", f"{A}x/no-es-de-a.png"],
        "fk": "cascade",
    }
    state.update(overrides)
    return state


def call(name, token="tok-a", body=None, method="POST", **state):
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"} if token else {}
    if body is None:
        body = {"user_id": A, "confirm": "DELETE_MY_ACCOUNT"}
    return {"name": name, "method": method, "headers": headers,
            "body": None if method in ("GET", "OPTIONS") else body, "state": seed(**state)}


SCENARIOS = [
    call("ok"),
    call("uppercase_id", body={"user_id": A.upper(), "confirm": "DELETE_MY_ACCOUNT"}),
    call("other_account", body={"user_id": B, "confirm": "DELETE_MY_ACCOUNT"}),
    call("bad_token", token="falso"),
    call("no_token", token=None),
    call("no_confirm", body={"user_id": A}),
    call("bad_json", body="{no es json"),
    call("get", method="GET"),
    call("options", method="OPTIONS"),
    call("storage_list_fails", fail={"storage_list": True}),
    call("storage_remove_fails", fail={"storage_remove": True}),
    call("restrict_fk", fk="restrict"),
    call("no_fk", fk="none"),
    call("auth_fails_once", fail={"delete_user": 1}),
    call("auth_fails_always", fail={"delete_user": 99}),
    call("many_files", objects=[f"{A}/g{i // 10}/cover-{i}.png" for i in range(2500)] + [f"{B}/x.png"]),
    call("late_upload", lateUpload=[f"{A}/profile/avatar-tarde.webp", f"{A}/g9/cover-tarde.png"]),
    call("final_sweep_fails", lateUpload=[f"{A}/profile/avatar-tarde.webp"],
         fail={"storage_list_after_auth": True}),
]


@unittest.skipIf(NODE is None, "Node no está instalado: no se puede ejecutar la Edge Function")
class EdgeFunctionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        done = subprocess.run([NODE, HARNESS, FUNCTION], input=json.dumps(SCENARIOS), capture_output=True,
                              text=True, timeout=120, cwd=TESTS_DIR)
        if done.returncode:
            raise AssertionError(f"la función falló:\n{done.stderr}")
        cls.results = json.loads(done.stdout)

    def result(self, name):
        return self.results[name]

    def assert_a_intact(self, result):
        self.assertIn(A, result["users"])
        self.assertEqual(len([g for g in result["tables"]["games"] if g["user_id"] == A]), 2)
        self.assertIn({"user_id": A}, result["tables"]["user_settings"])
        self.assertIn({"id": A}, result["tables"]["profiles"])

    def assert_b_intact(self, result):
        self.assertIn(B, result["users"])
        self.assertIn({"user_id": B, "id": "g3"}, result["tables"]["games"])
        self.assertIn({"user_id": B}, result["tables"]["user_settings"])
        self.assertIn({"id": B}, result["tables"]["profiles"])
        self.assertIn(f"{B}/g3/cover-4.png" if f"{B}/g3/cover-4.png" in seed()["objects"] else f"{B}/x.png",
                      result["objects"])

    def assert_a_gone(self, result):
        self.assertNotIn(A, result["users"], "el usuario de Auth se elimina")
        for table, column in (("games", "user_id"), ("user_settings", "user_id"), ("profiles", "id")):
            self.assertFalse([row for row in result["tables"][table] if row.get(column) == A], table)
        self.assertFalse([key for key in result["objects"] if key.startswith(f"{A}/")], "sin archivos de A")

    def test_deletes_auth_user_rows_and_files(self):
        result = self.result("ok")
        self.assertEqual(result["status"], 200, result["body"])
        self.assertEqual(result["body"], {"deleted": True, "user_id": A, "removed_files": 4})
        self.assert_a_gone(result)
        self.assert_b_intact(result)
        self.assertIn(f"{A}x/no-es-de-a.png", result["objects"], "un prefijo parecido no es la carpeta de A")
        self.assertIn(f"deleteUser {A} soft=false", result["calls"], "borrado definitivo (no soft delete)")
        self.assertEqual(result["cors"], "*")

    def test_uuid_case_is_irrelevant(self):
        self.assertEqual(self.result("uppercase_id")["status"], 200)

    def test_cannot_delete_another_account(self):
        result = self.result("other_account")
        self.assertEqual((result["status"], result["body"]["error"]), (403, "not_owner"))
        self.assert_a_intact(result)
        self.assert_b_intact(result)
        self.assertEqual(sorted(result["objects"]), sorted(seed()["objects"]))
        self.assertFalse([c for c in result["calls"] if c.startswith(("deleteUser", "remove", "delete "))])

    def test_rejects_requests_without_valid_session_or_confirmation(self):
        for name, status, code in (("bad_token", 401, "invalid_token"), ("no_token", 401, "no_token"),
                                   ("no_confirm", 400, "not_confirmed"), ("bad_json", 400, "bad_request"),
                                   ("get", 405, "method_not_allowed")):
            with self.subTest(name=name):
                result = self.result(name)
                self.assertEqual((result["status"], result["body"]["error"]), (status, code))
                self.assertFalse(result["body"]["data_removed"])
                self.assert_a_intact(result)
                self.assertEqual(sorted(result["objects"]), sorted(seed()["objects"]))

    def test_preflight(self):
        result = self.result("options")
        self.assertEqual((result["status"], result["cors"]), (200, "*"))

    def test_storage_failure_keeps_account_and_rows(self):
        for name in ("storage_list_fails", "storage_remove_fails"):
            with self.subTest(name=name):
                result = self.result(name)
                self.assertEqual((result["status"], result["body"]["error"]), (502, "storage_failed"))
                self.assert_a_intact(result)
                self.assertFalse([c for c in result["calls"] if c.startswith("deleteUser")])

    def test_without_cascade_rows_are_deleted_explicitly(self):
        for name in ("restrict_fk", "no_fk"):
            with self.subTest(name=name):
                result = self.result(name)
                self.assertEqual(result["status"], 200, result["body"])
                self.assert_a_gone(result)
                self.assert_b_intact(result)

    def test_auth_failure(self):
        self.assertEqual(self.result("auth_fails_once")["status"], 200)
        self.assert_a_gone(self.result("auth_fails_once"))
        result = self.result("auth_fails_always")
        self.assertEqual((result["status"], result["body"]["error"]), (502, "auth_failed"))
        self.assertTrue(result["body"]["data_removed"])
        self.assertIn(A, result["users"])
        self.assert_b_intact(result)

    def test_paginates_and_removes_every_file(self):
        result = self.result("many_files")
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["body"]["removed_files"], 2500)
        self.assertEqual(result["objects"], [f"{B}/x.png"])
        self.assertTrue(all(int(c.split()[1]) <= 100 for c in result["calls"] if c.startswith("remove")))

    def test_files_uploaded_during_deletion_are_swept_after_auth(self):
        result = self.result("late_upload")
        self.assertEqual(result["status"], 200, result["body"])
        self.assertEqual(result["body"]["removed_files"], 6)
        self.assert_a_gone(result)
        self.assert_b_intact(result)
        self.assertIn(f"{A}x/no-es-de-a.png", result["objects"])

    def test_failed_final_sweep_reports_cleanup_failed(self):
        result = self.result("final_sweep_fails")
        self.assertEqual((result["status"], result["body"]["error"]), (502, "cleanup_failed"))
        self.assertTrue(result["body"]["account_deleted"])
        self.assertTrue(result["body"]["data_removed"])
        self.assertNotIn(A, result["users"])
        self.assert_b_intact(result)

    def test_service_key_is_only_read_from_the_server_environment(self):
        source = read(FUNCTION)
        self.assertIn('Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")', source)
        for path in ("avilon_cloud.py", "Avilon_clean.py", "avilon_auth.py", "avilon_profile.py",
                     "avilon_link.py"):
            text = read(os.path.join(ROOT, path))
            self.assertNotIn("service_role", text.lower(), path)
            self.assertNotIn("SUPABASE_SERVICE_ROLE_KEY", text, path)


# ---------------------------------------------------------------------------
# 2. Supabase simulado con Auth, Storage y la función
# ---------------------------------------------------------------------------
class DeletionServer(Server):
    def __init__(self):
        super().__init__()
        self.users = {A, B, C}
        self.profiles = {A, B, C}
        self.function_error = None    # CloudError que devuelve la función (sin borrar nada)
        self.function_partial = None  # código: borra los datos pero no la cuenta y devuelve error
        self.drop_reply = False       # completa la eliminación pero la respuesta se pierde (red)
        self.function_calls = []

    def delete_account(self, uid):
        for key in [k for k in self.files if k.startswith(uid + "/")]:
            del self.files[key]
        self.games.pop(uid, None)
        self.settings.pop(uid, None)
        self.profiles.discard(uid)
        self.users.discard(uid)


class DeletionClient(ProfileClient):
    def _request(self, method, path, token, body, raw):
        server = self.server
        if path == "/functions/v1/delete-account":
            if server.down:
                raise ac.CloudError("network", "Connection refused")
            uid = self.uid_of(token)
            server.requests.append((uid, method, path))
            server.function_calls.append((uid, dict(body)))
            if server.gate is not None and server.gate[0] == "function":
                gate, server.gate = server.gate[1], None
                server.entered.set()
                gate.wait(10)
            if uid not in server.users:
                raise ac.CloudError("invalid_token", "La sesión no es válida.", 401)
            if body.get("confirm") != "DELETE_MY_ACCOUNT":
                raise ac.CloudError("not_confirmed", "", 400)
            if body.get("user_id") != uid:
                raise ac.CloudError("not_owner", "Solo puedes eliminar tu propia cuenta.", 403)
            if server.function_error is not None:
                raise server.function_error
            if server.function_partial:
                server.games.pop(uid, None)
                raise ac.CloudError(server.function_partial, "fallo", 502)
            server.delete_account(uid)
            if server.drop_reply:
                raise ac.CloudError("network", "connection reset")
            return {"deleted": True, "user_id": uid, "removed_files": 1}
        if self.uid_of(token) not in server.users and path.startswith(("/rest/v1/", "/storage/v1/")):
            raise ac.CloudError("23503", "violates foreign key constraint", 409)
        return super()._request(method, path, token, body, raw)

    def get_user(self, token):
        uid = self.uid_of(token)
        self.user_calls.append(uid)
        if self.server.down:
            raise ac.CloudError("network", "Connection refused")
        if uid not in self.server.users:
            raise ac.CloudError("user_not_found", "User from sub claim in JWT does not exist", 403)
        return json.loads(json.dumps(ACCOUNTS.get(uid) or {"id": uid, "email": f"{uid[:4]}@example.invalid"}))


def write_library(data_dir, uid, names, image=True):
    path, images = ac.library_paths(data_dir, uid)
    os.makedirs(images, exist_ok=True)
    games = [new_game(name) for name in names]
    if image:
        with open(os.path.join(images, "portada.png"), "wb") as handle:
            handle.write(b"png")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(games, handle)
    return path, images


def snapshot_tree(path):
    """{ruta relativa: contenido} de todo lo que hay bajo ``path``."""
    found = {}
    for folder, _dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(folder, name)
            with open(full, "rb") as handle:
                found[os.path.relpath(full, path)] = handle.read()
    return found


class CloudDeletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_delete_")
        self.server = DeletionServer()
        self.cloud = ac.CloudService(self.tmp)
        self.cloud.client = DeletionClient(self.server)
        self.cloud.prefs["libraries_version"] = ac.LIBRARIES_VERSION
        login(self.cloud, A)
        # Tres bibliotecas en el equipo: sin cuenta, A (se elimina) y B.
        write_library(self.tmp, None, ["Sin cuenta"])
        write_library(self.tmp, A, ["Hades", "Celeste"])
        write_library(self.tmp, B, ["De B"])
        for uid in (A, B):
            os.makedirs(os.path.join(self.tmp, "cloud"), exist_ok=True)
            for kind in ("sync", "deleted"):
                with open(os.path.join(self.tmp, "cloud", f"{kind}_{uid}.json"), "w") as handle:
                    json.dump({"games": {}}, handle)
        self.cloud.prefs["guest_copy_offered"] = [A, B]
        self.cloud._save_prefs()
        # Datos en la nube de A y de B.
        for uid in (A, B):
            self.server.rows(uid)["g"] = {"id": "g", "user_id": uid, "name": "x", "updated_at": "1"}
            self.server.settings[uid] = {"user_id": uid}
            self.server.files[f"{uid}/g/cover-1.png"] = b"img"
        self.guest_before = snapshot_tree(self.tmp)

    def tearDown(self):
        self.cloud.wait_idle(5)
        self.cloud.shutdown(timeout=1)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def delete(self):
        results = []
        self.cloud.delete_account(lambda result, error: results.append((result, error)))
        end = time.monotonic() + 10
        while not results and time.monotonic() < end:
            self.cloud.process_events(lambda event: None)
            time.sleep(0.01)
        self.assertTrue(results, "la eliminación debe terminar")
        return results[0]

    def local_a(self):
        return [path for path in snapshot_tree(self.tmp) if A in path]

    def assert_others_intact(self):
        now = snapshot_tree(self.tmp)
        for path, content in self.guest_before.items():
            if A not in path and path != "avilon_cloud.json":
                self.assertEqual(now.get(path), content, f"{path} no debe cambiar")
        self.assertIn(B, self.server.users)
        self.assertEqual(sorted(self.server.rows(B)), ["g"])
        self.assertIn(f"{B}/g/cover-1.png", self.server.files)

    def test_success_removes_remote_then_local_only_for_that_account(self):
        result, error = self.delete()
        self.assertIsNone(error)
        self.assertEqual(result["user_id"], A)
        # Remoto: cuenta, filas y archivos de A.
        self.assertNotIn(A, self.server.users)
        self.assertNotIn(A, self.server.games)
        self.assertNotIn(A, self.server.settings)
        self.assertFalse([k for k in self.server.files if k.startswith(A)])
        self.assertEqual(self.server.function_calls, [(A, {"user_id": A, "confirm": "DELETE_MY_ACCOUNT"})])
        self.assertIn(A, self.cloud.client.user_calls, "se comprueba en Auth que ya no existe")
        # Aún no se ha borrado nada local: eso solo ocurre al confirmar.
        self.assertTrue(self.local_a())
        removed = self.cloud.finish_account_deletion(A)
        self.assertEqual(self.local_a(), [])
        self.assertTrue(any(path.endswith(os.path.join("accounts", A)) for path in removed))
        self.assertFalse(self.cloud.logged_in)
        self.assertEqual(self.cloud.prefs["guest_copy_offered"], [B])
        self.assertNotIn("session", ac._read_json(self.cloud.prefs_file, {}))
        self.assert_others_intact()

    def test_local_cleanup_never_leaves_the_accounts_folder(self):
        with self.assertRaises(ValueError):
            self.cloud.finish_account_deletion("../../etc")
        with self.assertRaises(ValueError):
            self.cloud.finish_account_deletion(None)
        # Un enlace en accounts/ se quita sin seguirlo.
        outside = tempfile.mkdtemp(prefix="avilon_outside_")
        self.addCleanup(shutil.rmtree, outside, True)
        open(os.path.join(outside, "importante.txt"), "w").close()
        link = os.path.join(self.tmp, "accounts", C)
        os.symlink(outside, link)
        self.cloud.finish_account_deletion(C)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.exists(os.path.join(outside, "importante.txt")))
        self.assert_others_intact()

    def check_failure(self, expect_code, partial=False):
        result, error = self.delete()
        self.assertIsNone(result)
        self.assertIsInstance(error, ac.AccountDeletionError)
        self.assertEqual(error.code, expect_code)
        self.assertEqual(error.data_removed, partial)
        self.assertTrue(self.cloud.logged_in, "la sesión se conserva")
        self.assertEqual(snapshot_tree(self.tmp).keys() - {"avilon_cloud.json"},
                         self.guest_before.keys() - {"avilon_cloud.json"}, "no se borra nada local")
        self.assertEqual(self.cloud.deletion_incomplete(A), partial)
        self.assertEqual(self.cloud.sync_blocked(), partial)
        return error

    def test_network_error_keeps_everything(self):
        self.server.down = True
        self.check_failure("network")
        self.assertIn(A, self.server.users)

    def test_function_not_deployed_keeps_everything(self):
        self.server.function_error = ac.CloudError("NOT_FOUND", "Requested function was not found", 404)
        self.check_failure("function_missing")

    def test_server_error_keeps_everything(self):
        self.server.function_error = ac.CloudError("storage_failed", "No se pudieron borrar", 502)
        self.check_failure("storage_failed")
        self.assertEqual(self.server.rows(A)["g"]["name"], "x")

    def test_partial_failure_blocks_sync_of_that_account_until_retried(self):
        self.server.function_partial = "auth_failed"
        self.check_failure("auth_failed", partial=True)
        before = len(self.server.requests)
        self.assertIsNone(self.cloud.request_pull(self.cloud.library_paths(A)[1]))
        self.cloud.request_push([new_game("Nuevo")], SETTINGS)
        self.cloud.wait_idle(2)
        self.assertEqual(self.server.requests[before:], [], "no se sincroniza una cuenta a medio borrar")
        # Persistente (sobrevive a reiniciar AVILON) y solo para esa cuenta.
        reloaded = ac.CloudService(self.tmp)
        self.assertTrue(reloaded.deletion_incomplete(A))
        self.assertFalse(reloaded.deletion_incomplete(B))
        # Repetir la eliminación la completa.
        self.server.function_partial = None
        result, error = self.delete()
        self.assertIsNone(error)
        self.cloud.finish_account_deletion(A)
        self.assertNotIn("deletion_incomplete", self.cloud.prefs)

    def test_lost_reply_after_server_finished_is_confirmed_with_auth(self):
        self.server.drop_reply = True
        result, error = self.delete()
        self.assertIsNone(error, "Auth confirma que la cuenta ya no existe")
        self.assertEqual(result["warning"], "network")

    def test_wrong_answer_is_not_trusted(self):
        with mock.patch.object(DeletionClient, "delete_account", return_value={"deleted": True, "user_id": B}):
            self.check_failure("bad_answer", partial=True)

    def test_auth_still_has_the_user_after_ok_answer(self):
        with mock.patch.object(DeletionClient, "delete_account", return_value={"deleted": True, "user_id": A}):
            self.check_failure("still_exists", partial=True)

    def test_runs_after_the_current_sync_and_never_at_the_same_time(self):
        gate = threading.Event()
        self.server.gate = (r"GET /rest/v1/games\?select=\*", gate)
        self.cloud.request_pull(self.cloud.library_paths(A)[1])
        self.assertTrue(self.server.entered.wait(5))
        results = []
        self.cloud.delete_account(lambda result, error: results.append(error))
        time.sleep(0.2)
        self.assertEqual(self.server.function_calls, [], "espera a la descarga en curso")
        self.cloud.request_push([new_game("Durante")], SETTINGS)   # bloqueada durante la eliminación
        self.assertIsNone(self.cloud._pending_push, "no se programa ninguna subida")
        self.assertIsNone(self.cloud.request_pull(self.cloud.library_paths(A)[1]), "ni descargas")
        self.assertTrue(self.cloud.sync_blocked())
        gate.set()
        end = time.monotonic() + 10
        while not results and time.monotonic() < end:
            self.cloud.process_events(lambda event: None)
            time.sleep(0.01)
        self.assertEqual(results, [None])
        self.assertEqual(self.server.max_active, 1)
        self.assertFalse([r for r in self.server.requests if r[1] == "POST" and "games" in r[2]])

    def test_requires_a_session(self):
        self.cloud.sign_out()
        with self.assertRaises(ac.CloudError):
            self.cloud.delete_account(lambda *_: None)
        self.assertEqual(self.server.function_calls, [])

    def test_texts_exist_in_the_ten_languages(self):
        languages = ("es", "en", "fr", "de", "it", "pt", "nl", "ru", "ja", "zh")
        keys = set(ac.ACCOUNT_DELETION_TEXTS["es"])
        self.assertEqual(sorted(ac.ACCOUNT_DELETION_TEXTS), sorted(languages))
        for language in languages:
            self.assertEqual(set(ac.ACCOUNT_DELETION_TEXTS[language]), keys, language)
            self.assertIn("{email}", ac.cloud_text(language, "delete_account_confirm"))
            self.assertIn("{reason}", ac.cloud_text(language, "delete_account_failed"))
            self.assertIn("{n}", ac.cloud_text(language, "mass_delete_confirm"))
        # Los idiomas sin textos de cuenta propios siguen usando el inglés para el resto.
        self.assertEqual(ac.cloud_text("fr", "menu_logout"), ac.TEXTS["en"]["menu_logout"])


# ---------------------------------------------------------------------------
# 3. Ventana real
# ---------------------------------------------------------------------------
@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class AppDeletionTests(test_profile.ProfileAppTests):
    def setUp(self):
        super().setUp()
        self.server = DeletionServer()
        self.client = DeletionClient(self.server)
        self.cloud.client = self.client
        write_library(self.data_dir, None, ["Sin cuenta"])
        write_library(self.data_dir, B, ["De B"])
        self.server.files[f"{B}/g/cover-1.png"] = b"img"
        self.server.files[f"{A}/g/cover-1.png"] = b"img"
        self.typed = mock.patch.object(Avilon_clean.TypedConfirmDialog, "show", return_value=True)
        self.typed_show = self.typed.start()
        self.addCleanup(self.typed.stop)

    def view(self):
        return self.app.profile_view

    def open_profile(self, uid=A, games=("Hades", "Celeste")):
        app = self.open_app(uid, games=games)
        self.assertTrue(self.wait(lambda: not self.cloud.busy and app.cloud_ready or uid is None))
        app.show_profile_view()
        self.pump(0.3)
        return app

    def wait(self, condition, seconds=6.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if condition():
                return True
            self.pump(0.05)
        return condition()

    def menu_labels(self):
        menubar = self.app.menubar
        return [menubar.entrycget(i, "label") for i in range(menubar.index("end") + 1)]

    def test_profile_without_sync_now_and_with_delete_account(self):
        app = self.open_profile()
        buttons = self.view().buttons
        self.assertNotIn("sync", buttons, "«Sincronizar ahora» ya no está en el perfil")
        # Acciones de la cuenta y edición de la foto/portada del perfil.
        self.assertEqual(sorted(buttons), ["change_banner", "change_photo", "delete_account", "logout"])
        texts = widget_texts(self.view().frame)
        self.assertNotIn("Sincronizar ahora", texts)
        self.assertIn("Eliminar cuenta", texts)
        self.assertIn("ZONA DE PELIGRO", texts)
        self.assertEqual(buttons["delete_account"].kind, "destructive")
        self.assertEqual(buttons["logout"].kind, "danger")
        self.assertIsNotNone(app._periodic_sync_job, "la sincronización automática sigue programada")

    def test_guest_sees_no_delete_account(self):
        self.cloud.prefs["offline_mode"] = True
        self.open_profile(uid=None, games=("Local",))
        self.assertNotIn("delete_account", self.view().buttons)
        self.assertNotIn("Eliminar cuenta", widget_texts(self.view().frame))
        self.assertIsNone(self.view().danger_card)

    def test_menu_bar_has_no_account_menu(self):
        self.open_app(A)
        labels = self.menu_labels()
        self.assertNotIn("Cuenta", labels)
        self.assertEqual(len(labels), 3, labels)
        self.assertEqual(len(self.app.app_menus), 4)
        self.assertNotIn("", labels)
        self.assertTrue(hasattr(self.app, "profile_button"), "el perfil sigue en la barra lateral")

    def test_cancel_first_or_second_confirmation_changes_nothing(self):
        app = self.open_profile()
        local = snapshot_tree(self.data_dir)
        for first, second in ((False, True), (True, False)):
            self.messagebox.askyesno.return_value = first
            self.typed_show.return_value = second
            self.view().buttons["delete_account"].invoke()
            self.pump(0.3)
            self.assertEqual(self.server.function_calls, [])
            self.assertIn(A, self.server.users)
            self.assertTrue(self.cloud.logged_in)
        self.assertEqual(snapshot_tree(self.data_dir).keys(), local.keys())
        self.assertEqual(self.logouts, [])
        self.assertIsNotNone(app._periodic_sync_job)
        message = self.messagebox.askyesno.call_args.args[1]
        self.assertIn("ana@example.invalid", message)
        self.assertIn("No podrás recuperar", message)

    def test_confirm_deletes_everything_and_returns_to_sign_in(self):
        app = self.open_profile()
        self.assertTrue(self.wait(lambda: self.server.names(A) == ["Celeste", "Hades"]))
        self.messagebox.askyesno.return_value = True
        self.view().buttons["delete_account"].invoke()
        self.assertTrue(self.wait(lambda: self.logouts == [True]), "vuelve a la ventana de acceso")
        self.assertEqual(self.typed_show.call_count, 1, "segunda confirmación (escribir el correo)")
        # Remoto.
        self.assertNotIn(A, self.server.users)
        self.assertEqual(self.server.rows(A), {})
        self.assertNotIn(A, self.server.settings)
        self.assertFalse([key for key in self.server.files if key.startswith(A)])
        # Local.
        self.assertFalse([p for p in snapshot_tree(self.data_dir) if A in p])
        self.assertFalse(self.cloud.logged_in)
        self.assertTrue(app._closing)
        self.assertIsNone(app._periodic_sync_job)
        # Lo demás, intacto.
        guest_file, _ = ac.library_paths(self.data_dir, None)
        self.assertEqual([g["name"] for g in ac._read_json(guest_file, [])], ["Sin cuenta"])
        b_file, _ = ac.library_paths(self.data_dir, B)
        self.assertEqual([g["name"] for g in ac._read_json(b_file, [])], ["De B"])
        self.assertIn(f"{B}/g/cover-1.png", self.server.files)
        self.assertIn(B, self.server.users)
        self.messagebox.showinfo.assert_called()

    def test_failure_keeps_local_data_and_resumes_sync(self):
        app = self.open_profile()
        self.assertTrue(self.wait(lambda: self.server.names(A) == ["Celeste", "Hades"]))
        before = snapshot_tree(self.data_dir)
        self.messagebox.askyesno.return_value = True
        self.server.function_error = ac.CloudError("NOT_FOUND", "Requested function was not found", 404)
        self.view().buttons["delete_account"].invoke()
        self.assertTrue(self.wait(lambda: self.messagebox.showerror.called))
        title, message = self.messagebox.showerror.call_args.args[:2]
        self.assertEqual(title, "No se pudo eliminar la cuenta")
        self.assertIn("todavía no tiene activada", message)
        self.assertEqual({k for k in snapshot_tree(self.data_dir) if A in k}, {k for k in before if A in k})
        self.assertTrue(self.cloud.logged_in)
        self.assertEqual(self.logouts, [])
        self.assertIsNotNone(app._periodic_sync_job, "la sincronización se reanuda")
        self.assertIsNone(app._account_deletion)
        # Y sigue sincronizando con normalidad.
        app.games.append(new_game("Tras el error"))
        app.save_games()
        self.assertTrue(self.wait(lambda: "Tras el error" in self.server.names(A)))

    def test_button_is_disabled_while_deleting(self):
        app = self.open_profile()
        self.assertTrue(self.wait(lambda: not self.cloud.busy))
        gate = threading.Event()
        self.server.gate = ("function", gate)
        self.messagebox.askyesno.return_value = True
        self.view().buttons["delete_account"].invoke()
        self.assertTrue(self.server.entered.wait(5))
        self.pump(0.2)
        button = self.view().buttons["delete_account"]
        self.assertIsNone(button.command)
        self.assertIn("Eliminando cuenta…", widget_texts(self.view().frame))
        self.assertIsNone(app._periodic_sync_job, "sin sincronización durante la eliminación")
        button.invoke()   # no hace nada
        gate.set()
        self.assertTrue(self.wait(lambda: self.logouts == [True]))
        self.assertEqual(len(self.server.function_calls), 1)

    def test_held_mass_deletions_are_confirmed_once(self):
        app = self.open_app(A, games=[f"Juego {i}" for i in range(12)])
        self.assertTrue(self.wait(lambda: len(self.server.rows(A)) == 12))
        self.messagebox.askyesno.return_value = False
        for game in list(app.games):
            self.cloud.mark_deleted(game, A)
        app.games.clear()
        app.save_games()
        self.assertTrue(self.wait(lambda: self.messagebox.askyesno.called))
        self.assertEqual(len(self.server.rows(A)), 12, "retenidos hasta confirmar")
        self.assertIn("12", self.messagebox.askyesno.call_args.args[1])
        app.push_to_cloud()
        self.pump(0.5)
        self.assertEqual(self.messagebox.askyesno.call_count, 1, "no se vuelve a preguntar")
        app._held_deletions_asked = None   # el usuario lo vuelve a intentar y dice que sí
        self.messagebox.askyesno.return_value = True
        app.push_to_cloud()
        self.assertTrue(self.wait(lambda: len(self.server.rows(A)) == 0))


def load_tests(loader, tests, pattern):
    """Solo las pruebas de este módulo (AppDeletionTests hereda la base de test_profile,
    cuyas pruebas ya se ejecutan allí)."""
    suite = unittest.TestSuite()
    for case in (EdgeFunctionTests, CloudDeletionTests, AppDeletionTests):
        names = [name for name in loader.getTestCaseNames(case) if name in vars(case)]
        suite.addTests(case(name) for name in names)
    return suite


if __name__ == "__main__":
    unittest.main()
