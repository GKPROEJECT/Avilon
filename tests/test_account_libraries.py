"""Bibliotecas independientes por cuenta y protección contra borrados.

Incidente reproducido (11/12/2026): la biblioteca local era única para todo el
equipo.  Al pasar de la cuenta A a la B y volver a A, la fusión daba por
"borrados sin conexión" los juegos de A que no estaban en la lista local (que
era la de B) y la subida los eliminaba de la nube de A.

Todo es local: un Supabase simulado con varias cuentas que imita RLS (cada
token solo ve y modifica las filas de su usuario).  Sin red, sin cuentas
reales y sin tocar Supabase.

Ejecutar desde la raíz del proyecto:
    python -m unittest tests.test_account_libraries -v
"""
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import avilon_cloud as ac  # noqa: E402

try:
    import Avilon_clean  # noqa: E402
except Exception as error:  # pragma: no cover - entorno sin dependencias de la app
    Avilon_clean = None
    IMPORT_ERROR = error

A = "aaaaaaaa-1111-4111-8111-111111111111"
B = "bbbbbbbb-2222-4222-8222-222222222222"
SETTINGS = {"language": "es", "theme": "slate", "keybinds": {}}


# ---------------------------------------------------------------------------
# Supabase simulado con varias cuentas
# ---------------------------------------------------------------------------
class MultiServer:
    def __init__(self):
        self.games = {}            # uid -> {id: fila}
        self.files = {}            # clave -> bytes
        self.deletes = []          # (uid, [ids]) de cada DELETE de filas
        self.file_deletes = []     # (uid, [claves]) de cada borrado de ficheros
        self.requests = []         # (uid, método, ruta)
        self.gate = None           # threading.Event: bloquea la primera petición de juegos

    def rows(self, uid):
        return self.games.setdefault(uid, {})


class MultiClient(ac.SupabaseClient):
    def __init__(self, server):
        super().__init__("http://fake.local", "sb_publishable_test")
        self.server = server

    @staticmethod
    def uid_of(token):
        match = re.match(r"^t:([0-9a-f-]{36})$", token or "")
        if not match:
            raise ac.CloudError("bad_jwt", "JWT inválido", 401)
        return match.group(1)

    def request(self, method, path, token=None, body=None, raw=None, headers=None,
                content_type=None, timeout=0, expect_json=True):
        server = self.server
        if path.startswith("/auth/v1/logout"):
            return None
        uid = self.uid_of(token)
        server.requests.append((uid, method, path.split("?")[0]))
        if path.startswith("/rest/v1/games"):
            if server.gate is not None:
                gate, server.gate = server.gate, None
                gate.wait(5)
            rows = server.rows(uid)
            if method == "GET":
                return [dict(row) for row in rows.values()]
            if method == "POST":
                for row in body:  # RLS: with check (auth.uid() = user_id)
                    if row.get("user_id") != uid:
                        raise ac.CloudError("42501", "new row violates row-level security policy", 403)
                for row in body:
                    rows[row["id"]] = dict(row)
                return None
            if method == "DELETE":
                query = urllib.parse.parse_qs(path.split("?", 1)[1])
                ids = re.search(r"in\.\((.*)\)", query["id"][0]).group(1).split(",")
                if "user_id" in query:
                    assert query["user_id"][0] == f"eq.{uid}", "DELETE con filtro de otra cuenta"
                server.deletes.append((uid, ids))
                for game_id in ids:
                    rows.pop(game_id, None)  # RLS: solo las del dueño del token
                return None
        if path.startswith("/rest/v1/user_settings"):
            return [] if method == "GET" else None
        if path.startswith("/storage/v1/object/avilon-media/"):
            key = urllib.parse.unquote(path.split("avilon-media/", 1)[1])
            if not key.startswith(uid + "/"):
                raise ac.CloudError("403", "carpeta de otra cuenta", 403)
            server.files[key] = raw
            return None
        if method == "DELETE" and path == "/storage/v1/object/avilon-media":
            keys = list(body["prefixes"])
            assert all(key.startswith(uid + "/") for key in keys), "borrado de ficheros de otra cuenta"
            server.file_deletes.append((uid, keys))
            for key in keys:
                server.files.pop(key, None)
            return None
        raise AssertionError(f"Petición no simulada: {method} {path}")

    def download(self, token, key):
        uid = self.uid_of(token)
        if not key.startswith(uid + "/"):
            raise ac.CloudError("403", "carpeta de otra cuenta", 403)
        return self.server.files[key]


def login(cloud, uid):
    cloud.prefs["session"] = {
        "access_token": f"t:{uid}", "refresh_token": f"r:{uid}", "expires_at": time.time() + 3600,
        "user": {"id": uid, "email": f"{uid[:4]}@example.invalid", "user_metadata": {}},
    }


def sha_file(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def tree_digest(root):
    """Huella de todos los ficheros de una carpeta (rutas relativas + contenido)."""
    digest = {}
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            digest[os.path.relpath(path, root)] = sha_file(path)
    return digest


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_accounts_")
        self.server = MultiServer()
        self.services = []

    def tearDown(self):
        for cloud in self.services:
            if cloud._retry_timer:
                cloud._retry_timer.cancel()
            cloud.wait_idle(5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def service(self, name="pc"):
        data_dir = os.path.join(self.tmp, name)
        os.makedirs(data_dir, exist_ok=True)
        cloud = ac.CloudService(data_dir)
        cloud.client = MultiClient(self.server)
        self.services.append(cloud)
        return cloud

    @staticmethod
    def game(name, images_dir=None, cover=b""):
        game = {"name": name, "image_path": "", "map_type": "url", "map_content": "https://example.invalid/map",
                "favorite": False, "tasks": [], "description": "", "date_added": "2026-01-01",
                "total_play_time": 0, "last_opened_at": None}
        if cover and images_dir:
            os.makedirs(images_dir, exist_ok=True)
            path = os.path.join(images_dir, f"{name}.png")
            with open(path, "wb") as handle:
                handle.write(cover)
            game["image_path"] = path
        ac.ensure_game_ids([game])
        return game

    @staticmethod
    def run_jobs(cloud):
        assert cloud.wait_idle(10), "el hilo de sincronización no terminó"
        events = []
        cloud.process_events(events.append)
        return events

    def sync(self, cloud, games, images_dir):
        """Ciclo completo como lo hace la app: descargar, fusionar y subir."""
        user_id = cloud.user_id
        cloud.request_pull(images_dir)
        pulled = [event for event in self.run_jobs(cloud) if event[0] == "pulled"]
        self.assertTrue(pulled, "el pull falló")
        _, uid, rows, files, _ = pulled[0]
        self.assertEqual(uid, user_id)
        merged = cloud.merge(games, rows, files, user_id=uid)
        ac.ensure_game_ids(merged)
        cloud.request_push(merged, SETTINGS)
        self.run_jobs(cloud)
        return merged

    def names(self, games):
        return sorted(game["name"] for game in games)


# ---------------------------------------------------------------------------
# Servicio de nube: cambios de cuenta, marcas de borrado y protecciones
# ---------------------------------------------------------------------------
class CloudAccountTests(Base):
    def setUp(self):
        super().setUp()
        self.cloud = self.service()
        self.images_a = ac.library_paths(self.cloud.data_dir, A)[1]
        self.images_b = ac.library_paths(self.cloud.data_dir, B)[1]

    def seed_a(self):
        login(self.cloud, A)
        games = [self.game("Elden", self.images_a, b"ELDEN"), self.game("Hades")]
        games = self.sync(self.cloud, games, self.images_a)
        self.assertEqual(len(self.server.rows(A)), 2)
        return games

    def test_incident_a_b_a_never_deletes(self):
        """Escenario exacto del incidente, con la biblioteca de A vacía al volver."""
        self.seed_a()
        self.cloud.sign_out()
        login(self.cloud, B)
        self.sync(self.cloud, [], self.images_b)       # B nueva
        self.cloud.sign_out()
        login(self.cloud, A)
        # Lo que ocurría antes: la lista local era la de B (vacía).
        restored = self.sync(self.cloud, [], self.images_a)
        self.assertEqual(self.server.deletes, [], "cambiar de cuenta no debe enviar ningún DELETE")
        self.assertEqual(self.server.file_deletes, [])
        self.assertEqual(self.names(restored), ["Elden", "Hades"], "A recupera sus juegos de la nube")
        self.assertEqual(len(self.server.rows(A)), 2)

    def test_local_list_of_other_account_is_not_a_deletion(self):
        """Aunque la app pasara por error la lista de B a la cuenta A, nada se borra de A."""
        self.seed_a()
        self.cloud.sign_out()
        login(self.cloud, B)
        games_b = self.sync(self.cloud, [self.game("Celeste")], self.images_b)
        self.cloud.sign_out()
        login(self.cloud, A)
        self.sync(self.cloud, games_b, self.images_a)
        self.assertEqual(self.server.deletes, [])
        self.assertIn("Elden", [r["name"] for r in self.server.rows(A).values()])
        self.assertIn("Hades", [r["name"] for r in self.server.rows(A).values()])

    def test_explicit_delete_only_removes_that_game_of_that_account(self):
        games_a = self.seed_a()
        self.cloud.sign_out()
        login(self.cloud, B)
        self.sync(self.cloud, [self.game("Celeste")], self.images_b)
        self.cloud.sign_out()
        login(self.cloud, A)
        hades = next(g for g in games_a if g["name"] == "Hades")
        self.assertTrue(self.cloud.mark_deleted(hades))
        remaining = [g for g in games_a if g is not hades]
        self.sync(self.cloud, remaining, self.images_a)
        self.assertEqual(self.server.deletes, [(A, [hades["id"]])])
        self.assertEqual([r["name"] for r in self.server.rows(A).values()], ["Elden"])
        self.assertEqual([r["name"] for r in self.server.rows(B).values()], ["Celeste"])
        self.assertEqual(self.cloud.tombstones(A), {}, "la marca se retira tras borrar en la nube")

    def test_tombstone_of_never_synced_game_is_dropped(self):
        login(self.cloud, A)
        local_only = self.game("Borrador")
        self.cloud.mark_deleted(local_only)
        self.sync(self.cloud, [], self.images_a)
        self.assertEqual(self.server.deletes, [])
        self.assertEqual(self.cloud.tombstones(A), {})

    def test_mass_delete_is_held_until_confirmed(self):
        login(self.cloud, A)
        games = self.sync(self.cloud, [self.game(f"J{i:02d}") for i in range(12)], self.images_a)
        for game in games[:11]:
            self.cloud.mark_deleted(game)
        kept = games[11:]
        self.sync(self.cloud, kept, self.images_a)
        self.assertEqual(self.server.deletes, [], "más de 10 borrados a la vez se retienen")
        self.assertEqual(len(self.server.rows(A)), 12)
        self.assertEqual(sum(1 for i in self.cloud.issues if i.get("reason") == "mass_delete"), 11)
        # «Sincronizar ahora» confirma
        self.cloud.request_pull(self.images_a, retry_failed=True)
        pulled = [e for e in self.run_jobs(self.cloud) if e[0] == "pulled"][0]
        merged = self.cloud.merge(kept, pulled[2], pulled[3], user_id=A)
        self.assertEqual(len(merged), 1, "los juegos marcados no reaparecen")
        self.cloud.request_push(merged, SETTINGS)
        self.run_jobs(self.cloud)
        self.assertEqual(len(self.server.deletes), 1)
        self.assertEqual(len(self.server.rows(A)), 1)

    def test_cloud_losing_most_games_does_not_remove_them_here(self):
        login(self.cloud, A)
        games = self.sync(self.cloud, [self.game("Uno"), self.game("Dos"), self.game("Tres")], self.images_a)
        self.server.rows(A).clear()   # p. ej. la nube perdió los datos
        merged = self.sync(self.cloud, games, self.images_a)
        self.assertEqual(self.names(merged), ["Dos", "Tres", "Uno"], "no se quitan de este equipo")
        self.assertEqual(len(self.server.rows(A)), 0, "ni se vuelven a subir solos")
        self.assertEqual(sum(1 for i in self.cloud.issues if i.get("reason") == "cloud_missing"), 3)
        self.assertEqual(self.server.deletes, [])

    def test_single_deletion_elsewhere_still_propagates(self):
        login(self.cloud, A)
        games = self.sync(self.cloud, [self.game("Uno"), self.game("Dos"), self.game("Tres")], self.images_a)
        first = next(iter(self.server.rows(A)))
        self.server.rows(A).pop(first)   # borrado desde la web u otro equipo
        merged = self.sync(self.cloud, games, self.images_a)
        self.assertEqual(len(merged), 2)
        self.assertNotIn(first, [g["id"] for g in merged])

    def test_queued_push_is_dropped_after_switching_account(self):
        games = self.seed_a()
        requests_before = len(self.server.requests)
        games.append(self.game("Nuevo"))
        self.cloud._idle.clear()
        with self.cloud._pending_lock:
            self.cloud._pending_push = (games, ac.settings_canonical(SETTINGS), A)
        login(self.cloud, B)                      # la sesión cambia antes de que corra la tarea
        self.cloud._push_job()
        self.cloud._idle.set()
        self.assertEqual(len(self.server.requests), requests_before, "no se envía nada con el token de B")
        self.assertEqual(self.server.rows(B), {})

    def test_push_running_when_account_changes_stops_before_next_request(self):
        games = self.seed_a()
        games[0]["description"] = "editado"
        games.append(self.game("Nuevo"))
        self.server.gate = gate = threading.Event()
        self.cloud.request_push(games, SETTINGS)
        deadline = time.time() + 5
        while not self.server.requests or self.server.requests[-1][2] != "/rest/v1/games":
            if time.time() > deadline:
                self.fail("la subida no llegó al servidor")
            time.sleep(0.01)
        login(self.cloud, B)                      # cambio de cuenta en mitad de la subida
        gate.set()
        self.run_jobs(self.cloud)
        self.assertFalse([r for r in self.server.requests if r[0] == B], "ninguna petición con el token de B")
        self.assertEqual(self.server.rows(B), {})
        self.assertEqual(self.server.deletes, [])

    def test_state_files_are_per_account(self):
        self.seed_a()
        self.cloud.sign_out()
        login(self.cloud, B)
        self.sync(self.cloud, [self.game("Celeste")], self.images_b)
        self.assertEqual(len(self.cloud.load_state(A)["games"]), 2)
        self.assertEqual(len(self.cloud.load_state(B)["games"]), 1)


# ---------------------------------------------------------------------------
# Migración desde la biblioteca compartida
# ---------------------------------------------------------------------------
class MigrationTests(Base):
    def make_shared_install(self, owner=A):
        data_dir = os.path.join(self.tmp, "datos")
        images = os.path.join(data_dir, "game_images")
        os.makedirs(images)
        cover = os.path.join(images, "elden.png")
        with open(cover, "wb") as handle:
            handle.write(b"PNG-ELDEN")
        games = [{"id": "11111111-0000-4000-8000-000000000001", "name": "Elden", "image_path": cover,
                  "map_type": "url", "map_content": "https://x"}]
        with open(os.path.join(data_dir, "avilon_games.json"), "w", encoding="utf-8") as handle:
            json.dump(games, handle)
        prefs = {"session": {"access_token": "secreto"}}
        if owner:
            prefs["library_owner"] = owner
        os.makedirs(os.path.join(data_dir, "cloud"))
        with open(os.path.join(data_dir, "cloud", f"sync_{A}.json"), "w") as handle:
            json.dump({"games": {games[0]["id"]: {"hash": "x"}}}, handle)
        with open(os.path.join(data_dir, "avilon_cloud.json"), "w") as handle:
            json.dump(prefs, handle)
        return data_dir, prefs

    def test_backup_first_originals_untouched_and_owner_copy(self):
        data_dir, prefs = self.make_shared_install()
        before = tree_digest(data_dir)
        report = ac.migrate_shared_library(data_dir, prefs, now=1765400000)
        after = tree_digest(data_dir)
        for path, digest in before.items():
            self.assertEqual(after.get(path), digest, f"{path} no debe cambiar ni desaparecer")
        backup = report["backup"]
        self.assertTrue(os.path.isdir(backup))
        self.assertEqual(os.stat(backup).st_mode & 0o777, 0o700)
        backed = tree_digest(backup)
        for path, digest in before.items():
            self.assertEqual(backed.get(path), digest, f"{path} debe estar en la copia")
        self.assertIn("LEEME.json", backed)
        owner_file, _ = ac.library_paths(data_dir, A)
        with open(owner_file, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)[0]["name"], "Elden")
        self.assertEqual(prefs["libraries_version"], ac.LIBRARIES_VERSION)
        self.assertEqual(prefs["library_owner"], A, "se conserva para poder deshacer")

    def test_runs_once(self):
        data_dir, prefs = self.make_shared_install()
        self.assertIsNotNone(ac.migrate_shared_library(data_dir, prefs))
        self.assertIsNone(ac.migrate_shared_library(data_dir, prefs))
        self.assertEqual(len(os.listdir(os.path.join(data_dir, "backups"))), 1)

    def test_existing_account_library_is_never_overwritten(self):
        data_dir, prefs = self.make_shared_install()
        owner_file, _ = ac.library_paths(data_dir, A)
        os.makedirs(os.path.dirname(owner_file))
        with open(owner_file, "w") as handle:
            json.dump([{"name": "Ya existía"}], handle)
        ac.migrate_shared_library(data_dir, prefs)
        with open(owner_file) as handle:
            self.assertEqual(json.load(handle), [{"name": "Ya existía"}])

    def test_without_owner_root_stays_guest(self):
        data_dir, prefs = self.make_shared_install(owner=None)
        report = ac.migrate_shared_library(data_dir, prefs)
        self.assertIsNone(report["copied_to"])
        self.assertFalse(os.path.exists(os.path.join(data_dir, "accounts")))

    def test_fresh_install_creates_no_backup(self):
        data_dir = os.path.join(self.tmp, "nuevo")
        os.makedirs(data_dir)
        prefs = {}
        report = ac.migrate_shared_library(data_dir, prefs)
        self.assertIsNone(report["backup"])
        self.assertFalse(os.path.exists(os.path.join(data_dir, "backups")))

    def test_account_paths_reject_traversal(self):
        for bad in ("../x", "aaaaaaaa-1111-4111-8111-111111111111/../..", "", "x"):
            with self.assertRaises(ValueError):
                ac.library_paths(self.tmp, bad)


# ---------------------------------------------------------------------------
# La aplicación real (AvalonGameManager) cambiando de cuenta
# ---------------------------------------------------------------------------
@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class ManagerAccountTests(Base):
    def setUp(self):
        super().setUp()
        self.cloud = self.service("app")
        self.data_dir = self.cloud.data_dir
        guest_file, guest_images = ac.library_paths(self.data_dir)
        os.makedirs(guest_images)
        self.guest_games = [self.game("Sin cuenta 1", guest_images, b"GUEST1"), self.game("Sin cuenta 2")]
        with open(guest_file, "w", encoding="utf-8") as handle:
            json.dump(self.guest_games, handle)
        self.guest_file, self.guest_images = guest_file, guest_images
        self.answers = []      # respuestas a messagebox.askyesno, en orden
        self.asked = []
        patcher = mock.patch.object(Avilon_clean, "messagebox")
        self.messagebox = patcher.start()
        self.addCleanup(patcher.stop)
        self.messagebox.askyesno.side_effect = self.ask
        self.app = self.make_app()

    def ask(self, title, message, **_):
        self.asked.append(message)
        return self.answers.pop(0) if self.answers else False

    def make_app(self):
        manager = Avilon_clean.AvalonGameManager
        app = manager.__new__(manager)
        app.root = None
        app.cloud = self.cloud
        app.base_dir = self.data_dir
        app.current_language = "es"
        app.current_theme = "slate"
        app.keybinds = {}
        app.cloud_ready = False
        app.get_text = lambda key: key
        for name in ("refresh_games_display", "update_account_chip", "save_config"):
            setattr(app, name, lambda *a, **k: None)
        self.cloud.prepare_libraries()
        app.library_user = app._session_account()
        app.games_file, app.images_dir = self.cloud.library_paths(app.library_user)
        os.makedirs(app.images_dir, exist_ok=True)
        app.games = app.load_games()
        return app

    def pump(self):
        """Ejecutar las tareas de la nube y entregar sus eventos a la app (como el bucle de Tk)."""
        for _ in range(4):
            assert self.cloud.wait_idle(10)
            self.cloud.process_events(self.app._handle_cloud_event)

    def login(self, uid):
        login(self.cloud, uid)
        self.app._on_login_success()
        self.pump()

    def logout(self):
        self.answers.insert(0, True)    # confirmar «Cerrar sesión»
        self.app.logout_cloud()
        self.pump()

    def add(self, name, cover=b""):
        game = self.game(name, self.app.images_dir, cover)
        self.app.games.append(game)
        self.app.save_games()
        self.pump()
        return game

    def delete(self, name):
        game = next(g for g in self.app.games if g["name"] == name)
        self.answers.insert(0, True)    # confirmar el borrado
        self.app.delete_game(game)
        self.pump()

    def shown(self):
        return self.names(self.app.games)

    def test_switching_accounts_keeps_each_library_isolated(self):
        guest_before = sha_file(self.guest_file)
        guest_images_before = tree_digest(self.guest_images)
        # 1. Cuenta A: no copia la biblioteca sin cuenta, añade sus juegos.
        self.answers = [False]
        self.login(A)
        self.assertEqual(self.shown(), [])
        self.add("Elden", b"ELDEN")
        self.add("Hades")
        self.assertEqual(len(self.server.rows(A)), 2)
        # 2. Cierra sesión: vuelve la biblioteca sin cuenta, intacta.
        self.logout()
        self.assertEqual(self.shown(), ["Sin cuenta 1", "Sin cuenta 2"])
        self.assertEqual(sha_file(self.guest_file), guest_before)
        # 3. Cuenta B: solo ve sus juegos.
        self.answers = [False]
        self.login(B)
        self.assertEqual(self.shown(), [])
        self.add("Celeste")
        self.assertEqual([r["name"] for r in self.server.rows(B).values()], ["Celeste"])
        self.assertEqual(len(self.server.rows(A)), 2, "A no cambia")
        # 4. Vuelve A: reaparecen sus juegos, sin preguntas de «otra cuenta».
        self.logout()
        self.login(A)
        self.assertEqual(self.shown(), ["Elden", "Hades"])
        self.assertFalse(any("otra cuenta" in q or "another" in q for q in self.asked))
        # 5. En ningún momento se envió un DELETE ni se borró un fichero de la nube.
        self.assertEqual(self.server.deletes, [])
        self.assertEqual(self.server.file_deletes, [])
        self.assertEqual(sha_file(self.guest_file), guest_before)
        self.assertEqual(tree_digest(self.guest_images), guest_images_before)
        elden = next(g for g in self.app.games if g["name"] == "Elden")
        with open(elden["image_path"], "rb") as handle:
            self.assertEqual(handle.read(), b"ELDEN")

    def test_changes_in_one_account_never_reach_the_other(self):
        self.answers = [False]
        self.login(A)
        self.add("Elden")
        self.add("Hades")
        self.logout()
        self.answers = [False]
        self.login(B)
        self.add("Celeste")
        self.logout()
        self.login(A)
        self.add("Nuevo de A")
        self.app.games[0]["description"] = "editado en A"
        self.app.save_games()
        self.pump()
        hades_id = next(g["id"] for g in self.app.games if g["name"] == "Hades")
        self.delete("Hades")
        self.assertEqual(self.server.deletes, [(A, [hades_id])], "solo ese juego y solo en A")
        self.assertEqual([r["name"] for r in self.server.rows(B).values()], ["Celeste"])
        self.logout()
        self.login(B)
        self.assertEqual(self.shown(), ["Celeste"])
        self.assertEqual(sorted(r["name"] for r in self.server.rows(A).values()), ["Elden", "Nuevo de A"])

    def test_delete_while_logged_out_never_touches_cloud(self):
        self.answers = [False]
        self.login(A)
        self.add("Elden")
        self.logout()
        self.delete("Sin cuenta 2")
        self.assertEqual(self.shown(), ["Sin cuenta 1"])
        self.assertEqual(self.cloud.tombstones(A), {})
        self.login(A)
        self.assertEqual(self.shown(), ["Elden"])
        self.assertEqual(self.server.deletes, [])

    def test_guest_library_keeps_working_offline_without_account(self):
        self.assertIsNone(self.app.library_user)
        self.assertEqual(self.shown(), ["Sin cuenta 1", "Sin cuenta 2"])
        self.add("Sin cuenta 3")
        self.delete("Sin cuenta 1")
        with open(self.guest_file, encoding="utf-8") as handle:
            self.assertEqual(sorted(g["name"] for g in json.load(handle)), ["Sin cuenta 2", "Sin cuenta 3"])
        self.assertEqual(self.server.requests, [], "sin cuenta no hay ninguna petición a la nube")

    def test_copying_guest_library_is_explicit_and_a_copy(self):
        guest_before = sha_file(self.guest_file)
        self.answers = [True]                     # sí, copiar a la cuenta
        self.login(A)
        self.assertEqual(self.shown(), ["Sin cuenta 1", "Sin cuenta 2"])
        guest_ids = {g["id"] for g in self.guest_games}
        self.assertFalse(guest_ids & {g["id"] for g in self.app.games}, "las copias tienen ids nuevos")
        copied = next(g for g in self.app.games if g["name"] == "Sin cuenta 1")
        self.assertTrue(copied["image_path"].startswith(self.app.images_dir), "imagen copiada a la cuenta")
        self.assertEqual(sha_file(copied["image_path"]), sha_file(self.guest_games[0]["image_path"]))
        self.assertTrue(os.path.exists(self.guest_games[0]["image_path"]), "la original sigue en su sitio")
        self.assertEqual(len(self.server.rows(A)), 2)
        self.assertEqual(sha_file(self.guest_file), guest_before)
        # No se vuelve a preguntar a la misma cuenta.
        self.logout()
        asked = len(self.asked)
        self.login(A)
        self.assertEqual(len(self.asked), asked)

    def test_migrated_owner_library_gets_its_images_copied(self):
        """Biblioteca compartida antigua de A -> se abre como biblioteca de A sin tocar la original."""
        prefs = self.cloud.prefs
        prefs.pop("libraries_version", None)
        prefs["library_owner"] = A
        shutil.rmtree(os.path.join(self.data_dir, "accounts"), ignore_errors=True)
        ac.migrate_shared_library(self.data_dir, prefs)
        self.answers = [False]
        self.login(A)
        self.assertEqual(self.shown(), ["Sin cuenta 1", "Sin cuenta 2"])
        first = next(g for g in self.app.games if g["name"] == "Sin cuenta 1")
        self.assertTrue(first["image_path"].startswith(self.app.images_dir))
        self.assertTrue(os.path.exists(self.guest_games[0]["image_path"]))
        self.assertEqual(self.server.deletes, [])


if __name__ == "__main__":
    unittest.main()
