"""Sincronización automática periódica de AVILON (cada 60 s mientras está abierto).

Todo es local: un Supabase simulado con varias cuentas que imita RLS, la fecha
``updated_at`` de cada fila y el parámetro ``select`` de PostgREST.  El bucle
de Tk se sustituye por un reloj simulado (``FakeRoot``) para comprobar los
intervalos sin esperar minutos reales.  Sin red, sin cuentas reales y sin tocar
Supabase.

Ejecutar desde la raíz del proyecto:
    python -m unittest tests.test_periodic_sync -v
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
import types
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
# Supabase simulado
# ---------------------------------------------------------------------------
class Server:
    def __init__(self):
        self.games = {}          # uid -> {id: fila}
        self.settings = {}       # uid -> fila
        self.profile_rows = {}   # uid -> fila de profiles (la crea el «trigger» al consultarla)
        self.media_columns = True  # False: servidor sin la migración 003 (sin avatar_path/banner_path)
        self.files = {}          # clave -> bytes
        self.requests = []       # (uid, método, ruta con consulta)
        self.down = False        # sin conexión
        self.status_error = None  # CloudError a devolver en las peticiones REST
        self.gate = None         # (patrón, Event): bloquea la primera petición que coincida
        self.entered = threading.Event()
        self.clock = 0
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def rows(self, uid):
        return self.games.setdefault(uid, {})

    def touch(self):
        self.clock += 1
        return f"2026-12-12T10:00:00.{self.clock:06d}+00:00"

    def names(self, uid):
        return sorted(row["name"] for row in self.rows(uid).values())

    def full_pulls(self, uid=None):
        return [r for r in self.requests if r[1] == "GET" and "/rest/v1/games?select=*" in r[2]
                and (uid is None or r[0] == uid)]

    def light_checks(self, uid=None):
        return [r for r in self.requests if r[1] == "GET" and "/rest/v1/games?select=id,updated_at" in r[2]
                and (uid is None or r[0] == uid)]

    def writes(self):
        return [r for r in self.requests if r[1] in ("POST", "DELETE", "PUT")]


class Client(ac.SupabaseClient):
    def __init__(self, server):
        super().__init__("http://fake.local", "sb_publishable_test")
        self.server = server

    @staticmethod
    def uid_of(token):
        match = re.match(r"^t:([0-9a-f-]{36})$", token or "")
        if not match:
            raise ac.CloudError("bad_jwt", "JWT inválido", 401)
        return match.group(1)

    def _enter(self):
        server = self.server
        with server.lock:
            server.active += 1
            server.max_active = max(server.max_active, server.active)

    def _leave(self):
        with self.server.lock:
            self.server.active -= 1

    def request(self, method, path, token=None, body=None, raw=None, headers=None,
                content_type=None, timeout=0, expect_json=True):
        self._enter()
        try:
            return self._request(method, path, token, body, raw)
        finally:
            self._leave()

    def _request(self, method, path, token, body, raw):
        server = self.server
        if path.startswith("/auth/v1/logout"):
            return None
        if server.down:
            raise ac.CloudError("network", "Connection refused")
        uid = self.uid_of(token)
        server.requests.append((uid, method, path))
        if server.gate is not None and re.search(server.gate[0], f"{method} {path}"):
            gate, server.gate = server.gate[1], None
            server.entered.set()
            gate.wait(10)
        if server.status_error is not None and path.startswith("/rest/v1/"):
            raise server.status_error
        query = urllib.parse.parse_qs(path.split("?", 1)[1]) if "?" in path else {}
        select = (query.get("select") or ["*"])[0]

        def project(row):
            if select == "*":
                return dict(row)
            return {field: row.get(field) for field in select.split(",")}

        if path.startswith("/rest/v1/games"):
            rows = server.rows(uid)
            if method == "GET":
                return [project(row) for row in rows.values()]
            if method == "POST":
                for row in body:
                    if row.get("user_id") != uid:
                        raise ac.CloudError("42501", "new row violates row-level security policy", 403)
                for row in body:
                    stored = dict(row)
                    stored["updated_at"] = server.touch()
                    rows[row["id"]] = stored
                # Prefer: return=representation + select (como PostgREST).
                return [project(rows[row["id"]]) for row in body] if "select" in query else None
            if method == "DELETE":
                assert query["user_id"][0] == f"eq.{uid}", "DELETE con filtro de otra cuenta"
                for game_id in re.search(r"in\.\((.*)\)", query["id"][0]).group(1).split(","):
                    rows.pop(game_id, None)
                return None
        if path.startswith("/rest/v1/user_settings"):
            if method == "GET":
                row = server.settings.get(uid)
                return [project(row)] if row else []
            stored = dict(body)
            stored["updated_at"] = server.touch()
            server.settings[uid] = stored
            return None
        if path.startswith("/rest/v1/profiles"):
            # RLS de profiles: cada cuenta solo ve y cambia SU fila; las rutas
            # de imagen deben estar en su carpeta (restricciones de la migración 003).
            if not server.media_columns and ("avatar_path" in path or (body and "avatar_path" in body)
                                             or "banner_path" in path or (body and "banner_path" in body)):
                raise ac.CloudError("42703", "column profiles.avatar_path does not exist", 400)
            row_id = re.search(r"id=eq\.([0-9a-f-]+)", path).group(1)
            row = server.profile_rows.setdefault(uid, {"id": uid, "username": f"user_{uid[:4]}", "avatar_path": None,
                                                   "banner_path": None, "media_updated_at": None})
            if row_id != uid:
                return []        # la fila de otra cuenta no es visible
            if method == "GET":
                return [project(row)]
            if method == "PATCH":
                for column, value in body.items():
                    if column not in ("avatar_path", "banner_path"):
                        raise ac.CloudError("42501", f"permission denied for column {column}", 403)
                    kind = column.split("_")[0]
                    if value is not None and not re.match(
                            rf"^{uid}/profile/{kind}-[A-Za-z0-9_-]{{1,64}}\.(webp|png|jpe?g)$", value):
                        raise ac.CloudError("23514", "new row violates check constraint", 400)
                row.update(body)
                row["media_updated_at"] = server.touch()
                return [project(row)]
        if path.startswith("/storage/v1/object/avilon-media/"):
            key = urllib.parse.unquote(path.split("avilon-media/", 1)[1])
            if not key.startswith(uid + "/"):
                raise ac.CloudError("403", "carpeta de otra cuenta", 403)
            server.files[key] = raw
            return None
        if method == "DELETE" and path == "/storage/v1/object/avilon-media":
            for key in body["prefixes"]:
                assert key.startswith(uid + "/"), "borrado de ficheros de otra cuenta"
                server.files.pop(key, None)
            return None
        raise AssertionError(f"Petición no simulada: {method} {path}")

    def download(self, token, key):
        if self.server.down:
            raise ac.CloudError("network", "Connection refused")
        uid = self.uid_of(token)
        if not key.startswith(uid + "/"):
            raise ac.CloudError("403", "carpeta de otra cuenta", 403)
        if key not in self.server.files:
            raise ac.CloudError("not_found", "Object not found", 404)
        return self.server.files[key]


def login(cloud, uid):
    cloud.prefs["session"] = {
        "access_token": f"t:{uid}", "refresh_token": f"r:{uid}", "expires_at": time.time() + 3600,
        "user": {"id": uid, "email": f"{uid[:4]}@example.invalid", "user_metadata": {}},
    }


def new_game(name, images_dir=None, cover=b""):
    game = {"name": name, "image_path": "", "map_type": "url", "map_content": "https://example.invalid/map",
            "favorite": False, "tasks": [], "description": "", "date_added": "2026-12-12",
            "total_play_time": 0, "last_opened_at": None}
    if cover and images_dir:
        os.makedirs(images_dir, exist_ok=True)
        path = os.path.join(images_dir, f"{name}.png")
        with open(path, "wb") as handle:
            handle.write(cover)
        game["image_path"] = path
    ac.ensure_game_ids([game])
    return game


# ---------------------------------------------------------------------------
# Bucle de Tk simulado con reloj propio
# ---------------------------------------------------------------------------
class FakeRoot:
    def __init__(self):
        self.now = 0.0
        self.timers = {}
        self.seq = 0
        self.cancelled = []
        self.destroyed = False
        self.tk = types.SimpleNamespace(dooneevent=lambda flags: 0)
        self.on_callback = None   # se llama tras cada temporizador (para esperar al hilo)

    def after(self, ms, func=None, *args):
        if self.destroyed:
            raise Avilon_clean.tk.TclError("application has been destroyed")
        self.seq += 1
        timer = f"after#{self.seq}"
        self.timers[timer] = (self.now + ms / 1000.0, self.seq, func, args)
        return timer

    def after_cancel(self, timer):
        self.timers.pop(timer, None)
        self.cancelled.append(timer)

    def advance(self, seconds):
        """Avanzar el reloj ejecutando, en orden, los temporizadores que vencen."""
        target = self.now + seconds
        while True:
            due = [(when, seq, timer) for timer, (when, seq, _, _) in self.timers.items() if when <= target]
            if not due:
                break
            when, _, timer = min(due)
            _, _, func, args = self.timers.pop(timer)
            self.now = when
            func(*args)
            if self.on_callback:
                self.on_callback()
        self.now = target

    def pending(self, func_name):
        return [t for t, (_, _, func, _) in self.timers.items() if getattr(func, "__name__", "") == func_name]

    # Lo que usan on_closing / logout
    def configure(self, **_):
        pass

    def update_idletasks(self):
        pass

    def quit(self):
        pass

    def destroy(self):
        self.destroyed = True
        self.timers.clear()


# ---------------------------------------------------------------------------
# Pruebas con la aplicación real (AvalonGameManager sin ventana)
# ---------------------------------------------------------------------------
@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class PeriodicSyncTests(unittest.TestCase):
    INTERVAL = ac.PERIODIC_SYNC_SECONDS

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_periodic_")
        self.server = Server()
        self.clouds = []
        self.cloud = self.service("app")
        patcher = mock.patch.object(Avilon_clean, "messagebox")
        self.messagebox = patcher.start()
        self.addCleanup(patcher.stop)
        self.messagebox.askyesno.return_value = False
        self.app = None
        self.blocked = False

    def block(self, pattern):
        """Retener la próxima petición que coincida; devuelve la función que la libera."""
        gate = threading.Event()
        self.server.entered.clear()
        self.server.gate = (pattern, gate)
        self.blocked = True

        def release():
            self.blocked = False
            gate.set()
        return release

    def tearDown(self):
        if self.server.gate is not None:
            self.server.gate[1].set()
        self.blocked = False
        for cloud in self.clouds:
            cloud.wait_idle(5)
            cloud.shutdown(timeout=1)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def service(self, name):
        data_dir = os.path.join(self.tmp, name)
        os.makedirs(data_dir, exist_ok=True)
        cloud = ac.CloudService(data_dir)
        cloud.client = Client(self.server)
        self.clouds.append(cloud)
        return cloud

    def start_app(self, uid=None):
        """Abrir AVILON como lo hace __init__: biblioteca de la sesión + setup_cloud_sync()."""
        if uid:
            login(self.cloud, uid)
        manager = Avilon_clean.AvalonGameManager
        app = manager.__new__(manager)
        app.root = FakeRoot()
        app.root.on_callback = self.settle
        app.cloud = self.cloud
        app.base_dir = self.cloud.data_dir
        app.current_language = "es"
        app.current_theme = "slate"
        app.keybinds = {}
        app.colors = {}
        app.get_text = lambda key: key
        for name in ("refresh_games_display", "update_account_chip", "save_config"):
            setattr(app, name, lambda *a, **k: None)
        app.show_login_window = lambda: None
        self.cloud.prepare_libraries()
        app.library_user = app._session_account()
        app.games_file, app.images_dir = self.cloud.library_paths(app.library_user)
        os.makedirs(app.images_dir, exist_ok=True)
        app.games = app.load_games()
        self.app = app
        app.setup_cloud_sync()
        return app

    def settle(self):
        """Esperar a que el hilo de sincronización termine lo que tenga en cola."""
        if self.server.gate is not None or self.blocked:
            return   # una petición está retenida a propósito
        self.assertTrue(self.cloud.wait_idle(10), "el hilo de sincronización no terminó")

    def run_for(self, seconds):
        self.app.root.advance(seconds)
        self.settle()
        self.app.root.advance(0.5)   # entregar los últimos eventos

    def opened(self, uid=A):
        """Abrir AVILON con sesión y dejar terminada la sincronización inicial."""
        app = self.start_app(uid)
        self.run_for(1)
        self.assertTrue(app.cloud_ready, "la sincronización inicial no terminó")
        return app

    def other_device(self, uid, change):
        """Otro equipo (o la web) cambia la biblioteca de la cuenta en la nube."""
        other = self.service(f"other_{len(self.clouds)}")
        login(other, uid)
        images = other.library_paths(uid)[1]
        os.makedirs(images, exist_ok=True)
        other.request_pull(images)
        self.assertTrue(other.wait_idle(10))
        events = []
        other.process_events(events.append)
        pulled = [e for e in events if e[0] == "pulled"]
        self.assertTrue(pulled, "el otro equipo no pudo descargar")
        games = other.merge([], pulled[0][2], pulled[0][3], user_id=uid)
        games = change(games, images, other) or games
        other.request_push(games, SETTINGS)
        self.assertTrue(other.wait_idle(10))
        other.process_events(lambda e: None)
        return games

    def local_names(self, uid):
        path, _ = ac.library_paths(self.cloud.data_dir, uid)
        with open(path, encoding="utf-8") as handle:
            return sorted(game["name"] for game in json.load(handle))

    def app_names(self):
        return sorted(game["name"] for game in self.app.games)

    # 1 ----------------------------------------------------------------------
    def test_periodic_sync_starts_with_the_window(self):
        app = self.start_app(A)
        self.assertEqual(len(app.root.pending("_periodic_sync_tick")), 1)
        when = app.root.timers[app.root.pending("_periodic_sync_tick")[0]][0]
        self.assertAlmostEqual(when, 60.0)
        # Llamarlo otra vez (p. ej. desde otro sitio) no crea un segundo temporizador.
        app.start_periodic_sync()
        app.setup_cloud_sync()
        self.assertEqual(len(app.root.pending("_periodic_sync_tick")), 1)

    def test_periodic_sync_starts_even_without_session_and_waits_for_login(self):
        app = self.start_app(None)
        self.assertEqual(len(app.root.pending("_periodic_sync_tick")), 1)
        self.run_for(self.INTERVAL)
        self.assertEqual(self.server.requests, [], "sin sesión no se habla con Supabase")
        # Inicia sesión dentro de AVILON: a partir de ahí se sincroniza sola.
        login(self.cloud, A)
        app._on_login_success()
        self.run_for(1)
        self.other_device(A, lambda games, images, other: games + [new_game("Remoto")])
        self.run_for(self.INTERVAL)
        self.assertIn("Remoto", self.app_names())

    # 2 ----------------------------------------------------------------------
    def test_runs_about_every_sixty_seconds(self):
        self.assertEqual(ac.PERIODIC_SYNC_SECONDS, 60)
        self.assertEqual(Avilon_clean.AvalonGameManager.PERIODIC_SYNC_MS, 60000)
        app = self.opened()
        ticks = []
        original = app.periodic_sync

        def recorded():
            ticks.append(app.root.now)
            return original()
        app.periodic_sync = recorded
        self.run_for(5 * self.INTERVAL)
        self.assertEqual(len(ticks), 5)
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        for gap in gaps:
            self.assertAlmostEqual(gap, 60.0, delta=0.01)
        self.assertEqual(len(app.root.pending("_periodic_sync_tick")), 1, "un solo temporizador")

    def test_timer_survives_an_unexpected_error(self):
        app = self.opened()
        with mock.patch.object(app, "periodic_sync", side_effect=RuntimeError("fallo")):
            self.run_for(self.INTERVAL)
        self.assertEqual(len(app.root.pending("_periodic_sync_tick")), 1)

    def test_idle_cycles_only_make_two_light_requests(self):
        app = self.opened()
        app.games.append(new_game("Celeste"))
        app.save_games()
        self.run_for(1)
        self.run_for(self.INTERVAL)   # ve su propia subida: una descarga completa
        before = len(self.server.requests)
        full_before = len(self.server.full_pulls())
        self.run_for(3 * self.INTERVAL)
        new = self.server.requests[before:]
        self.assertEqual(len(new), 6, new)   # 3 ciclos × (juegos + ajustes), solo id/fecha
        self.assertTrue(all(r[1] == "GET" and "select=id,updated_at" in r[2] or "select=updated_at" in r[2]
                            for r in new), new)
        self.assertEqual(len(self.server.full_pulls()), full_before, "sin cambios no se descarga todo")
        self.assertEqual(self.cloud.status, "synced")

    # 3 ----------------------------------------------------------------------
    def test_local_changes_reach_supabase_without_user_action(self):
        app = self.opened()
        # Un cambio guardado sin subir (p. ej. falló la red en ese momento).
        self.server.down = True
        app.games.append(new_game("Hades", app.images_dir, b"HADES"))
        app.save_games()
        self.run_for(1)
        self.assertEqual(self.server.names(A), [])
        if self.cloud._retry_timer:
            self.cloud._retry_timer.cancel()   # que lo haga el ciclo periódico, no el reintento
        self.server.down = False
        self.run_for(self.INTERVAL)
        self.assertEqual(self.server.names(A), ["Hades"])
        row = next(iter(self.server.rows(A).values()))
        self.assertEqual(self.server.files[row["cover_path"]], b"HADES")
        self.assertEqual(self.cloud.status, "synced")

    def test_change_made_while_a_check_is_running_is_uploaded_after_it(self):
        app = self.opened()
        self.other_device(A, lambda games, images, other: games + [new_game("Remoto")])
        release = self.block(r"GET /rest/v1/games\?select=\*")
        app.root.advance(self.INTERVAL)          # empieza la descarga, queda bloqueada
        self.assertTrue(self.server.entered.wait(5))
        app.games.append(new_game("Local"))
        app.save_games()                          # durante la descarga no se sube aún
        self.assertNotIn("Local", self.server.names(A))
        release()
        self.run_for(1)
        self.assertEqual(self.server.names(A), ["Local", "Remoto"])
        self.assertEqual(self.app_names(), ["Local", "Remoto"])

    # 4 ----------------------------------------------------------------------
    def test_remote_changes_reach_the_local_library_without_restart(self):
        app = self.opened()
        app.games.append(new_game("Celeste"))
        app.save_games()
        self.run_for(1)

        def change(games, images, other):
            for game in games:
                if game["name"] == "Celeste":
                    game["favorite"] = True
                    game["tasks"] = [{"text": "Capítulo 9", "completed": False}]
            return games + [new_game("Hollow Knight", images, b"HK-COVER")]
        self.other_device(A, change)
        self.run_for(self.INTERVAL)
        self.assertEqual(self.app_names(), ["Celeste", "Hollow Knight"])
        self.assertEqual(self.local_names(A), ["Celeste", "Hollow Knight"])
        celeste = next(g for g in app.games if g["name"] == "Celeste")
        self.assertTrue(celeste["favorite"])
        self.assertEqual([t["text"] for t in celeste["tasks"]], ["Capítulo 9"])
        hk = next(g for g in app.games if g["name"] == "Hollow Knight")
        with open(hk["image_path"], "rb") as handle:
            self.assertEqual(handle.read(), b"HK-COVER")
        self.assertTrue(hk["image_path"].startswith(app.images_dir))

        # Borrado en el otro equipo: también llega.
        self.other_device(A, lambda games, images, other: (
            other.mark_deleted(next(g for g in games if g["name"] == "Celeste"), A),
            [g for g in games if g["name"] != "Celeste"])[1])
        self.run_for(self.INTERVAL)
        self.assertEqual(self.app_names(), ["Hollow Knight"])

    def test_remote_settings_are_applied(self):
        app = self.opened()
        applied = []
        app.apply_cloud_settings = applied.append
        other = self.service("web")
        login(other, A)
        other.request_push([], {"language": "en", "theme": "slate", "keybinds": {}})
        self.assertTrue(other.wait_idle(10))
        self.run_for(self.INTERVAL)
        self.assertEqual(applied and applied[-1]["language"], "en")

    # 5 ----------------------------------------------------------------------
    def test_no_simultaneous_syncs(self):
        app = self.opened()
        self.other_device(A, lambda games, images, other: games + [new_game("Remoto")])
        release = self.block(r"GET /rest/v1/games\?select=\*")
        app.root.advance(self.INTERVAL)
        self.assertTrue(self.server.entered.wait(5))
        requests_before = len(self.server.requests)
        # Llegan dos intervalos más, «Sincronizar ahora» y un guardado mientras sigue en curso.
        self.assertFalse(app.periodic_sync())
        app.root.advance(2 * self.INTERVAL)
        self.assertEqual(len(self.server.requests), requests_before, "no debe empezar otra sincronización")
        self.assertEqual(len(app.root.pending("_periodic_sync_tick")), 1)
        app.sync_now()
        release()
        self.run_for(1)
        self.assertEqual(self.server.max_active, 1, "nunca dos peticiones a la vez")
        self.assertEqual(self.app_names(), ["Remoto"])
        self.assertEqual(self.server.names(A), ["Remoto"])
        self.assertEqual(app._cloud_pulls(), {})

    def test_cycle_skipped_while_upload_in_progress(self):
        app = self.opened()
        release = self.block(r"POST /rest/v1/games")
        app.games.append(new_game("Grande"))
        app.save_games()
        self.assertTrue(self.server.entered.wait(5))
        self.assertTrue(self.cloud.busy)
        self.assertFalse(app.periodic_sync())
        release()
        self.run_for(1)
        self.assertTrue(app.periodic_sync())

    # 6 ----------------------------------------------------------------------
    def test_connection_errors_never_lose_data(self):
        app = self.opened()
        cover = b"COVER-ELDEN"
        app.games.append(new_game("Elden", app.images_dir, cover))
        app.games.append(new_game("Hades"))
        app.save_games()
        self.run_for(self.INTERVAL)
        cloud_before = json.dumps(self.server.rows(A), sort_keys=True)
        with open(app.games_file, "rb") as handle:
            local_before = handle.read()

        # Sin conexión durante varios ciclos, con cambios locales nuevos.
        self.server.down = True
        app.games.append(new_game("Offline"))
        app.save_games()
        self.run_for(4 * self.INTERVAL)
        self.assertEqual(self.app_names(), ["Elden", "Hades", "Offline"])
        self.assertEqual(self.local_names(A), ["Elden", "Hades", "Offline"])
        with open(next(g for g in app.games if g["name"] == "Elden")["image_path"], "rb") as handle:
            self.assertEqual(handle.read(), cover)
        self.assertEqual(json.dumps(self.server.rows(A), sort_keys=True), cloud_before)
        self.assertEqual(self.cloud.status, "error")
        self.assertNotEqual(local_before, b"")

        # Fallo del servidor (503) a mitad: tampoco se pierde nada.
        self.server.down = False
        self.server.status_error = ac.CloudError("503", "Service Unavailable", 503)
        self.run_for(self.INTERVAL)
        self.assertEqual(self.app_names(), ["Elden", "Hades", "Offline"])

        # Vuelve la conexión: el siguiente ciclo lo sube todo.
        self.server.status_error = None
        if self.cloud._retry_timer:
            self.cloud._retry_timer.cancel()
        self.cloud._throttled_until = 0
        self.run_for(self.INTERVAL)
        self.assertEqual(self.server.names(A), ["Elden", "Hades", "Offline"])
        self.assertEqual(self.app_names(), ["Elden", "Hades", "Offline"])
        self.assertEqual(self.cloud.status, "synced")

    def test_rate_limit_pauses_the_periodic_checks(self):
        app = self.opened()
        self.server.status_error = ac.CloudError("429", "Too Many Requests", 429, retry_after=300)
        self.run_for(self.INTERVAL)
        self.assertTrue(self.cloud.throttled)
        before = len(self.server.requests)
        self.run_for(2 * self.INTERVAL)   # dentro de la espera pedida: no se insiste
        self.assertEqual(len(self.server.requests), before)
        self.assertFalse(app.periodic_sync())

    def test_failed_image_download_keeps_the_game_and_retries(self):
        app = self.opened()
        self.other_device(A, lambda games, images, other: games + [new_game("Hades", images, b"HADES")])
        real_download = Client.download
        calls = {"n": 0}

        def flaky(client, token, key):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ac.CloudError("network", "reset")
            return real_download(client, token, key)
        with mock.patch.object(Client, "download", flaky):
            self.run_for(self.INTERVAL)
            self.assertEqual(self.app_names(), ["Hades"])   # el juego llega aunque falte la imagen
            if self.cloud._retry_timer:
                self.cloud._retry_timer.cancel()
            self.cloud._throttled_until = 0
            self.run_for(self.INTERVAL)                       # el siguiente ciclo descarga la imagen
        hades = app.games[0]
        with open(hades["image_path"], "rb") as handle:
            self.assertEqual(handle.read(), b"HADES")
        self.assertEqual(self.server.names(A), ["Hades"])

    # 7 ----------------------------------------------------------------------
    def _switch_during_cycle(self, gate_pattern, remote_change):
        app = self.opened(A)
        app.games.append(new_game("Juego de A"))
        app.save_games()
        self.run_for(self.INTERVAL)
        if remote_change:
            self.other_device(A, lambda games, images, other: games + [new_game("Otro de A")])
        a_cloud = self.server.names(A)
        release = self.block(gate_pattern)
        app.root.advance(self.INTERVAL)
        self.assertTrue(self.server.entered.wait(5))
        # Cierra sesión e inicia con B mientras la comprobación de A sigue en marcha.
        self.messagebox.askyesno.return_value = True
        app.logout_cloud()
        self.messagebox.askyesno.return_value = False
        login(self.cloud, B)
        app._on_login_success()
        release()
        self.run_for(1)
        app.games.append(new_game("Juego de B"))
        app.save_games()
        self.run_for(3 * self.INTERVAL)
        self.assertEqual(self.app_names(), ["Juego de B"])
        self.assertEqual(self.local_names(B), ["Juego de B"])
        self.assertEqual(self.server.names(B), ["Juego de B"])
        self.assertEqual(self.server.names(A), a_cloud, "la nube de A no cambia")
        self.assertEqual(self.local_names(A), ["Juego de A"], "la biblioteca local de A no cambia")
        self.assertTrue(all(uid in (A, B) for uid, _, _ in self.server.requests))

    def test_switching_account_during_light_check_never_mixes(self):
        self._switch_during_cycle(r"GET /rest/v1/games\?select=id,updated_at", remote_change=False)

    def test_switching_account_during_full_download_never_mixes(self):
        self._switch_during_cycle(r"GET /rest/v1/games\?select=\*", remote_change=True)

    def test_logout_stops_cycles_and_cancels_pending_work(self):
        app = self.opened(A)
        self.messagebox.askyesno.return_value = True
        app.logout_cloud()
        self.assertEqual(app.library_user, None)
        self.assertEqual(app._cloud_pulls(), {})
        before = len(self.server.requests)
        self.run_for(3 * self.INTERVAL)
        self.assertEqual(len(self.server.requests), before, "sin sesión no se sincroniza")

    def test_logout_with_session_loop_cancels_timer(self):
        app = self.opened(A)
        app.on_logout = lambda: None
        self.messagebox.askyesno.return_value = True
        app.logout_cloud()
        self.assertEqual(app.root.pending("_periodic_sync_tick"), [])

    # 8 ----------------------------------------------------------------------
    def test_closing_stops_timer_and_sync_thread(self):
        app = self.opened(A)
        timer = app.root.pending("_periodic_sync_tick")[0]
        worker = self.cloud._worker
        self.assertTrue(worker.is_alive())
        self.server.down = True
        app.games.append(new_game("Pendiente"))
        app.save_games()
        self.settle()
        self.assertIsNotNone(self.cloud._retry_timer)   # reintento programado
        retry_timer = self.cloud._retry_timer
        app.on_closing()
        self.assertIn(timer, app.root.cancelled)
        self.assertFalse(worker.is_alive(), "el hilo de sincronización debe terminar")
        self.assertFalse(retry_timer.is_alive(), "el reintento programado debe cancelarse")
        # Nada vuelve a programarse después del cierre.
        self.assertIsNone(app._periodic_sync_job)
        self.assertFalse(app.periodic_sync())
        self.assertIsNone(self.cloud.request_pull(app.images_dir))
        self.cloud.request_push(app.games, SETTINGS)
        self.assertFalse(self.cloud.busy)
        self.assertEqual(self.local_names(A), ["Pendiente"], "lo local queda guardado")

    def test_closing_waits_for_running_sync_before_stopping(self):
        app = self.opened(A)
        release = self.block(r"POST /rest/v1/games")
        app.games.append(new_game("Último"))
        app.save_games()
        self.assertTrue(self.server.entered.wait(5))
        threading.Timer(0.2, release).start()
        app.on_closing()
        self.assertEqual(self.server.names(A), ["Último"])
        self.assertFalse(self.cloud._worker.is_alive())

    # 9 ----------------------------------------------------------------------
    def test_startup_sync_still_works(self):
        self.other_device(A, lambda games, images, other: games + [new_game("De la nube")])
        self.server.requests.clear()
        app = self.start_app(A)
        self.assertFalse(app.cloud_ready)
        app.root.advance(0.3)
        self.assertEqual(self.server.requests, [], "la sincronización inicial espera 400 ms")
        self.run_for(1)
        self.assertTrue(app.cloud_ready)
        self.assertEqual(self.app_names(), ["De la nube"])
        self.assertEqual(len(self.server.full_pulls(A)), 1)

    def test_manual_sync_still_works_and_always_downloads_everything(self):
        app = self.opened(A)
        self.run_for(self.INTERVAL)
        full = len(self.server.full_pulls())
        # Aunque la comprobación ligera no vea cambios, «Sincronizar ahora» descarga todo
        # y vuelve a intentar los fallos permanentes.
        self.cloud.load_state(A)
        app.sync_now()
        self.assertFalse(app.cloud_ready)
        self.run_for(1)
        self.assertTrue(app.cloud_ready)
        self.assertEqual(len(self.server.full_pulls()), full + 1)
        self.other_device(A, lambda games, images, other: games + [new_game("Manual")])
        app.sync_now()
        self.run_for(1)
        self.assertEqual(self.app_names(), ["Manual"])

    def test_manual_sync_confirms_held_mass_deletions_but_periodic_does_not(self):
        app = self.opened(A)
        for index in range(12):
            app.games.append(new_game(f"Juego {index}"))
        app.save_games()
        self.run_for(1)
        self.assertEqual(len(self.server.rows(A)), 12)
        for game in list(app.games):
            self.cloud.mark_deleted(game, A)
        app.games = []
        app.save_games()
        self.run_for(3 * self.INTERVAL)
        self.assertEqual(len(self.server.rows(A)), 12, "los ciclos automáticos no confirman borrados masivos")
        self.assertEqual(app.games, [], "y tampoco devuelven los juegos borrados aquí")
        app.sync_now()
        self.run_for(1)
        self.assertEqual(len(self.server.rows(A)), 0)


# ---------------------------------------------------------------------------
# Servicio de nube (sin la app)
# ---------------------------------------------------------------------------
class CloudServicePeriodicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_periodic_svc_")
        self.server = Server()
        self.cloud = ac.CloudService(self.tmp)
        self.cloud.client = Client(self.server)
        login(self.cloud, A)
        self.images = self.cloud.library_paths(A)[1]

    def tearDown(self):
        self.cloud.wait_idle(5)
        self.cloud.shutdown(timeout=1)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def events(self):
        self.assertTrue(self.cloud.wait_idle(10))
        out = []
        self.cloud.process_events(out.append)
        return out

    def test_every_pull_reports_its_end_once(self):
        ticket = self.cloud.request_pull(self.images)
        kinds = [e for e in self.events() if e[0] == "pull_finished"]
        self.assertEqual(kinds, [("pull_finished", A, ticket, "applied")])
        ticket = self.cloud.request_pull(self.images, only_if_changed=True, quiet=True)
        self.assertEqual([e for e in self.events() if e[0] != "status"],
                         [("pull_finished", A, ticket, "unchanged")])
        self.server.down = True
        ticket = self.cloud.request_pull(self.images, only_if_changed=True, quiet=True)
        finished = [e for e in self.events() if e[0] == "pull_finished"]
        self.assertEqual(finished, [("pull_finished", A, ticket, "failed")])
        self.cloud._retry_timer.cancel()

    def test_quiet_check_does_not_flash_syncing_status(self):
        self.cloud.request_pull(self.images)
        self.events()
        statuses = []
        self.cloud.request_pull(self.images, only_if_changed=True, quiet=True)
        self.cloud.request_push([], SETTINGS, quiet=True)
        for event in self.events():
            if event[0] == "status":
                statuses.append(event[1])
        self.assertNotIn("syncing", statuses)

    def test_fingerprint_detects_add_change_delete_and_settings(self):
        fp = ac.CloudService.remote_fingerprint
        rows = [{"id": "1", "updated_at": "a"}, {"id": "2", "updated_at": "b"}]
        base = fp(rows, [])
        self.assertEqual(base, fp(list(reversed(rows)), []))
        self.assertNotEqual(base, fp(rows[:1], []))
        self.assertNotEqual(base, fp(rows + [{"id": "3", "updated_at": "c"}], []))
        self.assertNotEqual(base, fp([rows[0], {"id": "2", "updated_at": "z"}], []))
        self.assertNotEqual(base, fp(rows, [{"updated_at": "s"}]))

    def test_full_and_light_fingerprints_match(self):
        """La huella de una descarga completa coincide con la de la consulta ligera."""
        other = ac.CloudService(os.path.join(self.tmp, "o"))
        other.client = Client(self.server)
        login(other, A)
        other.request_push([new_game("X")], SETTINGS)
        self.assertTrue(other.wait_idle(10))
        self.cloud.request_pull(self.images)
        self.events()
        before = len(self.server.full_pulls())
        self.cloud.request_pull(self.images, only_if_changed=True, quiet=True)
        self.assertIn(("pull_finished", A, mock.ANY, "unchanged"), self.events())
        self.assertEqual(len(self.server.full_pulls()), before)
        other.shutdown(timeout=1)

    def test_fingerprint_is_per_account(self):
        self.cloud.request_pull(self.images)
        self.events()
        self.cloud.sign_out()
        self.assertIsNone(self.cloud._remote_marks)
        login(self.cloud, B)
        self.cloud.request_pull(self.cloud.library_paths(B)[1], only_if_changed=True, quiet=True)
        self.assertTrue(any(e[0] == "pulled" and e[1] == B for e in self.events()),
                        "la huella de A nunca vale para B")

    def _switch_while_blocked(self, pattern):
        self.cloud.request_pull(self.images)
        self.events()
        if pattern.endswith(r"select=\*"):
            other = ac.CloudService(os.path.join(self.tmp, "o"))
            other.client = Client(self.server)
            login(other, A)
            other.request_push([new_game("Cambio remoto")], SETTINGS)
            self.assertTrue(other.wait_idle(10))
            other.shutdown(timeout=1)
        gate = threading.Event()
        self.server.gate = (pattern, gate)
        ticket = self.cloud.request_pull(self.images, only_if_changed=True, quiet=True)
        self.assertTrue(self.server.entered.wait(5))
        self.cloud.sign_out()
        login(self.cloud, B)
        gate.set()
        events = self.events()
        self.assertFalse([e for e in events if e[0] == "pulled"], "los datos de A no se entregan a B")
        self.assertIn(("pull_finished", A, ticket, "failed"), events)
        self.assertFalse(os.path.exists(self.cloud._state_file(B)), "nada se guarda como estado de B")

    def test_account_change_during_light_check_discards_result(self):
        self._switch_while_blocked(r"GET /rest/v1/games\?select=id")

    def test_account_change_during_full_download_discards_result(self):
        self._switch_while_blocked(r"GET /rest/v1/games\?select=\*")

    def test_shutdown_is_idempotent_and_safe_without_worker(self):
        fresh = ac.CloudService(os.path.join(self.tmp, "fresh"))
        self.assertTrue(fresh.shutdown())
        self.assertTrue(fresh.shutdown())


# ---------------------------------------------------------------------------
# Temporizador real de Tk (si hay pantalla): el intervalo se cumple de verdad
# ---------------------------------------------------------------------------
@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class RealTkTimerTests(unittest.TestCase):
    def test_real_tk_timer_fires_at_the_interval(self):
        tk = Avilon_clean.tk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"sin pantalla para Tk: {error}")
        root.withdraw()
        manager = Avilon_clean.AvalonGameManager
        app = manager.__new__(manager)
        app.root = root
        ticks = []
        app.periodic_sync = lambda: ticks.append(time.monotonic())
        try:
            with mock.patch.object(manager, "PERIODIC_SYNC_MS", 200):   # 60 s a escala 1/300
                start = time.monotonic()
                app.start_periodic_sync()
                app.start_periodic_sync()   # no duplica
                deadline = start + 1.15
                while time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.005)
                app.stop_periodic_sync()
                stopped_at = len(ticks)
                end = time.monotonic() + 0.5
                while time.monotonic() < end:
                    root.update()
                    time.sleep(0.005)
        finally:
            root.destroy()
        self.assertEqual(len(ticks), 5, ticks)
        gaps = [b - a for a, b in zip([start] + ticks, ticks)]
        for gap in gaps:
            self.assertAlmostEqual(gap, 0.2, delta=0.08)
        self.assertEqual(len(ticks), stopped_at, "tras detenerlo no hay más ciclos")


if __name__ == "__main__":
    unittest.main()
