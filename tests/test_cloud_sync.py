"""Pruebas de la sincronización en la nube de AVILON contra un Supabase simulado.

No usan la red ni la cuenta real: el cliente HTTP se sustituye por un servidor
en memoria al que se le pueden inyectar fallos.

Ejecutar desde la raíz del proyecto:
    python -m unittest discover -s tests -v
"""

import hashlib
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import avilon_cloud as ac  # noqa: E402

UID = "11111111-1111-1111-1111-111111111111"
SETTINGS = {"language": "es", "theme": "slate", "keybinds": {}}


class FakeServer:
    """Estado del Supabase simulado + fallos inyectables."""

    def __init__(self):
        self.games = {}
        self.settings = {}
        self.files = {}
        self.uploads = []           # claves subidas (en orden)
        self.refresh_calls = 0
        self.refresh_error = None   # CloudError a lanzar al renovar el token
        self.upload_error = None    # f(key, data) -> CloudError | None
        self.row_error = None       # f(row) -> CloudError | None
        self.settings_error = None  # CloudError al guardar ajustes
        self.down = False           # simula falta de conexión
        self.downloads = []         # claves descargadas (intentos)
        self.download_error = None  # f(key) -> CloudError | None


class FakeClient(ac.SupabaseClient):
    def __init__(self, server):
        super().__init__("http://fake.local", "sb_publishable_test")
        self.server = server

    def request(self, method, path, token=None, body=None, raw=None, headers=None,
                content_type=None, timeout=0, expect_json=True):
        server = self.server
        if server.down:
            raise ac.CloudError("network", "Connection refused")
        if path.startswith("/auth/v1/token?grant_type=refresh_token"):
            server.refresh_calls += 1
            if server.refresh_error:
                raise server.refresh_error
            return {"access_token": f"t{server.refresh_calls}", "refresh_token": f"r{server.refresh_calls}",
                    "expires_in": 3600, "user": {"id": UID, "email": "a@b.c"}}
        if path.startswith("/rest/v1/games"):
            if method == "GET":
                return [dict(row) for row in server.games.values()]
            if method == "POST":
                for row in body:  # un lote se acepta o se rechaza entero, como en Postgres
                    error = server.row_error and server.row_error(row)
                    if error:
                        raise error
                for row in body:
                    server.games[row["id"]] = dict(row)
                return None
            if method == "DELETE":
                for game_id in re.search(r"in\.\((.*)\)", path).group(1).split(","):
                    server.games.pop(game_id, None)
                return None
        if path.startswith("/rest/v1/user_settings"):
            if method == "GET":
                return [server.settings] if server.settings else []
            if server.settings_error:
                raise server.settings_error
            server.settings = dict(body)
            return None
        if path.startswith("/storage/v1/object/avilon-media/"):
            key = urllib.parse.unquote(path.split("avilon-media/", 1)[1])
            error = server.upload_error and server.upload_error(key, raw)
            if error:
                raise error
            server.uploads.append(key)
            server.files[key] = raw
            return None
        if method == "DELETE" and path == "/storage/v1/object/avilon-media":
            for key in body["prefixes"]:
                server.files.pop(key, None)
            return None
        raise AssertionError(f"Petición no simulada: {method} {path}")

    def download(self, token, key):
        if self.server.down:
            raise ac.CloudError("network", "Connection refused")
        self.server.downloads.append(key)
        error = self.server.download_error and self.server.download_error(key)
        if error:
            raise error
        if key not in self.server.files:
            raise ac.CloudError("not_found", "Object not found", 400)
        return self.server.files[key]


class CloudTestCase(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.tmp = tempfile.mkdtemp(prefix="avilon_test_")
        self.devices = []

    def tearDown(self):
        for device in self.devices:
            if device._retry_timer:
                device._retry_timer.cancel()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- utilidades ----------------------------------------------------------
    def device(self, name="pc", expires_in=3600):
        data_dir = os.path.join(self.tmp, name)
        images = os.path.join(data_dir, "game_images")
        os.makedirs(images)
        cloud = ac.CloudService(data_dir)
        cloud.client = FakeClient(self.server)
        cloud.prefs["session"] = {
            "access_token": "t0", "refresh_token": "r0", "expires_at": time.time() + expires_in,
            "user": {"id": UID, "email": "a@b.c", "user_metadata": {"username": "tester"}},
        }
        cloud.images_dir = images
        self.devices.append(cloud)
        return cloud

    @staticmethod
    def write(path, data):
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    @staticmethod
    def run_jobs(cloud):
        assert cloud.wait_idle(10), "el hilo de sincronización no terminó"
        events = []
        cloud.process_events(events.append)
        return events

    def pull_merge(self, cloud, games, retry_failed=False):
        cloud.request_pull(cloud.images_dir, retry_failed=retry_failed)
        events = self.run_jobs(cloud)
        pulled = [event for event in events if event[0] == "pulled"]
        self.assertTrue(pulled, f"el pull falló: {events}")
        merged = cloud.merge(games, pulled[0][2], pulled[0][3])
        ac.ensure_game_ids(merged)
        return merged

    def push(self, cloud, games, settings=SETTINGS):
        cloud.request_push(games, settings)
        return self.run_jobs(cloud)

    def game(self, name, cover=None, map_path=None, url=None, **extra):
        game = {
            "name": name, "image_path": cover or "",
            "map_type": "url" if url else "image", "map_content": url or (map_path or ""),
            "favorite": False, "tasks": [], "description": "", "date_added": "2026-01-01",
            "total_play_time": 0, "last_opened_at": None,
        }
        game.update(extra)
        ac.ensure_game_ids([game])
        return game


class SyncTests(CloudTestCase):
    """Comportamiento ya existente (regresión)."""

    def test_full_cycle_between_two_devices(self):
        a = self.device("a")
        cover = self.write(os.path.join(a.images_dir, "c.png"), b"COVER")
        mapf = self.write(os.path.join(a.images_dir, "m.png"), b"MAP")
        games = [
            self.game("Elden", cover, mapf, favorite=True, tasks=[{"text": "Boss", "done": False}]),
            self.game("Hollow", url="https://map"),
        ]
        games = self.pull_merge(a, games)
        self.assertIn(("status", "synced"), self.push(a, games))
        self.assertEqual(len(self.server.games), 2)
        self.assertEqual(len(self.server.files), 2)

        b = self.device("b")
        games_b = self.pull_merge(b, [])
        elden = next(g for g in games_b if g["name"] == "Elden")
        with open(elden["image_path"], "rb") as handle:
            self.assertEqual(handle.read(), b"COVER")
        self.assertEqual(elden["tasks"], [{"text": "Boss", "done": False}])
        self.push(b, games_b)
        self.assertEqual(len(self.server.uploads), 2, "B no debe volver a subir las imágenes")

        # edición en A -> B
        games[0]["tasks"][0]["done"] = True
        games[0]["image_path"] = self.write(os.path.join(a.images_dir, "c2.png"), b"COVER2")
        self.push(a, games)
        self.assertEqual(len(self.server.files), 2, "la carátula antigua debe borrarse")
        games_b = self.pull_merge(b, games_b)
        elden = next(g for g in games_b if g["name"] == "Elden")
        self.assertTrue(elden["tasks"][0]["done"])

        # borrado sin conexión en B -> se propaga.  El borrado es explícito
        # (delete_game deja una marca): que falte en la lista no basta.
        b.mark_deleted(next(g for g in games_b if g["name"] == "Hollow"))
        games_b = [g for g in games_b if g["name"] != "Hollow"]
        games_b = self.pull_merge(b, games_b)
        self.assertEqual(len(games_b), 1, "un borrado local no debe resucitar")
        self.push(b, games_b)
        self.assertEqual(len(self.server.games), 1)
        self.assertEqual(len(self.pull_merge(a, games)), 1)

    def test_settings_restored_on_new_device(self):
        a = self.device("a")
        a_games = self.pull_merge(a, [])
        self.push(a, a_games, {"language": "en", "theme": "dark", "keybinds": {"search": "<Control-k>"}})
        b = self.device("b")
        b.request_pull(b.images_dir)
        pulled = [e for e in self.run_jobs(b) if e[0] == "pulled"][0]
        restored = b.merge_settings(SETTINGS, pulled[4])
        self.assertEqual(restored["language"], "en")
        self.assertEqual(restored["keybinds"], {"search": "<Control-k>"})


class SessionRenewalTests(CloudTestCase):
    """Fase 1 · punto 1: un 429 no debe cerrar la sesión."""

    def test_429_on_refresh_keeps_session_and_schedules_retry(self):
        cloud = self.device(expires_in=-10)  # token ya caducado: hay que renovarlo
        self.server.refresh_error = ac.CloudError("over_request_rate_limit", "Too many requests", 429,
                                                  retry_after=120)
        events = self.push(cloud, [])
        self.assertTrue(cloud.logged_in, "un 429 no debe cerrar la sesión")
        self.assertNotIn(("auth_expired",), events)
        self.assertIn(("status", "error"), events)
        self.assertEqual(cloud.prefs["session"]["refresh_token"], "r0", "la sesión guardada no debe cambiar")
        self.assertGreaterEqual(cloud.last_retry_delay, 120, "debe respetar Retry-After")

        # el servidor se recupera: el reintento funciona y la espera vuelve a la base
        self.server.refresh_error = None
        events = self.push(cloud, [])
        self.assertIn(("status", "synced"), events)
        self.assertNotEqual(cloud.prefs["session"]["access_token"], "t0", "el token debe renovarse")
        self.assertEqual(cloud._consecutive_failures, 0)

    def test_transient_refresh_error_uses_still_valid_token(self):
        cloud = self.device(expires_in=60)  # dentro del margen de renovación, pero aún válido
        self.server.refresh_error = ac.CloudError("over_request_rate_limit", "Too many requests", 429)
        token = cloud._access_token()
        self.assertEqual(token, "t0", "debe seguir usando el token vigente")
        self.assertTrue(cloud.logged_in)

    def test_server_errors_and_network_are_transient(self):
        for error in (ac.CloudError("network", "down"), ac.CloudError("500", "boom", 503),
                      ac.CloudError("timeout", "slow", 408)):
            cloud = self.device(name=f"pc{id(error)}", expires_in=-10)
            self.server.refresh_error = error
            events = self.push(cloud, [])
            self.assertTrue(cloud.logged_in, f"{error.status} no debe cerrar la sesión")
            self.assertNotIn(("auth_expired",), events)

    def test_invalid_refresh_token_still_expires_session(self):
        cloud = self.device(expires_in=-10)
        self.server.refresh_error = ac.CloudError("refresh_token_not_found", "Invalid Refresh Token", 400)
        events = self.push(cloud, [])
        self.assertIn(("auth_expired",), events)
        self.assertIn(("status", "expired"), events)

    def test_backoff_grows_and_is_capped(self):
        cloud = self.device()
        delays = []
        for attempt in range(1, 9):
            cloud._consecutive_failures = attempt
            delays.append(cloud._retry_delay())
        self.assertEqual(delays[:4], [45, 90, 180, 360])
        self.assertEqual(max(delays), ac.RETRY_MAX_SECONDS)
        cloud._consecutive_failures = 1
        self.assertEqual(cloud._retry_delay(ac.CloudError("x", "", 429, retry_after=10_000)),
                         ac.RETRY_MAX_SECONDS, "Retry-After también tiene tope")


class UploadFailureTests(CloudTestCase):
    """Fase 1 · punto 2: un fallo permanente no bloquea al resto."""

    def setUp(self):
        super().setUp()
        self.cloud = self.device("a")
        self.ok_cover = self.write(os.path.join(self.cloud.images_dir, "ok.png"), b"OK-COVER")
        self.big_map = self.write(os.path.join(self.cloud.images_dir, "big.png"), b"X" * 64)
        self.original_limit = ac.MAX_UPLOAD_BYTES
        ac.MAX_UPLOAD_BYTES = 32  # el "mapa grande" supera el límite

    def tearDown(self):
        ac.MAX_UPLOAD_BYTES = self.original_limit
        super().tearDown()

    def test_too_large_image_does_not_block_other_data(self):
        games = [
            self.game("Grande", self.ok_cover, self.big_map, tasks=[{"text": "t", "done": True}]),
            self.game("Normal", url="https://ok"),
        ]
        games = self.pull_merge(self.cloud, games)
        events = self.push(self.cloud, games)

        self.assertIn(("status", "partial"), events)
        self.assertNotIn(("status", "error"), events)
        self.assertEqual(len(self.server.games), 2, "los datos de ambos juegos deben subirse")
        big_row = self.server.games[games[0]["id"]]
        self.assertEqual(big_row["objectives"], [{"text": "t", "done": True}])
        self.assertIsNotNone(big_row["cover_path"], "la carátula válida sí se sube")
        self.assertIsNone(big_row["map_path"], "el mapa demasiado grande no se sube")
        self.assertEqual(len(self.cloud.issues), 1)
        self.assertEqual(self.cloud.issues[0]["reason"], "too_large")
        self.assertIsNone(self.cloud._retry_timer, "un fallo permanente no programa reintentos")

        # siguientes guardados: no se reintenta la imagen ni se reenvía la fila
        uploads, rows = len(self.server.uploads), dict(self.server.games)
        events = self.push(self.cloud, games)
        self.assertIn(("status", "partial"), events)
        self.assertEqual(len(self.server.uploads), uploads)
        self.assertEqual(self.server.games, rows)

        # otro cambio del mismo juego sí se sube (sin tocar la imagen fallida)
        games[0]["favorite"] = True
        self.push(self.cloud, games)
        self.assertTrue(self.server.games[games[0]["id"]]["favorite"])
        self.assertEqual(len(self.server.uploads), uploads)

    def test_replacing_failed_image_retries_it(self):
        games = self.pull_merge(self.cloud, [self.game("Grande", None, self.big_map)])
        self.push(self.cloud, games)
        self.assertEqual(len(self.cloud.issues), 1)
        games[0]["map_content"] = self.write(os.path.join(self.cloud.images_dir, "small.png"), b"small")
        events = self.push(self.cloud, games)
        self.assertIn(("status", "synced"), events)
        self.assertEqual(self.cloud.issues, [])
        self.assertIsNotNone(self.server.games[games[0]["id"]]["map_path"])

    def test_server_rejection_413_is_permanent_and_keeps_previous_image(self):
        games = self.pull_merge(self.cloud, [self.game("Juego", self.ok_cover)])
        self.push(self.cloud, games)
        old_key = self.server.games[games[0]["id"]]["cover_path"]

        self.server.upload_error = lambda key, data: ac.CloudError("Payload too large", "The object exceeded the maximum allowed size", 413)
        games[0]["image_path"] = self.write(os.path.join(self.cloud.images_dir, "new.png"), b"NEW")
        games[0]["description"] = "nueva descripción"
        events = self.push(self.cloud, games)

        row = self.server.games[games[0]["id"]]
        self.assertIn(("status", "partial"), events)
        self.assertEqual(row["description"], "nueva descripción", "los demás datos se suben")
        self.assertEqual(row["cover_path"], old_key, "la nube conserva la carátula anterior")
        self.assertIn(old_key, self.server.files, "la carátula anterior no se borra")
        self.assertEqual(row["cover_sha"], hashlib.sha256(b"OK-COVER").hexdigest())

        # otro PC recibe un estado coherente (carátula anterior + datos nuevos)
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        with open(games_b[0]["image_path"], "rb") as handle:
            self.assertEqual(handle.read(), b"OK-COVER")
        self.assertEqual(games_b[0]["description"], "nueva descripción")

        # en este PC, el siguiente pull no sustituye la imagen nueva por la antigua
        games = self.pull_merge(self.cloud, games)
        with open(games[0]["image_path"], "rb") as handle:
            self.assertEqual(handle.read(), b"NEW")

    def test_partially_synced_game_deleted_elsewhere_is_removed(self):
        games = self.pull_merge(self.cloud, [self.game("Grande", None, self.big_map)])
        self.push(self.cloud, games)
        self.server.games.clear()  # otro PC lo borró
        games = self.pull_merge(self.cloud, games)
        self.assertEqual(games, [], "subido a medias no equivale a un cambio local pendiente")

    def test_transient_upload_error_retries_later_without_marking_failure(self):
        self.server.upload_error = lambda key, data: ac.CloudError("503", "Service Unavailable", 503)
        games = self.pull_merge(self.cloud, [self.game("Juego", self.ok_cover)])
        events = self.push(self.cloud, games)
        self.assertIn(("status", "error"), events)
        self.assertEqual(self.cloud.issues, [], "un error temporal no es un fallo permanente")
        self.assertIsNotNone(self.cloud._retry_timer, "debe reintentarse más tarde")
        self.cloud._retry_timer.cancel()

        self.server.upload_error = None
        events = self.push(self.cloud, games)
        self.assertIn(("status", "synced"), events)
        self.assertEqual(len(self.server.games), 1)

    def test_rejected_row_does_not_block_other_rows(self):
        self.server.row_error = lambda row: (
            ac.CloudError("22001", "value too long", 400) if row["name"] == "Malo" else None)
        games = self.pull_merge(self.cloud, [self.game("Malo", url="https://a"), self.game("Bueno", url="https://b")])
        events = self.push(self.cloud, games)
        self.assertIn(("status", "partial"), events)
        self.assertEqual([r["name"] for r in self.server.games.values()], ["Bueno"])
        self.assertEqual([i["kind"] for i in self.cloud.issues], ["row"])

        # no se reintenta mientras los datos sean los mismos
        self.server.row_error = None
        self.push(self.cloud, games)
        self.assertEqual(len(self.server.games), 1)
        # al cambiar el juego, se vuelve a intentar
        games[0]["name"] = "Arreglado"
        events = self.push(self.cloud, games)
        self.assertIn(("status", "synced"), events)
        self.assertEqual(len(self.server.games), 2)

    def test_rejected_settings_are_not_retried_forever(self):
        self.server.settings_error = ac.CloudError("22P02", "invalid input", 400)
        self.push(self.cloud, [])
        self.assertEqual([i["kind"] for i in self.cloud.issues], ["settings"])
        self.assertIsNone(self.cloud._retry_timer)

    def test_sync_now_retries_failed_items(self):
        self.server.upload_error = lambda key, data: ac.CloudError("400", "bad", 400)
        games = self.pull_merge(self.cloud, [self.game("Juego", self.ok_cover)])
        self.push(self.cloud, games)
        self.assertEqual(len(self.cloud.issues), 1)
        self.server.upload_error = None
        games = self.pull_merge(self.cloud, games, retry_failed=True)  # "Sincronizar ahora"
        self.assertEqual(self.cloud.issues, [])
        events = self.push(self.cloud, games)
        self.assertIn(("status", "synced"), events)
        self.assertIsNotNone(self.server.games[games[0]["id"]]["cover_path"])

    def test_unreadable_file_is_permanent(self):
        games = self.pull_merge(self.cloud, [self.game("Juego", self.ok_cover)])
        os.chmod(self.ok_cover, 0)
        try:
            if os.access(self.ok_cover, os.R_OK):
                self.skipTest("se ejecuta como root: no se puede simular un fichero ilegible")
            self.cloud.hasher._cache[self.ok_cover] = (
                (os.stat(self.ok_cover).st_mtime_ns, os.stat(self.ok_cover).st_size), "f" * 64)
            events = self.push(self.cloud, games)
        finally:
            os.chmod(self.ok_cover, 0o644)
        self.assertIn(("status", "partial"), events)
        self.assertEqual(self.cloud.issues[0]["reason"], "unreadable")
        self.assertEqual(len(self.server.games), 1)


class OfflineTests(CloudTestCase):
    def test_offline_push_keeps_session_and_recovers(self):
        cloud = self.device()
        games = self.pull_merge(cloud, [self.game("Juego", url="https://a")])
        self.server.down = True
        events = self.push(cloud, games)
        self.assertIn(("status", "error"), events)
        self.assertTrue(cloud.logged_in)
        self.assertEqual(cloud.issues, [], "sin conexión no hay fallos permanentes")
        self.server.down = False
        events = self.push(cloud, games)
        self.assertIn(("status", "synced"), events)
        self.assertEqual(len(self.server.games), 1)


class DownloadFailureTests(CloudTestCase):
    """Fase 2: fallos individuales al descargar imágenes de la nube."""

    def setUp(self):
        super().setUp()
        # PC A sube dos juegos con carátula y uno con mapa + ajustes
        self.a = self.device("a")
        img = self.a.images_dir
        self.cover1 = self.write(os.path.join(img, "c1.png"), b"COVER-1")
        self.cover2 = self.write(os.path.join(img, "c2.png"), b"COVER-2")
        self.map1 = self.write(os.path.join(img, "m1.png"), b"MAP-1")
        self.games_a = self.pull_merge(self.a, [
            self.game("Uno", self.cover1, self.map1, description="v1"),
            self.game("Dos", self.cover2),
        ])
        self.push(self.a, self.games_a, {"language": "en", "theme": "dark", "keybinds": {}})
        self.key = {g["name"]: self.server.games[g["id"]]["cover_path"] for g in self.games_a}
        self.id = {g["name"]: g["id"] for g in self.games_a}

    def fail_downloads(self, keys, error):
        self.server.download_error = lambda key: error if key in keys else None

    def read(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    def edit_cover_in_a(self, name, data, **changes):
        game = next(g for g in self.games_a if g["name"] == name)
        game["image_path"] = self.write(os.path.join(self.a.images_dir, f"{name}-{len(data)}.png"), data)
        game.update(changes)
        self.push(self.a, self.games_a)
        return self.server.games[game["id"]]["cover_path"]

    def test_permanent_error_does_not_block_other_games_images_or_settings(self):
        self.fail_downloads({self.key["Uno"]}, ac.CloudError("403", "Forbidden", 403))
        b = self.device("b")
        b.request_pull(b.images_dir)
        events = self.run_jobs(b)
        pulled = [e for e in events if e[0] == "pulled"]
        self.assertTrue(pulled, "un fallo de una imagen no debe abortar la descarga")
        games = b.merge([], pulled[0][2], pulled[0][3])
        by_name = {g["name"]: g for g in games}
        self.assertEqual(set(by_name), {"Uno", "Dos"})
        self.assertEqual(by_name["Uno"]["description"], "v1", "los datos del juego llegan")
        self.assertEqual(by_name["Uno"]["image_path"], "", "sin carátula (no había copia local)")
        self.assertEqual(self.read(by_name["Uno"]["map_content"]), b"MAP-1", "el mapa del mismo juego sí llega")
        self.assertEqual(self.read(by_name["Dos"]["image_path"]), b"COVER-2", "las demás imágenes llegan")
        self.assertEqual(b.merge_settings(SETTINGS, pulled[0][4])["language"], "en", "los ajustes llegan")
        self.assertIsNone(b._retry_timer, "un error permanente no programa reintentos")
        self.assertFalse(b.pull_pending)

        # el push posterior no borra la carátula de la nube
        events = self.push(b, games)
        self.assertIn(("status", "partial"), events)
        self.assertEqual(self.server.games[self.id["Uno"]]["cover_path"], self.key["Uno"])
        self.assertIn(self.key["Uno"], self.server.files)
        self.assertEqual([(i["kind"], i["direction"], i["reason"]) for i in b.issues],
                         [("cover", "download", "rejected")])

    def test_existing_local_image_is_kept_when_download_fails(self):
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.push(b, games_b)
        old_cover = next(g for g in games_b if g["name"] == "Uno")["image_path"]

        new_key = self.edit_cover_in_a("Uno", b"COVER-1-NUEVA", description="v2")
        self.fail_downloads({new_key}, ac.CloudError("403", "Forbidden", 403))
        games_b = self.pull_merge(b, games_b)
        uno = next(g for g in games_b if g["name"] == "Uno")
        self.assertEqual(uno["description"], "v2", "el resto de cambios se aplican")
        self.assertEqual(uno["image_path"], old_cover, "se conserva la carátula local")
        self.assertTrue(os.path.isfile(old_cover))

        uploads = len(self.server.uploads)
        self.push(b, games_b)
        self.assertEqual(len(self.server.uploads), uploads, "la imagen de respaldo no se sube")
        self.assertEqual(self.server.games[self.id["Uno"]]["cover_path"], new_key,
                         "la nube conserva la carátula nueva")
        self.assertIn(new_key, self.server.files)

    def test_missing_object_404_keeps_local_image_and_cloud_reference(self):
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.push(b, games_b)
        old_cover = next(g for g in games_b if g["name"] == "Uno")["image_path"]
        new_key = self.edit_cover_in_a("Uno", b"COVER-1-OTRA")
        del self.server.files[new_key]  # el objeto desaparece del bucket
        games_b = self.pull_merge(b, games_b)
        uno = next(g for g in games_b if g["name"] == "Uno")
        self.assertEqual(uno["image_path"], old_cover)
        self.push(b, games_b)
        self.assertEqual(self.server.games[self.id["Uno"]]["cover_path"], new_key,
                         "un 404 no debe borrar la referencia de la nube")
        self.assertEqual(b.issues[0]["reason"], "missing")

    def test_permanent_failure_is_not_retried_until_image_changes(self):
        self.fail_downloads({self.key["Uno"]}, ac.CloudError("403", "Forbidden", 403))
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.push(b, games_b)
        # (el primer intento incluye una repetición tras renovar el token, por el 403)
        attempts = self.server.downloads.count(self.key["Uno"])
        for _ in range(3):
            games_b = self.pull_merge(b, games_b)
            self.push(b, games_b)
        self.assertEqual(self.server.downloads.count(self.key["Uno"]), attempts, "sin reintentos infinitos")
        self.assertIsNone(b._retry_timer)

        # la imagen cambia en la nube: se vuelve a intentar automáticamente
        self.server.download_error = None
        new_key = self.edit_cover_in_a("Uno", b"COVER-1-V3")
        games_b = self.pull_merge(b, games_b)
        uno = next(g for g in games_b if g["name"] == "Uno")
        self.assertEqual(self.read(uno["image_path"]), b"COVER-1-V3")
        self.assertIn(new_key, self.server.downloads)

    def test_sync_now_retries_permanent_download_failure(self):
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.push(b, games_b)
        old_cover = next(g for g in games_b if g["name"] == "Uno")["image_path"]
        new_key = self.edit_cover_in_a("Uno", b"COVER-1-NUEVA")
        self.fail_downloads({new_key}, ac.CloudError("403", "Forbidden", 403))
        games_b = self.pull_merge(b, games_b)
        self.push(b, games_b)
        self.assertEqual(len(b.issues), 1)

        self.server.download_error = None
        games_b = self.pull_merge(b, games_b, retry_failed=True)  # "Sincronizar ahora"
        uno = next(g for g in games_b if g["name"] == "Uno")
        self.assertEqual(self.read(uno["image_path"]), b"COVER-1-NUEVA", "se sustituye por la de la nube")
        self.assertNotEqual(uno["image_path"], old_cover)
        events = self.push(b, games_b)
        self.assertIn(("status", "synced"), events)
        self.assertEqual(b.issues, [])
        self.assertNotIn("pending_files", b.load_state()["games"][self.id["Uno"]])

    def test_corrupt_download_is_permanent_and_not_saved(self):
        self.server.files[self.key["Uno"]] = b"DATOS-DANADOS"
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.assertEqual(next(g for g in games_b if g["name"] == "Uno")["image_path"], "")
        self.assertFalse(any(self.read(os.path.join(b.images_dir, f)) == b"DATOS-DANADOS"
                             for f in os.listdir(b.images_dir)), "el archivo dañado no se guarda")
        self.push(b, games_b)
        self.assertEqual(b.issues[0]["reason"], "corrupt")
        self.assertEqual(self.server.games[self.id["Uno"]]["cover_path"], self.key["Uno"])

    def test_transient_error_retries_with_backoff_and_recovers(self):
        self.fail_downloads({self.key["Uno"]}, ac.CloudError("503", "Service Unavailable", 503))
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.assertTrue(b.pull_pending, "hay que volver a descargar")
        self.assertIsNotNone(b._retry_timer)
        self.assertEqual(b.last_retry_delay, 45)
        self.assertEqual(self.read(next(g for g in games_b if g["name"] == "Dos")["image_path"]), b"COVER-2")
        self.push(b, games_b)
        self.assertEqual([i["reason"] for i in b.issues], ["temporary"])
        self.assertEqual(self.server.games[self.id["Uno"]]["cover_path"], self.key["Uno"], "no se borra en la nube")
        self.assertNotIn("download:cover:" + self.id["Uno"], b.load_state().get("failed", {}),
                         "un error temporal no se anota como permanente")

        # sigue fallando: la espera crece
        b._retry_timer.cancel()
        games_b = self.pull_merge(b, games_b)
        self.assertEqual(b.last_retry_delay, 90)

        # se recupera: llega la imagen, se acaba el reintento y la espera vuelve a la base
        b._retry_timer.cancel()
        self.server.download_error = None
        games_b = self.pull_merge(b, games_b)
        self.assertEqual(self.read(next(g for g in games_b if g["name"] == "Uno")["image_path"]), b"COVER-1")
        self.assertFalse(b.pull_pending)
        self.assertEqual(b._pull_failures, 0)
        events = self.push(b, games_b)
        self.assertIn(("status", "synced"), events)

    def test_network_drop_stops_remaining_downloads(self):
        self.fail_downloads({self.key["Uno"], self.key["Dos"]}, ac.CloudError("network", "Connection reset"))
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.assertEqual(len(self.server.downloads), 1, "tras perder la red no se intentan más descargas")
        self.assertEqual(len(games_b), 2, "los datos de los juegos llegan igualmente")
        self.assertTrue(b.pull_pending)

    def test_rate_limit_429_on_download_is_temporary(self):
        self.fail_downloads({self.key["Uno"]}, ac.CloudError("429", "Too Many Requests", 429, retry_after=300))
        b = self.device("b")
        self.pull_merge(b, [])
        self.assertTrue(b.logged_in)
        self.assertTrue(b.pull_pending)
        self.assertGreaterEqual(b.last_retry_delay, 300, "respeta Retry-After")

    def test_user_replacing_pending_image_wins(self):
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.push(b, games_b)
        new_key = self.edit_cover_in_a("Uno", b"COVER-1-NUEVA")
        self.fail_downloads({new_key}, ac.CloudError("403", "Forbidden", 403))
        games_b = self.pull_merge(b, games_b)
        uno = next(g for g in games_b if g["name"] == "Uno")
        uno["image_path"] = self.write(os.path.join(b.images_dir, "elegida.png"), b"ELEGIDA-POR-USUARIO")
        self.push(b, games_b)
        row = self.server.games[self.id["Uno"]]
        self.assertEqual(self.server.files[row["cover_path"]], b"ELEGIDA-POR-USUARIO")

    def test_local_write_error_is_per_image(self):
        b = self.device("b")
        original = ac.CloudService._fetch_file
        blocker = self.write(os.path.join(self.tmp, "no-es-carpeta"), b"")

        def failing_fetch(service, row, kind, images_dir, failed):
            if kind == "cover" and row.get("cover_path") == self.key["Uno"]:
                images_dir = blocker  # un fichero donde debería haber una carpeta
            return original(service, row, kind, images_dir, failed)

        ac.CloudService._fetch_file = failing_fetch
        try:
            games_b = self.pull_merge(b, [])
        finally:
            ac.CloudService._fetch_file = original
        self.assertEqual(len(games_b), 2)
        self.assertEqual(self.read(next(g for g in games_b if g["name"] == "Dos")["image_path"]), b"COVER-2")
        self.push(b, games_b)
        self.assertEqual([i["reason"] for i in b.issues], ["local_write"])

    def test_deleted_elsewhere_with_pending_image_is_removed(self):
        b = self.device("b")
        games_b = self.pull_merge(b, [])
        self.push(b, games_b)
        new_key = self.edit_cover_in_a("Uno", b"COVER-1-NUEVA")
        self.fail_downloads({new_key}, ac.CloudError("403", "Forbidden", 403))
        games_b = self.pull_merge(b, games_b)
        self.push(b, games_b)
        del self.server.games[self.id["Uno"]]  # A lo borra
        games_b = self.pull_merge(b, games_b)
        self.assertEqual([g["name"] for g in games_b], ["Dos"], "una imagen pendiente no lo resucita")


class RetryEventTests(unittest.TestCase):
    """El reintento automático vuelve a descargar si hay imágenes pendientes."""

    def test_retry_pulls_when_downloads_pending(self):
        import Avilon_clean as A
        calls = []
        app = A.AvalonGameManager.__new__(A.AvalonGameManager)
        app.cloud = type("C", (), {"logged_in": True, "pull_pending": True})()
        app.cloud_ready = True
        app.push_to_cloud = lambda: calls.append("push")
        app.start_cloud_pull = lambda **kw: calls.append("pull")
        app._handle_cloud_event(("retry",))
        app.cloud.pull_pending = False
        app._handle_cloud_event(("retry",))
        self.assertEqual(calls, ["pull", "push"])


class ClassificationTests(unittest.TestCase):
    def test_error_classification(self):
        self.assertTrue(ac.is_transient_error(ac.CloudError("x", "", 429)))
        self.assertTrue(ac.is_transient_error(ac.CloudError("network")))
        self.assertTrue(ac.is_transient_error(ac.CloudError("x", "", 502)))
        self.assertFalse(ac.is_transient_error(ac.CloudError("x", "", 400)))
        self.assertFalse(ac.is_transient_error(ac.AuthExpiredError()))
        self.assertTrue(ac.is_permanent_error(ac.CloudError("x", "", 413)))
        self.assertFalse(ac.is_permanent_error(ac.CloudError("x", "", 429)))
        self.assertFalse(ac.is_permanent_error(ac.CloudError("x", "", 401)))
        self.assertFalse(ac.is_permanent_error(ac.AuthExpiredError()))

    def test_retry_after_header_parsing(self):
        self.assertEqual(ac._parse_retry_after("30"), 30)
        self.assertIsNone(ac._parse_retry_after("Wed, 21 Oct 2026 07:28:00 GMT"))
        self.assertIsNone(ac._parse_retry_after(None))


if __name__ == "__main__":
    unittest.main()
