"""Cambios simultáneos en la web y en AVILON: nunca se pisa un cambio remoto.

Antes, cualquier subida de AVILON (por ejemplo, al abrir un juego, que guarda
``last_opened_at``) sobrescribía la fila entera en Supabase aunque la web la
hubiera cambiado después de la última sincronización; el cambio de la web se
perdía también en la nube.  Ahora la subida comprueba ``updated_at`` (como la
web) y, si la fila cambió, primero descarga y fusiona por campos.

Todo es local: Supabase simulado (tests/test_periodic_sync.Server) con
``updated_at`` y ``select``.  Sin red ni cuentas reales.

    python -m unittest tests.test_sync_conflicts -v
"""
import os
import shutil
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS_DIR))
sys.path.insert(0, TESTS_DIR)

import avilon_cloud as ac  # noqa: E402
from test_periodic_sync import A, B, SETTINGS, Client, Server, login, new_game  # noqa: E402


class ConflictTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_conflicts_")
        self.server = Server()
        self.cloud = ac.CloudService(os.path.join(self.tmp, "pc"))
        self.cloud.client = Client(self.server)
        login(self.cloud, A)
        self.images = self.cloud.library_paths(A)[1]
        os.makedirs(self.images, exist_ok=True)

    def tearDown(self):
        self.cloud.wait_idle(5)
        self.cloud.shutdown(timeout=1)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- utilidades: el ciclo de la app (descargar, fusionar, subir) ------------------
    def events(self):
        self.assertTrue(self.cloud.wait_idle(10))
        out = []
        self.cloud.process_events(out.append)
        return out

    def pull(self, games):
        self.cloud.request_pull(self.images)
        pulled = [e for e in self.events() if e[0] == "pulled"]
        self.assertTrue(pulled)
        merged = self.cloud.merge(games, pulled[0][2], pulled[0][3], user_id=self.cloud.user_id)
        ac.ensure_game_ids(merged)
        return merged

    def push(self, games):
        """Subir; si hay conflicto, hacer lo que hace la app con «retry»: descargar,
        fusionar y volver a subir.  Devuelve (juegos, nº de vueltas)."""
        rounds = 0
        while True:
            rounds += 1
            self.assertLess(rounds, 5, "no debe quedarse en un bucle de reintentos")
            self.cloud.request_push(games, SETTINGS)
            events = self.events()
            if ("retry",) in events and self.cloud.pull_pending:
                games = self.pull(games)
                continue
            return games, rounds

    def web_edit(self, uid, game_id, **values):
        row = self.server.rows(uid)[game_id]
        row.update(values)
        row["updated_at"] = self.server.touch()

    def cloud_row(self, game_id, uid=A):
        return self.server.rows(uid)[game_id]

    def seed(self, *names):
        games = [new_game(name) for name in names]
        games, _ = self.push(self.pull(games))
        return games

    # -- casos ------------------------------------------------------------------------
    def test_local_save_never_overwrites_web_change(self):
        games = self.seed("Hades")
        gid = games[0]["id"]
        self.web_edit(A, gid, name="Hades II", favorite=True)
        games[0]["last_opened_at"] = "2026-12-13T00:00:00+01:00"   # se abrió en AVILON
        games, rounds = self.push(games)
        self.assertEqual(rounds, 2, "detecta el cambio remoto, fusiona y sube")
        row = self.cloud_row(gid)
        self.assertEqual((row["name"], row["favorite"]), ("Hades II", True), "la web se conserva")
        self.assertEqual(row["last_opened_at"], "2026-12-13T00:00:00+01:00", "y el cambio local también")
        self.assertEqual((games[0]["name"], games[0]["favorite"]), ("Hades II", True))

    def test_different_fields_changed_on_each_side_are_both_kept(self):
        games = self.seed("Celeste")
        gid = games[0]["id"]
        self.web_edit(A, gid, objectives=[{"text": "Capítulo 9", "done": True}])
        games[0]["description"] = "editado en AVILON"
        games[0]["favorite"] = True
        games, _ = self.push(games)
        row = self.cloud_row(gid)
        self.assertEqual(row["description"], "editado en AVILON")
        self.assertTrue(row["favorite"])
        self.assertEqual(row["objectives"], [{"text": "Capítulo 9", "done": True}])
        self.assertEqual(games[0]["tasks"], [{"text": "Capítulo 9", "done": True}])

    def test_same_field_changed_on_both_sides_keeps_cloud_like_before(self):
        games = self.seed("Hollow Knight")
        gid = games[0]["id"]
        self.web_edit(A, gid, name="Nombre web")
        games[0]["name"] = "Nombre AVILON"
        games, _ = self.push(games)
        self.assertEqual(self.cloud_row(gid)["name"], "Nombre web")
        self.assertEqual(games[0]["name"], "Nombre web")

    def test_usage_stats_keep_the_latest_values(self):
        games = self.seed("Elden")
        gid = games[0]["id"]
        self.web_edit(A, gid, last_opened_at="2026-12-10T10:00:00+01:00", total_play_time=50)
        games[0]["last_opened_at"] = "2026-12-12T10:00:00+01:00"
        games[0]["total_play_time"] = 20
        games, _ = self.push(games)
        row = self.cloud_row(gid)
        self.assertEqual(row["last_opened_at"], "2026-12-12T10:00:00+01:00")
        self.assertEqual(row["total_play_time"], 50)

    def test_unchanged_content_rewrite_does_not_loop(self):
        games = self.seed("Hades")
        gid = games[0]["id"]
        self.cloud_row(gid)["updated_at"] = self.server.touch()   # misma fila reescrita
        games[0]["favorite"] = True
        games, rounds = self.push(games)
        self.assertLessEqual(rounds, 2)
        self.assertTrue(self.cloud_row(gid)["favorite"])

    def test_no_check_and_no_extra_requests_when_nothing_changed(self):
        games = self.seed("Hades")
        before = len(self.server.requests)
        games, rounds = self.push(games)
        self.assertEqual(rounds, 1)
        self.assertEqual(self.server.requests[before:], [], "sin cambios locales no se pregunta nada")

    def test_web_deletion_while_edited_here_keeps_the_game(self):
        games = self.seed("Hades", "Celeste")
        gid = games[0]["id"]
        self.server.rows(A).pop(gid)                          # borrado en la web
        games[0]["description"] = "editado aquí"
        games, _ = self.push(games)
        self.assertIn(gid, self.server.rows(A), "el cambio local no se pierde: se vuelve a subir")
        self.assertEqual(self.cloud_row(gid)["description"], "editado aquí")

    def test_local_deletion_of_a_game_edited_on_the_web_recovers_it(self):
        games = self.seed("Hades", "Celeste")
        gid = games[0]["id"]
        self.cloud.mark_deleted(games[0], A)
        local = games[1:]
        self.web_edit(A, gid, description="la web lo cambió después")
        local, rounds = self.push(local)
        self.assertLessEqual(rounds, 2)
        self.assertIn(gid, self.server.rows(A), "no se borra un cambio de la web")
        self.assertIn(gid, [g["id"] for g in local], "se recupera en AVILON")
        self.assertNotIn(gid, self.cloud.tombstones(A))

    def test_plain_local_deletion_still_works(self):
        games = self.seed("Hades", "Celeste")
        self.cloud.mark_deleted(games[0], A)
        local, rounds = self.push(games[1:])
        self.assertEqual(rounds, 1)
        self.assertEqual(self.server.names(A), ["Celeste"])

    def test_mass_delete_guard_still_holds(self):
        games = self.seed(*[f"Juego {i}" for i in range(12)])
        for game in games:
            self.cloud.mark_deleted(game, A)
        self.push([])
        self.assertEqual(len(self.server.rows(A)), 12)

    def test_conflict_check_only_sees_own_account(self):
        games = self.seed("Hades")
        other = ac.CloudService(os.path.join(self.tmp, "b"))
        other.client = Client(self.server)
        login(other, B)
        other.request_push([new_game("De B")], SETTINGS)
        self.assertTrue(other.wait_idle(10))
        other.shutdown(timeout=1)
        games[0]["favorite"] = True
        games, rounds = self.push(games)
        self.assertEqual(rounds, 1, "las filas de otra cuenta no cuentan como cambios")
        self.assertEqual(self.server.names(A), ["Hades"])
        self.assertEqual(self.server.names(B), ["De B"])
        self.assertTrue(all(uid == A for uid, _, _ in self.server.requests if uid != B))


if __name__ == "__main__":
    unittest.main()
