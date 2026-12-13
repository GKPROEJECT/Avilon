"""Pruebas de la apertura de AVILON desde enlaces avilon://auth/recovery.

Usan sockets Unix reales en directorios temporales (sin red, sin Supabase).
La parte de Windows (registro del protocolo) se prueba con un ``winreg``
simulado; el *named pipe* solo puede probarse en un Windows real.
"""
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from multiprocessing.connection import Client
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import avilon_link as al  # noqa: E402

LINK = "avilon://auth/recovery#access_token=at-1&expires_in=3600&refresh_token=rt-1&type=recovery"


def wait_for(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class ArgumentTests(unittest.TestCase):
    def test_find_link_argument(self):
        self.assertEqual(al.find_link_argument([LINK]), LINK)
        self.assertEqual(al.find_link_argument(["--x", LINK, "otro"]), LINK)
        self.assertEqual(al.find_link_argument(["AVILON://auth/recovery#a=1"]), "AVILON://auth/recovery#a=1")
        for argv in ([], None, ["avilon://evil/recovery#a=1"], ["https://avilon.es/#access_token=a"],
                     ["avilon://auth/recovery#" + "a" * 9000], ["/home/user/juego.png"]):
            self.assertIsNone(al.find_link_argument(argv), argv)

    def test_relaunch_command_never_contains_the_link(self):
        script = al.relaunch_command(["/usr/lib/avilon/Avilon_clean.py", LINK, "--debug"],
                                     executable="/usr/bin/python", frozen=False)
        self.assertEqual(script, ["/usr/bin/python", "/usr/lib/avilon/Avilon_clean.py", "--debug"])
        frozen = al.relaunch_command([r"C:\Apps\Avilon.exe", LINK], executable=r"C:\Apps\Avilon.exe", frozen=True)
        self.assertEqual(frozen, [r"C:\Apps\Avilon.exe"])
        self.assertNotIn(LINK, " ".join(script + frozen))
        self.assertEqual(al.strip_link_arguments(["a", "Avilon:otra-cosa", "b"]), ["a", "b"])

    def test_messages(self):
        self.assertEqual(al.decode_message(al.encode_message(LINK)), LINK)
        bad = [b"no-json", b"[]", b'{"v":2,"type":"recovery_link","url":"%s"}' % LINK.encode(),
               b'{"v":1,"type":"otro","url":"%s"}' % LINK.encode(),
               b'{"v":1,"type":"recovery_link","url":"https://avilon.es/#a=1"}',
               b"\xff\xfe", b"x" * (al.MAX_MESSAGE_BYTES + 1), "texto"]
        for data in bad:
            self.assertIsNone(al.decode_message(data), data[:40])


class ChannelTestCase(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp(prefix="avilon_link_data_")
        # Ruta corta: los sockets Unix tienen un límite de ~108 caracteres.
        self.runtime = tempfile.mkdtemp(prefix="avl-", dir="/tmp")
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()
        shutil.rmtree(self.data, ignore_errors=True)
        shutil.rmtree(self.runtime, ignore_errors=True)

    def channel(self):
        return al.LinkChannel(self.data, platform="linux", runtime_base=self.runtime)

    def server(self, received):
        server = al.LinkServer(self.channel())
        self.servers.append(server)
        return server, server.start(received.append)


@unittest.skipUnless(sys.platform.startswith("linux"), "canal con socket Unix")
class LinkServerTests(ChannelTestCase):
    def test_link_reaches_the_running_instance(self):
        received = []
        server, started = self.server(received)
        self.assertTrue(started)
        self.assertTrue(al.send_link(self.channel(), LINK))
        self.assertTrue(wait_for(lambda: received == [LINK]))

    def test_private_permissions(self):
        received = []
        server, _ = self.server(received)
        channel = self.channel()
        mode = lambda path: stat.S_IMODE(os.stat(path).st_mode)  # noqa: E731
        self.assertEqual(mode(os.path.dirname(channel.address)), 0o700)
        self.assertEqual(mode(channel.address), 0o600)
        self.assertEqual(mode(channel.key_file), 0o600)
        self.assertEqual(len(channel.read_key()), 32)

    def test_only_one_instance_listens(self):
        first, started = self.server([])
        second, started_again = self.server([])
        self.assertTrue(started)
        self.assertFalse(started_again, "la segunda instancia no escucha")
        first.close()
        third, started_third = self.server([])
        self.assertTrue(started_third, "al cerrar la primera, otra puede escuchar")

    def test_wrong_key_is_rejected_and_server_keeps_working(self):
        received = []
        server, _ = self.server(received)
        channel = self.channel()
        good = channel.read_key()
        with open(channel.key_file, "w") as handle:
            handle.write("00" * 32)
        self.assertFalse(al.send_link(channel, LINK))
        with open(channel.key_file, "w") as handle:
            handle.write(good.hex())
        self.assertTrue(al.send_link(channel, LINK))
        self.assertTrue(wait_for(lambda: received == [LINK]))

    def test_invalid_messages_are_ignored(self):
        received = []
        server, _ = self.server(received)
        channel = self.channel()
        for payload in (b"basura", al.encode_message("https://avilon.es/#access_token=a&type=recovery"),
                        b'{"v":1,"type":"recovery_link","url":"avilon://evil/recovery#a=1"}'):
            connection = Client(channel.address, channel.family, authkey=channel.read_key())
            connection.send_bytes(payload)
            self.assertEqual(connection.recv_bytes(), b"rejected")
            connection.close()
        oversized = Client(channel.address, channel.family, authkey=channel.read_key())
        try:
            # El servidor lee la longitud, rechaza el mensaje y cierra: según el
            # momento, el cliente ve la conexión cerrada al escribir o al leer.
            oversized.send_bytes(b"x" * (al.MAX_MESSAGE_BYTES + 10))
            oversized.recv_bytes()
        except (EOFError, OSError):
            pass
        oversized.close()
        self.assertFalse(al.send_link(channel, "avilon://evil/recovery#a=1"), "el cliente tampoco lo envía")
        self.assertTrue(al.send_link(channel, LINK))
        self.assertTrue(wait_for(lambda: received == [LINK]))

    def test_no_instance_running(self):
        start = time.time()
        self.assertFalse(al.send_link(self.channel(), LINK))
        self.assertLess(time.time() - start, 2)

    def test_stale_socket_from_a_crash(self):
        channel = self.channel()
        with open(channel.address, "w"):
            pass
        received = []
        server, started = self.server(received)
        self.assertTrue(started)
        self.assertTrue(al.send_link(channel, LINK))

    def test_close_removes_socket(self):
        server, _ = self.server([])
        server.close()
        self.assertFalse(os.path.exists(self.channel().address))
        self.assertFalse(al.send_link(self.channel(), LINK))

    def test_unsafe_runtime_dir_is_fixed_or_rejected(self):
        directory = os.path.join(self.runtime, "avilon")
        os.makedirs(directory, mode=0o755)
        os.chmod(directory, 0o755)
        self.channel()
        self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)
        shutil.rmtree(directory)
        os.symlink(self.data, directory)
        with self.assertRaises(OSError):
            self.channel()


@unittest.skipUnless(sys.platform.startswith("linux"), "canal con socket Unix")
class HandoffTests(ChannelTestCase):
    class Child:
        def __init__(self, on_start=None):
            self.terminated = False
            self.exit_code = None
            if on_start:
                on_start()

        def poll(self):
            return self.exit_code

        def terminate(self):
            self.terminated = True

    def test_new_instance_receives_the_link_without_it_in_argv(self):
        received, commands = [], []

        def spawn(command):
            commands.append(command)
            # La "nueva instancia" empieza a escuchar un poco después.
            threading.Timer(0.3, lambda: self.server(received)).start()
            return self.Child()

        command = al.relaunch_command(["/usr/lib/avilon/Avilon_clean.py", LINK], executable="/usr/bin/python",
                                      frozen=False)
        self.assertTrue(al.handoff_to_new_instance(self.channel(), LINK, command, spawn=spawn,
                                                   timeout=5, interval=0.05))
        self.assertTrue(wait_for(lambda: received == [LINK]))
        self.assertNotIn(LINK, " ".join(commands[0]))

    def test_timeout_stops_the_new_instance(self):
        children = []

        def spawn(command):
            children.append(self.Child())
            return children[-1]

        self.assertFalse(al.handoff_to_new_instance(self.channel(), LINK, ["avilon"], spawn=spawn,
                                                    timeout=0.3, interval=0.05))
        self.assertTrue(children[0].terminated)

    def test_new_instance_that_crashes(self):
        child = self.Child()
        child.exit_code = 1
        self.assertFalse(al.handoff_to_new_instance(self.channel(), LINK, ["avilon"], spawn=lambda c: child,
                                                    timeout=2, interval=0.05))

    def test_cannot_start_program(self):
        def spawn(command):
            raise OSError("no existe")
        self.assertFalse(al.handoff_to_new_instance(self.channel(), LINK, ["avilon"], spawn=spawn, timeout=1))


class RouterTests(unittest.TestCase):
    class Window:
        def __init__(self):
            self.closed = False
            self.links = []

        def open_recovery_link(self, url):
            self.links.append(url)

    class Manager:
        def __init__(self):
            self.links = []
            self.auth_window = None

        def open_recovery_link(self, url):
            self.links.append(url)

    def test_waits_until_there_is_somewhere_to_deliver(self):
        router = al.RecoveryLinkRouter()
        router.submit(LINK)
        router.dispatch()
        self.assertTrue(router.has_pending())
        router.manager = self.Manager()
        router.dispatch()
        self.assertEqual(router.manager.links, [LINK])
        self.assertFalse(router.has_pending())

    def test_open_account_window_has_priority(self):
        router = al.RecoveryLinkRouter()
        router.manager = self.Manager()
        router.manager.auth_window = self.Window()
        router.submit(LINK)
        router.dispatch()
        self.assertEqual(router.manager.auth_window.links, [LINK])
        self.assertEqual(router.manager.links, [])
        router.manager.auth_window.closed = True
        router.submit(LINK)
        router.dispatch()
        self.assertEqual(router.manager.links, [LINK], "ventana cerrada: la biblioteca")

    def test_only_valid_and_latest_link(self):
        router = al.RecoveryLinkRouter()
        router.auth_window = self.Window()
        router.submit("https://avilon.es/#access_token=a&type=recovery")
        router.submit("avilon://evil/recovery#a=1")
        router.submit(LINK + "&n=1")
        router.submit(LINK + "&n=2")
        router.dispatch()
        self.assertEqual(router.auth_window.links, [LINK + "&n=2"])


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ, KEY_WRITE, REG_SZ = 1, 2, 1

    def __init__(self):
        self.values = {}
        self.writes = 0
        self.fail = False

    class _Key:
        def __init__(self, owner, path):
            self.owner, self.path = owner, path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def CreateKeyEx(self, root, path, reserved, access):
        if self.fail:
            raise OSError("acceso denegado")
        return self._Key(self, path)

    def QueryValueEx(self, key, name):
        if (key.path, name) not in self.values:
            raise FileNotFoundError(name)
        return self.values[(key.path, name)], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, value):
        self.writes += 1
        self.values[(key.path, name)] = value


class WindowsProtocolTests(unittest.TestCase):
    def test_registers_for_current_user_only_when_needed(self):
        reg = FakeWinreg()
        exe = r"C:\Program Files\AVILON\Avilon.exe"
        self.assertTrue(al.register_windows_protocol([exe], winreg_module=reg))
        key = al.WINDOWS_PROTOCOL_KEY
        self.assertEqual(reg.values[(key, "URL Protocol")], "")
        self.assertEqual(reg.values[(key, "")], "URL:AVILON Protocol")
        self.assertEqual(reg.values[(key + r"\shell\open\command", "")], f'"{exe}" "%1"')
        self.assertEqual(reg.values[(key + r"\DefaultIcon", "")], f'"{exe}",0')
        writes = reg.writes
        self.assertTrue(al.register_windows_protocol([exe], winreg_module=reg))
        self.assertEqual(reg.writes, writes, "nada que cambiar: no se escribe")
        moved = r"D:\Juegos\Avilon.exe"
        self.assertTrue(al.register_windows_protocol([moved], winreg_module=reg))
        self.assertEqual(reg.values[(key + r"\shell\open\command", "")], f'"{moved}" "%1"')

    def test_source_install_and_errors(self):
        reg = FakeWinreg()
        command = [r"C:\Python\pythonw.exe", r"C:\Avilon\Avilon_clean.py"]
        self.assertTrue(al.register_windows_protocol(command, winreg_module=reg))
        self.assertEqual(reg.values[(al.WINDOWS_PROTOCOL_KEY + r"\shell\open\command", "")],
                         r'"C:\Python\pythonw.exe" "C:\Avilon\Avilon_clean.py" "%1"')
        reg.fail = True
        self.assertFalse(al.register_windows_protocol(command, winreg_module=reg))

    def test_pipe_name_is_per_user(self):
        a = al.LinkChannel(r"C:\Users\ana\AppData\Roaming\avilon", platform="win32")
        b = al.LinkChannel(r"C:\Users\luis\AppData\Roaming\avilon", platform="win32")
        self.assertTrue(a.address.startswith(r"\\.\pipe\avilon-link-"))
        self.assertNotEqual(a.address, b.address)
        self.assertEqual(a.family, "AF_PIPE")


# ---------------------------------------------------------------------------
# Integración con Avilon_clean (sin abrir ventanas)
# ---------------------------------------------------------------------------
@unittest.skipUnless(sys.platform.startswith("linux"), "canal con socket Unix")
class StartupTests(ChannelTestCase):
    def setUp(self):
        super().setUp()
        import Avilon_clean
        self.app = Avilon_clean
        patcher = mock.patch.dict(os.environ, {"XDG_DATA_HOME": self.data, "XDG_RUNTIME_DIR": self.runtime})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.created = []
        real = al.LinkServer

        def tracking(channel):
            server = real(channel)
            self.created.append(server)
            return server
        patcher = mock.patch.object(al, "LinkServer", side_effect=tracking)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: [server.close() for server in self.created])

    def running_instance(self):
        data_dir = self.app.prepare_app_data_dir()
        received = []
        server = al.LinkServer(al.LinkChannel(data_dir))
        self.assertTrue(server.start(received.append))
        return received

    def test_link_goes_to_the_running_instance_and_process_ends(self):
        received = self.running_instance()
        with mock.patch.object(al, "handoff_to_new_instance") as handoff:
            self.assertIsNone(self.app.setup_recovery_links(["avilon", LINK]))
        handoff.assert_not_called()
        self.assertTrue(wait_for(lambda: received == [LINK]))

    def test_no_instance_hands_off_without_the_link(self):
        with mock.patch.object(al, "handoff_to_new_instance", return_value=True) as handoff:
            self.assertIsNone(self.app.setup_recovery_links(["/usr/lib/avilon/Avilon_clean.py", LINK]))
        command = handoff.call_args[0][2]
        self.assertNotIn(LINK, " ".join(command))

    def test_handoff_fails_this_process_opens_it(self):
        with mock.patch.object(al, "handoff_to_new_instance", return_value=False):
            router = self.app.setup_recovery_links(["avilon", LINK])
        self.assertTrue(router.has_pending())
        self.assertTrue(self.created[-1].listening, "y pasa a recibir los siguientes enlaces")

    def test_normal_start_listens_and_has_nothing_pending(self):
        router = self.app.setup_recovery_links(["avilon"])
        self.assertFalse(router.has_pending())
        self.assertTrue(self.created[-1].listening)
        self.assertTrue(al.send_link(al.LinkChannel(self.app.prepare_app_data_dir()), LINK))
        self.assertTrue(wait_for(lambda: not router.inbox.empty()))

    def test_second_normal_start_still_opens(self):
        self.running_instance()
        router = self.app.setup_recovery_links(["avilon"])
        self.assertIsNotNone(router, "abrir AVILON dos veces sigue funcionando como antes")
        self.assertFalse(self.created[-1].listening)


class ManagerLinkTests(unittest.TestCase):
    def setUp(self):
        import Avilon_clean
        self.app = Avilon_clean

    def manager(self, logged_in, configured=True):
        window = types.SimpleNamespace(links=[])
        window.open_recovery_link = window.links.append
        fake = types.SimpleNamespace(
            root=mock.Mock(),
            cloud=types.SimpleNamespace(configured=configured, logged_in=logged_in,
                                        email="ana@example.com", display_name="ana"),
            ct=lambda key: self.app.cloud_text("es", key),
            login_window=window,
        )
        fake.show_login_window = mock.Mock(return_value=window)
        return fake

    def test_signed_out_opens_account_window_with_link(self):
        fake = self.manager(logged_in=False)
        with mock.patch.object(self.app.messagebox, "showinfo") as info:
            self.app.AvalonGameManager.open_recovery_link(fake, LINK)
        info.assert_not_called()
        self.assertEqual(fake.login_window.links, [LINK])

    def test_signed_in_session_is_not_replaced(self):
        fake = self.manager(logged_in=True)
        with mock.patch.object(self.app.messagebox, "showinfo") as info:
            self.app.AvalonGameManager.open_recovery_link(fake, LINK)
        fake.show_login_window.assert_not_called()
        self.assertIn("ana@example.com", info.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
