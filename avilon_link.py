"""Apertura de AVILON desde enlaces avilon://auth/recovery (Linux y Windows).

Cuando el usuario pulsa «Restablecer contraseña» en el correo, Supabase valida
el enlace y redirige el navegador a ``avilon://auth/recovery#access_token=...``.
El sistema lanza entonces ``avilon <enlace>``.  Este módulo se encarga de que:

* si AVILON ya está abierto, el proceso nuevo le entregue el enlace por un
  canal local privado y termine al momento;
* si no lo está, se arranque AVILON SIN el enlace en la línea de órdenes (que
  otros usuarios del equipo pueden leer) y se le entregue por el mismo canal;
* solo se acepten direcciones avilon://auth/recovery bien formadas.

El canal es ``multiprocessing.connection`` con clave de autenticación:
socket Unix dentro de un directorio 0700 en Linux y *named pipe* en Windows.
La clave (aleatoria en cada arranque) se guarda en la carpeta de datos del
usuario con permisos 0600.  Nada de esto modifica la lógica de autenticación:
el enlace recibido se valida igual que uno pegado a mano.
"""

import hashlib
import json
import os
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from multiprocessing.connection import Client, Listener

from avilon_cloud import APP_LINK_SCHEME, is_app_recovery_link

MAX_MESSAGE_BYTES = 16 * 1024
KEY_FILE = "avilon_link.key"
CONNECT_TIMEOUT = 5.0
HANDOFF_TIMEOUT = 20.0
WINDOWS_PROTOCOL_KEY = r"Software\Classes\avilon"


# ---------------------------------------------------------------------------
# Argumentos de la línea de órdenes
# ---------------------------------------------------------------------------
def find_link_argument(argv):
    """Primer argumento que sea un enlace avilon://auth/recovery válido (o None)."""
    for arg in argv or ():
        if isinstance(arg, str) and arg[:len(APP_LINK_SCHEME) + 1].lower() == APP_LINK_SCHEME + ":":
            if is_app_recovery_link(arg):
                return arg
    return None


def strip_link_arguments(argv):
    """Los argumentos sin ningún enlace avilon: (para relanzar sin exponerlo)."""
    prefix = APP_LINK_SCHEME + ":"
    return [arg for arg in argv or () if not (isinstance(arg, str) and arg[:len(prefix)].lower() == prefix)]


def relaunch_command(argv=None, executable=None, frozen=None):
    """Orden para arrancar otra vez AVILON igual que ahora, pero sin enlaces."""
    argv = list(sys.argv if argv is None else argv)
    executable = executable or sys.executable
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    rest = strip_link_arguments(argv[1:])
    if frozen:
        return [executable, *rest]
    if sys.platform == "win32":   # sin ventana de consola
        pythonw = os.path.join(os.path.dirname(executable), "pythonw.exe")
        if os.path.isfile(pythonw):
            executable = pythonw
    return [executable, os.path.abspath(argv[0]), *rest]


# ---------------------------------------------------------------------------
# Rutas y claves del canal privado
# ---------------------------------------------------------------------------
def _private_dir(path):
    """Crear (o comprobar) un directorio del usuario actual con permisos 0700."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    import stat
    if not stat.S_ISDIR(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
        raise OSError(f"directorio no seguro: {path}")
    if info.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def runtime_dir(base=None):
    """Directorio privado para el socket y el bloqueo (Linux)."""
    if base is None:
        candidate = os.environ.get("XDG_RUNTIME_DIR")
        if candidate and os.path.isdir(candidate):
            base = candidate
        else:
            return _private_dir(os.path.join(tempfile.gettempdir(), f"avilon-{os.getuid()}"))
    return _private_dir(os.path.join(base, "avilon"))


def _windows_pipe_name(data_dir):
    # Un nombre por usuario: la carpeta de datos (%APPDATA%\\avilon) es distinta para cada uno.
    digest = hashlib.sha256(os.path.abspath(data_dir).lower().encode("utf-8")).hexdigest()[:24]
    return rf"\\.\pipe\avilon-link-{digest}"


class LinkChannel:
    """Dónde escucha la instancia principal y con qué clave."""

    def __init__(self, data_dir, platform=None, runtime_base=None):
        self.data_dir = data_dir
        self.platform = platform or sys.platform
        self.windows = self.platform == "win32"
        self.key_file = os.path.join(data_dir, KEY_FILE)
        if self.windows:
            self.family = "AF_PIPE"
            self.address = _windows_pipe_name(data_dir)
            self.lock_file = os.path.join(data_dir, "avilon_link.lock")
        else:
            self.family = "AF_UNIX"
            directory = runtime_dir(runtime_base)
            self.address = os.path.join(directory, "link.sock")
            self.lock_file = os.path.join(directory, "link.lock")

    def write_key(self):
        key = secrets.token_bytes(32)
        temporary = self.key_file + f".{os.getpid()}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.write(fd, key.hex().encode("ascii"))
        finally:
            os.close(fd)
        os.replace(temporary, self.key_file)
        return key

    def read_key(self):
        try:
            with open(self.key_file, "rb") as handle:
                return bytes.fromhex(handle.read(256).decode("ascii").strip())
        except (OSError, ValueError, UnicodeDecodeError):
            return None


# ---------------------------------------------------------------------------
# Bloqueo de instancia principal (la que recibe los enlaces)
# ---------------------------------------------------------------------------
class _InstanceLock:
    def __init__(self, path):
        self.path = path
        self.fd = None

    def acquire(self):
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self):
        if self.fd is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                try:
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None


# ---------------------------------------------------------------------------
# Servidor (instancia principal)
# ---------------------------------------------------------------------------
def decode_message(data):
    """Validar un mensaje recibido; devuelve el enlace o None."""
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_MESSAGE_BYTES:
        return None
    try:
        message = json.loads(bytes(data).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(message, dict) or message.get("v") != 1 or message.get("type") != "recovery_link":
        return None
    url = message.get("url")
    return url if is_app_recovery_link(url) else None


def encode_message(url):
    return json.dumps({"v": 1, "type": "recovery_link", "url": url}).encode("utf-8")


class LinkServer:
    """Escucha enlaces de otros procesos de AVILON del mismo usuario."""

    def __init__(self, channel):
        self.channel = channel
        self._lock = _InstanceLock(channel.lock_file)
        self._listener = None
        self._thread = None
        self._closed = threading.Event()
        self.listening = False

    def start(self, on_link):
        """Empezar a escuchar si ninguna otra instancia lo hace.  ``on_link`` se
        llama desde un hilo secundario: debe limitarse a encolar el enlace."""
        try:
            if not self._lock.acquire():
                return False
            key = self.channel.write_key()
            if not self.channel.windows:
                try:   # socket de una ejecución anterior que terminó mal (tenemos el bloqueo)
                    os.unlink(self.channel.address)
                except FileNotFoundError:
                    pass
            self._listener = Listener(self.channel.address, self.channel.family, authkey=key)
            if not self.channel.windows:
                os.chmod(self.channel.address, 0o600)
        except OSError as error:
            print(f"No se pudo preparar la recepción de enlaces de AVILON: {error}")
            self._cleanup()
            return False
        self.listening = True
        self._thread = threading.Thread(target=self._serve, args=(on_link,), daemon=True,
                                        name="avilon-link-server")
        self._thread.start()
        return True

    def _serve(self, on_link):
        while not self._closed.is_set():
            try:
                connection = self._listener.accept()   # verifica la clave (HMAC)
            except Exception:
                if self._closed.is_set():
                    return
                time.sleep(0.05)   # clave incorrecta, cliente que se cierra...: se ignora
                continue
            try:
                url = None
                if connection.poll(CONNECT_TIMEOUT):
                    url = decode_message(connection.recv_bytes(MAX_MESSAGE_BYTES))
                connection.send_bytes(b"ok" if url else b"rejected")
                if url:
                    on_link(url)
            except Exception:
                pass   # mensaje demasiado grande o conexión rota: se descarta
            finally:
                try:
                    connection.close()
                except Exception:
                    pass

    def close(self):
        self._closed.set()
        self._cleanup()

    def _cleanup(self):
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()   # también borra el socket Unix
            except Exception:
                pass
        self._lock.release()
        self.listening = False


# ---------------------------------------------------------------------------
# Cliente (proceso lanzado por el navegador)
# ---------------------------------------------------------------------------
def send_link(channel, url, timeout=CONNECT_TIMEOUT):
    """Entregar el enlace a la instancia principal.  True si lo ha aceptado."""
    if not is_app_recovery_link(url):
        return False
    result = {"ok": False}

    def deliver():
        key = channel.read_key()
        if not key:
            return
        try:
            connection = Client(channel.address, channel.family, authkey=key)
        except Exception:
            return
        try:
            connection.send_bytes(encode_message(url))
            if connection.poll(timeout):
                result["ok"] = connection.recv_bytes(64) == b"ok"
        except Exception:
            pass
        finally:
            try:
                connection.close()
            except Exception:
                pass

    worker = threading.Thread(target=deliver, daemon=True, name="avilon-link-client")
    worker.start()
    worker.join(timeout)
    return result["ok"]


def _spawn_detached(command):
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
              "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(command, **kwargs)


def handoff_to_new_instance(channel, url, command, spawn=_spawn_detached,
                            timeout=HANDOFF_TIMEOUT, interval=0.25, sender=send_link):
    """Arrancar AVILON sin el enlace en sus argumentos y entregárselo después.

    Devuelve True si la nueva instancia lo ha recibido.  Si no lo consigue a
    tiempo, la detiene (la ha arrancado este proceso) y devuelve False: el
    llamador abre entonces AVILON él mismo con el enlace.
    """
    try:
        child = spawn(command)
    except OSError:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child.poll() is not None:
            return False   # la nueva instancia terminó (error al arrancar)
        if sender(channel, url):
            return True
        time.sleep(interval)
    try:
        child.terminate()
    except OSError:
        pass
    return False


# ---------------------------------------------------------------------------
# Reparto de enlaces dentro de la aplicación (hilo de Tk)
# ---------------------------------------------------------------------------
class RecoveryLinkRouter:
    """Recoge enlaces (de cualquier hilo) y los entrega en el hilo de Tk.

    Destino, por orden: la ventana de cuenta abierta; si no hay, la biblioteca
    (que abre la ventana de cuenta o avisa si ya hay sesión).  Mientras no
    existe ninguna de las dos (pantalla de carga, actualización), el enlace
    espera en la cola.
    """

    def __init__(self):
        self.inbox = queue.Queue()
        self.auth_window = None
        self.manager = None
        self._waiting = []

    def submit(self, url):
        if is_app_recovery_link(url):
            self.inbox.put(url)

    def has_pending(self):
        return bool(self._waiting) or not self.inbox.empty()

    def _live_auth_window(self):
        for window in (self.auth_window, getattr(self.manager, "auth_window", None)):
            if window is not None and not getattr(window, "closed", True):
                return window
        return None

    def dispatch(self):
        """Entregar lo pendiente.  Llamar SOLO desde el hilo de Tk."""
        while True:
            try:
                self._waiting.append(self.inbox.get_nowait())
            except queue.Empty:
                break
        if not self._waiting:
            return
        # Si llegan varios, solo cuenta el último (cada correo nuevo anula el anterior).
        url = self._waiting[-1]
        window = self._live_auth_window()
        if window is not None:
            self._waiting.clear()
            window.open_recovery_link(url)
        elif self.manager is not None:
            self._waiting.clear()
            self.manager.open_recovery_link(url)


# ---------------------------------------------------------------------------
# Registro del protocolo en Windows (en Linux lo hace avilon.desktop)
# ---------------------------------------------------------------------------
def windows_open_command(command):
    """Valor de shell\\open\\command: cada parte entre comillas y "%1" al final."""
    return " ".join(f'"{part}"' for part in command) + ' "%1"'


def register_windows_protocol(command, winreg_module=None):
    """Registrar avilon:// para el usuario actual (HKCU, sin administrador).

    Solo escribe si falta algo o apunta a otro programa (p. ej. si el .exe se
    movió).  Devuelve True si el registro queda correcto.
    """
    if winreg_module is None:
        try:
            import winreg as winreg_module
        except ImportError:
            return False
    reg = winreg_module
    open_command = windows_open_command(command)
    wanted = {
        WINDOWS_PROTOCOL_KEY: {"": "URL:AVILON Protocol", "URL Protocol": ""},
        WINDOWS_PROTOCOL_KEY + r"\DefaultIcon": {"": f'"{command[0]}",0'},
        WINDOWS_PROTOCOL_KEY + r"\shell\open\command": {"": open_command},
    }
    try:
        for path, values in wanted.items():
            with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_READ | reg.KEY_WRITE) as key:
                for name, value in values.items():
                    try:
                        current, kind = reg.QueryValueEx(key, name)
                    except OSError:
                        current, kind = None, None
                    if current != value or kind != reg.REG_SZ:
                        reg.SetValueEx(key, name, 0, reg.REG_SZ, value)
        return True
    except OSError as error:
        print(f"No se pudo registrar el protocolo avilon:// en Windows: {error}")
        return False


def windows_launch_command():
    """Programa que debe abrir los enlaces en Windows (el .exe, o pythonw + script)."""
    if getattr(sys, "frozen", False):
        return [os.path.abspath(sys.executable)]
    python = sys.executable
    pythonw = os.path.join(os.path.dirname(python), "pythonw.exe")
    if os.path.isfile(pythonw):
        python = pythonw
    return [os.path.abspath(python), os.path.abspath(sys.argv[0])]
