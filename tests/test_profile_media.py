"""Foto y portada del perfil: validación, Supabase (profiles + Storage) e interfaz.

Todo se ejecuta contra el Supabase simulado de test_periodic_sync (sin red, sin
cuentas reales), con los datos en una carpeta temporal.  El simulador aplica las
mismas reglas que la migración 003: cada cuenta solo ve y cambia su fila de
profiles, y las rutas de imagen deben estar en su propia carpeta.

Ejecutar desde la raíz del proyecto:
    python -m unittest tests.test_profile_media -v
"""
import hashlib
import io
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

from PIL import Image

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS_DIR))
sys.path.insert(0, TESTS_DIR)

import avilon_cloud as ac  # noqa: E402
import avilon_profile as ap  # noqa: E402
from test_periodic_sync import A, B, Client, Server, login, new_game  # noqa: E402
from test_profile import ProfileClient, session_login, widget_texts  # noqa: E402

try:
    import Avilon_clean  # noqa: E402
except Exception as error:  # pragma: no cover - entorno sin dependencias de la app
    Avilon_clean = None
    IMPORT_ERROR = error

LANGUAGES = ["es", "en", "fr", "de", "it", "pt", "nl", "ru", "ja", "zh"]
THEMES = ["slate", "dark", "light", "blue", "green", "cyberpunk", "gaming_rgb", "retro_arcade",
          "midnight_gaming", "esports"]


def make_image(folder, name, size=(800, 600), color=(40, 120, 200), mode="RGB", fmt=None, **save):
    path = os.path.join(folder, name)
    image = Image.new(mode, size, color)
    # Un detalle para que dos imágenes del mismo color no sean idénticas.
    image.putpixel((0, 0), (255, 0, 0) if mode == "RGB" else (255, 0, 0, 255))
    image.save(path, fmt, **save)
    return path


def webp_bytes(color=(10, 20, 30), size=(512, 512)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "WEBP")
    return buffer.getvalue()


class Waiter:
    """Recoge el resultado de una operación asíncrona de CloudService."""

    def __init__(self, cloud):
        self.cloud = cloud
        self.result = None
        self.done = threading.Event()

    def __call__(self, media, error):
        self.result = (media, error)
        self.done.set()

    def wait(self, timeout=10):
        end = time.monotonic() + timeout
        while not self.done.is_set() and time.monotonic() < end:
            self.cloud.process_events(lambda _event: None)
            time.sleep(0.01)
        self.cloud.process_events(lambda _event: None)
        assert self.done.is_set(), "la operación no terminó"
        return self.result


# ---------------------------------------------------------------------------
# Validación y procesado de imágenes
# ---------------------------------------------------------------------------
class ImageValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_media_img_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def error_key(self, path, kind="avatar"):
        with self.assertRaises(ap.ProfileImageError) as caught:
            ap.load_profile_image(path, kind)
        return caught.exception.key

    def test_accepts_common_formats(self):
        for name, fmt, mode in (("a.png", "PNG", "RGBA"), ("a.jpg", "JPEG", "RGB"), ("a.webp", "WEBP", "RGB"),
                                ("a.gif", "GIF", "RGB"), ("a.bmp", "BMP", "RGB")):
            with self.subTest(name=name):
                color = (1, 2, 3, 255) if mode == "RGBA" else (1, 2, 3)
                image = ap.load_profile_image(make_image(self.tmp, name, mode=mode, color=color, fmt=fmt), "banner")
                self.assertEqual(image.size, (800, 600))
                self.assertIn(image.mode, ("RGB", "RGBA"))

    def test_rejects_wrong_extension_corrupt_and_missing_files(self):
        text = os.path.join(self.tmp, "nota.txt")
        with open(text, "w") as handle:
            handle.write("hola")
        self.assertEqual(self.error_key(text), "profile_err_format")
        fake = os.path.join(self.tmp, "falsa.png")
        with open(fake, "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\nesto no es una imagen")
        self.assertEqual(self.error_key(fake), "profile_err_unreadable")
        empty = os.path.join(self.tmp, "vacia.jpg")
        open(empty, "wb").close()
        self.assertEqual(self.error_key(empty), "profile_err_unreadable")
        self.assertEqual(self.error_key(os.path.join(self.tmp, "no_existe.png")), "profile_err_unreadable")
        # Extensión de imagen pero formato no admitido (TIFF con nombre .png).
        tiff = make_image(self.tmp, "tiff.png", fmt="TIFF")
        self.assertEqual(self.error_key(tiff), "profile_err_format")

    def test_rejects_too_small_too_large_and_too_many_pixels(self):
        small = make_image(self.tmp, "small.png", size=(100, 100))
        self.assertEqual(self.error_key(small, "avatar"), "profile_err_too_small")
        narrow = make_image(self.tmp, "narrow.png", size=(500, 400))
        self.assertEqual(self.error_key(narrow, "banner"), "profile_err_too_small")
        self.assertIsNotNone(ap.load_profile_image(narrow, "avatar"))
        big = make_image(self.tmp, "big.png", size=(900, 900))
        with mock.patch.object(ap, "PROFILE_IMAGE_MAX_MEGAPIXELS", 0.5):
            self.assertEqual(self.error_key(big), "profile_err_too_many_pixels")
        with mock.patch.object(ap, "PROFILE_IMAGE_MAX_FILE_MB", 0.000001):
            error = None
            try:
                ap.load_profile_image(big, "avatar")
            except ap.ProfileImageError as caught:
                error = caught
            self.assertEqual(error.key, "profile_err_too_big")
            self.assertIn("MB", error.text(lambda key: ac.cloud_text("es", key)))

    def test_exif_orientation_and_animated_gif(self):
        image = Image.new("RGB", (600, 300), (0, 0, 0))
        exif = Image.Exif()
        exif[0x0112] = 6            # girada 90°
        path = os.path.join(self.tmp, "rotada.jpg")
        image.save(path, "JPEG", exif=exif)
        self.assertEqual(ap.load_profile_image(path, "avatar").size, (300, 600))
        frames = [Image.new("RGB", (300, 300), color) for color in ((255, 0, 0), (0, 255, 0))]
        gif = os.path.join(self.tmp, "anim.gif")
        frames[0].save(gif, save_all=True, append_images=frames[1:], duration=100, loop=0)
        loaded = ap.load_profile_image(gif, "avatar")
        self.assertEqual(loaded.getpixel((150, 150))[:3], (255, 0, 0), "primer fotograma")

    def test_render_produces_fixed_size_webp(self):
        image = ap.load_profile_image(make_image(self.tmp, "foto.png", size=(1200, 900)), "avatar")
        box = ap.cover_box(image.width, image.height, 1, 1)
        data, ext = ap.render_profile_image(image, "avatar", box)
        self.assertEqual(ext, ".webp")
        with Image.open(io.BytesIO(data)) as result:
            self.assertEqual((result.format, result.size), ("WEBP", (512, 512)))
        data, _ = ap.render_profile_image(image, "banner", ap.cover_box(1200, 900, 3, 1))
        with Image.open(io.BytesIO(data)) as result:
            self.assertEqual(result.size, (1500, 500))
        self.assertLess(len(data), ac.PROFILE_MEDIA_MAX_BYTES)

    def test_cover_box_keeps_proportion_and_stays_inside(self):
        for size, target in (((800, 600), (1, 1)), ((800, 600), (3, 1)), ((300, 1200), (3, 1))):
            left, top, right, bottom = ap.cover_box(*size, *target)
            self.assertAlmostEqual((right - left) / (bottom - top), target[0] / target[1], places=5)
            self.assertGreaterEqual(left, 0)
            self.assertGreaterEqual(top, 0)
            self.assertLessEqual(right, size[0] + 1e-6)
            self.assertLessEqual(bottom, size[1] + 1e-6)


# ---------------------------------------------------------------------------
# Servicio de nube: Supabase (profiles + Storage)
# ---------------------------------------------------------------------------
class CloudMediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_media_cloud_")
        self.server = Server()
        self.cloud = self.service("pc1")
        login(self.cloud, A)

    def tearDown(self):
        for cloud in getattr(self, "_clouds", []):
            cloud.shutdown(timeout=1)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def service(self, name):
        data_dir = os.path.join(self.tmp, name)
        os.makedirs(data_dir, exist_ok=True)
        cloud = ac.CloudService(data_dir)
        cloud.client = Client(self.server)
        self.__dict__.setdefault("_clouds", []).append(cloud)
        return cloud

    def run_op(self, start, cloud=None):
        cloud = cloud or self.cloud
        waiter = Waiter(cloud)
        self.assertTrue(start(waiter))
        return waiter.wait()

    def set_image(self, kind, data, cloud=None):
        cloud = cloud or self.cloud
        return self.run_op(lambda w: cloud.set_profile_image(kind, data, ".webp", w), cloud)

    def files(self, uid=A):
        return sorted(key for key in self.server.files if key.startswith(f"{uid}/profile/"))

    def test_set_replace_and_remove_avatar_and_banner(self):
        for kind in ("avatar", "banner"):
            with self.subTest(kind=kind):
                first, second = webp_bytes((1, 2, 3)), webp_bytes((9, 8, 7))
                media, error = self.set_image(kind, first)
                self.assertIsNone(error)
                key = f"{A}/profile/{kind}-{hashlib.sha256(first).hexdigest()[:24]}.webp"
                self.assertEqual(self.server.profile_rows[A][f"{kind}_path"], key)
                self.assertEqual(self.server.files[key], first)
                self.assertEqual(media[f"{kind}_path"], key)
                with open(media[kind], "rb") as handle:
                    self.assertEqual(handle.read(), first, "copia local para verla sin conexión")
                # La misma imagen otra vez: ni se sube ni se duplica.
                uploads = len([r for r in self.server.requests if r[1] == "POST" and kind in r[2]])
                self.set_image(kind, first)
                self.assertEqual(len([r for r in self.server.requests if r[1] == "POST" and kind in r[2]]), uploads)
                # Sustituir: queda solo la nueva (en la nube y en el equipo).
                media, error = self.set_image(kind, second)
                self.assertIsNone(error)
                self.assertEqual([k for k in self.files() if f"/{kind}-" in k],
                                 [media[f"{kind}_path"]])
                folder = os.path.dirname(media[kind])
                self.assertEqual([n for n in os.listdir(folder) if n.startswith(kind)],
                                 [os.path.basename(media[kind])])
                # Quitar: ruta NULL, fichero borrado, sin copia local.
                media, error = self.run_op(lambda w: self.cloud.remove_profile_image(kind, w))
                self.assertIsNone(error)
                self.assertIsNone(self.server.profile_rows[A][f"{kind}_path"])
                self.assertEqual([k for k in self.files() if f"/{kind}-" in k], [])
                self.assertIsNone(media[kind])
                self.assertIsNone(media[f"{kind}_path"])

    def test_profile_row_stores_only_paths_never_image_data(self):
        self.set_image("avatar", webp_bytes())
        row = self.server.profile_rows[A]
        self.assertLess(len(json.dumps(row)), 400)
        self.assertNotIn("base64", json.dumps(row).lower())
        patches = [r for r in self.server.requests if r[1] == "PATCH"]
        self.assertEqual(len(patches), 1)

    def test_upload_failure_keeps_previous_image(self):
        first = webp_bytes((1, 1, 1))
        media, _ = self.set_image("avatar", first)
        previous = media["avatar_path"]
        original = self.cloud.client.request

        def failing(method, path, *args, **kwargs):
            if method == "POST" and "/storage/" in path:
                raise ac.CloudError("network", "Connection reset")
            return original(method, path, *args, **kwargs)

        with mock.patch.object(self.cloud.client, "request", side_effect=failing):
            media, error = self.set_image("avatar", webp_bytes((2, 2, 2)))
        self.assertIsInstance(error, ac.CloudError)
        self.assertEqual(self.server.profile_rows[A]["avatar_path"], previous)
        self.assertEqual(media["avatar_path"], previous)
        self.assertTrue(os.path.isfile(media["avatar"]), "la foto anterior sigue en el equipo")
        self.assertEqual(self.files(), [previous])

    def test_profile_update_failure_removes_new_file_and_keeps_previous(self):
        media, _ = self.set_image("banner", webp_bytes((1, 1, 1)))
        previous = media["banner_path"]
        original = self.cloud.client.request

        def failing(method, path, *args, **kwargs):
            if method == "PATCH":
                raise ac.CloudError("503", "Service Unavailable", 503)
            return original(method, path, *args, **kwargs)

        with mock.patch.object(self.cloud.client, "request", side_effect=failing):
            media, error = self.set_image("banner", webp_bytes((5, 5, 5)))
        self.assertIsNotNone(error)
        self.assertEqual(self.server.profile_rows[A]["banner_path"], previous)
        self.assertEqual(self.files(), [previous], "el fichero nuevo no queda huérfano")
        self.assertEqual(media["banner_path"], previous)

    def test_offline_change_fails_without_touching_anything(self):
        media, _ = self.set_image("avatar", webp_bytes((1, 1, 1)))
        self.server.down = True
        _, error = self.set_image("avatar", webp_bytes((3, 3, 3)))
        self.assertEqual(error.code, "network")
        _, error = self.run_op(lambda w: self.cloud.remove_profile_image("avatar", w))
        self.assertEqual(error.code, "network")
        self.server.down = False
        self.assertEqual(self.server.profile_rows[A]["avatar_path"], media["avatar_path"])
        self.assertEqual(self.cloud.profile_media()["avatar"], media["avatar"])

    def test_server_without_migration_is_reported_and_nothing_changes(self):
        self.server.media_columns = False
        media, error = self.run_op(self.cloud.refresh_profile_media)
        self.assertIsNone(error)
        self.assertIs(media["supported"], False)
        _, error = self.set_image("avatar", webp_bytes())
        self.assertEqual(error.code, "profile_media_unsupported")
        self.assertEqual(self.files(), [])

    def test_existing_profiles_without_images_still_work(self):
        media, error = self.run_op(self.cloud.refresh_profile_media)
        self.assertIsNone(error)
        self.assertEqual((media["avatar"], media["banner"], media["supported"]), (None, None, True))

    def test_images_follow_the_account_to_another_computer_and_restart(self):
        avatar, banner = webp_bytes((1, 2, 3)), webp_bytes((4, 5, 6), (1500, 500))
        self.set_image("avatar", avatar)
        self.set_image("banner", banner)
        # Otro equipo (o la web) con la misma cuenta: las descarga de la nube.
        other = self.service("pc2")
        login(other, A)
        self.assertEqual(other.profile_media()["avatar"], None)
        media, error = self.run_op(other.refresh_profile_media, other)
        self.assertIsNone(error)
        with open(media["avatar"], "rb") as handle:
            self.assertEqual(handle.read(), avatar)
        with open(media["banner"], "rb") as handle:
            self.assertEqual(handle.read(), banner)
        # Reiniciar AVILON: se ven sin red, desde la copia local.
        other._save_prefs()
        restarted = ac.CloudService(other.data_dir)
        restarted.client = Client(self.server)
        self._clouds.append(restarted)
        self.server.down = True
        self.assertEqual(restarted.profile_media()["avatar"], media["avatar"])
        self.server.down = False
        # Cambio hecho en otro equipo: aquí se ve al volver a consultar.
        newer = webp_bytes((7, 7, 7))
        self.set_image("avatar", newer)
        media, _ = self.run_op(other.refresh_profile_media, other)
        with open(media["avatar"], "rb") as handle:
            self.assertEqual(handle.read(), newer)
        self.assertEqual(len([n for n in os.listdir(os.path.dirname(media["avatar"])) if n.startswith("avatar")]), 1)
        # Si el otro equipo la quita, aquí también desaparece (y su copia local).
        self.run_op(lambda w: self.cloud.remove_profile_image("banner", w))
        media, _ = self.run_op(other.refresh_profile_media, other)
        self.assertIsNone(media["banner"])

    # --- Descarga independiente de foto y portada -----------------------------
    def second_device(self):
        other = self.service("pc2")
        login(other, A)
        return other

    def read(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    def fail_download(self, cloud, failing_kind, error):
        """Hacer que solo la descarga de un tipo de imagen falle con ``error``."""
        original = cloud.client.download

        def download(token, key):
            if f"/profile/{failing_kind}-" in key:
                raise error
            return original(token, key)
        cloud.client.download = download

    def test_missing_remote_banner_does_not_block_the_avatar(self):
        avatar = webp_bytes((1, 2, 3))
        self.set_image("avatar", avatar)
        self.set_image("banner", webp_bytes((4, 5, 6), (1500, 500)))
        # El fichero de la portada desaparece de Storage (p. ej. subida a medias en la web).
        banner_key = next(k for k in self.files() if "/banner-" in k)
        del self.server.files[banner_key]
        other = self.second_device()
        with mock.patch("builtins.print") as printed:
            media, error = self.run_op(other.refresh_profile_media, other)
        self.assertIsNone(error, "un fichero que falta no es un error para el usuario")
        self.assertEqual(self.read(media["avatar"]), avatar)
        self.assertIsNone(media["banner"])
        self.assertEqual(media["download_failed"], {"banner": "missing"})
        logged = " ".join(str(c) for c in printed.call_args_list)
        self.assertIn("banner", logged)
        self.assertNotIn(other.prefs["session"]["access_token"], logged, "nunca se registra el token")

    def test_missing_remote_avatar_does_not_block_the_banner(self):
        banner = webp_bytes((4, 5, 6), (1500, 500))
        self.set_image("avatar", webp_bytes((1, 2, 3)))
        self.set_image("banner", banner)
        del self.server.files[next(k for k in self.files() if "/avatar-" in k)]
        other = self.second_device()
        media, error = self.run_op(other.refresh_profile_media, other)
        self.assertIsNone(error)
        self.assertEqual(self.read(media["banner"]), banner)
        self.assertIsNone(media["avatar"])
        self.assertEqual(media["download_failed"], {"avatar": "missing"})

    def test_connection_error_on_one_image_still_updates_the_other(self):
        other = self.second_device()
        old_avatar, old_banner = webp_bytes((1, 1, 1)), webp_bytes((2, 2, 2), (1500, 500))
        self.set_image("avatar", old_avatar)
        self.set_image("banner", old_banner)
        media, _ = self.run_op(other.refresh_profile_media, other)
        old_avatar_file = media["avatar"]
        # Se cambian las dos en el primer equipo; en el segundo falla la red al bajar la foto.
        new_avatar, new_banner = webp_bytes((3, 3, 3)), webp_bytes((4, 4, 4), (1500, 500))
        self.set_image("avatar", new_avatar)
        self.set_image("banner", new_banner)
        self.fail_download(other, "avatar", ac.CloudError("network", "Connection reset"))
        media, error = self.run_op(other.refresh_profile_media, other)
        self.assertIsNone(error)
        self.assertEqual(media["download_failed"], {"avatar": "temporary"})
        self.assertEqual(self.read(media["banner"]), new_banner, "la portada se actualiza")
        self.assertEqual(media["avatar"], old_avatar_file, "se mantiene la foto anterior")
        self.assertEqual(self.read(old_avatar_file), old_avatar)
        # Al reiniciar sigue la foto anterior (no se borró).
        other._save_prefs()
        restarted = ac.CloudService(other.data_dir)
        restarted.client = Client(self.server)
        self._clouds.append(restarted)
        self.assertEqual(self.read(restarted.profile_media()["avatar"]), old_avatar)
        # Cuando vuelve la red, se descarga la nueva y la anterior se limpia.
        media, error = self.run_op(restarted.refresh_profile_media, restarted)
        self.assertIsNone(error)
        self.assertEqual(self.read(media["avatar"]), new_avatar)
        self.assertEqual(media["download_failed"], {})
        self.assertFalse(os.path.exists(old_avatar_file))

    def test_server_errors_and_missing_files_never_delete_valid_local_copies(self):
        other = self.second_device()
        avatar, banner = webp_bytes((1, 1, 1)), webp_bytes((2, 2, 2), (1500, 500))
        self.set_image("avatar", avatar)
        self.set_image("banner", banner)
        media, _ = self.run_op(other.refresh_profile_media, other)
        kept = dict(media)
        self.set_image("avatar", webp_bytes((5, 5, 5)))
        self.set_image("banner", webp_bytes((6, 6, 6), (1500, 500)))
        for kind in ("avatar", "banner"):
            del self.server.files[next(k for k in self.files() if f"/{kind}-" in k)]
        for failure in (None, ac.CloudError("http_503", "unavailable", 503)):
            if failure is not None:
                self.fail_download(other, "avatar", failure)
                self.fail_download(other, "banner", failure)
            media, error = self.run_op(other.refresh_profile_media, other)
            self.assertIsNone(error)
            self.assertEqual(set(media["download_failed"]), {"avatar", "banner"})
            self.assertEqual(media["avatar"], kept["avatar"])
            self.assertEqual(media["banner"], kept["banner"])
            self.assertEqual(self.read(media["avatar"]), avatar)
            self.assertEqual(self.read(media["banner"]), banner)

    def test_total_outage_reports_error_and_keeps_everything(self):
        other = self.second_device()
        self.set_image("avatar", webp_bytes((1, 1, 1)))
        media, _ = self.run_op(other.refresh_profile_media, other)
        self.server.down = True
        again, error = self.run_op(other.refresh_profile_media, other)
        self.assertIsNotNone(error)
        self.assertEqual(again["avatar"], media["avatar"])
        self.assertTrue(os.path.isfile(again["avatar"]))

    def test_expired_session_during_download_is_not_swallowed(self):
        self.set_image("avatar", webp_bytes((1, 1, 1)))
        other = self.second_device()
        self.fail_download(other, "avatar", ac.AuthExpiredError())
        with mock.patch.object(other, "_authed", side_effect=lambda f, *a: f(other.prefs["session"]["access_token"], *a)):
            _media, error = self.run_op(other.refresh_profile_media, other)
        self.assertIsInstance(error, ac.AuthExpiredError)

    def test_logout_and_login_again_keeps_images_of_that_account_only(self):
        self.set_image("avatar", webp_bytes((1, 2, 3)))
        avatar = self.cloud.profile_media()["avatar"]
        self.cloud.sign_out()
        self.assertEqual(self.cloud.profile_media()["avatar"], None, "sin sesión no hay foto")
        login(self.cloud, B)
        media, _ = self.run_op(self.cloud.refresh_profile_media)
        self.assertIsNone(media["avatar"], "la cuenta B no ve la foto de A")
        self.cloud.sign_out()
        login(self.cloud, A)
        self.assertEqual(self.cloud.profile_media()["avatar"], avatar)
        media, _ = self.run_op(self.cloud.refresh_profile_media)
        self.assertEqual(media["avatar"], avatar)

    def test_accounts_are_isolated(self):
        media, _ = self.set_image("avatar", webp_bytes((1, 2, 3)))
        key_a = media["avatar_path"]
        other = self.service("pc_b")
        login(other, B)
        token_b = f"t:{B}"
        # B no puede leer el fichero ni la fila de A.
        with self.assertRaises(ac.CloudError) as caught:
            other.client.download(token_b, key_a)
        self.assertEqual(caught.exception.status, 403)
        self.assertIsNone(other.client.get_profile_media(token_b, A))
        # B no puede cambiar la fila de A ni apuntar su perfil a ficheros de A.
        with self.assertRaises(ac.CloudError):
            other.client.update_profile_media(token_b, A, {"avatar_path": None})
        self.assertEqual(self.server.profile_rows[A]["avatar_path"], key_a)
        with self.assertRaises(ac.CloudError) as caught:
            other.client.update_profile_media(token_b, B, {"avatar_path": key_a})
        self.assertEqual(caught.exception.code, "23514")
        # Ni subir ni borrar en la carpeta de A.
        with self.assertRaises(ac.CloudError):
            other.client.upload(token_b, f"{A}/profile/avatar-x.webp", b"x", "image/webp")
        with self.assertRaises(AssertionError):
            other.client.remove_objects(token_b, [key_a])
        self.assertIn(key_a, self.server.files)

    def test_paths_of_other_accounts_are_never_used_locally(self):
        self.assertTrue(ac.CloudService.valid_profile_media_key(f"{A}/profile/avatar-abc.webp", A, "avatar"))
        for key in (f"{B}/profile/avatar-abc.webp", f"{A}/profile/banner-abc.webp", f"{A}/avatar-abc.webp",
                    f"{A}/profile/avatar-../../x.webp", f"{A}/profile/avatar-abc.exe", "", None):
            self.assertFalse(ac.CloudService.valid_profile_media_key(key, A, "avatar"), key)
        # Una fila manipulada que apunta a otra cuenta se ignora (no se descarga).
        self.server.profile_rows[A] = {"id": A, "avatar_path": f"{B}/profile/avatar-abc.webp",
                                       "banner_path": None, "media_updated_at": None}
        media, error = self.run_op(self.cloud.refresh_profile_media)
        self.assertIsNone(error)
        self.assertIsNone(media["avatar"])
        self.assertFalse([r for r in self.server.requests if B in r[2] and r[1] == "GET" and "storage" in r[2]])

    def test_switching_account_during_upload_discards_the_result(self):
        gate = threading.Event()
        self.server.gate = (r"POST /storage/", gate)
        waiter = Waiter(self.cloud)
        self.cloud.set_profile_image("avatar", webp_bytes(), ".webp", waiter)
        self.assertTrue(self.server.entered.wait(5))
        self.cloud.sign_out()
        login(self.cloud, B)
        gate.set()
        media, error = waiter.wait()
        self.assertIsInstance(error, ac.AccountChangedError)
        self.assertIsNone(self.server.profile_rows.get(B, {}).get("avatar_path"))
        self.assertIsNone(self.cloud.profile_media()["avatar"])

    def test_game_sync_never_deletes_profile_images(self):
        media, _ = self.set_image("avatar", webp_bytes())
        images = self.cloud.library_paths(A)[1]
        game = new_game("Hades", images, cover=b"cover-1")
        self.cloud.request_push([game], {"language": "es", "theme": "slate", "keybinds": {}})
        self.assertTrue(self.cloud.wait_idle(10))
        with open(game["image_path"], "wb") as handle:
            handle.write(b"cover-2")
        self.cloud.request_push([game], {"language": "es", "theme": "slate", "keybinds": {}})
        self.assertTrue(self.cloud.wait_idle(10))
        self.cloud.request_push([], {"language": "es", "theme": "slate", "keybinds": {}})
        self.assertTrue(self.cloud.wait_idle(10))
        self.assertIn(media["avatar_path"], self.server.files)
        self.assertEqual(self.server.profile_rows[A]["avatar_path"], media["avatar_path"])

    def test_account_deletion_cleanup_removes_local_profile_images(self):
        media, _ = self.set_image("avatar", webp_bytes())
        state = os.path.join(self.cloud.data_dir, "cloud", f"profile_{A}.json")
        self.assertTrue(os.path.isfile(state))
        removed = self.cloud.finish_account_deletion(A)
        self.assertFalse(os.path.exists(media["avatar"]))
        self.assertFalse(os.path.exists(state))
        self.assertIn(state, removed)

    def test_invalid_input_is_rejected_before_any_request(self):
        with self.assertRaises(ValueError):
            self.cloud.set_profile_image("icono", webp_bytes(), ".webp", lambda *a: None)
        with self.assertRaises(ValueError):
            self.cloud.set_profile_image("avatar", webp_bytes(), ".exe", lambda *a: None)
        with self.assertRaises(ValueError):
            self.cloud.set_profile_image("avatar", b"x" * (ac.PROFILE_MEDIA_MAX_BYTES + 1), ".webp",
                                         lambda *a: None)
        self.assertEqual(self.server.requests, [])
        self.cloud.sign_out()
        self.assertFalse(self.cloud.set_profile_image("avatar", webp_bytes(), ".webp", lambda *a: None))
        self.assertFalse(self.cloud.refresh_profile_media(lambda *a: None))


# ---------------------------------------------------------------------------
# Interfaz: «Mi perfil» con la aplicación real
# ---------------------------------------------------------------------------
@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class ProfileMediaAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="avilon_media_app_")
        env = mock.patch.dict(os.environ, {"XDG_DATA_HOME": self.tmp, "XDG_CONFIG_HOME": self.tmp})
        env.start()
        self.addCleanup(env.stop)
        for module in (Avilon_clean, ap):
            patcher = mock.patch.object(module, "messagebox")
            box = patcher.start()
            box.askyesno.return_value = True
            self.addCleanup(patcher.stop)
        self.profile_box = ap.messagebox
        self.data_dir = Avilon_clean.prepare_app_data_dir()
        self.assertTrue(self.data_dir.startswith(self.tmp))
        self.server = Server()
        self.cloud = None
        self.root = None
        self.app = None
        self.images = os.path.join(self.tmp, "imagenes")
        os.makedirs(self.images)

    def tearDown(self):
        self.close_app()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def close_app(self):
        if self.app is not None:
            try:
                self.app.stop_periodic_sync()
            except Exception:  # noqa: BLE001
                pass
        if self.cloud is not None:
            self.cloud.wait_idle(5)
            self.cloud.shutdown(timeout=1)
        if self.root is not None:
            try:
                for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                    self.root.after_cancel(timer)
                self.root.destroy()
            except tk.TclError:
                pass
        self.root = self.app = self.cloud = None

    def open_app(self, uid=A, language="es", theme="slate"):
        self.close_app()
        with open(os.path.join(self.data_dir, "avilon_config.json"), "w", encoding="utf-8") as handle:
            json.dump({"language": language, "theme": theme, "startup": False, "tutorial_completed": True}, handle)
        self.cloud = ac.CloudService(self.data_dir)
        self.cloud.client = ProfileClient(self.server)
        self.cloud.prefs["libraries_version"] = ac.LIBRARIES_VERSION
        if uid:
            session_login(self.cloud, uid, with_profile_fields=True)
        self.cloud._save_prefs()
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"sin pantalla para Tk: {error}")
        self.root.geometry("1200x800")
        self.app = Avilon_clean.AvalonGameManager(self.root, cloud=self.cloud, on_logout=lambda: None)
        self.pump(1.0)
        return self.app

    def pump(self, seconds=0.3):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                self.root.update()
            except tk.TclError:
                return
            time.sleep(0.01)

    def wait_for(self, condition, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.pump(0.05)
            if condition():
                return True
        return False

    def view(self):
        return self.app.profile_view

    def edit(self, kind, path):
        editor = self.view().open_editor(kind, path)
        self.assertIsNotNone(editor)
        self.pump(0.2)
        return editor

    def test_hero_has_banner_photo_and_integrated_edit_buttons(self):
        app = self.open_app()
        view = app.show_profile_view()
        self.pump(0.5)
        self.assertEqual(view.values["avatar"], "")
        self.assertEqual(view.values["banner"], "")
        texts = widget_texts(view.frame)
        for text in ("Añadir foto", "🖼  Añadir portada", "Ana López", "ana@example.invalid", "Cuenta AVILON"):
            self.assertIn(text, texts)
        self.assertIn("AL", texts, "sin foto: iniciales")
        self.assertNotIn("remove_photo", view.buttons)
        self.assertNotIn("remove_banner", view.buttons)

    def test_change_photo_and_banner_with_preview_then_remove(self):
        app = self.open_app()
        view = app.show_profile_view()
        self.pump(0.4)
        # Foto: el editor muestra vista previa y permite encuadrar y acercar.
        editor = self.edit("avatar", make_image(self.images, "foto.png", size=(1200, 800)))
        self.assertTrue(editor.window.winfo_ismapped())
        before = editor.crop_box()
        self.assertAlmostEqual(before[2] - before[0], before[3] - before[1], places=3, msg="recorte cuadrado")
        editor.set_zoom(2.0)
        editor._press(types.SimpleNamespace(x=100, y=100))
        editor._motion(types.SimpleNamespace(x=160, y=100))
        after = editor.crop_box()
        self.assertLess(after[2] - after[0], before[2] - before[0], "más zoom, recorte menor")
        self.assertGreaterEqual(after[0], 0)
        self.assertEqual(len(editor._previews), 2, "vista previa grande y pequeña")
        editor.save()
        self.assertTrue(self.wait_for(lambda: editor.closed and view.busy is None))
        avatar = self.server.profile_rows[A]["avatar_path"]
        self.assertTrue(avatar.startswith(f"{A}/profile/avatar-"))
        self.assertTrue(self.wait_for(lambda: self.view().values.get("avatar")))
        self.assertNotIn("AL", widget_texts(app.profile_button), "la barra lateral muestra la foto")
        self.assertIn("remove_photo", self.view().buttons)
        # Portada
        editor = self.edit("banner", make_image(self.images, "portada.jpg", size=(1600, 900), fmt="JPEG"))
        left, top, right, bottom = editor.crop_box()
        self.assertAlmostEqual((right - left) / (bottom - top), 3.0, places=3)
        editor.save()
        self.assertTrue(self.wait_for(lambda: editor.closed and self.view().values.get("banner")))
        self.assertIn("remove_banner", self.view().buttons)
        # Quitar ambas (con confirmación)
        self.view().buttons["remove_photo"].invoke()
        self.assertTrue(self.wait_for(lambda: not self.view().values.get("avatar")))
        self.view().buttons["remove_banner"].invoke()
        self.assertTrue(self.wait_for(lambda: not self.view().values.get("banner")))
        self.assertEqual(self.profile_box.askyesno.call_count, 2)
        self.assertIsNone(self.server.profile_rows[A]["avatar_path"])
        self.assertIsNone(self.server.profile_rows[A]["banner_path"])
        self.assertEqual([k for k in self.server.files if "/profile/" in k], [])
        self.assertIn("AL", widget_texts(app.profile_button), "vuelve la imagen predeterminada")

    def test_cancel_and_declined_confirmation_change_nothing(self):
        app = self.open_app()
        view = app.show_profile_view()
        self.pump(0.3)
        editor = self.edit("avatar", make_image(self.images, "foto.png"))
        editor.close()
        self.pump(0.2)
        self.assertNotIn(A, [uid for uid, row in self.server.profile_rows.items() if row.get("avatar_path")])
        self.assertFalse([r for r in self.server.requests if r[1] in ("POST", "PATCH") and "profile" in r[2]])
        editor = self.edit("avatar", make_image(self.images, "foto2.png"))
        editor.save()
        self.assertTrue(self.wait_for(lambda: editor.closed and self.view().values.get("avatar")))
        self.profile_box.askyesno.return_value = False
        self.view().buttons["remove_photo"].invoke()
        self.pump(0.3)
        self.assertIsNotNone(self.server.profile_rows[A]["avatar_path"])

    def test_invalid_file_shows_message_and_opens_no_editor(self):
        app = self.open_app()
        view = app.show_profile_view()
        self.pump(0.3)
        small = make_image(self.images, "mini.png", size=(50, 50))
        self.assertIsNone(view.open_editor("avatar", small))
        self.profile_box.showerror.assert_called_once()
        self.assertIn("128 × 128", self.profile_box.showerror.call_args[0][1])
        # Elegir archivo: el diálogo del sistema se usa con filtro de imágenes.
        with mock.patch.object(ap.filedialog, "askopenfilename", return_value="") as ask:
            view.choose_image("banner")
        patterns = ask.call_args.kwargs["filetypes"][0][1]
        for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp", "*.gif", "*.bmp"):
            self.assertIn(ext, patterns)

    def test_upload_error_keeps_editor_open_and_profile_unchanged(self):
        app = self.open_app()
        view = app.show_profile_view()
        self.pump(0.3)
        editor = self.edit("avatar", make_image(self.images, "foto.png"))
        editor.save()
        self.assertTrue(self.wait_for(lambda: editor.closed))
        previous = self.server.profile_rows[A]["avatar_path"]
        self.server.down = True
        editor = self.edit("avatar", make_image(self.images, "otra.png", color=(200, 10, 10)))
        editor.save()
        self.assertTrue(self.wait_for(lambda: not editor.busy))
        self.assertFalse(editor.closed, "la ventana sigue abierta para reintentar")
        self.assertIn("No se pudo guardar", editor.status.cget("text"))
        self.assertEqual(self.server.profile_rows[A]["avatar_path"], previous)
        self.assertTrue(self.view().values["avatar"])
        self.assertIn("No se pudo guardar", self.view().values["media_status"])
        editor.close()

    def test_images_come_back_after_logout_login_and_restart(self):
        app = self.open_app()
        view = app.show_profile_view()
        self.pump(0.3)
        editor = self.edit("avatar", make_image(self.images, "foto.png"))
        editor.save()
        self.assertTrue(self.wait_for(lambda: editor.closed and self.view().values.get("avatar")))
        key = self.server.profile_rows[A]["avatar_path"]
        # Reiniciar AVILON (otra instancia sobre los mismos datos).
        self.close_app()
        self.open_app()
        self.assertNotIn("AL", widget_texts(self.app.profile_button), "foto disponible al arrancar")
        # Borrar la copia local: se recupera de la nube al abrir el perfil.
        shutil.rmtree(os.path.join(self.data_dir, "accounts", A, "profile"))
        self.app._profile_media_cache = None
        view = self.app.show_profile_view()
        self.assertTrue(self.wait_for(lambda: self.view().values.get("avatar")))
        with open(self.view().values["avatar"], "rb") as handle:
            self.assertEqual(handle.read(), self.server.files[key])
        # Cerrar sesión y entrar con otra cuenta: nunca se muestra la foto de A.
        self.cloud.sign_out()
        session_login(self.cloud, B, with_profile_fields=True)
        self.app._on_login_success()
        self.pump(0.5)
        view = self.app.show_profile_view()
        self.pump(0.5)
        self.assertEqual(self.view().values["avatar"], "")
        self.assertEqual(self.view().values["display_name"], "Bruno")

    def test_server_without_migration_disables_editing_with_message(self):
        self.server.media_columns = False
        app = self.open_app()
        app.show_profile_view()
        self.assertTrue(self.wait_for(lambda: self.view().values.get("media_status")))
        self.assertEqual(self.view().values["media_status"], ac.cloud_text("es", "profile_err_unsupported"))
        self.assertFalse(self.view().buttons["change_photo"].enabled)

    def test_guest_profile_has_no_image_editing(self):
        app = self.open_app(uid=None)
        view = app.show_profile_view()
        self.pump(0.3)
        for name in ("change_photo", "change_banner", "remove_photo", "remove_banner"):
            self.assertNotIn(name, view.buttons)

    def test_all_themes_and_languages_render_without_raw_keys(self):
        avatar = make_image(self.images, "foto.png")
        for index, (theme, language) in enumerate(zip(THEMES, LANGUAGES)):
            with self.subTest(theme=theme, language=language):
                app = self.open_app(language=language, theme=theme)
                view = app.show_profile_view()
                self.pump(0.3)
                if index == 0:
                    editor = self.edit("avatar", avatar)
                    editor.save()
                    self.assertTrue(self.wait_for(lambda: editor.closed))
                for width in (560, 1100):
                    self.view()._on_resize(types.SimpleNamespace(width=width))
                    self.pump(0.1)
                texts = [t for t in widget_texts(self.view().frame) if t]
                raw = [t for t in texts if t.startswith(("profile_", "delete_account"))]
                self.assertEqual(raw, [], "claves sin traducir")
                self.assertIn(ac.cloud_text(language, "profile_title"), texts)
                self.assertTrue(any(ac.cloud_text(language, "profile_add_banner") in t for t in texts))
                self.assertIn(ac.cloud_text(language, "profile_change_photo"), texts, "la foto sigue tras reiniciar")
                self.close_app()

    def test_new_texts_exist_in_all_languages(self):
        keys = set(ac.PROFILE_TEXTS["es"])
        for language in LANGUAGES:
            missing = sorted(k for k in keys if k not in ac.TEXTS[language])
            self.assertEqual(missing, [], language)
            # Y todo el perfil existente también está traducido (no solo es/en).
            profile_keys = [k for k in ac.TEXTS["es"] if k.startswith("profile_")]
            self.assertEqual(sorted(k for k in profile_keys if k not in ac.TEXTS[language]), [], language)


if __name__ == "__main__":
    unittest.main()
