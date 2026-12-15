"""Versión interna 5.0 y comparación de versiones del actualizador.

Sin red: ``urllib.request.urlopen`` se sustituye por un servidor simulado que
responde como ``/programs/avilon/releases/latest/linux``.  No se descarga ni se
instala nada.

    python -m unittest tests.test_app_version -v
"""
import io
import json
import os
import sys
import types
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS_DIR))
sys.path.insert(0, TESTS_DIR)

try:
    import Avilon_clean  # noqa: E402
except Exception as error:  # pragma: no cover - entorno sin dependencias de la app
    Avilon_clean = None
    IMPORT_ERROR = error


class FakeResponse(io.BytesIO):
    def __init__(self, url, payload):
        super().__init__(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        self._url = url

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class VersionTests(unittest.TestCase):
    def setUp(self):
        self.requests = []

    def latest(self, payload, installed="5.0"):
        """Ejecutar check_for_updates contra un servidor simulado."""
        def urlopen(request, timeout=None):
            self.requests.append(request.full_url)
            return FakeResponse(request.full_url, payload)

        with mock.patch.object(Avilon_clean, "APP_VERSION", installed), \
                mock.patch.object(Avilon_clean.urllib.request, "urlopen", urlopen), \
                mock.patch("builtins.print") as printed:
            result = Avilon_clean.check_for_updates()
        self.printed = [" ".join(map(str, call.args)) for call in printed.call_args_list]
        return result

    @staticmethod
    def release(version, platform="linux"):
        return {"version": version, "platform": platform, "sha256": "a" * 64}

    # 1. versión interna --------------------------------------------------------------
    def test_internal_version_is_5_0(self):
        self.assertEqual(Avilon_clean.APP_VERSION, "5.0")
        self.assertEqual(Avilon_clean.parse_version(Avilon_clean.APP_VERSION), (5,))

    def test_splash_and_about_take_the_version_from_app_version(self):
        translations = Avilon_clean.AvalonGameManager.load_translations(types.SimpleNamespace())
        self.assertEqual(len(translations), 10)
        for language, texts in translations.items():
            self.assertTrue(texts["splash_version"].endswith(" 5.0"), (language, texts["splash_version"]))
        # Una sola fuente: si cambia APP_VERSION, cambia el splash.
        with mock.patch.object(Avilon_clean, "APP_VERSION", "9.9"):
            translations = Avilon_clean.AvalonGameManager.load_translations(types.SimpleNamespace())
        self.assertTrue(all(t["splash_version"].endswith(" 9.9") for t in translations.values()))
        # «Acerca de» usa APP_VERSION (no hay otro número de versión escrito a mano).
        import inspect
        about = inspect.getsource(Avilon_clean.AvalonGameManager.show_about_dialog)
        self.assertIn('f"Versión {APP_VERSION}"', about)
        source = inspect.getsource(Avilon_clean)
        for old in ("3.5", "4.2"):
            self.assertNotIn(f'"{old}"', source)
            self.assertNotIn(f"'{old}'", source)

    # 2-4. comparación con el servidor ------------------------------------------------
    def test_installed_older_versions_detect_published_5_0(self):
        for installed in ("4.2", "3.5"):
            self.requests = []
            result = self.latest(self.release("5.0"), installed=installed)
            self.assertEqual(result["version"], "5.0", installed)
            self.assertEqual(result["download_url"],
                             f"{Avilon_clean.UPDATE_SERVER}/programs/avilon/releases/5.0/linux/download")
            self.assertEqual(self.requests, [Avilon_clean.UPDATE_CHECK_URL])

    def test_installed_5_0_does_not_offer_published_4_2_or_3_5(self):
        for version in ("4.2", "3.5"):
            self.assertIsNone(self.latest(self.release(version)), version)
        self.assertEqual(self.printed, [], "no es un error: simplemente no hay actualización")

    def test_installed_5_0_ignores_same_version(self):
        for version in ("5.0", "5", "5.0.0", "5.0.0.0"):
            self.assertIsNone(self.latest(self.release(version)), version)

    def test_installed_5_0_detects_future_versions(self):
        for version in ("5.1", "5.0.1", "6.0", "5.10"):
            result = self.latest(self.release(version))
            self.assertIsNotNone(result, version)
            self.assertEqual(result["version"], version)

    def test_older_versions_are_never_updates(self):
        for version in ("4.9", "4.10", "4.2.1", "3.5", "1", "0.9"):
            self.assertIsNone(self.latest(self.release(version)), version)

    def test_comparison_is_numeric_not_textual(self):
        self.assertTrue(Avilon_clean.is_newer_version("4.10", "4.2"))
        self.assertTrue(Avilon_clean.is_newer_version("10.0", "9.9"))
        self.assertFalse(Avilon_clean.is_newer_version("4.2", "4.2.0"))
        self.assertFalse(Avilon_clean.is_newer_version("4.2.0", "4.2"))
        self.assertTrue(Avilon_clean.is_newer_version("4.2", "3.5"))
        self.assertFalse(Avilon_clean.is_newer_version("3.5", "4.2"))
        self.assertTrue(Avilon_clean.is_newer_version("5.1"))          # contra APP_VERSION
        self.assertFalse(Avilon_clean.is_newer_version("4.2"))
        self.assertFalse(Avilon_clean.is_newer_version("5.0"))
        self.assertTrue(Avilon_clean.is_newer_version("5.0", "4.2"))
        self.assertFalse(Avilon_clean.is_newer_version("4.2", "5.0"))

    # 5. plataformas --------------------------------------------------------------------
    def test_only_linux_releases_are_offered(self):
        self.assertIsNone(self.latest(self.release("9.0", platform="windows"), installed="3.5"))
        self.assertIsNone(self.latest({"version": "9.0"}, installed="3.5"))

    def test_windows_skips_the_check_and_linux_runs_it(self):
        for platform, expected_calls in (("win32", 0), ("linux", 1)):
            splash = mock.MagicMock()
            splash.update_check_finished = False
            with mock.patch.object(Avilon_clean.sys, "platform", platform):
                try:
                    Avilon_clean.SplashScreen.show(splash)
                except Exception:
                    pass  # el resto de show() necesita una ventana real
            self.assertEqual(splash.start_update_check.call_count, expected_calls, platform)
            if platform == "win32":
                self.assertTrue(splash.update_check_finished, "Windows no espera al actualizador")

    def test_download_url_still_belongs_to_the_update_server(self):
        result = self.latest(self.release("5.1"))
        Avilon_clean._validate_update_url(result["download_url"])   # no lanza

    # 6. errores ------------------------------------------------------------------------
    def test_invalid_or_broken_answers_never_raise(self):
        for payload in (self.release("4.x"), self.release(""), self.release("v4.3"), self.release("4..3"),
                        self.release(None), b"no es json", b"[]"):
            try:
                result = self.latest(payload)
            except Exception as error:  # pragma: no cover
                self.fail(f"{payload!r} lanzó {error!r}")
            self.assertIsNone(result, payload)

    def test_network_errors_never_raise(self):
        def urlopen(request, timeout=None):
            raise OSError("sin conexión")

        with mock.patch.object(Avilon_clean.urllib.request, "urlopen", urlopen), \
                mock.patch("builtins.print"):
            self.assertIsNone(Avilon_clean.check_for_updates())

    def test_parse_version_rejects_garbage(self):
        for bad in ("", "4.", ".4", "4,2", "4.2-beta", "abc", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                Avilon_clean.parse_version(bad)


if __name__ == "__main__":
    unittest.main()
