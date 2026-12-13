"""Ciclo de vida de los objetos de Tk frente a los hilos de sincronización.

Problema reproducido: las imágenes y variables de Tk liberan su parte de Tcl en
``__del__``.  Si el recolector de basura de Python las libera desde un hilo
secundario (el de sincronización), esa llamada a Tk espera al hilo principal;
si el hilo principal está a su vez esperando a la sincronización (cierre de la
app), ambos quedan bloqueados.

Todo es local: GoTrue simulado, sin red ni correos.  Necesita pantalla (Tk).
"""
import gc
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkinter as tk  # noqa: E402

from PIL import Image, ImageTk  # noqa: E402

import avilon_cloud as ac  # noqa: E402
import avilon_auth  # noqa: E402
from avilon_auth import AuthWindow  # noqa: E402
from test_cloud_auth import EMAIL, OLD_PASSWORD, FakeAuthClient, FakeAuthServer  # noqa: E402

try:
    import Avilon_clean  # noqa: E402
except Exception as error:  # pragma: no cover - entorno sin dependencias de la app
    Avilon_clean = None
    IMPORT_ERROR = error


def make_root():
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise unittest.SkipTest(f"sin pantalla para Tk: {error}")
    root.withdraw()
    return root


def run_in_mainloop(root, func, limit=20):
    """Ejecutar func() desde dentro de mainloop (como un manejador de la app)."""
    result = {}

    def call():
        try:
            result["value"] = func()
        except BaseException as error:  # noqa: BLE001
            result["error"] = error
        finally:
            try:
                root.quit()
            except tk.TclError:
                pass

    root.after(10, call)
    guard = root.after(int(limit * 1000), root.quit)
    root.mainloop()
    try:
        root.after_cancel(guard)
    except tk.TclError:
        pass
    if "error" in result:
        raise result["error"]
    return result.get("value")


def cancel_timers(root):
    for timer in root.tk.splitlist(root.tk.call("after", "info")):
        try:
            root.after_cancel(timer)
        except tk.TclError:
            pass


# ---------------------------------------------------------------------------
# Ventanas de autenticación
# ---------------------------------------------------------------------------
class AuthWindowLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = make_root()

    @classmethod
    def tearDownClass(cls):
        cancel_timers(cls.root)
        gc.collect()
        cls.root.destroy()
        gc.collect()

    def setUp(self):
        self.data = tempfile.mkdtemp(prefix="avilon_lifecycle_test_")
        self.server = FakeAuthServer()
        self.outcome = []
        gc.collect()
        self.images_before = set(self.root.tk.splitlist(self.root.tk.call("image", "names")))

    def tearDown(self):
        cancel_timers(self.root)
        self.root.update()
        gc.collect()
        shutil.rmtree(self.data, ignore_errors=True)

    def new_window(self):
        cloud = ac.CloudService(self.data)
        cloud.client = FakeAuthClient(self.server)
        icon_setter = Avilon_clean.set_window_icon if Avilon_clean else None
        window = AuthWindow(self.root, cloud, language="es", icon_setter=icon_setter,
                            on_success=lambda: self.outcome.append("success"),
                            on_offline=lambda: self.outcome.append("offline"),
                            on_close=lambda: self.outcome.append("close"))
        self.root.update()
        return window

    def images_now(self):
        return set(self.root.tk.splitlist(self.root.tk.call("image", "names")))

    def assert_released(self, window, variables):
        self.assertTrue(window.closed)
        self.assertEqual(self.images_now(), self.images_before,
                         "todas las imágenes de la ventana se borran al cerrarla, sin esperar al recolector")
        for name in variables:
            self.assertFalse(self.root.getboolean(self.root.tk.call("info", "exists", name)),
                             f"variable {name} borrada")
        leftovers = [r for r in avilon_auth.collect_tk_resources(window)
                     if (isinstance(r, ImageTk.PhotoImage) and getattr(r, "_PhotoImage__photo", None))
                     or (isinstance(r, tk.Image) and r.name)
                     or (isinstance(r, tk.Variable) and r._tk is not None)]
        self.assertEqual(leftovers, [], "ningún objeto conserva un __del__ que llame a Tk")

    def variable_names(self, window):
        return [field.var._name for field in window.fields]

    def test_window_creates_tk_images_and_variables(self):
        """Control: la ventana sí crea recursos de Tk que hay que liberar."""
        window = self.new_window()
        self.assertGreater(len(self.images_now() - self.images_before), 20)
        resources = avilon_auth.collect_tk_resources(window)
        self.assertGreater(len(resources), 25)
        window._close()

    def test_close_button_releases_everything(self):
        window = self.new_window()
        names = self.variable_names(window)
        window._close()
        self.assert_released(window, names)
        self.assertEqual(self.outcome, ["close"])

    def test_successful_login_releases_everything(self):
        window = self.new_window()
        names = self.variable_names(window)
        window.email.var.set(EMAIL)
        window.password.var.set(OLD_PASSWORD)
        window._submit()
        deadline = time.time() + 5
        while not window.closed and time.time() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assert_released(window, names)
        self.assertEqual(self.outcome, ["success"])

    def test_continue_offline_releases_everything(self):
        window = self.new_window()
        names = self.variable_names(window)
        window._continue_offline()
        self.assert_released(window, names)
        self.assertEqual(self.outcome, ["offline"])

    def test_late_network_result_after_close_is_ignored(self):
        window = self.new_window()
        window.email.var.set(EMAIL)
        window.password.var.set(OLD_PASSWORD)
        window._submit()
        window.busy = False
        window._close()           # se cierra antes de que llegue la respuesta
        deadline = time.time() + 2
        while time.time() < deadline:
            window.cloud.process_events()
            self.root.update()
            time.sleep(0.01)
        self.assertEqual(self.outcome, ["close"], "la respuesta tardía no reabre ni repite nada")

    def test_garbage_collection_in_sync_thread_does_not_wait_for_tk(self):
        """Reproducción: el recolector se ejecuta en un hilo secundario mientras
        el hilo principal (dentro de mainloop) está ocupado esperando."""
        gc.collect()
        gc.disable()      # que nada se recoja antes de tiempo en el hilo principal
        try:
            window = self.new_window()
            window._close()
            del window    # queda en ciclos de referencias, pendiente del recolector

            def scenario():
                worker = threading.Thread(target=gc.collect, name="avilon-cloud-test")
                start = time.monotonic()
                worker.start()
                worker.join(3)                        # el hilo principal NO atiende a Tk
                elapsed = time.monotonic() - start
                blocked = worker.is_alive()
                while worker.is_alive():              # rescate: no dejar la batería colgada
                    self.root.update()
                    worker.join(0.05)
                return blocked, elapsed

            blocked, elapsed = run_in_mainloop(self.root, scenario)
        finally:
            gc.enable()
        self.assertFalse(blocked, "el recolector quedó esperando al hilo principal de Tk")
        self.assertLess(elapsed, 1.0)


# ---------------------------------------------------------------------------
# Cierre de la aplicación con una sincronización en curso
# ---------------------------------------------------------------------------
class FakeSyncingCloud:
    """Simula CloudService con un trabajo de sincronización en curso."""

    def __init__(self, logged_in=True):
        self.logged_in = logged_in
        self.idle = threading.Event()
        self.closing_started = threading.Event()
        self.wait_calls = 0
        self.job_finished_at = None
        self.on_first_wait = None   # se ejecuta en el hilo principal al empezar a esperar

    def wait_idle(self, timeout=6.0):
        self.wait_calls += 1
        if self.wait_calls == 1 and self.on_first_wait:
            self.on_first_wait()
        self.closing_started.set()
        return self.idle.wait(timeout)

    def start_job(self, work):
        def job():
            self.closing_started.wait(5)
            work()
            self.job_finished_at = time.monotonic()
            self.idle.set()
        thread = threading.Thread(target=job, name="avilon-cloud", daemon=True)
        thread.start()
        return thread


@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class AppClosingTests(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.app = Avilon_clean.AvalonGameManager.__new__(Avilon_clean.AvalonGameManager)
        self.app.root = self.root

    def tearDown(self):
        try:
            cancel_timers(self.root)
            self.root.destroy()
        except tk.TclError:
            pass
        gc.collect()

    def close_app(self):
        start = time.monotonic()
        self.root.after(10, self.app.on_closing)     # como el botón de cerrar
        guard = self.root.after(20000, self.root.quit)
        self.root.mainloop()
        self.closed_at = time.monotonic()
        try:
            self.root.after_cancel(guard)
        except tk.TclError:
            pass
        return self.closed_at - start

    def root_destroyed(self):
        try:
            self.root.winfo_exists()
            return False
        except tk.TclError:
            return True

    def test_close_while_sync_releases_tk_image_in_worker(self):
        """Durante el cierre, el hilo de sincronización libera una imagen de Tk."""
        self.app.cloud = cloud = FakeSyncingCloud()
        holder = [tk.PhotoImage(master=self.root, width=4, height=4)]
        cloud.start_job(lambda: holder.clear())   # __del__ de la imagen en el hilo de sincronización
        elapsed = self.close_app()
        self.assertIsNotNone(cloud.job_finished_at, "la sincronización terminó antes de cerrar")
        self.assertLessEqual(cloud.job_finished_at, self.closed_at)
        self.assertLess(elapsed, 2.0, f"el cierre no espera el tiempo máximo ({elapsed:.1f} s)")
        self.assertTrue(self.root_destroyed())

    def test_close_while_sync_releases_pil_image_in_worker(self):
        self.app.cloud = cloud = FakeSyncingCloud()
        holder = [ImageTk.PhotoImage(Image.new("RGBA", (4, 4)), master=self.root)]
        cloud.start_job(lambda: holder.clear())
        elapsed = self.close_app()
        self.assertIsNotNone(cloud.job_finished_at)
        self.assertLess(elapsed, 2.0)

    def test_close_waits_for_normal_sync_to_finish(self):
        self.app.cloud = cloud = FakeSyncingCloud()
        cloud.start_job(lambda: time.sleep(0.3))
        elapsed = self.close_app()
        self.assertIsNotNone(cloud.job_finished_at)
        self.assertLessEqual(cloud.job_finished_at, self.closed_at)
        self.assertGreaterEqual(elapsed, 0.3)
        self.assertLess(elapsed, 2.0)

    def test_close_gives_up_after_the_timeout(self):
        self.app.cloud = cloud = FakeSyncingCloud()
        self.app.CLOUD_CLOSE_TIMEOUT = 0.5
        release = threading.Event()
        cloud.start_job(lambda: release.wait(10))      # sincronización que no termina
        elapsed = self.close_app()
        release.set()
        self.assertGreaterEqual(elapsed, 0.5)
        self.assertLess(elapsed, 2.0)
        self.assertTrue(self.root_destroyed(), "la app se cierra aunque la sincronización no termine")

    def test_user_events_and_timers_are_not_processed_while_waiting(self):
        self.app.cloud = cloud = FakeSyncingCloud()
        processed = []
        self.root.bind("<<AvilonProbe>>", lambda _e: processed.append("event"))

        def queue_user_activity():
            self.root.event_generate("<<AvilonProbe>>", when="tail")
            self.root.after(0, lambda: processed.append("timer"))
        cloud.on_first_wait = queue_user_activity      # actividad que llega DURANTE el cierre
        cloud.start_job(lambda: time.sleep(0.3))
        self.close_app()
        self.assertEqual(processed, [], "durante el cierre no se atienden eventos ni temporizadores de la app")

    def test_second_close_request_is_ignored(self):
        self.app.cloud = FakeSyncingCloud()
        self.app._closing = True
        self.app.on_closing()
        self.assertFalse(self.root_destroyed())
        self.assertEqual(self.app.cloud.wait_calls, 0)

    def test_not_logged_in_closes_without_waiting(self):
        self.app.cloud = cloud = FakeSyncingCloud(logged_in=False)
        elapsed = self.close_app()
        self.assertEqual(cloud.wait_calls, 0)
        self.assertLess(elapsed, 1.0)
        self.assertTrue(self.root_destroyed())


if __name__ == "__main__":
    unittest.main()
