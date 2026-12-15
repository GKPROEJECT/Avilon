# -*- coding: utf-8 -*-
import tkinter as tk
import _tkinter
from tkinter import ttk, filedialog, messagebox, simpledialog
import json
import os
import shutil
from PIL import Image, ImageTk, ImageDraw
import webbrowser
import tkinter.font as tkFont
import urllib.parse
import re
import time
import subprocess
import sys
import platform
import shlex
from datetime import datetime, timedelta
import threading
import hashlib
import tempfile
import urllib.request
import queue
import atexit
import gc

from avilon_cloud import CloudService, PERIODIC_SYNC_SECONDS, cloud_text, ensure_game_ids, valid_account_id
from avilon_auth import AuthWindow
from avilon_profile import (ProfileView, Tooltip, TypedConfirmDialog, initials as profile_initials,
                            profile_avatar_images)
import avilon_link


# Configuración del actualizador Linux
# Versión real de la aplicación: la usan el actualizador, el splash y «Acerca de».
APP_VERSION = "5.0"

UPDATE_SERVER = "https://desktop-7btaoqb.tail65f39c.ts.net"
UPDATE_CHECK_URL = (
    f"{UPDATE_SERVER}/programs/avilon/releases/latest/linux"
)


VERSION_PATTERN = re.compile(r"[0-9]+(?:\.[0-9]+)*")


def parse_version(version):
    """Convertir «4.2» en (4, 2).  Los ceros finales no cuentan: 4.2 == 4.2.0."""
    version = str(version).strip()
    if not VERSION_PATTERN.fullmatch(version):
        raise ValueError(f"Versión no válida: {version!r}")
    parts = [int(part) for part in version.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer_version(candidate, current=None):
    """¿Es ``candidate`` posterior a ``current`` (por defecto, APP_VERSION)?

    Una versión igual o anterior nunca es una actualización."""
    return parse_version(candidate) > parse_version(APP_VERSION if current is None else current)


def check_for_updates():
    """Consultar si existe una versión Linux más reciente de AVILON."""
    try:
        request = urllib.request.Request(
            UPDATE_CHECK_URL,
            headers={"User-Agent": "AVILON-Updater"}
        )

        with urllib.request.urlopen(request, timeout=8) as response:
            _validate_update_url(response.geturl())
            release = json.loads(response.read().decode("utf-8"))

        if release.get("platform") != "linux":
            return None

        latest_version = str(release.get("version", ""))
        if not VERSION_PATTERN.fullmatch(latest_version):
            raise ValueError("El servidor devolvió una versión no válida.")

        if not is_newer_version(latest_version):
            return None  # igual o anterior a la instalada: no es una actualización

        return {
            "version": latest_version,
            "sha256": release.get("sha256"),
            "download_url": (
                f"{UPDATE_SERVER}/programs/avilon/releases/"
                f"{latest_version}/linux/download"
            )
        }

    except Exception as error:
        print(f"Error comprobando actualizaciones: {error}")
        return None


def _validate_update_url(url):
    """Rechazar URLs de actualización que no pertenezcan al servidor HTTPS."""
    parsed_url = urllib.parse.urlparse(url)
    server_url = urllib.parse.urlparse(UPDATE_SERVER)
    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != server_url.hostname
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.port not in (None, 443)
    ):
        raise ValueError("La URL de actualización no es HTTPS de confianza.")


def acquire_update_lock():
    """Impedir que dos procesos de AVILON actualicen el paquete a la vez."""
    import fcntl

    lock_path = os.path.join(
        tempfile.gettempdir(),
        f"avilon-update-{os.getuid()}.lock"
    )
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    lock_fd = os.open(lock_path, flags, 0o600)
    os.fchmod(lock_fd, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        os.close(lock_fd)
        raise RuntimeError(
            "Ya hay otra actualización de AVILON en curso."
        ) from error
    return lock_fd


def release_update_lock(lock_fd):
    """Liberar el bloqueo de actualización después de un error previo a instalar."""
    import fcntl

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)



def download_update(update_info, progress_callback=None):
    """Descargar la actualización y verificar su SHA-256."""
    download_url = update_info.get("download_url")
    expected_sha256 = str(update_info.get("sha256", "")).lower()

    if not download_url or len(expected_sha256) != 64:
        raise ValueError("Información de actualización no válida.")

    _validate_update_url(download_url)

    if not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise ValueError("El SHA-256 recibido no es válido.")

    temp_fd, temp_path = tempfile.mkstemp(
        prefix="avilon_update_",
        suffix=".pkg.tar.zst"
    )

    try:
        request = urllib.request.Request(
            download_url,
            headers={"User-Agent": "AVILON-Updater"}
        )

        with urllib.request.urlopen(request, timeout=30) as response:
            _validate_update_url(response.geturl())
            total_size = int(response.headers.get("Content-Length", 0))
            downloaded = 0
            sha256 = hashlib.sha256()

            with os.fdopen(temp_fd, "wb") as package_file:
                temp_fd = None

                while True:
                    chunk = response.read(1024 * 1024)

                    if not chunk:
                        break

                    package_file.write(chunk)
                    sha256.update(chunk)
                    downloaded += len(chunk)

                    if total_size and progress_callback:
                        progress_callback(
                            min(100, int(downloaded * 100 / total_size))
                        )

        if sha256.hexdigest().lower() != expected_sha256:
            raise ValueError(
                "La verificación SHA-256 ha fallado."
            )

        return temp_path

    except Exception:
        if temp_fd is not None:
            os.close(temp_fd)

        if os.path.exists(temp_path):
            os.remove(temp_path)

        raise


def start_update_installer(package_path, lock_fd):
    """Iniciar el instalador privilegiado, esperando al cierre de AVILON."""

    if not os.path.isfile(package_path):
        raise FileNotFoundError("No se encuentra el paquete descargado.")

    helper_code = r'''
import os
import sys
import time
import subprocess
import fcntl

app_pid = int(sys.argv[1])
package_path = sys.argv[2]
helper_path = sys.argv[3]
lock_fd = int(sys.argv[4])
error_message = None

# Esperar a que AVILON se cierre completamente.
while True:
    try:
        os.kill(app_pid, 0)
        time.sleep(0.25)
    except ProcessLookupError:
        break
    except PermissionError:
        time.sleep(0.25)

try:
    result = subprocess.run([
        "pkexec",
        "/usr/bin/pacman",
        "-U",
        "--noconfirm",
        package_path
    ], check=False)
    if result.returncode == 126:
        error_message = "Se canceló o denegó la autorización. AVILON no se actualizó."
    elif result.returncode != 0:
        error_message = (
            "pacman no pudo instalar la actualización "
            f"(código de salida {result.returncode})."
        )
except OSError as error:
    error_message = f"No se pudo iniciar el instalador: {error}"
finally:
    for temporary_file in (package_path, helper_path):
        try:
            os.remove(temporary_file)
        except OSError:
            pass

if error_message:
    try:
        import tkinter as tk
        from tkinter import messagebox
        dialog_root = tk.Tk()
        dialog_root.withdraw()
        messagebox.showerror("Actualización de AVILON", error_message)
        dialog_root.destroy()
    except Exception as error:
        print(f"{error_message} ({error})", file=sys.stderr)

try:
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
finally:
    os.close(lock_fd)

try:
    subprocess.Popen(
        ["/usr/bin/avilon"],
        start_new_session=True
    )
except OSError as error:
    try:
        import tkinter as tk
        from tkinter import messagebox
        dialog_root = tk.Tk()
        dialog_root.withdraw()
        messagebox.showerror(
            "Actualización de AVILON",
            f"No se pudo volver a iniciar AVILON: {error}"
        )
        dialog_root.destroy()
    except Exception as display_error:
        print(f"No se pudo volver a iniciar AVILON: {error} ({display_error})",
              file=sys.stderr)
'''

    fd, helper_path = tempfile.mkstemp(
        prefix="avilon_installer_",
        suffix=".py"
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as helper_file:
            helper_file.write(helper_code)

        os.chmod(helper_path, 0o700)

        subprocess.Popen(
            [
                sys.executable,
                helper_path,
                str(os.getpid()),
                package_path,
                helper_path,
                str(lock_fd)
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(lock_fd,)
        )
        os.close(lock_fd)

    except Exception:
        if os.path.exists(helper_path):
            os.remove(helper_path)
        raise


def resource_path(relative_path):
    """Obtener la ruta correcta para recursos, funciona tanto en .py como en .exe"""
    base_path = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


def get_app_data_dir():
    """Obtener el directorio de datos apropiado para el sistema operativo."""
    if sys.platform.startswith('linux'):
        data_home = os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share'))
        return os.path.join(data_home, 'Avilon')
    if sys.platform == 'win32' and getattr(sys, 'frozen', False):
        return os.path.join(os.environ.get('APPDATA', os.path.expanduser('~/AppData/Roaming')), 'Avilon')
    if getattr(sys, 'frozen', False):
        return os.path.join(os.path.expanduser('~'), '.avilon')
    return os.path.dirname(os.path.abspath(__file__))


def prepare_app_data_dir():
    """Crear datos del usuario y conservar datos de una instalación Linux anterior."""
    data_dir = get_app_data_dir()
    os.makedirs(data_dir, exist_ok=True)
    if sys.platform.startswith('linux'):
        legacy_dir = os.path.dirname(os.path.abspath(__file__))
        if os.path.abspath(legacy_dir) != os.path.abspath(data_dir):
            for filename in ('avilon_games.json', 'avilon_config.json'):
                legacy_file = os.path.join(legacy_dir, filename)
                current_file = os.path.join(data_dir, filename)
                if os.path.isfile(legacy_file) and not os.path.exists(current_file):
                    shutil.copy2(legacy_file, current_file)
    return data_dir


def set_window_icon(window):
    """Apply platform-appropriate, high-resolution Avilon window icons."""
    try:
        if sys.platform == 'win32':
            icon_path = resource_path('logo.ico')
            if os.path.isfile(icon_path):
                window.iconbitmap(icon_path)
                return

        icon_path = resource_path('logo.png')
        if os.path.isfile(icon_path):
            with Image.open(icon_path) as source:
                master_icon = source.convert('RGBA')
            icon_sizes = (16, 24, 32, 48, 64, 128, 256)
            icons = tuple(
                ImageTk.PhotoImage(
                    fit_icon_to_square(master_icon, size),
                    master=window,
                )
                for size in icon_sizes
            )
            window.iconphoto(True, *icons)
            window._avilon_icons = icons
            return

        logo_path = resource_path('logo.png')
        if os.path.isfile(logo_path):
            with Image.open(logo_path) as logo:
                icon = ImageTk.PhotoImage(fit_icon_to_square(logo), master=window)
            window.iconphoto(True, icon)
            window._avilon_icons = (icon,)
    except Exception as e:
        print(f"No se pudo aplicar el icono de Avilon: {e}")


def fit_icon_to_square(image, size=128):
    image = image.convert('RGBA')
    image.thumbnail((size, size), Image.Resampling.LANCZOS)
    square = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    square.alpha_composite(image, ((size - image.width) // 2, (size - image.height) // 2))
    return square


def desktop_entry_quote(value):
    """Escapar argumentos para la sintaxis Exec de archivos .desktop."""
    escaped = (value.replace('\\', '\\\\').replace('"', '\\"')
               .replace('$', '\\$').replace('`', '\\`').replace('%', '%%'))
    return f'"{escaped}"'


def get_primary_monitor_bounds(window):
    """Return the primary monitor bounds, with a Tk screen-size fallback."""
    if sys.platform.startswith('linux'):
        try:
            import gi
            gi.require_version('Gdk', '3.0')
            from gi.repository import Gdk

            display = Gdk.Display.get_default()
            if display is not None:
                monitor = display.get_primary_monitor()
                if monitor is None and display.get_n_monitors() > 0:
                    monitors = [
                        display.get_monitor(index)
                        for index in range(display.get_n_monitors())
                    ]
                    monitor = next(
                        (
                            candidate for candidate in monitors
                            if candidate is not None
                            and candidate.get_geometry().x <= 0
                            < candidate.get_geometry().x + candidate.get_geometry().width
                            and candidate.get_geometry().y <= 0
                            < candidate.get_geometry().y + candidate.get_geometry().height
                        ),
                        monitors[0]
                    )
                if monitor is not None:
                    geometry = monitor.get_geometry()
                    if geometry.width > 0 and geometry.height > 0:
                        return geometry.x, geometry.y, geometry.width, geometry.height
        except (ImportError, ValueError, AttributeError, RuntimeError):
            pass

    return 0, 0, window.winfo_screenwidth(), window.winfo_screenheight()


def center_window_on_primary_monitor(window, width, height):
    """Center a Tk window on the primary display (placement may be WM-managed on Wayland)."""
    monitor_x, monitor_y, monitor_width, monitor_height = get_primary_monitor_bounds(window)
    width = min(width, monitor_width)
    height = min(height, monitor_height)
    x = monitor_x + (monitor_width - width) // 2
    y = monitor_y + (monitor_height - height) // 2
    window.geometry(f"{width}x{height}+{x}+{y}")
    return x, y, width, height


def is_path_within(path, directory):
    try:
        return os.path.commonpath((os.path.abspath(path), os.path.abspath(directory))) == os.path.abspath(directory)
    except (OSError, ValueError):
        return False


def mousewheel_units(event):
    if getattr(event, 'num', None) == 4:
        return -3
    if getattr(event, 'num', None) == 5:
        return 3
    delta = getattr(event, 'delta', 0)
    if abs(delta) >= 120:
        return -int(delta / 120)
    return -1 if delta > 0 else 1 if delta < 0 else 0


import threading
if sys.platform == 'win32':
    import winreg
else:
    winreg = None
try:
    import pygetwindow as gw
except ImportError:
    gw = None


class UpdateWindow:
    """Ventana gráfica para actualizar AVILON en Linux."""

    def __init__(
        self,
        update_info,
        on_later=None,
        parent=None,
        on_prepare_install=None
    ):
        self.update_info = update_info
        self.on_later = on_later
        self.parent = parent
        self.on_prepare_install = on_prepare_install
        self.update_started = False
        self.update_lock_fd = None
        self.events = queue.Queue()
        self.root = tk.Toplevel(parent) if parent else tk.Tk()
        self.root.title("Actualización de AVILON")
        self.root.geometry("440x270")
        self.root.resizable(False, False)
        self.root.configure(bg="#202124")
        self.root.protocol("WM_DELETE_WINDOW", self.later)
        if parent:
            self.root.transient(parent)
            self.root.grab_set()

        self.progress = tk.DoubleVar(value=0)

        tk.Label(
            self.root,
            text="¡Hay una nueva versión de AVILON!",
            bg="#202124",
            fg="white",
            font=("Arial", 15, "bold")
        ).pack(pady=(25, 10))

        tk.Label(
            self.root,
            text=f"Versión disponible: {update_info['version']}",
            bg="#202124",
            fg="#cccccc",
            font=("Arial", 11)
        ).pack(pady=5)

        self.status = tk.Label(
            self.root,
            text="Preparado para actualizar",
            bg="#202124",
            fg="#cccccc"
        )
        self.status.pack(pady=10)

        self.progress_bar = ttk.Progressbar(
            self.root,
            variable=self.progress,
            maximum=100,
            length=350,
            mode="determinate"
        )
        self.progress_bar.pack(pady=5)

        buttons = tk.Frame(self.root, bg="#202124")
        buttons.pack(pady=15)

        self.button = ttk.Button(
            buttons,
            text="Actualizar ahora",
            command=self.start_update
        )
        self.button.pack(side="left", padx=8)

        self.later_button = ttk.Button(
            buttons,
            text="Más tarde",
            command=self.later
        )
        self.later_button.pack(side="left", padx=8)

    def later(self):
        if self.update_started:
            return

        if self.on_later:
            self._destroy_window()
            self.on_later()
        else:
            self._destroy_window()

    def set_progress(self, value):
        self.events.put(("progress", value))

    def start_update(self):
        if self.update_started:
            return

        try:
            self.update_lock_fd = acquire_update_lock()
        except Exception as error:
            self.show_error(str(error))
            return

        self.update_started = True
        self.button.config(state="disabled")
        self.later_button.config(state="disabled")
        self.status.config(text="Descargando actualización...")

        def worker():
            try:
                package_path = download_update(
                    self.update_info,
                    self.set_progress
                )
                self.events.put(("downloaded", package_path))

            except Exception as error:
                self.events.put(("error", str(error)))

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(50, self._process_events)

    def _process_events(self):
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == "progress":
                    self.progress.set(value)
                elif event == "downloaded":
                    self._start_installer(value)
                elif event == "error":
                    self.show_error(value)
        except queue.Empty:
            pass

        if self._window_exists() and self.update_started:
            self.root.after(50, self._process_events)

    def _start_installer(self, package_path):
        self.status.config(text="Descarga verificada. Instalando...")
        try:
            start_update_installer(package_path, self.update_lock_fd)
            self.update_lock_fd = None
        except Exception as error:
            try:
                os.remove(package_path)
            except OSError:
                pass
            self.show_error(str(error))
            return

        if self.on_prepare_install:
            self.on_prepare_install()
        else:
            self._destroy_window()

    def _window_exists(self):
        try:
            return bool(self.root.winfo_exists())
        except tk.TclError:
            return False

    def _destroy_window(self):
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def show_error(self, message):
        if self.update_lock_fd is not None:
            release_update_lock(self.update_lock_fd)
            self.update_lock_fd = None
        self.update_started = False
        self.button.config(state="normal")
        self.later_button.config(state="normal")
        self.status.config(text="No se pudo completar la actualización.")
        messagebox.showerror(
            "Error de actualización",
            message,
            parent=self.root
        )

    def show(self):
        if self.parent is None:
            self.root.mainloop()

class SplashScreen:


    def __init__(self, language='es', translations=None, theme='slate'):
        self.language = language
        self.translations = translations if translations else {}
        self.theme = theme

        # Estado del comprobador de actualizaciones
        self.update_info = None
        self.update_check_finished = False
        self.update_check_thread = None
        self.update_check_results = queue.Queue()
        
        self.splash = tk.Tk()
        self.splash.title("AVILON")
        
        # Ocultar inmediatamente la ventana para evitar el parpadeo
        self.splash.withdraw()
        
        set_window_icon(self.splash)
        
        # Configurar ventana sin bordes y centrada
        self.splash.overrideredirect(True)
        self.palette = self.build_palette(theme)
        self.font_family = tkFont.nametofont('TkDefaultFont', root=self.splash).actual('family')
        self.splash.configure(bg=self.palette['bg'])
        self.splash_width = 640
        self.splash_height = 440
        self.splash_geometry = center_window_on_primary_monitor(
            self.splash, self.splash_width, self.splash_height
        )
        
        # Crear canvas para efectos de fondo
        self.canvas = tk.Canvas(
            self.splash, 
            width=self.splash_width,
            height=self.splash_height,
            highlightthickness=0,
            bg=self.palette['bg']
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)
        
        # Crear fondo con gradiente
        self.create_gradient_background()
        
        # Crear borde con efecto glow
        self.create_border_glow()
        
        # Variables para animaciones
        self.logo_animation_step = 0
        self.title_alpha = 0
        self.glow_intensity = 0
        self.animation_active = True
        self.after_ids = set()
        
        # Contenedor principal
        self.setup_main_content()
        
        # Configurar estilo de la barra de progreso
        self.setup_progress_style()
        
        # Iniciar animaciones de entrada
        self.start_entrance_animation()


    def start_update_check(self):
        """Consultar actualizaciones en segundo plano."""
        def worker():
            result = check_for_updates()
            self.update_check_results.put(result)

        self.update_check_thread = threading.Thread(
            target=worker,
            daemon=True
        )
        self.update_check_thread.start()
        self.splash.after(50, self._process_update_check)

    def _process_update_check(self):
        try:
            result = self.update_check_results.get_nowait()
        except queue.Empty:
            if not self.update_check_finished:
                self.splash.after(50, self._process_update_check)
            return

        self.finish_update_check(result)

    def finish_update_check(self, result):
        """Guardar el resultado de la comprobación."""
        self.update_info = result
        self.update_check_finished = True

        
    # Composición (coordenadas verticales del contenido)
    LOGO_Y = 124
    LOGO_SIZE = 128
    TITLE_Y = 242
    TAGLINE_Y = 280
    SUBTITLE_Y = 306
    PROGRESS_Y = 350
    STATUS_Y = 372
    VERSION_Y = 414

    @staticmethod
    def _hex_to_rgb(color):
        color = color.lstrip('#')
        return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))

    @classmethod
    def blend(cls, top, bottom, alpha):
        """top * alpha + bottom * (1 - alpha)."""
        t, b = cls._hex_to_rgb(top), cls._hex_to_rgb(bottom)
        return '#%02x%02x%02x' % tuple(round(x * alpha + y * (1 - alpha)) for x, y in zip(t, b))

    @classmethod
    def luminance(cls, color):
        def channel(v):
            v /= 255
            return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
        r, g, b = (channel(v) for v in cls._hex_to_rgb(color))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    @classmethod
    def build_palette(cls, theme):
        """Colores del splash a partir del tema guardado por el usuario."""
        themes = AvalonGameManager.__new__(AvalonGameManager).load_themes()
        colors = themes.get(theme) or themes['slate']
        bg = colors['bg_dark']
        text = colors.get('text_primary', colors['text'])
        accent = colors['accent']
        light = cls.luminance(bg) > 0.5
        return {
            'bg': bg,
            'light': light,
            'text': text,
            'secondary': colors.get('text_secondary', text),
            'muted': colors.get('text_muted', text),
            'accent': accent,
            'accent_end': colors.get('accent_hover', accent),
            'border': cls.blend(text, bg, 0.12),
            'track': cls.blend(text, bg, 0.10),
            'glow': accent,
            'disc': cls.blend(text, bg, 0.88) if light else cls.blend(text, bg, 0.05),
            'disc_ring': cls.blend(accent, bg, 0.55 if light else 0.35),
        }

    def create_gradient_background(self):
        """Fondo liso del tema con un halo suave del color de acento tras el logotipo."""
        from PIL import ImageDraw, ImageFilter
        width, height = self.splash_width, self.splash_height
        palette = self.palette
        image = Image.new('RGB', (width, height), palette['bg'])
        glow = Image.new('L', (width, height), 0)
        radius = 190
        ImageDraw.Draw(glow).ellipse(
            (width // 2 - radius, self.LOGO_Y - radius * 0.8, width // 2 + radius, self.LOGO_Y + radius * 0.8),
            fill=int(255 * (0.10 if palette['light'] else 0.18)))
        glow = glow.filter(ImageFilter.GaussianBlur(70))
        image.paste(Image.new('RGB', (width, height), palette['glow']), (0, 0), glow)

        # Disco tras el logotipo (dibujado a 4x para bordes suaves)
        scale = 4
        disc_r = self.LOGO_SIZE // 2 + 6
        size = (disc_r * 2 + 4) * scale
        disc = Image.new('RGBA', (size, size), (0, 0, 0, 0))
        ImageDraw.Draw(disc).ellipse((2 * scale, 2 * scale, size - 2 * scale, size - 2 * scale),
                                     fill=palette['disc'], outline=palette['disc_ring'], width=scale * 2)
        disc = disc.resize((size // scale, size // scale), Image.Resampling.LANCZOS)
        image.paste(disc, (width // 2 - disc.width // 2, self.LOGO_Y - disc.height // 2), disc)
        self.disc_radius = disc_r

        self.background_photo = ImageTk.PhotoImage(image, master=self.splash)
        self.canvas.create_image(0, 0, image=self.background_photo, anchor='nw')

    def create_border_glow(self):
        """Borde fino del color del tema."""
        self.canvas.create_rectangle(
            0, 0, self.splash_width - 1, self.splash_height - 1,
            outline=self.palette['border'], width=1, fill=''
        )

    def setup_main_content(self):
        """Configurar el contenido principal del splash"""
        self.setup_animated_logo()
        self.create_title()
        self.create_subtitle()
        self.create_modern_progress_bar()
        self.create_status_area()
        self.create_decorative_particles()

    def setup_animated_logo(self):
        """Logotipo recortado a su contorno, con fotogramas de aparición."""
        self.logo_frames = []
        try:
            logo_path = resource_path("logo.png")
            logo_image = Image.open(logo_path).convert('RGBA')
            bbox = logo_image.getchannel('A').getbbox()
            if bbox:
                logo_image = logo_image.crop(bbox)
            logo_image.thumbnail((self.LOGO_SIZE - 26, self.LOGO_SIZE - 26), Image.Resampling.LANCZOS)
            alpha = logo_image.getchannel('A')
            for step in range(1, 9):
                frame = logo_image.copy()
                frame.putalpha(alpha.point(lambda v, f=step / 8: int(v * f)))
                self.logo_frames.append(ImageTk.PhotoImage(frame, master=self.splash))
            self.logo_photo = self.logo_frames[-1]
            self.logo_id = self.canvas.create_image(
                self.splash_width // 2, self.LOGO_Y + 10, image=self.logo_frames[0], anchor='center'
            )
        except Exception:
            self.logo_id = self.canvas.create_text(
                self.splash_width // 2, self.LOGO_Y + 10, text="◆", font=(self.font_family, 48, 'bold'),
                fill=self.palette['accent'], anchor='center'
            )

    def create_title(self):
        """Nombre de la aplicación y lema."""
        self.title_id = self.canvas.create_text(
            self.splash_width // 2, self.TITLE_Y, text="AVILON",
            font=(self.font_family, 30, 'bold'),
            fill=self.palette['bg'], anchor='center'
        )
        self.tagline_id = self.canvas.create_text(
            self.splash_width // 2, self.TAGLINE_Y,
            text=self.get_splash_text('splash_tagline'),
            font=(self.font_family, 8, 'bold'),
            fill=self.palette['bg'], anchor='center'
        )

    def create_subtitle(self):
        """Subtítulo."""
        subtitle_text = self.get_splash_text('splash_subtitle')
        self.subtitle_id = self.canvas.create_text(
            self.splash_width // 2, self.SUBTITLE_Y, text=subtitle_text,
            font=(self.font_family, 11),
            fill=self.palette['bg'], anchor='center'
        )

    def create_modern_progress_bar(self):
        """Pista fina y redondeada; el relleno se dibuja en update_progress."""
        progress_x1 = 150
        progress_x2 = self.splash_width - 150
        progress_h = 4

        self.progress_bg = self.canvas.create_line(
            progress_x1 + progress_h / 2, self.PROGRESS_Y + progress_h / 2,
            progress_x2 - progress_h / 2, self.PROGRESS_Y + progress_h / 2,
            fill=self.palette['track'], width=progress_h, capstyle='round'
        )

        self.progress_value = 0
        self.progress_shown = 0.0
        self.progress_items = []
        self.progress_x1 = progress_x1
        self.progress_x2 = progress_x2
        self.progress_y = self.PROGRESS_Y
        self.progress_h = progress_h

    def create_status_area(self):
        """Estado a la izquierda y porcentaje a la derecha, bajo la barra; versión al pie."""
        status_text = self.get_splash_text('splash_initializing')
        self.status_id = self.canvas.create_text(
            self.progress_x1, self.STATUS_Y, text=status_text,
            font=(self.font_family, 9),
            fill=self.palette['secondary'], anchor='w'
        )
        self.progress_percent_id = self.canvas.create_text(
            self.progress_x2, self.STATUS_Y, text='0%',
            font=(self.font_family, 9, 'bold'),
            fill=self.palette['accent'], anchor='e'
        )
        self.fit_status_text()

        version_text = self.get_splash_text('splash_version')
        self.version_id = self.canvas.create_text(
            self.splash_width // 2, self.VERSION_Y, text=version_text,
            font=(self.font_family, 8),
            fill=self.palette['muted'], anchor='center'
        )

    def fit_status_text(self):
        """Si el estado no cabe junto al porcentaje, centrarlo bajo la barra (porcentaje oculto no: se mueve)."""
        status_box = self.canvas.bbox(self.status_id)
        percent_box = self.canvas.bbox(self.progress_percent_id)
        if status_box and percent_box and status_box[2] > percent_box[0] - 12:
            self.canvas.itemconfig(self.status_id, anchor='center')
            self.canvas.coords(self.status_id, self.splash_width // 2, self.STATUS_Y + 18)
            self.canvas.itemconfig(self.progress_percent_id, anchor='center')
            self.canvas.coords(self.progress_percent_id, self.splash_width // 2, self.STATUS_Y)
        else:
            self.canvas.itemconfig(self.status_id, anchor='w')
            self.canvas.coords(self.status_id, self.progress_x1, self.STATUS_Y)
            self.canvas.itemconfig(self.progress_percent_id, anchor='e')
            self.canvas.coords(self.progress_percent_id, self.progress_x2, self.STATUS_Y)

    def create_decorative_particles(self):
        """Sin partículas: diseño limpio."""
        self.particles = []

    def start_entrance_animation(self):
        """Iniciar animaciones de entrada"""
        self.animate_logo_entrance()
        self.animate_title_fade_in()

    def schedule_after(self, delay, callback):
        """Programar una tarea del splash que se pueda cancelar antes de destruirlo."""
        after_id = None

        def run_callback():
            self.after_ids.discard(after_id)
            if self.animation_active:
                callback()

        after_id = self.splash.after(delay, run_callback)
        self.after_ids.add(after_id)
        return after_id
    
    def animate_logo_entrance(self):
        """El logotipo aparece y sube 10 px suavemente."""
        if self.animation_active and self.logo_animation_step < 25:
            progress = self.logo_animation_step / 24
            eased = 1 - (1 - progress) ** 3
            self.canvas.coords(self.logo_id, self.splash_width // 2, self.LOGO_Y + 10 - 10 * eased)
            if self.logo_frames:
                index = min(len(self.logo_frames) - 1, int(eased * len(self.logo_frames)))
                self.canvas.itemconfig(self.logo_id, image=self.logo_frames[index])
            self.logo_animation_step += 1
            self.schedule_after(40, self.animate_logo_entrance)

    def animate_title_fade_in(self):
        """Los textos aparecen desde el color del fondo."""
        if self.animation_active and self.title_alpha < 255:
            self.title_alpha = min(255, self.title_alpha + 18)
            alpha = self.title_alpha / 255
            bg = self.palette['bg']
            self.canvas.itemconfig(self.title_id, fill=self.blend(self.palette['text'], bg, alpha))
            self.canvas.itemconfig(self.tagline_id, fill=self.blend(self.palette['accent'], bg, alpha))
            self.canvas.itemconfig(self.subtitle_id, fill=self.blend(self.palette['secondary'], bg, alpha))
            self.schedule_after(80, self.animate_title_fade_in)

    def setup_progress_style(self):
        """Configurar el estilo de la barra de progreso"""
        style = ttk.Style()
        style.theme_use('clam')

        style.configure(
            "Modern.TProgressbar",
            background=self.palette['accent'],
            troughcolor=self.palette['track'],
            borderwidth=0,
            lightcolor=self.palette['accent'],
            darkcolor=self.palette['accent_end'],
            relief='flat'
        )

    def update_progress(self, value, status_text):
        """Actualizar la barra de progreso y el texto de estado"""
        self.progress_value = value
        self.canvas.itemconfig(self.status_id, text=status_text)
        self.canvas.itemconfig(self.progress_percent_id, text=f'{value}%')
        self.fit_status_text()
        self.animate_progress_fill()
        self.animate_status_pulse()
        self.splash.update_idletasks()

    def draw_progress_fill(self, value):
        for item in self.progress_items:
            self.canvas.delete(item)
        self.progress_items.clear()
        if value <= 0:
            return
        h = self.progress_h
        width = (self.progress_x2 - self.progress_x1) * value / 100
        x1 = self.progress_x1 + h / 2
        x2 = max(x1 + 0.5, self.progress_x1 + width - h / 2)
        y = self.progress_y + h / 2
        self.progress_items.append(self.canvas.create_line(
            x1, y, x2, y, fill=self.palette['accent'], width=h, capstyle='round'))

    def animate_progress_fill(self):
        """El relleno avanza con suavidad hasta el valor real (unos 200 ms)."""
        target = self.progress_value
        if getattr(self, 'progress_anim', None):
            self.after_ids.discard(self.progress_anim)
            try:
                self.splash.after_cancel(self.progress_anim)
            except tk.TclError:
                pass
        start = self.progress_shown
        steps = 10

        def step(i=1):
            self.progress_shown = start + (target - start) * (1 - (1 - i / steps) ** 2)
            self.draw_progress_fill(self.progress_shown)
            self.progress_anim = self.schedule_after(20, lambda: step(i + 1)) if i < steps else None

        self.progress_anim = None
        step()

    def animate_status_pulse(self):
        """Pulsación sutil del texto de estado"""
        colors = [self.palette['secondary'], self.palette['text'], self.palette['secondary']]
        for i, color in enumerate(colors):
            self.schedule_after(i * 80, lambda c=color: self.canvas.itemconfig(self.status_id, fill=c))

    def simulate_loading(self):
        """Simular proceso de carga con efectos visuales mejorados"""
        self.loading_steps = [
            (5, self.get_splash_text('splash_init_components')),
            (15, self.get_splash_text('splash_loading_config')),
            (30, self.get_splash_text('splash_verifying_files')),
            (45, self.get_splash_text('splash_setting_interface')),
            (60, self.get_splash_text('splash_preparing_library')),
            (75, self.get_splash_text('splash_indexing_content')),
            (90, self.get_splash_text('splash_final_touches')),
            (100, self.get_splash_text('splash_ready'))
        ]
        
        self.current_step = 0
        self.update_loading_step()
    
    def update_loading_step(self):
        """Actualizar un paso de carga con efectos"""
        if self.current_step < len(self.loading_steps):
            progress, status = self.loading_steps[self.current_step]
            self.update_progress(progress, status)
            self.current_step += 1
            
            # Efecto visual especial en ciertos pasos
            if progress in [30, 60, 90]:
                self.create_loading_effect()
            
            # Tiempo variable según el paso (más realista)
            delay = 400 if progress < 50 else 600 if progress < 90 else 300
            self.schedule_after(delay, self.update_loading_step)
        else:
            # Completar la carga con animación de salida
            self.schedule_after(800, self.start_exit_animation)
    
    def create_loading_effect(self):
        """Un anillo discreto que se expande desde el disco del logotipo."""
        self.create_energy_wave()

    def create_energy_wave(self):
        """Anillo que se desvanece en el fondo."""
        center_x = self.splash_width // 2
        center_y = self.LOGO_Y
        base = self.disc_radius
        wave = self.canvas.create_oval(0, 0, 0, 0, outline=self.palette['accent'], width=1.5, fill='')
        self.canvas.tag_lower(wave, self.logo_id)
        steps = 16

        def expand_wave(i=0):
            if i <= steps:
                t = i / steps
                r = base + 26 * (1 - (1 - t) ** 2)
                self.canvas.coords(wave, center_x - r, center_y - r, center_x + r, center_y + r)
                self.canvas.itemconfig(wave, outline=self.blend(self.palette['accent'], self.palette['bg'],
                                                                0.7 * (1 - t)))
                self.schedule_after(40, lambda: expand_wave(i + 1))
            else:
                self.canvas.delete(wave)

        expand_wave()

    def start_exit_animation(self):
        """Iniciar animación de salida"""
        self.exit_alpha = 255
        self.fade_out()
    
    def fade_out(self):
        """Animación de fade out elegante"""
        if self.exit_alpha > 0:
            self.exit_alpha -= 12
            
            for particle in self.particles:
                self.canvas.move(particle, 0, 1)
            
            self.schedule_after(40, self.fade_out)
        else:
            self.close_splash()
    
    def get_splash_text(self, key):
        """Obtener texto traducido para el splash screen"""
        if not self.translations:
            return key
        
        lang_dict = self.translations.get(self.language, {})
        return lang_dict.get(key, self.translations.get('es', {}).get(key, key))

    def close_splash(self):
        """Cerrar el splash cuando termine la comprobación de actualizaciones."""

        # Si la comprobación sigue en curso, esperar un poco.
        if not self.update_check_finished:
            self.splash.after(200, self.close_splash)
            return

        self.animation_active = False

        for after_id in self.after_ids:
            try:
                self.splash.after_cancel(after_id)
            except tk.TclError:
                pass

        self.after_ids.clear()

        try:
            self.splash.destroy()
        except tk.TclError:
            pass

        if hasattr(self, 'on_complete_callback') and self.on_complete_callback:
            self.on_complete_callback()

    
    def show(self, on_complete=None):
        """Mostrar el splash screen y iniciar la simulación de carga"""
        self.on_complete_callback = on_complete
        
        # Hacer visible la ventana (fue ocultada en __init__)
        self.splash.deiconify()
        if sys.platform.startswith("linux"):
            self.start_update_check()
        else:
            self.update_check_finished = True
        
        # Efecto de fade in inicial
        self.splash.attributes('-alpha', 0.0)
        self.splash.update()
        
        def fade_in(alpha=0.0):
            if alpha < 1.0:
                alpha = min(1.0, alpha + 0.1)
                self.splash.attributes('-alpha', alpha)
                self.schedule_after(30, lambda: fade_in(alpha))
            else:
                # Iniciar simulación de carga después del fade in
                self.schedule_after(500, self.simulate_loading)
        
        fade_in()
        self.splash.mainloop()

class GuideScrollbar(tk.Canvas):
    """Barra de desplazamiento fina dibujada (guía de usuario): solo presentación.

    Se usa como un ttk.Scrollbar: ``command`` recibe ('moveto', fracción) o
    ('scroll', n, 'pages') y ``set(first, last)`` la actualiza.  Se oculta cuando
    todo el contenido cabe.
    """

    def __init__(self, parent, command, track, thumb, thumb_hover, width=12):
        super().__init__(parent, width=width, bg=track, highlightthickness=0, bd=0)
        self.command = command
        self._first, self._last = 0.0, 1.0
        self._thumb, self._thumb_hover = thumb, thumb_hover
        self._hover = False
        self._drag_offset = None
        self.bind('<Configure>', lambda event: self._redraw())
        self.bind('<Enter>', lambda event: self._set_hover(True))
        self.bind('<Leave>', lambda event: self._set_hover(False))
        self.bind('<ButtonPress-1>', self._press)
        self.bind('<B1-Motion>', self._drag)
        self.bind('<ButtonRelease-1>', lambda event: setattr(self, '_drag_offset', None))

    def set(self, first, last):
        self._first, self._last = float(first), float(last)
        self._redraw()

    def _set_hover(self, hover):
        self._hover = hover
        self._redraw()

    def _thumb_span(self):
        height = max(1, self.winfo_height())
        top = self._first * height
        bottom = max(top + 28, self._last * height)
        return top, min(height, bottom)

    def _redraw(self):
        try:
            self.delete('all')
        except tk.TclError:
            return
        if self._last - self._first >= 0.999:
            return
        top, bottom = self._thumb_span()
        width = int(self.cget('width'))
        stroke = 6 if self._hover or self._drag_offset is not None else 4
        x = width / 2
        self.create_line(x, top + stroke, x, bottom - stroke, width=stroke, capstyle=tk.ROUND,
                         fill=self._thumb_hover if self._hover else self._thumb)

    def _press(self, event):
        top, bottom = self._thumb_span()
        if top <= event.y <= bottom:
            self._drag_offset = event.y - top
        else:
            self._drag_offset = None
            if self.command:
                self.command('scroll', -1 if event.y < top else 1, 'pages')

    def _drag(self, event):
        if self._drag_offset is None or not self.command:
            return
        height = max(1, self.winfo_height())
        self.command('moveto', max(0.0, (event.y - self._drag_offset) / height))


class AvalonGameManager:
    def __init__(self, root, available_update=None, cloud=None, on_logout=None):
        self.root = root
        self.available_update = available_update
        self.cloud = cloud
        # Al cerrar sesión: si se indica, se cierra la ventana principal y el
        # arranque vuelve a mostrar la ventana de cuenta (ver run_account_session).
        self.on_logout = on_logout
        self.cloud_ready = False
        self.update_window = None
        center_window_on_primary_monitor(self.root, 1200, 800)
        self.root.configure(bg="#2f3136")
        
        # Obtener directorio base del programa (funciona tanto en .py como en .exe)
        self.base_dir = prepare_app_data_dir()
        
        # Configurar icono de la ventana principal
        try:
            self.icon_path = resource_path("logo.ico")
            set_window_icon(self.root)
        except Exception as e:
            print(f"No se pudo cargar el icono: {e}")
            self.icon_path = None
        
        # Biblioteca local: cada cuenta tiene la suya (accounts/<uid>/) y la de
        # "sin cuenta" sigue en la raíz de los datos.  Nunca se mezclan solas.
        if self.cloud is None:
            self.cloud = CloudService(self.base_dir)
        try:
            self.cloud.prepare_libraries()
        except OSError as error:
            print(f"No se pudo preparar la biblioteca por cuentas: {error}")
        self.library_user = self._session_account()
        self.games_file, self.images_dir = self.cloud.library_paths(self.library_user)
        os.makedirs(self.images_dir, exist_ok=True)
        self.games = self.load_games()
        
        # Variable para la búsqueda
        self.search_var = None
        
        # Sistema de favoritos
        self.favorites_filter = "all"
        self.game_card_widgets = {}  # Almacenar referencias a widgets de tarjetas por nombre de juego
        
        # Sistema de idiomas y configuración
        self.config_file = os.path.join(self.base_dir, "avilon_config.json")
        self.config_existed_before_start = os.path.isfile(self.config_file)
        
        self.default_keybinds = {
            'add_game': '<Control-n>',
            'config': '<Control-Shift-P>',
            'help': '<F1>',
            'search': '<Control-f>',
            'clear_search': '<Escape>',
            'refresh': '<F5>',
            'favorites': '<Control-Shift-F>',
            'exit': '<Control-q>'
        }
        
        self.config = self.load_config()
        self.tutorial_completed = self.config.get(
            'tutorial_completed',
            self.config_existed_before_start,
        )
        self.current_language = self.config.get('language', 'es')
        self.current_theme = self.config.get('theme', 'slate')
        self.startup_enabled = self.config.get('startup', False)
        self.keybinds = self.config.get('keybinds', self.default_keybinds.copy())
        self.translations = self.load_translations()
        self.themes = self.load_themes()
        
        self.root.title('AVILON')
        
        # Configurar estilo Discord-like
        self.setup_styles()
        
        # Crear barra de menú
        self.create_menu_bar()
        
        # Crear la interfaz
        self.create_main_interface()
        
        # Migrar juegos existentes al directorio local (solo la primera vez)
        self.migrate_existing_games()

        # Cargar juegos después de migrar rutas de imágenes existentes
        self.refresh_games_display()
        
        # Configurar atajos de teclado
        self.setup_keyboard_shortcuts()
        
        # Variables para animaciones gaming
        self.animation_running = False
        self.animation_after_id = None
        self.rgb_index = 0
        self.pulse_alpha = 0
        self.glow_intensity = 0
        
        # Configurar cierre de aplicación para limpiar CEF
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
        
        # Iniciar animaciones si el tema lo requiere
        self.start_theme_animations()
        if not self.tutorial_completed:
            self.root.after(350, self.show_first_run_tutorial)

        # Cuenta de Avilon y sincronización en la nube
        self.setup_cloud_sync()

    # ------------------------------------------------------------------
    # Cuenta de Avilon y sincronización en la nube
    # ------------------------------------------------------------------
    def ct(self, key):
        """Texto traducido de la interfaz de cuenta."""
        return cloud_text(getattr(self, 'current_language', 'es'), key)

    def _session_account(self):
        """Cuenta cuya biblioteca corresponde a la sesión actual (None = sin cuenta)."""
        cloud = self.cloud
        if cloud is not None and cloud.logged_in and valid_account_id(cloud.user_id):
            return cloud.user_id.lower()
        return None

    def switch_library(self, user_id):
        """Mostrar la biblioteca local de otra cuenta (o la de sin cuenta).

        La biblioteca anterior ya está guardada en su propio fichero: no se
        copia, no se sube y no se borra nada al cambiar.
        """
        user_id = user_id.lower() if valid_account_id(user_id) else None
        if user_id == getattr(self, 'library_user', None):
            return False
        self.cloud_ready = False
        self._cloud_pulls().clear()   # las descargas de la cuenta anterior ya no cuentan
        self.library_user = user_id
        self.games_file, self.images_dir = self.cloud.library_paths(user_id)
        os.makedirs(self.images_dir, exist_ok=True)
        self.games = self.load_games()
        changed = ensure_game_ids(self.games)
        if changed:
            self.save_games(sync=False)
        # Las imágenes que aún estén fuera de la carpeta de esta biblioteca (por
        # ejemplo, tras la migración) se COPIAN a ella; las originales no se tocan.
        self.migrate_existing_games()
        self.refresh_games_display()
        return True

    def setup_cloud_sync(self):
        """Preparar la sincronización y, si hay sesión, descargar la biblioteca de la nube."""
        if self.cloud is None:
            self.cloud = CloudService(self.base_dir)
        self.cloud_ready = False
        if ensure_game_ids(self.games):
            self.save_games(sync=False)
        self._poll_cloud_events()
        self.update_account_chip()
        if self.cloud.logged_in:
            self.root.after(400, self.start_cloud_pull)
            self.root.after(600, self._request_profile_media)
        self.start_periodic_sync()

    # -- Sincronización periódica -------------------------------------------------
    PERIODIC_SYNC_MS = int(PERIODIC_SYNC_SECONDS * 1000)

    def _cloud_pulls(self):
        """Descargas en curso: {número de tarea: cuenta}.  Mientras haya alguna de
        la cuenta abierta no se sube nada (la subida se hace al terminar)."""
        pulls = self.__dict__.get('_pending_pulls')
        if pulls is None:
            pulls = self.__dict__['_pending_pulls'] = {}
        return pulls

    def _pull_in_progress(self):
        account = self._session_account()
        pulls = self._cloud_pulls()
        for ticket in [t for t, owner in pulls.items() if owner != account]:
            pulls.pop(ticket)   # de una sesión anterior: nunca bloquean a esta
        return bool(pulls)

    def _track_pull(self, ticket):
        if ticket is not None and self.cloud is not None:
            self._cloud_pulls()[ticket] = self._session_account()

    def start_periodic_sync(self):
        """Programar la sincronización automática (una sola vez por ventana)."""
        if getattr(self, '_periodic_sync_job', None) is not None or getattr(self, '_closing', False):
            return
        try:
            self._periodic_sync_job = self.root.after(self.PERIODIC_SYNC_MS, self._periodic_sync_tick)
        except (tk.TclError, AttributeError):
            self._periodic_sync_job = None

    def stop_periodic_sync(self):
        job, self._periodic_sync_job = getattr(self, '_periodic_sync_job', None), None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except (tk.TclError, AttributeError, ValueError):
                pass

    def _periodic_sync_tick(self):
        self._periodic_sync_job = None
        if getattr(self, '_closing', False):
            return
        try:
            self.periodic_sync()
        except Exception as error:  # noqa: BLE001 - el temporizador debe seguir
            print(f"Error en la sincronización periódica: {error}")
        self.start_periodic_sync()

    def periodic_sync(self):
        """Una vuelta de la sincronización automática.  Devuelve True si se ha programado.

        Sube lo pendiente (sin peticiones si no hay cambios) y comprueba si la
        nube ha cambiado; solo entonces descarga y fusiona, igual que al abrir
        AVILON.  No hace nada sin sesión, con otra biblioteca abierta, mientras
        otra sincronización está en curso o si Supabase ha pedido esperar.
        """
        cloud = self.cloud
        if getattr(self, '_closing', False) or not (cloud and cloud.logged_in):
            return False
        if not getattr(self, 'cloud_ready', False):
            return False   # descarga inicial o «Sincronizar ahora» aún sin terminar
        if getattr(self, 'library_user', None) != self._session_account():
            return False
        if self._pull_in_progress() or cloud.busy or cloud.throttled:
            return False
        self.push_to_cloud(quiet=True)
        self._track_pull(cloud.request_pull(self.images_dir, only_if_changed=True, quiet=True))
        return True

    def _poll_cloud_events(self):
        try:
            self.cloud.process_events(self._handle_cloud_event)
        except Exception as error:
            print(f"Error procesando eventos de la nube: {error}")
        try:
            self.root.after(150, self._poll_cloud_events)
        except tk.TclError:
            pass

    def _handle_cloud_event(self, event):
        kind = event[0]
        if kind == 'status':
            self.update_account_chip()
            self._check_held_deletions()
        elif kind == 'pulled':
            try:
                self._apply_cloud_pull(*event[1:])
            except Exception:
                # No se fusionó: la próxima comprobación descargará todo otra vez.
                self.cloud.invalidate_remote_marks()
                raise
        elif kind == 'pull_finished':
            self._on_pull_finished(*event[1:])
        elif kind == 'auth_expired':
            self._on_cloud_session_expired()
        elif kind == 'account_missing':
            self._on_cloud_account_missing()
        elif kind == 'retry' and self.cloud.logged_in:
            if self.cloud_ready and not getattr(self.cloud, 'pull_pending', False):
                self.push_to_cloud()
            else:
                self.start_cloud_pull()

    def start_cloud_pull(self, retry_failed=False):
        """Descargar la biblioteca de la nube y fusionarla con la local."""
        if not (self.cloud and self.cloud.logged_in):
            return
        self.cloud_ready = False
        self._track_pull(self.cloud.request_pull(self.images_dir, retry_failed=retry_failed))
        self.update_account_chip()

    def _on_pull_finished(self, user_id, ticket, outcome):
        pulls = self._cloud_pulls()
        if pulls.pop(ticket, None) is None:
            return   # de otra sesión o ya descartada
        if self._pull_in_progress() or not (self.cloud and self.cloud.logged_in):
            return
        if user_id != self.cloud.user_id or outcome == 'failed':
            return   # tras un fallo sube el reintento programado o el siguiente ciclo
        # Subir lo que se haya cambiado mientras se descargaba.
        self.push_to_cloud(quiet=outcome != 'applied')

    def _apply_cloud_pull(self, user_id, rows, files, settings):
        if user_id != self.cloud.user_id:
            return
        # Los datos de una cuenta solo se fusionan con la biblioteca local de esa
        # misma cuenta.  Si la que está abierta es otra, se cambia antes.
        if not valid_account_id(user_id):
            return
        if self.library_user != user_id.lower():
            self.switch_library(user_id)

        before = json.dumps(self.games, sort_keys=True, default=str)
        merged = self.cloud.merge(self.games, rows, files, user_id=user_id)
        ensure_game_ids(merged)
        if not merged and not rows:
            merged = self._offer_guest_copy(user_id) or merged
        after = json.dumps(merged, sort_keys=True, default=str)
        self.games = merged
        if before != after:
            self.save_games(sync=False)
            self.refresh_games_display()
            self.cleanup_unused_images()

        new_settings = self.cloud.merge_settings(self.get_cloud_settings(), settings)
        if new_settings:
            self.apply_cloud_settings(new_settings)

        self.cloud_ready = True
        self.push_to_cloud()
        self.update_account_chip()

    def get_cloud_settings(self):
        return {
            'language': self.current_language,
            'theme': self.current_theme,
            'keybinds': dict(getattr(self, 'keybinds', {}) or {}),
        }

    def apply_cloud_settings(self, settings):
        """Aplicar idioma, tema y atajos guardados en la cuenta."""
        changed = False
        language = settings.get('language')
        if language in self.translations and language != self.current_language:
            self.current_language = language
            changed = True
        theme = settings.get('theme')
        if theme in self.themes and theme != self.current_theme:
            self.stop_theme_animations()
            self.current_theme = theme
            self.colors = self.themes[theme]
            self.start_theme_animations()
            changed = True
        keybinds = settings.get('keybinds')
        if isinstance(keybinds, dict) and keybinds:
            merged_keybinds = {**self.default_keybinds, **keybinds}
            if merged_keybinds != self.keybinds:
                self.keybinds = merged_keybinds
                self.setup_keyboard_shortcuts()
                changed = True
        if changed:
            self.save_config(sync=False)
            self.refresh_interface()

    def _offer_guest_copy(self, user_id):
        """Cuenta vacía: ofrecer COPIAR la biblioteca sin cuenta (una vez por cuenta).

        La biblioteca sin cuenta no cambia.  Las copias reciben identificadores
        nuevos y sus imágenes se copian a la carpeta de la cuenta.
        """
        offered = self.cloud.prefs.setdefault('guest_copy_offered', [])
        if user_id in offered:
            return []
        guest_file, _ = self.cloud.library_paths(None)
        try:
            with open(guest_file, 'r', encoding='utf-8') as handle:
                guest_games = json.load(handle)
        except (OSError, ValueError):
            return []
        if not isinstance(guest_games, list) or not guest_games:
            return []
        offered.append(user_id)
        self.cloud._save_prefs()
        question = self.ct('copy_guest_prompt').replace('{n}', str(len(guest_games)))
        if not messagebox.askyesno('AVILON', question, parent=self.root):
            return []
        copies = []
        for game in json.loads(json.dumps(guest_games)):   # copia independiente
            if isinstance(game, dict):
                game.pop('id', None)
                copies.append(game)
        ensure_game_ids(copies)
        self.games = copies
        self.migrate_existing_games()   # copia las imágenes a la carpeta de la cuenta
        return self.games

    def push_to_cloud(self, quiet=False):
        """Subir los cambios locales (se ejecuta en segundo plano)."""
        if not (self.cloud and self.cloud.logged_in and getattr(self, 'cloud_ready', False)):
            return
        # Solo se sube la biblioteca de la cuenta con la sesión abierta.
        if getattr(self, 'library_user', None) != self._session_account():
            return
        # Con una descarga en curso, subir ahora podría hacer que se fusionaran
        # después datos de la nube anteriores a esta subida: se sube al terminar.
        if self._pull_in_progress():
            return
        self.cloud.request_push(self.games, self.get_cloud_settings(), quiet=quiet)

    def show_login_window(self):
        if not self.cloud.configured:
            messagebox.showwarning('AVILON', self.ct('err_not_configured'), parent=self.root)
            return None
        self.auth_window = AuthWindow(
            self.root,
            self.cloud,
            language=self.current_language,
            logo_path=resource_path('logo.png'),
            on_success=self._on_login_success,
            modal=True,
            icon_setter=set_window_icon,
        )
        return self.auth_window

    def open_recovery_link(self, url):
        """Enlace avilon://auth/recovery recibido con la biblioteca abierta."""
        try:
            self.root.deiconify()
            self.root.lift()
        except tk.TclError:
            pass
        if not self.cloud or not self.cloud.configured:
            messagebox.showwarning('AVILON', self.ct('err_not_configured'), parent=self.root)
            return
        if self.cloud.logged_in:
            # No se cambia la sesión de este equipo por un enlace: hay que cerrarla antes.
            messagebox.showinfo(
                'AVILON',
                self.ct('recovery_link_logged_in').replace('{email}', self.cloud.email or self.cloud.display_name),
                parent=self.root,
            )
            return
        window = self.show_login_window()
        if window is not None:
            window.open_recovery_link(url)

    def _on_login_success(self):
        self.switch_library(self._session_account())
        self.update_account_chip()
        self.start_cloud_pull()
        self._request_profile_media()

    def sync_now(self):
        if self.cloud and self.cloud.logged_in:
            self.start_cloud_pull(retry_failed=True)

    def _check_held_deletions(self):
        """Borrados masivos retenidos por seguridad: preguntar UNA vez si se borran
        también de la nube (lo que antes se confirmaba con «Sincronizar ahora»).
        Si el usuario dice que no, siguen retenidos y no se vuelve a preguntar
        por los mismos juegos."""
        cloud = self.cloud
        if cloud is None or not cloud.logged_in or getattr(self, '_closing', False) \
                or getattr(self, '_account_deletion', None):
            return
        held = sorted(str(issue.get('game') or '') for issue in (getattr(cloud, 'issues', None) or [])
                      if issue.get('reason') == 'mass_delete')
        if not held:
            return
        signature = (cloud.user_id, tuple(held))
        if signature == getattr(self, '_held_deletions_asked', None):
            return
        self._held_deletions_asked = signature

        def ask():
            if getattr(self, '_closing', False) or not (self.cloud and self.cloud.user_id == signature[0]):
                return
            message = self.ct('mass_delete_confirm').replace('{n}', str(len(held)))
            if messagebox.askyesno(self.ct('mass_delete_title'), message, icon='warning', parent=self.root):
                self.sync_now()

        try:
            self.root.after(0, ask)
        except tk.TclError:
            pass

    # -- Eliminación de la cuenta -------------------------------------------------
    def _confirm_account_deletion(self, email):
        """Doble confirmación explícita.  Devuelve True solo si se confirman ambas."""
        message = self.ct('delete_account_confirm').replace('{email}', email or '')
        if not messagebox.askyesno(self.ct('delete_account_confirm_title'), message, icon='warning',
                                   default='no', parent=self.root):
            return False
        dialog = TypedConfirmDialog(
            self.root, self.colors, getattr(self.profile_view, 'font', 'TkDefaultFont')
            if getattr(self, 'profile_view', None) else 'TkDefaultFont',
            self.ct('delete_account_type_title'), self.ct('delete_account_type'), email,
            self.ct('delete_account_type_button'), self.ct('delete_account_cancel'))
        self.apply_window_icon(dialog.window)
        return dialog.show()

    def delete_account(self):
        """«Eliminar cuenta» (perfil): elimina la cuenta en Supabase y, SOLO cuando
        el servidor lo confirma, borra los datos locales de esa cuenta."""
        cloud = self.cloud
        if not (cloud and cloud.logged_in) or getattr(self, '_account_deletion', None):
            return
        user_id, email = cloud.user_id.lower(), cloud.email
        if not self._confirm_account_deletion(email):
            return   # cancelado: no se ha tocado nada
        if not (self.cloud and self.cloud.logged_in and self.cloud.user_id.lower() == user_id):
            return   # la sesión cambió mientras se confirmaba
        self._account_deletion = user_id
        self.stop_periodic_sync()   # se reanuda si la eliminación falla
        try:
            self.root.configure(cursor='watch')
        except tk.TclError:
            pass
        self._refresh_profile_view()
        try:
            cloud.delete_account(lambda result, error: self._on_account_deleted(user_id, result, error))
        except Exception as error:  # noqa: BLE001 - se informa al usuario
            self._on_account_deleted(user_id, None, error)

    def _deletion_reason(self, error):
        code = getattr(error, 'code', '')
        if getattr(error, 'data_removed', False):
            return self.ct('delete_reason_partial')
        if code == 'function_missing':
            return self.ct('delete_reason_function_missing')
        if code == 'network':
            return self.ct('delete_reason_network')
        if code in ('auth_expired', 'invalid_token', 'no_token'):
            return self.ct('delete_reason_auth_expired')
        return self.ct('delete_reason_other')

    def _on_account_deleted(self, user_id, result, error):
        self._account_deletion = None
        try:
            self.root.configure(cursor='')
        except tk.TclError:
            pass
        if error is not None:
            # Nada local se borra: la biblioteca de la cuenta sigue intacta.
            print(f"No se pudo eliminar la cuenta: {getattr(error, 'code', '')} {error}")
            if not getattr(self, '_closing', False):
                self.start_periodic_sync()   # no hace nada si la cuenta queda bloqueada
                self._refresh_profile_view()
                message = self.ct('delete_account_failed').replace('{reason}', self._deletion_reason(error))
                messagebox.showerror(self.ct('delete_account_failed_title'), message, parent=self.root)
            return
        self._finish_account_deletion(user_id)

    def _finish_account_deletion(self, user_id):
        """La cuenta ya no existe en Supabase: limpiar lo local de ESA cuenta y volver
        a la ventana de acceso (o a la biblioteca sin cuenta)."""
        self.stop_periodic_sync()
        self.cloud_ready = False
        self._cloud_pulls().clear()
        # Ventanas secundarias (juego abierto, configuración...) de esa cuenta.
        for window in list(self.root.winfo_children()):
            if isinstance(window, tk.Toplevel):
                try:
                    window.destroy()
                except tk.TclError:
                    pass
        # Primero se deja de usar su biblioteca (nada vuelve a escribir en su carpeta).
        if getattr(self, 'library_user', None) == user_id:
            self.switch_library(None)
        try:
            removed = self.cloud.finish_account_deletion(user_id)
            print(f"Cuenta eliminada; datos locales borrados: {len(removed)}")
        except Exception as error:  # noqa: BLE001 - la cuenta remota ya no existe
            print(f"No se pudieron borrar todos los datos locales de la cuenta: {error}")
        self._profile_fetched_for = None
        messagebox.showinfo('AVILON', self.ct('delete_account_done'), parent=self.root)
        on_logout = getattr(self, 'on_logout', None)
        if on_logout is not None:
            self._close_for_logout()
            on_logout()   # vuelve a la ventana de autenticación
            return
        self.update_account_chip()
        self.show_library_view()
        self.start_periodic_sync()
        self.show_login_window()

    def show_sync_issues(self):
        """Listar lo que no se ha podido subir y el motivo."""
        issues = list(getattr(self.cloud, 'issues', []) or [])
        if not issues:
            return
        lines = []
        for issue in issues:
            kind = self.ct(f"issue_{issue.get('kind', 'row')}")
            if issue.get('kind') in ('cover', 'map'):
                kind = f"{kind} ({self.ct('issue_' + issue.get('direction', 'upload'))})"
            reason = self.ct(f"reason_{issue.get('reason', 'rejected')}")
            game = issue.get('game')
            label = f"{game} — {kind}" if game else kind
            detail = issue.get('detail')
            if issue.get('reason') in ('too_large', 'rejected') and detail:
                # Rechazo sin motivo conocido: mostrar lo que ha dicho el servidor.
                reason = f"{reason} ({detail[:200]})"
            lines.append(f"• {label}: {reason}")
        message = "\n\n".join([self.ct('issues_intro'), "\n".join(lines), self.ct('issues_footer')])
        messagebox.showwarning(self.ct('issues_title'), message, parent=self.root)

    def logout_cloud(self):
        if not (self.cloud and self.cloud.logged_in):
            return
        if not messagebox.askyesno(self.ct('menu_logout'), self.ct('logout_confirm'), parent=self.root):
            return
        on_logout = getattr(self, 'on_logout', None)
        if on_logout is not None:
            # Dar tiempo a que lleguen a la nube los últimos cambios de esta cuenta
            # (su biblioteca local queda guardada igualmente en su carpeta).
            try:
                self.root.configure(cursor='watch')
                self.root.update_idletasks()
            except tk.TclError:
                pass
            self._wait_cloud_before_exit(self.CLOUD_LOGOUT_TIMEOUT)
        self.cloud_ready = False
        self._cloud_pulls().clear()
        self.cloud.sign_out()
        if on_logout is None:
            self.switch_library(None)   # la biblioteca de la cuenta queda guardada en su carpeta
            self.update_account_chip()
            return
        self._close_for_logout()
        on_logout()

    def _close_for_logout(self):
        """Cerrar la ventana principal y todas sus ventanas secundarias."""
        self._closing = True
        self.stop_periodic_sync()
        try:
            self.stop_theme_animations()
        except Exception as error:  # noqa: BLE001 - el cierre debe completarse
            print(f"No se pudieron detener las animaciones: {error}")
        try:
            self.root.quit()
            self.root.destroy()
        except tk.TclError:
            pass

    def _on_cloud_account_missing(self):
        """La cuenta de la sesión ya no existe en Supabase: cerrar sesión sin borrar nada.

        Sus juegos quedan en su biblioteca local (accounts/<uid>/) y nunca se
        pasan a otra cuenta.
        """
        self.cloud_ready = False
        self.cloud.sign_out()
        self.switch_library(None)
        self.update_account_chip()
        messagebox.showwarning('AVILON', self.ct('account_missing'), parent=self.root)
        self.show_login_window()

    def _on_cloud_session_expired(self):
        self.cloud_ready = False
        self.cloud.sign_out()
        self.switch_library(None)
        self.update_account_chip()
        messagebox.showwarning('AVILON', self.ct('session_expired'), parent=self.root)
        self.show_login_window()

    def _cloud_status(self):
        """(texto, color) del estado actual de la cuenta."""
        if not (self.cloud and self.cloud.logged_in):
            return self.ct('status_local'), self.colors.get('text_muted', '#8a8a8a')
        status = self.cloud.status
        if not self.cloud_ready and status not in ('error', 'expired'):
            status = 'syncing'
        palette = {
            'synced': self.colors.get('success', '#3ba55d'),
            'syncing': self.colors.get('accent', '#5865f2'),
            'error': self.colors.get('warning', '#faa61a'),
            'expired': self.colors.get('danger', '#ed4245'),
            'partial': self.colors.get('warning', '#faa61a'),
            'local': self.colors.get('success', '#3ba55d'),
        }
        key = {'local': 'status_synced'}.get(status, f'status_{status}')
        text = self.ct(key).replace('{n}', str(len(getattr(self.cloud, 'issues', []) or [])))
        return text, palette.get(status, palette['synced'])

    def update_account_chip(self):
        """La cuenta o su estado han cambiado: actualizar el avatar de la barra
        lateral y «Mi perfil» si está abierto.  (Ya no hay indicador encima de
        la biblioteca; el nombre se conserva porque lo llama todo el sistema de
        cuentas y sincronización.)"""
        cloud = self.cloud
        current = cloud.user_id if cloud is not None and cloud.logged_in else None
        if getattr(self, '_profile_fetched_for', None) not in (None, current):
            self._profile_fetched_for = None   # otra cuenta: volver a consultar sus datos
        self._draw_profile_button()
        if getattr(self, 'active_view', 'library') == 'profile':
            self._refresh_profile_view()
            self._request_profile_data()

    def apply_window_icon(self, window):
        """Aplicar el icono a cualquier ventana"""
        set_window_icon(window)
    
    def setup_keyboard_shortcuts(self):
        """Configurar atajos de teclado para mayor comodidad"""
        keybinds = self.keybinds
        
        try:
            add_game_key = keybinds.get('add_game', '<Control-n>')
            if add_game_key:
                self.root.bind(add_game_key, lambda e: self.show_add_game_dialog())
            
            config_key = keybinds.get('config', '<Control-Shift-P>')
            if config_key:
                self.root.bind(config_key, lambda e: self.show_config_dialog())
            
            help_key = keybinds.get('help', '<F1>')
            if help_key:
                self.root.bind(help_key, lambda e: self.show_user_guide_dialog())
            
            search_key = keybinds.get('search', '<Control-f>')
            if search_key:
                self.root.bind(search_key, lambda e: self.focus_search_bar())
            
            clear_search_key = keybinds.get('clear_search', '<Escape>')
            if clear_search_key:
                self.root.bind(clear_search_key, lambda e: self.clear_search_and_focus())
            
            refresh_key = keybinds.get('refresh', '<F5>')
            if refresh_key:
                self.root.bind(refresh_key, lambda e: self.refresh_games_display())
            
            favorites_key = keybinds.get('favorites', '<Control-Shift-F>')
            if favorites_key:
                self.root.bind(favorites_key, lambda e: self.toggle_favorites_filter())
            
            exit_key = keybinds.get('exit', '<Control-q>')
            if exit_key:
                self.root.bind(exit_key, lambda e: self.on_closing())
        except Exception as e:
            print(f"Error setting up keyboard shortcuts: {e}")
    
    
    def focus_search_bar(self):
        """Enfocar la barra de búsqueda"""
        if hasattr(self, 'search_entry') and self.search_entry:
            self.open_search_bar()
            self.search_entry.focus_set()
            # Si hay placeholder, eliminarlo
            if hasattr(self, 'placeholder_active') and self.placeholder_active:
                self.remove_placeholder()
    
    def clear_search_and_focus(self):
        """Limpiar búsqueda y quitar foco"""
        if hasattr(self, 'search_var') and self.search_var:
            self.search_var.set("")
            self.on_search_change()
        if hasattr(self, 'search_entry') and self.search_entry:
            self.search_entry.master.focus()  # Quitar foco de la barra de búsqueda
    
    def toggle_favorites_filter(self):
        """Alternar entre mostrar todos los juegos y solo favoritos"""
        if hasattr(self, 'favorites_filter'):
            if self.favorites_filter == "all":
                self.set_favorites_filter("favorites")
            else:
                self.set_favorites_filter("all")
    
    def setup_styles(self):
        """Configurar estilos según el tema seleccionado"""
        style = ttk.Style()
        
        # Obtener colores del tema actual
        self.colors = self.themes.get(self.current_theme, self.themes['slate'])
        sidebar_color = self.colors.get('sidebar', self.colors['bg_dark'])
        background_color = self.colors['bg_dark']
        matching_background = sidebar_color.lower() == background_color.lower()
        blend_color = self.colors['bg_medium'] if matching_background else background_color
        blend_ratio = 0.05 if matching_background else 0.75
        self.sidebar_color = '#{:02x}{:02x}{:02x}'.format(
            *(
                round(
                    int(sidebar_color[index:index + 2], 16) * (1 - blend_ratio)
                    + int(blend_color[index:index + 2], 16) * blend_ratio
                )
                for index in (1, 3, 5)
            )
        )
        self.ui_font_family = tkFont.nametofont('TkDefaultFont').actual('family')
        
        # Actualizar el fondo de la ventana principal
        self.root.configure(bg=self.colors['bg_dark'])
        
        # Configurar ttk styles
        style.theme_use('clam')
        style.configure('Dark.TFrame', background=self.colors['bg_dark'])
        style.configure('Sidebar.TFrame', background=self.colors['sidebar'])
        style.configure(
            'Dark.TLabel',
            background=self.colors['bg_dark'],
            foreground=self.colors['text'],
            font=(self.ui_font_family, 10),
        )
        style.configure(
            'Section.TLabel',
            background=self.colors['bg_dark'],
            foreground=self.colors['text_muted'],
            font=(self.ui_font_family, 9),
        )
        
        self.card_shadow_color = self.colors['bg_dark']
        style.configure(
            'Game.TFrame',
            background=self.colors['bg_light'],
            relief='flat',
            borderwidth=1,
        )
        style.configure(
            'GameHover.TFrame',
            background=self.colors['bg_light'],
            relief='solid',
            borderwidth=1,
        )
        
        button_text_color = '#ffffff' if self.current_theme == 'light' else self.colors['text']
        style.configure(
            'Accent.TButton',
            background=self.colors['accent'],
            foreground=button_text_color,
            borderwidth=0,
            focuscolor='none',
            padding=(14, 9),
            font=(self.ui_font_family, 10, 'bold'),
        )
        style.map(
            'Accent.TButton',
            background=[
                ('pressed', self.colors.get('accent_hover', self.colors['accent'])),
                ('active', self.colors.get('accent_hover', self.colors['accent'])),
            ],
        )
        style.configure(
            'GameTitle.TLabel',
            background=self.colors['bg_light'],
            foreground=self.colors['text_primary'],
            font=(self.ui_font_family, 11, 'bold'),
        )
        style.configure(
            'GameSubtitle.TLabel',
            background=self.colors['bg_light'],
            foreground=self.colors['text_secondary'],
            font=(self.ui_font_family, 9),
        )
        if hasattr(self, 'menubar'):
            self._apply_menu_colors()
    
    def load_translations(self):
        """Cargar todas las traducciones"""
        return {
            'es': {
                # Menús
                'file_menu': 'Archivo',
                'view_menu': 'Ver',
                'help_menu': 'Ayuda',
                'config_menu': 'Configuración',
                'about_menu': 'Acerca de',
                'exit_menu': 'Salir',
                'search_menu': 'Buscar',
                'toggle_favorites_menu': 'Alternar Favoritos',
                'refresh_list_menu': 'Actualizar Lista',
                
                # Ventana principal
                'window_title': 'Avilon',
                'add_game': 'Añadir Juego',
                'export_games': 'Exportar Juegos',
                'import_games': 'Importar Juegos',
                'export_game_dialog_title': 'Seleccionar Juegos para Exportar',
                'import_game_dialog_title': 'Importar Juegos',

                'export_button': 'Exportar Seleccionados',
                'import_button': 'Importar Juegos',
                'exported_successfully': 'Juegos exportados correctamente',
                'imported_successfully': 'Juegos importados correctamente',
                'export_failed': 'Error al exportar juegos',
                'import_failed': 'Error al importar juegos',
                'add_game_button': '+ Añadir Juego',
                'library': 'BIBLIOTECA',
                'games_count': 'juegos',
                'game_singular': 'juego',
                'no_games': 'No hay juegos en tu biblioteca.\nVe a "Archivo" → "Añadir Juego" para comenzar.',
                'no_favorites': 'No tienes ningún juego favorito.',
                'no_games_search': 'No se encontraron juegos que coincidan con la búsqueda',
                'no_recent_games': 'Los juegos que abras aparecerán aquí.',
                'search_placeholder': 'Buscar juegos... (favoritos siempre visibles)',
                
                # Formulario añadir juego
                'add_game_title': 'Añadir Nuevo Juego',
                'game_name': 'Nombre del juego:',
                'game_image': 'Imagen del juego:',
                'browse_image': 'Examinar imagen',
                'map_content': 'Ruta/URL del mapa:',
                'map_type_label': 'Tipo de mapa:',
                'map_type_image': 'Imagen',
                'map_type_web': 'Página web',
                'browse_map': 'Examinar',
                'save': 'Guardar',
                'cancel': 'Cancelar',
                'save_changes': 'Guardar cambios',
                
                # Mensajes
                'error': 'Error',
                'success': 'Éxito',
                'game_saved': 'Juego guardado correctamente',
                'fill_required_fields': 'Por favor, completa todos los campos requeridos',
                'invalid_image': 'Formato de imagen no válido',
                'invalid_url': 'URL no válida',
                'select_image': 'Seleccionar imagen',
                'select_map': 'Seleccionar mapa',
                'image_files': 'Archivos de imagen',
                'all_files': 'Todos los archivos',
                
                # Ventana acerca de
                'about_title': 'Acerca de Avilon',
                'about_description': 'Avilon es un programa diseñado y programado por una única persona, donde podrás gestionar los mapas de tus juegos favoritos',
                'close': 'Cerrar',
                
                # Configuración
                'config_title': 'Configuración',
                'language_label': 'Idioma:',
                'theme_label': 'Tema:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'Pizarra',
                'theme_dark': 'Oscuro',
                'theme_light': 'Claro',
                'theme_blue': 'Azul',
                'theme_green': 'Verde',
                'theme_cyberpunk': 'Cyberpunk',
                'theme_gaming_rgb': 'Gaming RGB',
                'theme_retro_arcade': 'Retro Arcade',
                'theme_midnight_gaming': 'Gaming Nocturno',
                'theme_esports': 'Esports',
                'apply': 'Aplicar',
                'config_saved': 'Configuración guardada correctamente',
                'config_section_language_desc': 'Selecciona el idioma de la interfaz',
                'config_section_theme_desc': 'Elige el tema visual de la aplicación',
                'config_section_startup_desc': 'Inicia Avilon automáticamente con el sistema',
                'startup_auto_start_label': 'Iniciar automáticamente con el sistema',
                
                # Botones de juego
                'view_map': 'Ver mapa',
                'edit': 'Editar',
                'delete': 'Eliminar',
                'delete_game': 'Borrar juego',
                'edit_game': 'Editar juego',
                'no_image': 'Sin imagen',
                'confirm_delete': '¿Estás seguro de que quieres eliminar este juego?',
                'confirm_title': 'Confirmar',
                'yes': 'Sí',
                'no': 'No',
                
                # Editar juego
                'edit_game_title': 'Editar Juego',
                
                # Títulos de ventana
                'map_window_title': 'Mapa',
                
                # Sistema de favoritos
                'all_games': 'Todos',
                'favorites': 'Favoritos',
                'recent': 'Recientes',
                'add_to_favorites': 'Añadir a favoritos',
                'remove_from_favorites': 'Quitar de favoritos',
                
                # Inicio automático
                'startup_label': 'Iniciar con el sistema:',
                'startup_enabled': 'Programa configurado para iniciar con el sistema',
                'startup_disabled': 'Programa removido del inicio automático',
                'startup_error': 'Error al configurar el inicio automático',
                
                # Guía de uso
                'how_to_use_menu': 'Cómo se usa',
                'tutorial_menu': 'Ver tutorial',
                'report_bug_menu': 'Reportar un error',
                'user_guide_title': 'Guía de Usuario - Cómo usar Avilon',
                'guide_tab_games': 'Juegos',
                'guide_tab_maps': 'Mapas', 
                'guide_tab_features': 'Características',
                'guide_tab_tips': 'Consejos',
                
                # Pestaña Juegos
                'guide_games_title': '🎮 Gestión de Juegos',
                'guide_games_add_title': '📝 Cómo agregar un juego:',
                'guide_games_add_content': '''1. Ve al menú "Archivo" → "Añadir Juego"
2. Escribe el nombre del juego
3. Escribe una descripción del juego (opcional)
4. Selecciona una imagen (obligatoria):
   • Formatos soportados: PNG, JPG, JPEG, BMP, GIF
   • Recomendado: 250x280 píxeles
5. Configura el mapa (ver pestaña "Mapas")
6. Haz clic en "Guardar"''',
                'guide_games_manage_title': '⚙️ Gestionar juegos existentes:',
                'guide_games_manage_content': '''• Hacer clic en ⭐ para marcar/desmarcar como favorito
• "Editar" para modificar los datos del juego
• "Eliminar" para borrar el juego de la biblioteca''',
                
                # Pestaña Mapas
                'guide_maps_title': '🗺️ Configuración de Mapas',
                'guide_maps_types_title': '📋 Tipos de mapas soportados:',
                'guide_maps_image_title': '🖼️ Mapas de Imagen:',
                'guide_maps_image_content': '''• Formatos: PNG, JPG, JPEG, BMP, GIF
• Funciones: Zoom, desplazamiento, pantalla completa
• Ideal para mapas estáticos del juego''',
                'guide_maps_web_title': '🌐 Mapas Web (iframe):',
                'guide_maps_web_content': '''• Cualquier URL válida (http:// o https://)
• Mapas interactivos online
• Wikis de juegos, guías web, etc.
• Se abre en ventana integrada''',
                
                # Pestaña Características
                'guide_features_title': '✨ Características Principales',
                'guide_features_search_title': '🔍 Sistema de Búsqueda:',
                'guide_features_search_content': '''• Buscar por nombre de juego
• Los favoritos siempre permanecen visibles
• Filtros: "Todos" y "Favoritos"''',
                'guide_features_themes_title': '🎨 Temas y Personalización:',
                'guide_features_themes_content': '''• 10 temas disponibles: Pizarra, Oscuro, Claro, Azul, Verde, Cyberpunk, Gaming RGB, Retro Arcade, Gaming Nocturno, Esports
• Idiomas múltiples soportados
• Configuración guardada automáticamente''',
                'guide_features_main_content': '''• Biblioteca de juegos con portada, descripción y fecha de adición
• Al abrir un juego: su mapa (imagen o página web) y su lista de objetivos
• Filtros "Todos", "Favoritos" y "Recientes", y búsqueda por nombre
• Exportación e importación de juegos en archivos ZIP
• Cuenta opcional para sincronizar tu biblioteca en la nube''',
                'guide_features_startup_title': '🚀 Inicio Automático:',
                'guide_features_startup_content': '''• Configurable desde Configuración
• Inicia con el sistema si está habilitado
• Fácil activación/desactivación''',
                
                # Pestaña Consejos
                'guide_tips_title': '💡 Consejos y Trucos',
                'guide_tips_organization_title': '📚 Organización:',
                'guide_tips_organization_content': '''• Usa nombres descriptivos para tus juegos
• Marca como favoritos los juegos que más uses
• Organiza las imágenes por categorías''',
                'guide_tips_images_title': '🖼️ Mejores Prácticas para Imágenes:',
                'guide_tips_images_content': '''• Usa imágenes con buena resolución
• Tamaño recomendado: 250x280 píxeles
• Evita imágenes muy pesadas (>5MB)''',
                'guide_tips_maps_title': '🗺️ Consejos para Mapas:',
                'guide_tips_maps_content': '''• Para mapas web, verifica que la URL sea accesible
• Los mapas de imagen grandes se pueden hacer zoom
• Usa mapas interactivos cuando sea posible''',
                
                # Pestaña Atajos de Teclado
                'guide_tab_shortcuts': 'Atajos de Teclado',
                'guide_shortcuts_title': '⌨️ Atajos de Teclado',
                'guide_shortcuts_subtitle': 'Acelera tu trabajo con estos atajos de teclado útiles',
                'guide_shortcuts_games_title': '🎮 Gestión de Juegos',
                'guide_shortcuts_games_content': '''• Ctrl + N - Añadir nuevo juego
• Ctrl + F - Buscar juegos
• Escape - Limpiar búsqueda
• F5 - Actualizar lista de juegos
• Ctrl + Shift + F - Alternar vista de favoritos''',
                'guide_shortcuts_navigation_title': '🧭 Navegación y Configuración',
                'guide_shortcuts_navigation_content': '''• F1 - Abrir guía de usuario
• Ctrl + Shift + P - Abrir configuración
• Ctrl + Q - Salir de la aplicación''',
                'guide_shortcuts_tips_title': '💡 Consejos para Atajos',
                'guide_shortcuts_tips_content': '''• Los atajos funcionan en cualquier parte de la aplicación
• Puedes usar tanto mayúsculas como minúsculas
• La tecla Escape siempre limpia la búsqueda actual
• F1 es tu tecla de ayuda rápida''',
                'guide_shortcuts_workflow_title': '⚡ Flujo de Trabajo Rápido',
                'guide_shortcuts_workflow_content': 'Los atajos de teclado pueden personalizarse en la ventana de Configuración. Abre la ventana de Configuración desde el menú o presiona Ctrl + Shift + P para cambiar los atajos según tus preferencias.',
                'guide_shortcuts_open_settings': 'Abrir Configuración',
                
                # Subtítulo de la guía
                'guide_subtitle': 'Todo lo que necesitas saber para usar Avilon',
                
                # Objetivos en la presentación del juego
                'objectives': 'Objetivos',
                'no_objectives': 'Sin objetivos',
                'new_objective': 'Nuevo objetivo',
                'write_objective': 'Escribe el objetivo:',
                'add_objective': 'Añadir objetivo',
                
                # Descripción y metadata del juego
                'game_description': 'Descripción (opcional):',
                'description': 'Descripción',
                'added_date': 'Fecha de adición',
                'play_time': 'Tiempo jugado',
                'days': 'días',
                'day': 'día',
                'hours': 'horas',
                'hour': 'hora',
                'minutes': 'minutos',
                'minute': 'minuto',
                'never_opened': 'Aún no abierto',
                
                # Splash Screen
                'splash_tagline': 'BIBLIOTECA DE JUEGOS  •  MAPAS  •  GUÍAS',
                'splash_subtitle': 'Gestor de Biblioteca de Mapas',
                'splash_version': f'versión {APP_VERSION}',
                'splash_initializing': 'Iniciando...',
                'splash_init_components': '🔧 Inicializando componentes...',
                'splash_loading_config': '⚙️ Cargando configuración...',
                'splash_verifying_files': '📁 Verificando archivos...',
                'splash_setting_interface': '🎨 Configurando interfaz...',
                'splash_preparing_library': '🎮 Preparando biblioteca de juegos...',
                'splash_indexing_content': '🔍 Indexando contenido...',
                'splash_final_touches': '✨ Aplicando últimos toques...',
                'splash_ready': '🚀 ¡Listo para despegar!',
                
                # Atajos de teclado
                'keybinds_label': 'Atajos de teclado',
                'keybinds_desc': 'Personaliza los atajos de teclado',
                'command': 'Comando',
                'add_game_label': 'Añadir juego',
                'search_label': 'Buscar',
                'clear_search_label': 'Limpiar búsqueda',
                'refresh_label': 'Actualizar',
                'help_label': 'Guía de usuario',
                'favorites_label': 'Favoritos',
                'reset': 'Restablecer predeterminados',
                'capture_keybind': 'Presiona la combinación de teclas...',
                'capture_cancel': '(Presiona ESC para cancelar)',
                'capture_button': '🎹 Capturar'
            },
            
            'en': {
                # Menus
                'file_menu': 'File',
                'view_menu': 'View',
                'help_menu': 'Help',
                'config_menu': 'Settings',
                'about_menu': 'About',
                'exit_menu': 'Exit',
                'search_menu': 'Search',
                'toggle_favorites_menu': 'Toggle Favorites',
                'refresh_list_menu': 'Refresh List',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': 'Add Game',
                'export_games': 'Export Games',
                'import_games': 'Import Games',
                'export_game_dialog_title': 'Select Games to Export',
                'import_game_dialog_title': 'Import Games',

                'export_button': 'Export Selected',
                'import_button': 'Import Games',
                'exported_successfully': 'Games exported successfully',
                'imported_successfully': 'Games imported successfully',
                'export_failed': 'Error exporting games',
                'import_failed': 'Error importing games',
                'add_game_button': '+ Add Game',
                'library': 'LIBRARY',
                'games_count': 'games',
                'game_singular': 'game',
                'no_games': 'No games in your library.\nGo to "File" → "Add Game" to get started.',
                'no_favorites': 'You don’t have any favorite games.',
                'no_games_search': 'No games found matching your search',
                'no_recent_games': 'Games you open will appear here.',
                'search_placeholder': 'Search games... (favorites always visible)',
                
                # Add game form
                'add_game_title': 'Add New Game',
                'game_name': 'Game name:',
                'game_image': 'Game image:',
                'browse_image': 'Browse image',
                'map_content': 'Map path/URL:',
                'map_type_label': 'Map type:',
                'map_type_image': 'Image',
                'map_type_web': 'Website',
                'browse_map': 'Browse',
                'save': 'Save',
                'cancel': 'Cancel',
                'save_changes': 'Save changes',
                
                # Messages
                'error': 'Error',
                'success': 'Success',
                'game_saved': 'Game saved successfully',
                'fill_required_fields': 'Please fill in all required fields',
                'invalid_image': 'Invalid image format',
                'invalid_url': 'Invalid URL',
                'select_image': 'Select image',
                'select_map': 'Select map',
                'image_files': 'Image files',
                'all_files': 'All files',
                
                # About window
                'about_title': 'About Avilon',
                'about_description': 'Avilon is a program designed and programmed by a single person, where you can manage maps for your favorite games',
                'close': 'Close',
                
                # Configuration
                'config_title': 'Settings',
                'language_label': 'Language:',
                'theme_label': 'Theme:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'Slate',
                'theme_dark': 'Dark',
                'theme_light': 'Light',
                'theme_blue': 'Blue',
                'theme_green': 'Green',
                'theme_cyberpunk': 'Cyberpunk',
                'theme_gaming_rgb': 'Gaming RGB',
                'theme_retro_arcade': 'Retro Arcade',
                'theme_midnight_gaming': 'Midnight Gaming',
                'theme_esports': 'Esports',
                'apply': 'Apply',
                'config_saved': 'Settings saved successfully',
                'config_section_language_desc': 'Select the interface language',
                'config_section_theme_desc': 'Choose the visual theme of the application',
                'config_section_startup_desc': 'Start Avilon automatically with the system',
                'startup_auto_start_label': 'Start automatically with the system',
                
                # Game buttons
                'view_map': 'View map',
                'view_guide': 'View guide',
                'edit': 'Edit',
                'delete': 'Delete',
                'delete_game': 'Delete game',
                'edit_game': 'Edit game',
                'no_image': 'No image',
                'confirm_delete': 'Are you sure you want to delete this game?',
                'confirm_title': 'Confirm',
                'yes': 'Yes',
                'no': 'No',
                
                # Edit game
                'edit_game_title': 'Edit Game',
                
                # Window titles
                'map_window_title': 'Map',
                
                # Favorites system
                'all_games': 'All',
                'favorites': 'Favorites',
                'recent': 'Recent',
                'add_to_favorites': 'Add to favorites',
                'remove_from_favorites': 'Remove from favorites',
                
                # Startup
                'startup_label': 'Start with system:',
                'startup_enabled': 'Program configured to start with the system',
                'startup_disabled': 'Program removed from automatic startup',
                'startup_error': 'Error configuring automatic startup',
                
                # User Guide
                'how_to_use_menu': 'How to Use',
                'tutorial_menu': 'View Tutorial',
                'report_bug_menu': 'Report an error',
                'user_guide_title': 'User Guide - How to use Avilon',
                'guide_tab_games': 'Games',
                'guide_tab_maps': 'Maps', 
                'guide_tab_features': 'Features',
                'guide_tab_tips': 'Tips',
                
                # Games tab
                'guide_games_title': '🎮 Game Management',
                'guide_games_add_title': '📝 How to add a game:',
                'guide_games_add_content': '''1. Go to "File" → "Add Game" menu
2. Enter the game name
3. Enter a game description (optional)
4. Select an image (required):
   • Supported formats: PNG, JPG, JPEG, BMP, GIF
   • Recommended: 250x280 pixels
5. Configure the map (see "Maps" tab)
6. Click "Save"''',
                'guide_games_manage_title': '⚙️ Managing existing games:',
                'guide_games_manage_content': '''• Click on ⭐ to mark/unmark as favorite
• "Edit" to modify game data
• "Delete" to remove the game from library''',
                
                # Maps tab
                'guide_maps_title': '🗺️ Map Configuration',
                'guide_maps_types_title': '📋 Supported map types:',
                'guide_maps_image_title': '🖼️ Image Maps:',
                'guide_maps_image_content': '''• Formats: PNG, JPG, JPEG, BMP, GIF
• Features: Zoom, pan, fullscreen
• Ideal for static game maps''',
                'guide_maps_web_title': '🌐 Web Maps (iframe):',
                'guide_maps_web_content': '''• Any valid URL (http:// or https://)
• Interactive online maps
• Game wikis, web guides, etc.
• Opens in integrated window''',
                
                # Features tab
                'guide_features_title': '✨ Main Features',
                'guide_features_search_title': '🔍 Search System:',
                'guide_features_search_content': '''• Search by game name
• Favorites always remain visible
• Filters: "All" and "Favorites"''',
                'guide_features_themes_title': '🎨 Themes and Customization:',
                'guide_features_themes_content': '''• 10 available themes: Slate, Dark, Light, Blue, Green, Cyberpunk, Gaming RGB, Retro Arcade, Midnight Gaming, Esports
• Multiple language support
• Settings saved automatically''',
                'guide_features_main_content': '''• Game library with cover, description and date added
• When you open a game: its map (image or web page) and its list of objectives
• "All", "Favorites" and "Recent" filters, plus search by name
• Export and import games as ZIP files
• Optional account to sync your library to the cloud''',
                'guide_features_startup_title': '🚀 Auto Start:',
                'guide_features_startup_content': '''• Configurable from Settings
• Starts with the system if enabled
• Easy activation/deactivation''',
                
                # Tips tab
                'guide_tips_title': '💡 Tips and Tricks',
                'guide_tips_organization_title': '📚 Organization:',
                'guide_tips_organization_content': '''• Use descriptive names for your games
• Mark frequently used games as favorites
• Organize images by categories''',
                'guide_tips_images_title': '🖼️ Best Practices for Images:',
                'guide_tips_images_content': '''• Use good resolution images
• Recommended size: 250x280 pixels
• Avoid very heavy images (>5MB)''',
                'guide_tips_maps_title': '🗺️ Map Tips:',
                'guide_tips_maps_content': '''• For web maps, verify the URL is accessible
• Large image maps can be zoomed
• Use interactive maps when possible''',
                
                # Keyboard Shortcuts tab
                'guide_tab_shortcuts': 'Keyboard Shortcuts',
                'guide_shortcuts_title': '⌨️ Keyboard Shortcuts',
                'guide_shortcuts_subtitle': 'Speed up your work with these useful keyboard shortcuts',
                'guide_shortcuts_games_title': '🎮 Game Management',
                'guide_shortcuts_games_content': '''• Ctrl + N - Add new game
• Ctrl + F - Search games
• Escape - Clear search
• F5 - Refresh game list
• Ctrl + Shift + F - Toggle favorites view''',
                'guide_shortcuts_navigation_title': '🧭 Navigation and Settings',
                'guide_shortcuts_navigation_content': '''• F1 - Open user guide
• Ctrl + Shift + P - Open settings
• Ctrl + Q - Exit application''',
                'guide_shortcuts_tips_title': '💡 Shortcut Tips',
                'guide_shortcuts_tips_content': '''• Shortcuts work anywhere in the application
• You can use both uppercase and lowercase
• Escape key always clears current search
• F1 is your quick help key''',
                'guide_shortcuts_workflow_title': '⚡ Quick Workflow',
                'guide_shortcuts_workflow_content': 'Keyboard shortcuts can be customized in the Settings window. Open the Settings window from the menu or press Ctrl + Shift + P to modify shortcuts according to your preferences.',
                'guide_shortcuts_open_settings': 'Open Settings',
                
                # Guide subtitle
                'guide_subtitle': 'Everything you need to know about using Avilon',
                
                # Objectives in game presentation
                'objectives': 'Objectives',
                'no_objectives': 'No objectives',
                'new_objective': 'New objective',
                'write_objective': 'Write the objective:',
                'add_objective': 'Add objective',
                
                # Game description and metadata
                'game_description': 'Description (optional):',
                'description': 'Description',
                'added_date': 'Added date',
                'play_time': 'Play time',
                'days': 'days',
                'day': 'day',
                'hours': 'hours',
                'hour': 'hour',
                'minutes': 'minutes',
                'minute': 'minute',
                'never_opened': 'Never opened',
                
                # Splash Screen
                'splash_tagline': 'GAME LIBRARY  •  MAPS  •  GUIDES',
                'splash_subtitle': 'Map Library Manager',
                'splash_version': f'version {APP_VERSION}',
                'splash_initializing': 'Starting up...',
                'splash_init_components': '🔧 Initializing components...',
                'splash_loading_config': '⚙️ Loading configuration...',
                'splash_verifying_files': '📁 Verifying files...',
                'splash_setting_interface': '🎨 Setting up interface...',
                'splash_preparing_library': '🎮 Preparing game library...',
                'splash_indexing_content': '🔍 Indexing content...',
                'splash_final_touches': '✨ Applying final touches...',
                'splash_ready': '🚀 Ready to launch!',
                
                # Keyboard shortcuts
                'keybinds_label': 'Keyboard Shortcuts',
                'keybinds_desc': 'Customize your keyboard shortcuts',
                'command': 'Command',
                'add_game_label': 'Add game',
                'search_label': 'Search',
                'clear_search_label': 'Clear search',
                'refresh_label': 'Refresh',
                'help_label': 'User guide',
                'favorites_label': 'Favorites',
                'reset': 'Reset to defaults',
                'capture_keybind': 'Press the key combination...',
                'capture_cancel': '(Press ESC to cancel)',
                'capture_button': '🎹 Capture'
            },
            
            'fr': {
                # Menus
                'file_menu': 'Fichier',
                'view_menu': 'Affichage',
                'help_menu': 'Aide',
                'config_menu': 'Paramètres',
                'about_menu': 'À propos',
                'exit_menu': 'Quitter',
                'search_menu': 'Rechercher',
                'toggle_favorites_menu': 'Basculer Favoris',
                'refresh_list_menu': 'Actualiser la Liste',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': 'Ajouter un jeu',
                'export_games': 'Exporter des jeux',
                'import_games': 'Importer des jeux',
                'export_game_dialog_title': 'Sélectionner les jeux à exporter',
                'import_game_dialog_title': 'Importer des jeux',

                'export_button': 'Exporter la sélection',
                'import_button': 'Importer des jeux',
                'exported_successfully': 'Jeux exportés avec succès',
                'imported_successfully': 'Jeux importés avec succès',
                'export_failed': 'Erreur lors de l\'export des jeux',
                'import_failed': 'Erreur lors de l\'import des jeux',
                'add_game_button': '+ Ajouter un jeu',
                'library': 'BIBLIOTHÈQUE',
                'games_count': 'jeux',
                'game_singular': 'jeu',
                'no_games': 'Aucun jeu dans votre bibliothèque.\nAllez dans "Fichier" → "Ajouter un jeu" pour commencer.',
                'no_favorites': 'Vous n’avez aucun jeu favori.',
                'no_games_search': 'Aucun jeu trouvé correspondant à votre recherche',
                'no_recent_games': 'Les jeux ouverts apparaîtront ici.',
                'search_placeholder': 'Rechercher des jeux... (favoris toujours visibles)',
                
                # Add game form
                'add_game_title': 'Ajouter un nouveau jeu',
                'game_name': 'Nom du jeu:',
                'game_image': 'Image du jeu:',
                'browse_image': 'Parcourir l\'image',
                'map_content': 'Chemin/URL de la carte:',
                'map_type_label': 'Type de carte:',
                'map_type_image': 'Image',
                'map_type_web': 'Site web',
                'browse_map': 'Parcourir',
                'save': 'Sauvegarder',
                'cancel': 'Annuler',
                'save_changes': 'Sauvegarder les modifications',
                
                # Messages
                'error': 'Erreur',
                'success': 'Succès',
                'game_saved': 'Jeu sauvegardé avec succès',
                'fill_required_fields': 'Veuillez remplir tous les champs requis',
                'invalid_image': 'Format d\'image invalide',
                'invalid_url': 'URL invalide',
                'select_image': 'Sélectionner une image',
                'select_map': 'Sélectionner une carte',
                'image_files': 'Fichiers image',
                'all_files': 'Tous les fichiers',
                
                # About window
                'about_title': 'À propos d\'Avilon',
                'about_description': 'Avilon est un programme conçu et programmé par une seule personne, où vous pouvez gérer les cartes de vos jeux préférés',
                'close': 'Fermer',
                
                # Configuration
                'config_title': 'Paramètres',
                'language_label': 'Langue:',
                'theme_label': 'Thème:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'Ardoise',
                'theme_dark': 'Sombre',
                'theme_light': 'Clair',
                'theme_blue': 'Bleu',
                'theme_green': 'Vert',
                'theme_cyberpunk': 'Cyberpunk',
                'theme_gaming_rgb': 'Gaming RGB',
                'theme_retro_arcade': 'Rétro Arcade',
                'theme_midnight_gaming': 'Gaming de Minuit',
                'theme_esports': 'Esports',
                'apply': 'Appliquer',
                'config_saved': 'Paramètres sauvegardés avec succès',
                
                # Game buttons
                'view_map': 'Voir la carte',
                'edit': 'Modifier',
                'delete': 'Supprimer',
                'delete_game': 'Supprimer le jeu',
                'edit_game': 'Modifier le jeu',
                'no_image': 'Aucune image',
                'confirm_delete': 'Êtes-vous sûr de vouloir supprimer ce jeu?',
                'confirm_title': 'Confirmer',
                'yes': 'Oui',
                'no': 'Non',
                
                # Edit game
                'edit_game_title': 'Modifier le jeu',
                
                # Window titles
                'map_window_title': 'Carte',
                
                # Favorites system
                'all_games': 'Tous',
                'favorites': 'Favoris',
                'recent': 'Récents',
                'add_to_favorites': 'Ajouter aux favoris',
                'remove_from_favorites': 'Retirer des favoris',
                
                # Startup
                'startup_label': 'Démarrer avec le système:',
                'startup_enabled': 'Programme configuré pour démarrer avec le système',
                'startup_disabled': 'Programme retiré du démarrage automatique',
                'startup_error': 'Erreur lors de la configuration du démarrage automatique',
                
                # Configuration sections
                'config_section_language_desc': 'Sélectionnez la langue de l\'interface',
                'config_section_theme_desc': 'Choisissez le thème visuel de l\'application',
                'config_section_startup_desc': 'Démarrez Avilon automatiquement avec le système',
                'startup_auto_start_label': 'Démarrer automatiquement avec le système',
                
                # User Guide
                'how_to_use_menu': 'Comment utiliser',
                'tutorial_menu': 'Voir le tutoriel',
                'report_bug_menu': 'Signaler une erreur',
                'user_guide_title': 'Guide Utilisateur - Comment utiliser Avilon',
                'guide_tab_games': 'Jeux',
                'guide_tab_maps': 'Cartes',
                'guide_tab_features': 'Fonctionnalités',
                'guide_tab_tips': 'Conseils',
                
                # Games tab
                'guide_games_title': '🎮 Gestion des Jeux',
                'guide_games_add_title': '📝 Comment ajouter un jeu:',
                'guide_games_add_content': '''1. Allez au menu "Fichier" → "Ajouter un jeu"
2. Écrivez le nom du jeu
3. Écrivez une description du jeu (facultatif)
4. Sélectionnez une image (obligatoire):
   • Formats supportés: PNG, JPG, JPEG, BMP, GIF
   • Recommandé: 250x280 pixels
5. Configurez la carte (voir onglet "Cartes")
6. Cliquez sur "Enregistrer"''',
                'guide_games_manage_title': '⚙️ Gérer les jeux existants:',
                'guide_games_manage_content': '''• Cliquez sur ⭐ pour marquer/démarquer comme favori
• "Modifier" pour modifier les données du jeu
• "Supprimer" pour supprimer le jeu de la bibliothèque''',
                
                # Maps tab
                'guide_maps_title': '🗺️ Configuration des Cartes',
                'guide_maps_types_title': '📋 Types de cartes supportés:',
                'guide_maps_image_title': '🖼️ Cartes Image:',
                'guide_maps_image_content': '''• Formats: PNG, JPG, JPEG, BMP, GIF
• Fonctionnalités: Zoom, panoramique, plein écran
• Idéal pour les cartes de jeu statiques''',
                'guide_maps_web_title': '🌐 Cartes Web (iframe):',
                'guide_maps_web_content': '''• N\'importe quelle URL valide (http:// ou https://)
• Cartes interactives en ligne
• Wikis de jeu, guides web, etc.
• S\'ouvre dans une fenêtre intégrée''',
                
                # Features tab
                'guide_features_title': '✨ Fonctionnalités Principales',
                'guide_features_search_title': '🔍 Système de Recherche:',
                'guide_features_search_content': '''• Rechercher par nom de jeu
• Les favoris restent toujours visibles
• Filtres: "Tous" et "Favoris"''',
                'guide_features_themes_title': '🎨 Thèmes et Personnalisation:',
                'guide_features_themes_content': '''• 10 thèmes disponibles: Ardoise, Sombre, Clair, Bleu, Vert, Cyberpunk, Gaming RGB, Rétro Arcade, Gaming de Minuit, Esports
• Support de plusieurs langues
• Paramètres enregistrés automatiquement''',
                'guide_features_main_content': '''• Bibliothèque de jeux avec jaquette, description et date d\'ajout
• À l\'ouverture d\'un jeu : sa carte (image ou page web) et sa liste d\'objectifs
• Filtres "Tous", "Favoris" et "Récents", et recherche par nom
• Exportation et importation de jeux dans des fichiers ZIP
• Compte facultatif pour synchroniser votre bibliothèque dans le cloud''',
                'guide_features_startup_title': '🚀 Démarrage Automatique:',
                'guide_features_startup_content': '''• Configurable depuis les Paramètres
• Démarre avec le système si activé
• Activation/désactivation facile''',
                
                # Tips tab
                'guide_tips_title': '💡 Conseils et Astuces',
                'guide_tips_organization_title': '📚 Organisation:',
                'guide_tips_organization_content': '''• Utilisez des noms descriptifs pour vos jeux
• Marquez comme favoris les jeux que vous utilisez souvent
• Organisez les images par catégories''',
                'guide_tips_images_title': '🖼️ Meilleures Pratiques pour les Images:',
                'guide_tips_images_content': '''• Utilisez des images de bonne qualité
• Taille recommandée: 250x280 pixels
• Évitez les images très lourdes (>5MB)''',
                'guide_tips_maps_title': '🗺️ Conseils pour les Cartes:',
                'guide_tips_maps_content': '''• Pour les cartes web, vérifiez que l\'URL est accessible
• Les grandes cartes images peuvent être zoomées
• Utilisez des cartes interactives si possible''',
                
                # Keyboard Shortcuts tab - Already exists below
                # Pestaña Atajos de Teclado
                'guide_tab_shortcuts': 'Raccourcis Clavier',
                'guide_shortcuts_title': '⌨️ Raccourcis Clavier',
                'guide_shortcuts_subtitle': 'Accélérez votre travail avec ces raccourcis clavier utiles',
                'guide_shortcuts_games_title': '🎮 Gestion des Jeux',
                'guide_shortcuts_games_content': '''• Ctrl + N - Ajouter un nouveau jeu
• Ctrl + F - Rechercher des jeux
• Échap - Effacer la recherche
• F5 - Actualiser la liste des jeux
• Ctrl + Shift + F - Basculer l'affichage des favoris''',
                'guide_shortcuts_navigation_title': '🧭 Navigation et Paramètres',
                'guide_shortcuts_navigation_content': '''• F1 - Ouvrir le guide utilisateur
• Ctrl + Shift + P - Ouvrir les paramètres
• Ctrl + Q - Quitter l'application''',
                'guide_shortcuts_tips_title': '💡 Conseils pour les Raccourcis',
                'guide_shortcuts_tips_content': '''• Les raccourcis fonctionnent partout dans l'application
• Vous pouvez utiliser majuscules et minuscules
• La touche Échap efface toujours la recherche actuelle
• F1 est votre touche d'aide rapide''',
                'guide_shortcuts_workflow_title': '⚡ Flux de Travail Rapide',
                'guide_shortcuts_workflow_content': 'Les raccourcis clavier peuvent être personnalisés dans la fenêtre Paramètres. Ouvrez la fenêtre Paramètres depuis le menu ou appuyez sur Ctrl + Shift + P pour modifier les raccourcis selon vos préférences.',
                'guide_shortcuts_open_settings': 'Ouvrir Paramètres',
                
                # Guide subtitle
                'guide_subtitle': 'Tout ce que vous devez savoir pour utiliser Avilon',
                
                # Objectifs dans la présentation du jeu
                'objectives': 'Objectifs',
                'no_objectives': 'Aucun objectif',
                'new_objective': 'Nouvel objectif',
                'write_objective': 'Écrivez l\'objectif:',
                'add_objective': 'Ajouter un objectif',
                
                # Description et métadonnées du jeu
                'game_description': 'Description (optionnel):',
                'description': 'Description',
                'added_date': 'Date d\'ajout',
                'play_time': 'Temps de jeu',
                'days': 'jours',
                'day': 'jour',
                'hours': 'heures',
                'hour': 'heure',
                'minutes': 'minutes',
                'minute': 'minute',
                'never_opened': 'Jamais ouvert',
                
                # Splash Screen
                'splash_tagline': 'BIBLIOTHÈQUE DE JEUX  •  CARTES  •  GUIDES',
                'splash_subtitle': 'Gestionnaire de Bibliothèque de Cartes',
                'splash_version': f'version {APP_VERSION}',
                'splash_initializing': 'Démarrage...',
                'splash_init_components': '🔧 Initialisation des composants...',
                'splash_loading_config': '⚙️ Chargement de la configuration...',
                'splash_verifying_files': '📁 Vérification des fichiers...',
                'splash_setting_interface': '🎨 Configuration de l\'interface...',
                'splash_preparing_library': '🎮 Préparation de la bibliothèque de jeux...',
                'splash_indexing_content': '🔍 Indexation du contenu...',
                'splash_final_touches': '✨ Application des dernières touches...',
                'splash_ready': '🚀 Prêt à lancer!',
                
                # Raccourcis clavier
                'keybinds_label': 'Raccourcis clavier',
                'keybinds_desc': 'Personnalisez vos raccourcis clavier',
                'command': 'Commande',
                'add_game_label': 'Ajouter un jeu',
                'search_label': 'Rechercher',
                'clear_search_label': 'Effacer la recherche',
                'refresh_label': 'Actualiser',
                'help_label': 'Guide utilisateur',
                'favorites_label': 'Favoris',
                'reset': 'Réinitialiser par défaut',
                'capture_keybind': 'Appuyez sur la combinaison de touches...',
                'capture_cancel': '(Appuyez sur ESC pour annuler)',
                'capture_button': '🎹 Capturer'
            },
            
            'de': {
                # Menus
                'file_menu': 'Datei',
                'view_menu': 'Ansicht',
                'help_menu': 'Hilfe',
                'config_menu': 'Einstellungen',
                'about_menu': 'Über',
                'exit_menu': 'Beenden',
                'search_menu': 'Suchen',
                'toggle_favorites_menu': 'Favoriten umschalten',
                'refresh_list_menu': 'Liste aktualisieren',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': 'Spiel hinzufügen',
                'export_games': 'Spiele exportieren',
                'import_games': 'Spiele importieren',
                'export_game_dialog_title': 'Spiele zum Exportieren auswählen',
                'import_game_dialog_title': 'Spiele importieren',

                'export_button': 'Auswahl exportieren',
                'import_button': 'Spiele importieren',
                'exported_successfully': 'Spiele erfolgreich exportiert',
                'imported_successfully': 'Spiele erfolgreich importiert',
                'export_failed': 'Fehler beim Exportieren von Spielen',
                'import_failed': 'Fehler beim Importieren von Spielen',
                'add_game_button': '+ Spiel hinzufügen',
                'library': 'BIBLIOTHEK',
                'games_count': 'Spiele',
                'game_singular': 'Spiel',
                'no_games': 'Keine Spiele in Ihrer Bibliothek.\nGehen Sie zu "Datei" → "Spiel hinzufügen", um zu beginnen.',
                'no_favorites': 'Du hast keine Lieblingsspiele.',
                'no_games_search': 'Keine Spiele gefunden, die Ihrer Suche entsprechen',
                'no_recent_games': 'Geöffnete Spiele erscheinen hier.',
                'search_placeholder': 'Spiele suchen... (Favoriten immer sichtbar)',
                
                # Add game form
                'add_game_title': 'Neues Spiel hinzufügen',
                'game_name': 'Spielname:',
                'game_image': 'Spielbild:',
                'browse_image': 'Bild durchsuchen',
                'map_content': 'Karten-Pfad/URL:',
                'map_type_label': 'Kartentyp:',
                'map_type_image': 'Bild',
                'map_type_web': 'Webseite',
                'browse_map': 'Durchsuchen',
                'save': 'Speichern',
                'cancel': 'Abbrechen',
                'save_changes': 'Änderungen speichern',
                
                # Messages
                'error': 'Fehler',
                'success': 'Erfolg',
                'game_saved': 'Spiel erfolgreich gespeichert',
                'fill_required_fields': 'Bitte füllen Sie alle erforderlichen Felder aus',
                'invalid_image': 'Ungültiges Bildformat',
                'invalid_url': 'Ungültige URL',
                'select_image': 'Bild auswählen',
                'select_map': 'Karte auswählen',
                'image_files': 'Bilddateien',
                'all_files': 'Alle Dateien',
                
                # About window
                'about_title': 'Über Avilon',
                'about_description': 'Avilon ist ein Programm, das von einer einzigen Person entworfen und programmiert wurde, mit dem Sie Karten für Ihre Lieblingsspiele verwalten können',
                'close': 'Schließen',
                
                # Configuration
                'config_title': 'Einstellungen',
                'language_label': 'Sprache:',
                'theme_label': 'Design:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'Schiefer',
                'theme_dark': 'Dunkel',
                'theme_light': 'Hell',
                'theme_blue': 'Blau',
                'theme_green': 'Grün',
                'theme_cyberpunk': 'Cyberpunk',
                'theme_gaming_rgb': 'Gaming RGB',
                'theme_retro_arcade': 'Retro Arcade',
                'theme_midnight_gaming': 'Mitternacht Gaming',
                'theme_esports': 'Esports',
                'apply': 'Anwenden',
                'config_saved': 'Einstellungen erfolgreich gespeichert',
                
                # Game buttons
                'view_map': 'Karte anzeigen',
                'edit': 'Bearbeiten',
                'delete': 'Löschen',
                'delete_game': 'Spiel löschen',
                'edit_game': 'Spiel bearbeiten',
                'no_image': 'Kein Bild',
                'confirm_delete': 'Sind Sie sicher, dass Sie dieses Spiel löschen möchten?',
                'confirm_title': 'Bestätigen',
                'yes': 'Ja',
                'no': 'Nein',
                
                # Edit game
                'edit_game_title': 'Spiel bearbeiten',
                
                # Window titles
                'map_window_title': 'Karte',
                
                # Favorites system
                'all_games': 'Alle',
                'favorites': 'Favoriten',
                'recent': 'Zuletzt',
                'add_to_favorites': 'Zu Favoriten hinzufügen',
                'remove_from_favorites': 'Aus Favoriten entfernen',
                
                # Startup
                'startup_label': 'Mit dem System starten:',
                'startup_enabled': 'Programm für den Systemstart konfiguriert',
                'startup_disabled': 'Programm aus automatischem Start entfernt',
                'startup_error': 'Fehler beim Konfigurieren des automatischen Starts',
                
                # Configuration sections
                'config_section_language_desc': 'Wählen Sie die Schnittstelle Sprache',
                'config_section_theme_desc': 'Wählen Sie das visuelle Design der Anwendung',
                'config_section_startup_desc': 'Starten Sie Avilon automatisch mit dem System',
                'startup_auto_start_label': 'Automatisch mit dem System starten',
                
                # User Guide
                'how_to_use_menu': 'Gebrauchsanleitung',
                'tutorial_menu': 'Tutorial anzeigen',
                'report_bug_menu': 'Fehler melden',
                'user_guide_title': 'Benutzerhandbuch - Wie man Avilon verwendet',
                'guide_tab_games': 'Spiele',
                'guide_tab_maps': 'Karten',
                'guide_tab_features': 'Funktionen',
                'guide_tab_tips': 'Tipps',
                
                # Games tab
                'guide_games_title': '🎮 Spielverwaltung',
                'guide_games_add_title': '📝 Wie man ein Spiel hinzufügt:',
                'guide_games_add_content': '''1. Gehen Sie zum Menü "Datei" → "Spiel hinzufügen"
2. Geben Sie den Spielnamen ein
3. Geben Sie eine Spielbeschreibung ein (optional)
4. Wählen Sie ein Bild (erforderlich):
   • Unterstützte Formate: PNG, JPG, JPEG, BMP, GIF
   • Empfohlen: 250x280 Pixel
5. Konfigurieren Sie die Karte (siehe Reiter "Karten")
6. Klicken Sie auf "Speichern"''',
                'guide_games_manage_title': '⚙️ Vorhandene Spiele verwalten:',
                'guide_games_manage_content': '''• Klicken Sie auf ⭐, um als Favorit zu markieren/aufzuheben
• "Bearbeiten", um Spieldaten zu ändern
• "Löschen", um das Spiel aus der Bibliothek zu entfernen''',
                
                # Maps tab
                'guide_maps_title': '🗺️ Kartenkonfiguration',
                'guide_maps_types_title': '📋 Unterstützte Kartentypen:',
                'guide_maps_image_title': '🖼️ Bildkarten:',
                'guide_maps_image_content': '''• Formate: PNG, JPG, JPEG, BMP, GIF
• Funktionen: Zoom, Schwenken, Vollbildmodus
• Ideal für statische Spielkarten''',
                'guide_maps_web_title': '🌐 Webbkarten (iframe):',
                'guide_maps_web_content': '''• Jede gültige URL (http:// oder https://)
• Interaktive Online-Karten
• Spiel-Wikis, Web-Handbücher, etc.
• Öffnet sich in integriertem Fenster''',
                
                # Features tab
                'guide_features_title': '✨ Hauptfunktionen',
                'guide_features_search_title': '🔍 Suchsystem:',
                'guide_features_search_content': '''• Nach Spielname suchen
• Favoriten bleiben immer sichtbar
• Filter: "Alle" und "Favoriten"''',
                'guide_features_themes_title': '🎨 Themen und Anpassung:',
                'guide_features_themes_content': '''• 10 verfügbare Themen: Schiefer, Dunkel, Hell, Blau, Grün, Cyberpunk, Gaming RGB, Retro Arcade, Mitternacht Gaming, Esports
• Unterstützung mehrerer Sprachen
• Einstellungen werden automatisch gespeichert''',
                'guide_features_main_content': '''• Spielebibliothek mit Cover, Beschreibung und Hinzufügedatum
• Beim Öffnen eines Spiels: seine Karte (Bild oder Webseite) und seine Zielliste
• Filter "Alle", "Favoriten" und "Zuletzt" sowie Suche nach Namen
• Export und Import von Spielen als ZIP-Dateien
• Optionales Konto, um Ihre Bibliothek in der Cloud zu synchronisieren''',
                'guide_features_startup_title': '🚀 Automatischer Start:',
                'guide_features_startup_content': '''• Konfigurierbar aus den Einstellungen
• Startet mit dem System, wenn aktiviert
• Einfache Aktivierung/Deaktivierung''',
                
                # Tips tab
                'guide_tips_title': '💡 Tipps und Tricks',
                'guide_tips_organization_title': '📚 Organisation:',
                'guide_tips_organization_content': '''• Verwenden Sie beschreibende Namen für Ihre Spiele
• Markieren Sie häufig verwendete Spiele als Favoriten
• Organisieren Sie Bilder nach Kategorien''',
                'guide_tips_images_title': '🖼️ Best Practices für Bilder:',
                'guide_tips_images_content': '''• Verwenden Sie Bilder in guter Qualität
• Empfohlene Größe: 250x280 Pixel
• Vermeiden Sie sehr große Bilder (>5MB)''',
                'guide_tips_maps_title': '🗺️ Kartentipps:',
                'guide_tips_maps_content': '''• Überprüfen Sie bei Webkarten, ob die URL erreichbar ist
• Große Bildkarten können vergrößert werden
• Verwenden Sie interaktive Karten wenn möglich''',
                
                # Keyboard Shortcuts tab - Already exists below
                # Pestaña Atajos de Teclado
                'guide_tab_shortcuts': 'Tastenkürzel',
                'guide_shortcuts_title': '⌨️ Tastenkürzel',
                'guide_shortcuts_subtitle': 'Beschleunigen Sie Ihre Arbeit mit diesen nützlichen Tastenkürzeln',
                'guide_shortcuts_games_title': '🎮 Spielverwaltung',
                'guide_shortcuts_games_content': '''• Strg + N - Neues Spiel hinzufügen
• Strg + F - Spiele suchen
• Escape - Suche löschen
• F5 - Spielliste aktualisieren
• Strg + Shift + F - Favoritenansicht umschalten''',
                'guide_shortcuts_navigation_title': '🧭 Navigation und Einstellungen',
                'guide_shortcuts_navigation_content': '''• F1 - Benutzerhandbuch öffnen
• Strg + Shift + P - Einstellungen öffnen
• Strg + Q - Anwendung beenden''',
                'guide_shortcuts_tips_title': '💡 Tipps für Tastenkürzel',
                'guide_shortcuts_tips_content': '''• Tastenkürzel funktionieren überall in der Anwendung
• Sie können Groß- und Kleinbuchstaben verwenden
• Die Escape-Taste löscht immer die aktuelle Suche
• F1 ist Ihre schnelle Hilfe-Taste''',
                'guide_shortcuts_workflow_title': '⚡ Schneller Arbeitsablauf',
                'guide_shortcuts_workflow_content': 'Tastenkombinationen können im Einstellungsfenster angepasst werden. Öffnen Sie das Einstellungsfenster über das Menü oder drücken Sie Strg + Umschalt + P, um die Tastenkombinationen nach Ihren Vorlieben zu ändern.',
                'guide_shortcuts_open_settings': 'Einstellungen öffnen',
                
                # Guide subtitle
                'guide_subtitle': 'Alles, was Sie über die Verwendung von Avilon wissen müssen',
                
                # Ziele in der Spielpräsentation
                'objectives': 'Ziele',
                'no_objectives': 'Keine Ziele',
                'new_objective': 'Neues Ziel',
                'write_objective': 'Schreiben Sie das Ziel:',
                'add_objective': 'Ziel hinzufügen',
                
                # Spielbeschreibung und Metadaten
                'game_description': 'Beschreibung (optional):',
                'description': 'Beschreibung',
                'added_date': 'Hinzugefügt am',
                'play_time': 'Spielzeit',
                'days': 'Tage',
                'day': 'Tag',
                'hours': 'Stunden',
                'hour': 'Stunde',
                'minutes': 'Minuten',
                'minute': 'Minute',
                'never_opened': 'Noch nie geöffnet',
                
                # Splash Screen
                'splash_tagline': 'SPIELEBIBLIOTHEK  •  KARTEN  •  GUIDES',
                'splash_subtitle': 'Kartenbibliotheks-Manager',
                'splash_version': f'Version {APP_VERSION}',
                'splash_initializing': 'Starten...',
                'splash_init_components': '🔧 Komponenten werden initialisiert...',
                'splash_loading_config': '⚙️ Konfiguration wird geladen...',
                'splash_verifying_files': '📁 Dateien werden überprüft...',
                'splash_setting_interface': '🎨 Schnittstelle wird konfiguriert...',
                'splash_preparing_library': '🎮 Spielbibliothek wird vorbereitet...',
                'splash_indexing_content': '🔍 Inhalte werden indiziert...',
                'splash_final_touches': '✨ Letzte Anpassungen werden vorgenommen...',
                'splash_ready': '🚀 Bereit zum Starten!',
                
                # Tastenkombinationen
                'keybinds_label': 'Tastenkombinationen',
                'keybinds_desc': 'Passen Sie Ihre Tastenkombinationen an',
                'command': 'Befehl',
                'add_game_label': 'Spiel hinzufügen',
                'search_label': 'Suchen',
                'clear_search_label': 'Suche löschen',
                'refresh_label': 'Aktualisieren',
                'help_label': 'Benutzerhandbuch',
                'favorites_label': 'Favoriten',
                'reset': 'Auf Standard zurücksetzen',
                'capture_keybind': 'Drücken Sie die Tastenkombination...',
                'capture_cancel': '(Drücken Sie ESC zum Abbrechen)',
                'capture_button': '🎹 Erfassen'
            },
            
            'it': {
                # Menus
                'file_menu': 'File',
                'view_menu': 'Visualizza',
                'help_menu': 'Aiuto',
                'config_menu': 'Impostazioni',
                'about_menu': 'Informazioni',
                'exit_menu': 'Esci',
                'search_menu': 'Cerca',
                'toggle_favorites_menu': 'Alterna Preferiti',
                'refresh_list_menu': 'Aggiorna Elenco',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': 'Aggiungi gioco',
                'export_games': 'Esporta giochi',
                'import_games': 'Importa giochi',
                'export_game_dialog_title': 'Seleziona giochi da esportare',
                'import_game_dialog_title': 'Importa giochi',

                'export_button': 'Esporta selezionati',
                'import_button': 'Importa giochi',
                'exported_successfully': 'Giochi esportati con successo',
                'imported_successfully': 'Giochi importati con successo',
                'export_failed': 'Errore durante l\'esportazione dei giochi',
                'import_failed': 'Errore durante l\'importazione dei giochi',
                'add_game_button': '+ Aggiungi gioco',
                'library': 'LIBRERIA',
                'games_count': 'giochi',
                'game_singular': 'gioco',
                'no_games': 'Nessun gioco nella tua libreria.\nVai su "File" → "Aggiungi gioco" per iniziare.',
                'no_favorites': 'Non hai giochi preferiti.',
                'no_games_search': 'Nessun gioco trovato corrispondente alla tua ricerca',
                'no_recent_games': 'I giochi aperti appariranno qui.',
                'search_placeholder': 'Cerca giochi... (preferiti sempre visibili)',
                
                # Add game form
                'add_game_title': 'Aggiungi nuovo gioco',
                'game_name': 'Nome del gioco:',
                'game_image': 'Immagine del gioco:',
                'browse_image': 'Sfoglia immagine',
                'map_content': 'Percorso/URL della mappa:',
                'map_type_label': 'Tipo di mappa:',
                'map_type_image': 'Immagine',
                'map_type_web': 'Sito web',
                'browse_map': 'Sfoglia',
                'save': 'Salva',
                'cancel': 'Annulla',
                'save_changes': 'Salva modifiche',
                
                # Messages
                'error': 'Errore',
                'success': 'Successo',
                'game_saved': 'Gioco salvato con successo',
                'fill_required_fields': 'Si prega di compilare tutti i campi obbligatori',
                'invalid_image': 'Formato immagine non valido',
                'invalid_url': 'URL non valido',
                'select_image': 'Seleziona immagine',
                'select_map': 'Seleziona mappa',
                'image_files': 'File immagine',
                'all_files': 'Tutti i file',
                
                # About window
                'about_title': 'Informazioni su Avilon',
                'about_description': 'Avilon è un programma progettato e programmato da una singola persona, dove puoi gestire le mappe dei tuoi giochi preferiti',
                'close': 'Chiudi',
                
                # Configuration
                'config_title': 'Impostazioni',
                'language_label': 'Lingua:',
                'theme_label': 'Tema:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'Lavagna',
                'theme_dark': 'Scuro',
                'theme_light': 'Chiaro',
                'theme_blue': 'Blu',
                'theme_green': 'Verde',
                'theme_cyberpunk': 'Cyberpunk',
                'theme_gaming_rgb': 'Gaming RGB',
                'theme_retro_arcade': 'Retro Arcade',
                'theme_midnight_gaming': 'Gaming Notturno',
                'theme_esports': 'Esports',
                'apply': 'Applica',
                'config_saved': 'Impostazioni salvate con successo',
                
                # Game buttons
                'view_map': 'Visualizza mappa',
                'edit': 'Modifica',
                'delete': 'Elimina',
                'delete_game': 'Elimina gioco',
                'edit_game': 'Modifica gioco',
                'no_image': 'Nessuna immagine',
                'confirm_delete': 'Sei sicuro di voler eliminare questo gioco?',
                'confirm_title': 'Conferma',
                'yes': 'Sì',
                'no': 'No',
                
                # Edit game
                'edit_game_title': 'Modifica gioco',
                
                # Window titles
                'map_window_title': 'Mappa',
                
                # Favorites system
                'all_games': 'Tutti',
                'favorites': 'Preferiti',
                'recent': 'Recenti',
                'add_to_favorites': 'Aggiungi ai preferiti',
                'remove_from_favorites': 'Rimuovi dai preferiti',
                
                # Startup
                'startup_label': 'Avvia con il sistema:',
                'startup_enabled': 'Programma configurato per l’avvio con il sistema',
                'startup_disabled': 'Programma rimosso dall\'avvio automatico',
                'startup_error': 'Errore durante la configurazione dell\'avvio automatico',
                
                # Configuration sections
                'config_section_language_desc': 'Seleziona la lingua dell\'interfaccia',
                'config_section_theme_desc': 'Scegli il tema visivo dell\'applicazione',
                'config_section_startup_desc': 'Avvia Avilon automaticamente con il sistema',
                'startup_auto_start_label': 'Avvia automaticamente con il sistema',
                
                # User Guide
                'how_to_use_menu': 'Come usare',
                'tutorial_menu': 'Mostra tutorial',
                'report_bug_menu': 'Segnala un errore',
                'user_guide_title': 'Guida Utente - Come usare Avilon',
                'guide_tab_games': 'Giochi',
                'guide_tab_maps': 'Mappe',
                'guide_tab_features': 'Caratteristiche',
                'guide_tab_tips': 'Suggerimenti',
                
                # Games tab
                'guide_games_title': '🎮 Gestione Giochi',
                'guide_games_add_title': '📝 Come aggiungere un gioco:',
                'guide_games_add_content': '''1. Vai al menu "File" → "Aggiungi gioco"
2. Scrivi il nome del gioco
3. Scrivi una descrizione del gioco (facoltativo)
4. Seleziona un\'immagine (obbligatoria):
   • Formati supportati: PNG, JPG, JPEG, BMP, GIF
   • Consigliato: 250x280 pixel
5. Configura la mappa (vedi tab "Mappe")
6. Fai clic su "Salva"''',
                'guide_games_manage_title': '⚙️ Gestisci giochi esistenti:',
                'guide_games_manage_content': '''• Fai clic su ⭐ per contrassegnare/deselezionare come preferito
• "Modifica" per modificare i dati del gioco
• "Elimina" per rimuovere il gioco dalla libreria''',
                
                # Maps tab
                'guide_maps_title': '🗺️ Configurazione Mappe',
                'guide_maps_types_title': '📋 Tipi di mappe supportate:',
                'guide_maps_image_title': '🖼️ Mappe Immagine:',
                'guide_maps_image_content': '''• Formati: PNG, JPG, JPEG, BMP, GIF
• Funzioni: Zoom, panoramica, schermo intero
• Ideale per mappe statiche del gioco''',
                'guide_maps_web_title': '🌐 Mappe Web (iframe):',
                'guide_maps_web_content': '''• Qualsiasi URL valido (http:// o https://)
• Mappe interattive online
• Wiki di giochi, guide web, ecc.
• Si apre in finestra integrata''',
                
                # Features tab
                'guide_features_title': '✨ Caratteristiche Principali',
                'guide_features_search_title': '🔍 Sistema di Ricerca:',
                'guide_features_search_content': '''• Cerca per nome del gioco
• I preferiti rimangono sempre visibili
• Filtri: "Tutti" e "Preferiti"''',
                'guide_features_themes_title': '🎨 Temi e Personalizzazione:',
                'guide_features_themes_content': '''• 10 temi disponibili: Lavagna, Scuro, Chiaro, Blu, Verde, Cyberpunk, Gaming RGB, Retro Arcade, Gaming Notturno, Esports
• Supporto per più lingue
• Impostazioni salvate automaticamente''',
                'guide_features_main_content': '''• Libreria di giochi con copertina, descrizione e data di aggiunta
• Aprendo un gioco: la sua mappa (immagine o pagina web) e la sua lista di obiettivi
• Filtri "Tutti", "Preferiti" e "Recenti", e ricerca per nome
• Esportazione e importazione dei giochi in file ZIP
• Account facoltativo per sincronizzare la tua libreria nel cloud''',
                'guide_features_startup_title': '🚀 Avvio Automatico:',
                'guide_features_startup_content': '''• Configurabile dalle Impostazioni
• Si avvia con il sistema se abilitato
• Facile attivazione/disattivazione''',
                
                # Tips tab
                'guide_tips_title': '💡 Suggerimenti e Trucchi',
                'guide_tips_organization_title': '📚 Organizzazione:',
                'guide_tips_organization_content': '''• Usa nomi descrittivi per i tuoi giochi
• Contrassegna come preferiti i giochi più usati
• Organizza le immagini per categorie''',
                'guide_tips_images_title': '🖼️ Best Practice per Immagini:',
                'guide_tips_images_content': '''• Usa immagini ad alta risoluzione
• Dimensione consigliata: 250x280 pixel
• Evita immagini molto pesanti (>5MB)''',
                'guide_tips_maps_title': '🗺️ Suggerimenti per Mappe:',
                'guide_tips_maps_content': '''• Per mappe web, verifica che l\'URL sia accessibile
• Le mappe immagine grandi possono essere ingrandite
• Usa mappe interattive quando possibile''',
                
                # Keyboard Shortcuts tab
                'guide_tab_shortcuts': 'Scorciatoie da Tastiera',
                'guide_shortcuts_title': '⌨️ Scorciatoie da Tastiera',
                'guide_shortcuts_subtitle': 'Accelera il tuo lavoro con questi utili scorciatoi da tastiera',
                'guide_shortcuts_games_title': '🎮 Gestione Giochi',
                'guide_shortcuts_games_content': '''• Ctrl + N - Aggiungi nuovo gioco
• Ctrl + F - Cerca giochi
• Escape - Cancella ricerca
• F5 - Aggiorna lista dei giochi
• Ctrl + Shift + F - Attiva/disattiva visualizzazione preferiti''',
                'guide_shortcuts_navigation_title': '🧭 Navigazione e Impostazioni',
                'guide_shortcuts_navigation_content': '''• F1 - Apri guida utente
• Ctrl + Shift + P - Apri impostazioni
• Ctrl + Q - Esci dall\'applicazione''',
                'guide_shortcuts_tips_title': '💡 Suggerimenti per Scorciatoi',
                'guide_shortcuts_tips_content': '''• Gli scorciatoi funzionano ovunque nell\'applicazione
• Puoi usare maiuscole e minuscole
• Il tasto Escape cancella sempre la ricerca corrente
• F1 è il tuo tasto di aiuto rapido''',
                'guide_shortcuts_workflow_title': '⚡ Flusso di Lavoro Veloce',
                'guide_shortcuts_workflow_content': 'I tasti di scelta rapida possono essere personalizzati nella finestra Impostazioni. Apri la finestra Impostazioni dal menu o premi Ctrl + Maiusc + P per modificare i tasti di scelta rapida secondo le tue preferenze.',
                'guide_shortcuts_open_settings': 'Apri Impostazioni',
                
                # Guide subtitle
                'guide_subtitle': 'Tutto quello che devi sapere per usare Avilon',
                
                # Obiettivi nella presentazione del gioco
                'objectives': 'Obiettivi',
                'no_objectives': 'Nessun obiettivo',
                'new_objective': 'Nuovo obiettivo',
                'write_objective': 'Scrivi l\'obiettivo:',
                'add_objective': 'Aggiungi obiettivo',
                
                # Descrizione del gioco e metadati
                'game_description': 'Descrizione (opzionale):',
                'description': 'Descrizione',
                'added_date': 'Data di aggiunta',
                'play_time': 'Tempo di gioco',
                'days': 'giorni',
                'day': 'giorno',
                'hours': 'ore',
                'hour': 'ora',
                'minutes': 'minuti',
                'minute': 'minuto',
                'never_opened': 'Mai aperto',
                
                # Splash Screen
                'splash_tagline': 'LIBRERIA GIOCHI  •  MAPPE  •  GUIDE',
                'splash_subtitle': 'Gestione Biblioteca Mappe',
                'splash_version': f'versione {APP_VERSION}',
                'splash_initializing': 'Avvio...',
                'splash_init_components': '🔧 Inizializzazione componenti...',
                'splash_loading_config': '⚙️ Caricamento configurazione...',
                'splash_verifying_files': '📁 Verifica dei file...',
                'splash_setting_interface': '🎨 Configurazione interfaccia...',
                'splash_preparing_library': '🎮 Preparazione libreria giochi...',
                'splash_indexing_content': '🔍 Indicizzazione contenuti...',
                'splash_final_touches': '✨ Applicazione ultimi ritocchi...',
                'splash_ready': '🚀 Pronto per il lancio!',
                
                # Scorciatoie da tastiera
                'keybinds_label': 'Scorciatoie da tastiera',
                'keybinds_desc': 'Personalizza le tue scorciatoie da tastiera',
                'command': 'Comando',
                'add_game_label': 'Aggiungi gioco',
                'search_label': 'Ricerca',
                'clear_search_label': 'Cancella ricerca',
                'refresh_label': 'Aggiorna',
                'help_label': 'Guida utente',
                'favorites_label': 'Preferiti',
                'reset': 'Ripristina impostazioni predefinite',
                'capture_keybind': 'Premi la combinazione di tasti...',
                'capture_cancel': '(Premi ESC per annullare)',
                'capture_button': '🎹 Cattura'
            },
            
            'pt': {
                # Menus
                'file_menu': 'Arquivo',
                'view_menu': 'Visualizar',
                'help_menu': 'Ajuda',
                'config_menu': 'Configurações',
                'about_menu': 'Sobre',
                'exit_menu': 'Sair',
                'search_menu': 'Buscar',
                'toggle_favorites_menu': 'Alternar Favoritos',
                'refresh_list_menu': 'Atualizar Lista',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': 'Adicionar jogo',
                'export_games': 'Exportar jogos',
                'import_games': 'Importar jogos',
                'export_game_dialog_title': 'Selecione jogos para exportar',
                'import_game_dialog_title': 'Importar jogos',

                'export_button': 'Exportar selecionados',
                'import_button': 'Importar jogos',
                'exported_successfully': 'Jogos exportados com sucesso',
                'imported_successfully': 'Jogos importados com sucesso',
                'export_failed': 'Erro ao exportar jogos',
                'import_failed': 'Erro ao importar jogos',
                'add_game_button': '+ Adicionar jogo',
                'library': 'BIBLIOTECA',
                'games_count': 'jogos',
                'game_singular': 'jogo',
                'no_games': 'Nenhum jogo na sua biblioteca.\nVá para "Arquivo" → "Adicionar jogo" para começar.',
                'no_favorites': 'Você não tem jogos favoritos.',
                'no_games_search': 'Nenhum jogo encontrado correspondente à sua pesquisa',
                'no_recent_games': 'Os jogos abertos aparecerão aqui.',
                'search_placeholder': 'Buscar jogos... (favoritos sempre visíveis)',
                
                # Add game form
                'add_game_title': 'Adicionar novo jogo',
                'game_name': 'Nome do jogo:',
                'game_image': 'Imagem do jogo:',
                'browse_image': 'Procurar imagem',
                'map_content': 'Caminho/URL do mapa:',
                'map_type_label': 'Tipo de mapa:',
                'map_type_image': 'Imagem',
                'map_type_web': 'Site web',
                'browse_map': 'Procurar',
                'save': 'Salvar',
                'cancel': 'Cancelar',
                'save_changes': 'Salvar alterações',
                
                # Messages
                'error': 'Erro',
                'success': 'Sucesso',
                'game_saved': 'Jogo salvo com sucesso',
                'fill_required_fields': 'Por favor, preencha todos os campos obrigatórios',
                'invalid_image': 'Formato de imagem inválido',
                'invalid_url': 'URL inválida',
                'select_image': 'Selecionar imagem',
                'select_map': 'Selecionar mapa',
                'image_files': 'Arquivos de imagem',
                'all_files': 'Todos os arquivos',
                
                # About window
                'about_title': 'Sobre Avilon',
                'about_description': 'Avilon é um programa projetado e programado por uma única pessoa, onde você pode gerenciar mapas dos seus jogos favoritos',
                'close': 'Fechar',
                
                # Configuration
                'config_title': 'Configurações',
                'language_label': 'Idioma:',
                'theme_label': 'Tema:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'Ardósia',
                'theme_dark': 'Escuro',
                'theme_light': 'Claro',
                'theme_blue': 'Azul',
                'theme_green': 'Verde',
                'theme_cyberpunk': 'Cyberpunk',
                'theme_gaming_rgb': 'Gaming RGB',
                'theme_retro_arcade': 'Retro Arcade',
                'theme_midnight_gaming': 'Gaming Noturno',
                'theme_esports': 'Esports',
                'apply': 'Aplicar',
                'config_saved': 'Configurações salvas com sucesso',
                
                # Game buttons
                'view_map': 'Ver mapa',
                'edit': 'Editar',
                'delete': 'Excluir',
                'delete_game': 'Excluir jogo',
                'edit_game': 'Editar jogo',
                'no_image': 'Sem imagem',
                'confirm_delete': 'Tem certeza de que deseja excluir este jogo?',
                'confirm_title': 'Confirmar',
                'yes': 'Sim',
                'no': 'Não',
                
                # Edit game
                'edit_game_title': 'Editar jogo',
                
                # Window titles
                'map_window_title': 'Mapa',
                
                # Favorites system
                'all_games': 'Todos',
                'favorites': 'Favoritos',
                'recent': 'Recentes',
                'add_to_favorites': 'Adicionar aos favoritos',
                'remove_from_favorites': 'Remover dos favoritos',
                
                # Startup
                'startup_label': 'Iniciar com o sistema:',
                'startup_enabled': 'Programa configurado para iniciar com o sistema',
                'startup_disabled': 'Programa removido do início automático',
                'startup_error': 'Erro ao configurar o início automático',
                
                # Configuration sections
                'config_section_language_desc': 'Selecione o idioma da interface',
                'config_section_theme_desc': 'Escolha o tema visual da aplicação',
                'config_section_startup_desc': 'Inicie Avilon automaticamente com o sistema',
                'startup_auto_start_label': 'Iniciar automaticamente com o sistema',
                
                # User Guide
                'how_to_use_menu': 'Como usar',
                'tutorial_menu': 'Ver tutorial',
                'report_bug_menu': 'Reportar um erro',
                'user_guide_title': 'Guia do Usuário - Como usar Avilon',
                'guide_tab_games': 'Jogos',
                'guide_tab_maps': 'Mapas',
                'guide_tab_features': 'Recursos',
                'guide_tab_tips': 'Dicas',
                
                # Games tab
                'guide_games_title': '🎮 Gerenciamento de Jogos',
                'guide_games_add_title': '📝 Como adicionar um jogo:',
                'guide_games_add_content': '''1. Vá para o menu "Arquivo" → "Adicionar Jogo"
2. Escreva o nome do jogo
3. Escreva uma descrição do jogo (opcional)
4. Selecione uma imagem (obrigatória):
   • Formatos suportados: PNG, JPG, JPEG, BMP, GIF
   • Recomendado: 250x280 pixels
5. Configure o mapa (veja aba "Mapas")
6. Clique em "Salvar"''',
                'guide_games_manage_title': '⚙️ Gerenciar jogos existentes:',
                'guide_games_manage_content': '''• Clique em ⭐ para marcar/desmarcar como favorito
• "Editar" para modificar dados do jogo
• "Excluir" para remover o jogo da biblioteca''',
                
                # Maps tab
                'guide_maps_title': '🗺️ Configuração de Mapas',
                'guide_maps_types_title': '📋 Tipos de mapas suportados:',
                'guide_maps_image_title': '🖼️ Mapas de Imagem:',
                'guide_maps_image_content': '''• Formatos: PNG, JPG, JPEG, BMP, GIF
• Recursos: Zoom, panorâmica, tela inteira
• Ideal para mapas estáticos do jogo''',
                'guide_maps_web_title': '🌐 Mapas Web (iframe):',
                'guide_maps_web_content': '''• Qualquer URL válida (http:// ou https://)
• Mapas interativos online
• Wikis de jogos, guias web, etc.
• Abre em janela integrada''',
                
                # Features tab
                'guide_features_title': '✨ Recursos Principais',
                'guide_features_search_title': '🔍 Sistema de Pesquisa:',
                'guide_features_search_content': '''• Pesquisar por nome do jogo
• Favoritos sempre permanecem visíveis
• Filtros: "Todos" e "Favoritos"''',
                'guide_features_themes_title': '🎨 Temas e Personalização:',
                'guide_features_themes_content': '''• 10 temas disponíveis: Ardósia, Escuro, Claro, Azul, Verde, Cyberpunk, Gaming RGB, Retro Arcade, Gaming Noturno, Esports
• Suporte para múltiplos idiomas
• Configurações salvas automaticamente''',
                'guide_features_main_content': '''• Biblioteca de jogos com capa, descrição e data de adição
• Ao abrir um jogo: o seu mapa (imagem ou página web) e a sua lista de objetivos
• Filtros "Todos", "Favoritos" e "Recentes", e pesquisa por nome
• Exportação e importação de jogos em arquivos ZIP
• Conta opcional para sincronizar sua biblioteca na nuvem''',
                'guide_features_startup_title': '🚀 Inicialização Automática:',
                'guide_features_startup_content': '''• Configurável nas Configurações
• Inicia com o sistema se habilitado
• Fácil ativação/desativação''',
                
                # Tips tab
                'guide_tips_title': '💡 Dicas e Truques',
                'guide_tips_organization_title': '📚 Organização:',
                'guide_tips_organization_content': '''• Use nomes descritivos para seus jogos
• Marque como favoritos os jogos mais usados
• Organize as imagens por categorias''',
                'guide_tips_images_title': '🖼️ Melhores Práticas para Imagens:',
                'guide_tips_images_content': '''• Use imagens com boa resolução
• Tamanho recomendado: 250x280 pixels
• Evite imagens muito pesadas (>5MB)''',
                'guide_tips_maps_title': '🗺️ Dicas para Mapas:',
                'guide_tips_maps_content': '''• Para mapas web, verifique se a URL está acessível
• Mapas de imagem grandes podem ser ampliados
• Use mapas interativos quando possível''',
                
                # Keyboard Shortcuts tab
                'guide_tab_shortcuts': 'Atalhos de Teclado',
                'guide_shortcuts_title': '⌨️ Atalhos de Teclado',
                'guide_shortcuts_subtitle': 'Acelere seu trabalho com estes atalhos de teclado úteis',
                'guide_shortcuts_games_title': '🎮 Gerenciamento de Jogos',
                'guide_shortcuts_games_content': '''• Ctrl + N - Adicionar novo jogo
• Ctrl + F - Pesquisar jogos
• Escape - Limpar pesquisa
• F5 - Atualizar lista de jogos
• Ctrl + Shift + F - Alternar visualização de favoritos''',
                'guide_shortcuts_navigation_title': '🧭 Navegação e Configurações',
                'guide_shortcuts_navigation_content': '''• F1 - Abrir guia do usuário
• Ctrl + Shift + P - Abrir configurações
• Ctrl + Q - Sair da aplicação''',
                'guide_shortcuts_tips_title': '💡 Dicas para Atalhos',
                'guide_shortcuts_tips_content': '''• Os atalhos funcionam em qualquer lugar da aplicação
• Você pode usar maiúsculas e minúsculas
• A tecla Escape sempre limpa a pesquisa atual
• F1 é sua tecla de ajuda rápida''',
                'guide_shortcuts_workflow_title': '⚡ Fluxo de Trabalho Rápido',
                'guide_shortcuts_workflow_content': 'Os atalhos de teclado podem ser personalizados na janela Configurações. Abra a janela Configurações no menu ou pressione Ctrl + Shift + P para modificar os atalhos de acordo com suas preferências.',
                'guide_shortcuts_open_settings': 'Abrir Configurações',
                
                # Guide subtitle
                'guide_subtitle': 'Tudo que você precisa saber para usar Avilon',
                
                # Objetivos na apresentação do jogo
                'objectives': 'Objetivos',
                'no_objectives': 'Nenhum objetivo',
                'new_objective': 'Novo objetivo',
                'write_objective': 'Escreva o objetivo:',
                'add_objective': 'Adicionar objetivo',
                
                # Descrição do jogo e metadados
                'game_description': 'Descrição (opcional):',
                'description': 'Descrição',
                'added_date': 'Data de adição',
                'play_time': 'Tempo de jogo',
                'days': 'dias',
                'day': 'dia',
                'hours': 'horas',
                'hour': 'hora',
                'minutes': 'minutos',
                'minute': 'minuto',
                'never_opened': 'Nunca aberto',
                
                # Splash Screen
                'splash_tagline': 'BIBLIOTECA DE JOGOS  •  MAPAS  •  GUIAS',
                'splash_subtitle': 'Gerenciador de Biblioteca de Mapas',
                'splash_version': f'versão {APP_VERSION}',
                'splash_initializing': 'Iniciando...',
                'splash_init_components': '🔧 Inicializando componentes...',
                'splash_loading_config': '⚙️ Carregando configuração...',
                'splash_verifying_files': '📁 Verificando arquivos...',
                'splash_setting_interface': '🎨 Configurando interface...',
                'splash_preparing_library': '🎮 Preparando biblioteca de jogos...',
                'splash_indexing_content': '🔍 Indexando conteúdo...',
                'splash_final_touches': '✨ Aplicando toques finais...',
                'splash_ready': '🚀 Pronto para lançar!',
                
                # Atalhos de teclado
                'keybinds_label': 'Atalhos de teclado',
                'keybinds_desc': 'Personalize seus atalhos de teclado',
                'command': 'Comando',
                'add_game_label': 'Adicionar jogo',
                'search_label': 'Pesquisar',
                'clear_search_label': 'Limpar pesquisa',
                'refresh_label': 'Atualizar',
                'help_label': 'Guia do usuário',
                'favorites_label': 'Favoritos',
                'reset': 'Redefinir padrões',
                'capture_keybind': 'Pressione a combinação de teclas...',
                'capture_cancel': '(Pressione ESC para cancelar)',
                'capture_button': '🎹 Capturar'
            },
            
            'nl': {
                # Menus
                'file_menu': 'Bestand',
                'view_menu': 'Weergave',
                'help_menu': 'Help',
                'config_menu': 'Instellingen',
                'about_menu': 'Over',
                'exit_menu': 'Afsluiten',
                'search_menu': 'Zoeken',
                'toggle_favorites_menu': 'Favorieten Wisselen',
                'refresh_list_menu': 'Lijst Vernieuwen',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': 'Spel toevoegen',
                'export_games': 'Spellen exporteren',
                'import_games': 'Spellen importeren',
                'export_game_dialog_title': 'Selecteer spellen om te exporteren',
                'import_game_dialog_title': 'Spellen importeren',

                'export_button': 'Selectie exporteren',
                'import_button': 'Spellen importeren',
                'exported_successfully': 'Spellen succesvol geëxporteerd',
                'imported_successfully': 'Spellen succesvol geïmporteerd',
                'export_failed': 'Fout bij het exporteren van spellen',
                'import_failed': 'Fout bij het importeren van spellen',
                'add_game_button': '+ Spel toevoegen',
                'library': 'BIBLIOTHEEK',
                'games_count': 'spellen',
                'game_singular': 'spel',
                'no_games': 'Geen spellen in je bibliotheek.\nGa naar "Bestand" → "Spel toevoegen" om te beginnen.',
                'no_favorites': 'Je hebt geen favoriete spellen.',
                'no_games_search': 'Geen spellen gevonden die overeenkomen met je zoekopdracht',
                'no_recent_games': 'Geopende spellen verschijnen hier.',
                'search_placeholder': 'Zoek spellen... (favorieten altijd zichtbaar)',
                
                # Add game form
                'add_game_title': 'Nieuw spel toevoegen',
                'game_name': 'Spelnaam:',
                'game_image': 'Spelafbeelding:',
                'browse_image': 'Afbeelding bladeren',
                'map_content': 'Kaart pad/URL:',
                'map_type_label': 'Kaart type:',
                'map_type_image': 'Afbeelding',
                'map_type_web': 'Website',
                'browse_map': 'Bladeren',
                'save': 'Opslaan',
                'cancel': 'Annuleren',
                'save_changes': 'Wijzigingen opslaan',
                
                # Messages
                'error': 'Fout',
                'success': 'Succes',
                'game_saved': 'Spel succesvol opgeslagen',
                'fill_required_fields': 'Vul alle verplichte velden in',
                'invalid_image': 'Ongeldige afbeeldingsformaat',
                'invalid_url': 'Ongeldige URL',
                'select_image': 'Selecteer afbeelding',
                'select_map': 'Selecteer kaart',
                'image_files': 'Afbeeldingsbestanden',
                'all_files': 'Alle bestanden',
                
                # About window
                'about_title': 'Over Avilon',
                'about_description': 'Avilon is een programma ontworpen en geprogrammeerd door één persoon, waar je kaarten voor je favoriete spellen kunt beheren',
                'close': 'Sluiten',
                
                # Configuration
                'config_title': 'Instellingen',
                'language_label': 'Taal:',
                'theme_label': 'Thema:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'Lei',
                'theme_dark': 'Donker',
                'theme_light': 'Licht',
                'theme_blue': 'Blauw',
                'theme_green': 'Groen',
                'theme_cyberpunk': 'Cyberpunk',
                'theme_gaming_rgb': 'Gaming RGB',
                'theme_retro_arcade': 'Retro Arcade',
                'theme_midnight_gaming': 'Middernacht Gaming',
                'theme_esports': 'Esports',
                'apply': 'Toepassen',
                'config_saved': 'Instellingen succesvol opgeslagen',
                
                # Game buttons
                'view_map': 'Kaart bekijken',
                'edit': 'Bewerken',
                'delete': 'Verwijderen',
                'delete_game': 'Spel verwijderen',
                'edit_game': 'Spel bewerken',
                'no_image': 'Geen afbeelding',
                'confirm_delete': 'Weet je zeker dat je dit spel wilt verwijderen?',
                'confirm_title': 'Bevestigen',
                'yes': 'Ja',
                'no': 'Nee',
                
                # Edit game
                'edit_game_title': 'Spel bewerken',
                
                # Window titles
                'map_window_title': 'Kaart',
                
                # Favorites system
                'all_games': 'Alle',
                'favorites': 'Favorieten',
                'recent': 'Recent',
                'add_to_favorites': 'Toevoegen aan favorieten',
                'remove_from_favorites': 'Verwijderen uit favorieten',
                
                # Startup
                'startup_label': 'Starten met het systeem:',
                'startup_enabled': 'Programma ingesteld om met het systeem te starten',
                'startup_disabled': 'Programma verwijderd van automatisch opstarten',
                'startup_error': 'Fout bij het instellen van automatisch opstarten',
                
                # Configuration sections
                'config_section_language_desc': 'Selecteer de taal van de interface',
                'config_section_theme_desc': 'Kies het visuele thema van de applicatie',
                'config_section_startup_desc': 'Start Avilon automatisch met het systeem',
                'startup_auto_start_label': 'Automatisch starten met het systeem',
                
                # User Guide
                'how_to_use_menu': 'Hoe te gebruiken',
                'tutorial_menu': 'Tutorial bekijken',
                'report_bug_menu': 'Een fout melden',
                'user_guide_title': 'Gebruikershandleiding - Hoe Avilon te gebruiken',
                'guide_tab_games': 'Spellen',
                'guide_tab_maps': 'Kaarten',
                'guide_tab_features': 'Kenmerken',
                'guide_tab_tips': 'Tips',
                
                # Games tab
                'guide_games_title': '🎮 Spelbeheer',
                'guide_games_add_title': '📝 Een spel toevoegen:',
                'guide_games_add_content': '''1. Ga naar menu "Bestand" → "Spel toevoegen"
2. Typ de spelnaam in
3. Typ een spelomschrijving in (optioneel)
4. Selecteer een afbeelding (vereist):
   • Ondersteunde formaten: PNG, JPG, JPEG, BMP, GIF
   • Aanbevolen: 250x280 pixels
5. Configureer de kaart (zie tab "Kaarten")
6. Klik op "Opslaan"''',
                'guide_games_manage_title': '⚙️ Bestaande spellen beheren:',
                'guide_games_manage_content': '''• Klik op ⭐ om als favoriet in/uit te schakelen
• "Bewerken" om spelgegevens aan te passen
• "Verwijderen" om het spel uit je bibliotheek te verwijderen''',
                
                # Maps tab
                'guide_maps_title': '🗺️ Kaartconfiguratie',
                'guide_maps_types_title': '📋 Ondersteunde kaarttypen:',
                'guide_maps_image_title': '🖼️ Afbeeldingskaarten:',
                'guide_maps_image_content': '''• Formaten: PNG, JPG, JPEG, BMP, GIF
• Functies: Zoomen, pannen, volledig scherm
• Ideaal voor statische spelkaarten''',
                'guide_maps_web_title': '🌐 Webkaarten (iframe):',
                'guide_maps_web_content': '''• Elke geldige URL (http:// of https://)
• Interactieve online kaarten
• Spelwiki\'s, webgidsen, enz.
• Opent in geïntegreerd venster''',
                
                # Features tab
                'guide_features_title': '✨ Hoofdfuncties',
                'guide_features_search_title': '🔍 Zoeksysteem:',
                'guide_features_search_content': '''• Zoeken op spelnaam
• Favorieten blijven altijd zichtbaar
• Filters: "Alle" en "Favorieten"''',
                'guide_features_themes_title': '🎨 Thema\'s en Aanpassing:',
                'guide_features_themes_content': '''• 10 beschikbare thema\'s: Lei, Donker, Licht, Blauw, Groen, Cyberpunk, Gaming RGB, Retro Arcade, Middernacht Gaming, Esports
• Ondersteuning voor meerdere talen
• Instellingen automatisch opgeslagen''',
                'guide_features_main_content': '''• Spellenbibliotheek met omslag, beschrijving en datum van toevoeging
• Bij het openen van een spel: de kaart (afbeelding of webpagina) en de lijst met doelstellingen
• Filters "Alle", "Favorieten" en "Recent", plus zoeken op naam
• Spellen exporteren en importeren als ZIP-bestanden
• Optioneel account om je bibliotheek in de cloud te synchroniseren''',
                'guide_features_startup_title': '🚀 Automatisch Starten:',
                'guide_features_startup_content': '''• Configureerbaar vanuit Instellingen
• Start met het systeem als ingeschakeld
• Gemakkelijke in/uitschakeling''',
                
                # Tips tab
                'guide_tips_title': '💡 Tips en Trucs',
                'guide_tips_organization_title': '📚 Organisatie:',
                'guide_tips_organization_content': '''• Gebruik beschrijvende namen voor je spellen
• Markeer veel gebruikte spellen als favoriet
• Organiseer afbeeldingen naar categorie\'ën''',
                'guide_tips_images_title': '🖼️ Beste Praktijken voor Afbeeldingen:',
                'guide_tips_images_content': '''• Gebruik afbeeldingen met goede resolutie
• Aanbevolen grootte: 250x280 pixels
• Vermijd zeer zware afbeeldingen (>5MB)''',
                'guide_tips_maps_title': '🗺️ Kaart Tips:',
                'guide_tips_maps_content': '''• Voor webkaarten, controleer of de URL toegankelijk is
• Grote afbeeldingskaarten kunnen worden ingezoomd
• Gebruik interactieve kaarten waar mogelijk''',
                
                # Keyboard Shortcuts tab
                'guide_tab_shortcuts': 'Toetsenbord Snelkoppelingen',
                'guide_shortcuts_title': '⌨️ Toetsenbord Snelkoppelingen',
                'guide_shortcuts_subtitle': 'Versnel je werk met deze nuttige toetsenbordssnelkoppelingen',
                'guide_shortcuts_games_title': '🎮 Spelbeheer',
                'guide_shortcuts_games_content': '''• Ctrl + N - Nieuw spel toevoegen
• Ctrl + F - Spellen zoeken
• Escape - Zoekopdracht wissen
• F5 - Spellenlijst vernieuwen
• Ctrl + Shift + F - Favorieten weergave omschakelen''',
                'guide_shortcuts_navigation_title': '🧭 Navigatie en Instellingen',
                'guide_shortcuts_navigation_content': '''• F1 - Gebruikershandleiding openen
• Ctrl + Shift + P - Instellingen openen
• Ctrl + Q - Toepassing afsluiten''',
                'guide_shortcuts_tips_title': '💡 Snelkoppeling Tips',
                'guide_shortcuts_tips_content': '''• Snelkoppelingen werken overal in de toepassing
• Je kunt zowel hoofd- als kleine letters gebruiken
• Escape wist altijd de huidige zoekopdracht
• F1 is je snelle hulptoets''',
                'guide_shortcuts_workflow_title': '⚡ Snelle Workflow',
                'guide_shortcuts_workflow_content': 'Toetsenbordsnelkoppelingen kunnen worden aangepast in het instellingenvenster. Open het instellingenvenster via het menu of druk op Ctrl + Shift + P om snelkoppelingen naar uw voorkeur aan te passen.',
                'guide_shortcuts_open_settings': 'Instellingen openen',
                
                # Guide subtitle
                'guide_subtitle': 'Alles wat je moet weten om Avilon te gebruiken',
                
                # Doelstellingen in gamepresentatie
                'objectives': 'Doelstellingen',
                'no_objectives': 'Geen doelstellingen',
                'new_objective': 'Nieuwe doelstelling',
                'write_objective': 'Schrijf de doelstelling:',
                'add_objective': 'Doelstelling toevoegen',
                
                # Spelomschrijving en metagegevens
                'game_description': 'Beschrijving (optioneel):',
                'description': 'Beschrijving',
                'added_date': 'Toegevoegde datum',
                'play_time': 'Speeltijd',
                'days': 'dagen',
                'day': 'dag',
                'hours': 'uren',
                'hour': 'uur',
                'minutes': 'minuten',
                'minute': 'minuut',
                'never_opened': 'Nog nooit geopend',
                
                # Splash Screen
                'splash_tagline': 'GAMEBIBLIOTHEEK  •  KAARTEN  •  GIDSEN',
                'splash_subtitle': 'Kaartbibliotheker',
                'splash_version': f'versie {APP_VERSION}',
                'splash_initializing': 'Starten...',
                'splash_init_components': '🔧 Componenten initialiseren...',
                'splash_loading_config': '⚙️ Configuratie laden...',
                'splash_verifying_files': '📁 Bestanden verifiëren...',
                'splash_setting_interface': '🎨 Interface configureren...',
                'splash_preparing_library': '🎮 Spelbibliotheken voorbereiden...',
                'splash_indexing_content': '🔍 Inhoud indexeren...',
                'splash_final_touches': '✨ Laatste aanpassingen toepassen...',
                'splash_ready': '🚀 Klaar om te starten!',
                
                # Sneltoetsen
                'keybinds_label': 'Sneltoetsen',
                'keybinds_desc': 'Pas uw sneltoetsen aan',
                'command': 'Opdracht',
                'add_game_label': 'Spel toevoegen',
                'search_label': 'Zoeken',
                'clear_search_label': 'Zoekterm wissen',
                'refresh_label': 'Vernieuwen',
                'help_label': 'Gebruikershandleiding',
                'favorites_label': 'Favorieten',
                'reset': 'Standaardinstellingen herstellen',
                'capture_keybind': 'Druk op de toetscombinatie...',
                'capture_cancel': '(Druk op ESC om te annuleren)',
                'capture_button': '🎹 Vastleggen'
            },
            
            'ru': {
                # Menus
                'file_menu': 'Файл',
                'view_menu': 'Вид',
                'help_menu': 'Справка',
                'config_menu': 'Настройки',
                'about_menu': 'О программе',
                'exit_menu': 'Выход',
                'search_menu': 'Поиск',
                'toggle_favorites_menu': 'Переключить Избранное',
                'refresh_list_menu': 'Обновить Список',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': 'Добавить игру',
                'export_games': 'Экспортировать игры',
                'import_games': 'Импортировать игры',
                'export_game_dialog_title': 'Выберите игры для экспорта',
                'import_game_dialog_title': 'Импортировать игры',

                'export_button': 'Экспортировать выбранное',
                'import_button': 'Импортировать игры',
                'exported_successfully': 'Игры успешно экспортированы',
                'imported_successfully': 'Игры успешно импортированы',
                'export_failed': 'Ошибка при экспорте игр',
                'import_failed': 'Ошибка при импорте игр',
                'add_game_button': '+ Добавить игру',
                'library': 'БИБЛИОТЕКА',
                'games_count': 'игр',
                'game_singular': 'игра',
                'no_games': 'Нет игр в вашей библиотеке.\nПерейдите в "Файл" → "Добавить игру", чтобы начать.',
                'no_favorites': 'У вас нет любимых игр.',
                'no_games_search': 'Не найдено игр, соответствующих вашему поиску',
                'no_recent_games': 'Открытые игры появятся здесь.',
                'search_placeholder': 'Поиск игр... (избранные всегда видимы)',
                
                # Add game form
                'add_game_title': 'Добавить новую игру',
                'game_name': 'Название игры:',
                'game_image': 'Изображение игры:',
                'browse_image': 'Выбрать изображение',
                'map_content': 'Путь/URL карты:',
                'map_type_label': 'Тип карты:',
                'map_type_image': 'Изображение',
                'map_type_web': 'Веб-сайт',
                'browse_map': 'Обзор',
                'save': 'Сохранить',
                'cancel': 'Отмена',
                'save_changes': 'Сохранить изменения',
                
                # Messages
                'error': 'Ошибка',
                'success': 'Успех',
                'game_saved': 'Игра успешно сохранена',
                'fill_required_fields': 'Пожалуйста, заполните все обязательные поля',
                'invalid_image': 'Неверный формат изображения',
                'invalid_url': 'Неверный URL',
                'select_image': 'Выбрать изображение',
                'select_map': 'Выбрать карту',
                'image_files': 'Файлы изображений',
                'all_files': 'Все файлы',
                
                # About window
                'about_title': 'О Avilon',
                'about_description': 'Avilon - это программа, разработанная и запрограммированная одним человеком, где вы можете управлять картами ваших любимых игр',
                'close': 'Закрыть',
                
                # Configuration
                'config_title': 'Настройки',
                'language_label': 'Язык:',
                'theme_label': 'Тема:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'Сланец',
                'theme_dark': 'Тёмная',
                'theme_light': 'Светлая',
                'theme_blue': 'Синяя',
                'theme_green': 'Зелёная',
                'theme_cyberpunk': 'Киберпанк',
                'theme_gaming_rgb': 'Gaming RGB',
                'theme_retro_arcade': 'Ретро Аркада',
                'theme_midnight_gaming': 'Полуночный Гейминг',
                'theme_esports': 'Киберспорт',
                'apply': 'Применить',
                'config_saved': 'Настройки успешно сохранены',
                
                # Game buttons
                'view_map': 'Посмотреть карту',
                'edit': 'Редактировать',
                'delete': 'Удалить',
                'delete_game': 'Удалить игру',
                'edit_game': 'Редактировать игру',
                'no_image': 'Нет изображения',
                'confirm_delete': 'Вы уверены, что хотите удалить эту игру?',
                'confirm_title': 'Подтвердить',
                'yes': 'Да',
                'no': 'Нет',
                
                # Edit game
                'edit_game_title': 'Редактировать игру',
                
                # Window titles
                'map_window_title': 'Карта',
                
                # Favorites system
                'all_games': 'Все',
                'favorites': 'Избранные',
                'recent': 'Недавние',
                'add_to_favorites': 'Добавить в избранное',
                'remove_from_favorites': 'Удалить из избранного',
                
                # Startup
                'startup_label': 'Запуск вместе с системой:',
                'startup_enabled': 'Программа настроена для запуска вместе с системой',
                'startup_disabled': 'Программа удалена из автозапуска',
                'startup_error': 'Ошибка настройки автозапуска',
                
                # Configuration sections
                'config_section_language_desc': 'Выберите язык интерфейса',
                'config_section_theme_desc': 'Выберите визуальную тему приложения',
                'config_section_startup_desc': 'Запускайте Avilon автоматически при запуске системы',
                'startup_auto_start_label': 'Запускать автоматически при запуске системы',
                
                # User Guide
                'how_to_use_menu': 'Как использовать',
                'tutorial_menu': 'Показать обучение',
                'report_bug_menu': 'Сообщить об ошибке',
                'user_guide_title': 'Руководство пользователя - Как использовать Avilon',
                'guide_tab_games': 'Игры',
                'guide_tab_maps': 'Карты',
                'guide_tab_features': 'Возможности',
                'guide_tab_tips': 'Советы',
                
                # Games tab
                'guide_games_title': '🎮 Управление Играми',
                'guide_games_add_title': '📝 Как добавить игру:',
                'guide_games_add_content': '''1. Перейдите в меню "Файл" → "Добавить игру"
2. Введите название игры
3. Введите описание игры (опционально)
4. Выберите изображение (обязательно):
   • Поддерживаемые форматы: PNG, JPG, JPEG, BMP, GIF
   • Рекомендуется: 250x280 пиксели
5. Настройте карту (см. вкладку "Карты")
6. Нажмите "Сохранить"''',
                'guide_games_manage_title': '⚙️ Управление существующими играми:',
                'guide_games_manage_content': '''• Нажмите на ⭐ для отмечения/отмены отметки избранного
• "Редактировать" для изменения данных игры
• "Удалить" для удаления игры из библиотеки''',
                
                # Maps tab
                'guide_maps_title': '🗺️ Настройка Карт',
                'guide_maps_types_title': '📋 Поддерживаемые типы карт:',
                'guide_maps_image_title': '🖼️ Карты-Изображения:',
                'guide_maps_image_content': '''• Форматы: PNG, JPG, JPEG, BMP, GIF
• Функции: Масштабирование, панорамирование, полноэкранный режим
• Идеально для статических карт игры''',
                'guide_maps_web_title': '🌐 Веб-Карты (iframe):',
                'guide_maps_web_content': '''• Любой действительный URL (http:// или https://)
• Интерактивные онлайн-карты
• Wiki игр, веб-гайды и т. д.
• Открывается в встроенном окне''',
                
                # Features tab
                'guide_features_title': '✨ Основные Возможности',
                'guide_features_search_title': '🔍 Система Поиска:',
                'guide_features_search_content': '''• Поиск по названию игры
• Избранные всегда остаются видимыми
• Фильтры: "Все" и "Избранные"''',
                'guide_features_themes_title': '🎨 Темы и Настройка:',
                'guide_features_themes_content': '''• 10 доступных тем: Сланец, Тёмная, Светлая, Синяя, Зелёная, Киберпанк, Gaming RGB, Ретро Аркада, Полуночный Гейминг, Киберспорт
• Поддержка нескольких языков
• Параметры сохраняются автоматически''',
                'guide_features_main_content': '''• Библиотека игр с обложкой, описанием и датой добавления
• При открытии игры: её карта (изображение или веб-страница) и список целей
• Фильтры "Все", "Избранные" и "Недавние", а также поиск по названию
• Экспорт и импорт игр в ZIP-файлах
• Необязательная учётная запись для синхронизации библиотеки в облаке''',
                'guide_features_startup_title': '🚀 Автоматический Запуск:',
                'guide_features_startup_content': '''• Настраивается из Параметров
• Запускается вместе с системой, если включено
• Легкое включение/отключение''',
                
                # Tips tab
                'guide_tips_title': '💡 Советы и Трюки',
                'guide_tips_organization_title': '📚 Организация:',
                'guide_tips_organization_content': '''• Используйте описательные названия для ваших игр
• Отметьте часто используемые игры как избранные
• Организуйте изображения по категориям''',
                'guide_tips_images_title': '🖼️ Лучшие Практики для Изображений:',
                'guide_tips_images_content': '''• Используйте изображения хорошего качества
• Рекомендуемый размер: 250x280 пиксели
• Избегайте очень больших изображений (>5MB)''',
                'guide_tips_maps_title': '🗺️ Советы по Картам:',
                'guide_tips_maps_content': '''• Для веб-карт проверьте доступность URL
• Большие карты-изображения можно масштабировать
• По возможности используйте интерактивные карты''',
                
                # Keyboard Shortcuts tab
                'guide_tab_shortcuts': 'Горячие Клавиши',
                'guide_shortcuts_title': '⌨️ Горячие Клавиши',
                'guide_shortcuts_subtitle': 'Ускорьте свою работу с помощью этих полезных сочетаний клавиш',
                'guide_shortcuts_games_title': '🎮 Управление Играми',
                'guide_shortcuts_games_content': '''• Ctrl + N - Добавить новую игру
• Ctrl + F - Поиск игр
• Escape - Очистить поиск
• F5 - Обновить список игр
• Ctrl + Shift + F - Переключить представление избранного''',
                'guide_shortcuts_navigation_title': '🧭 Навигация и Параметры',
                'guide_shortcuts_navigation_content': '''• F1 - Открыть руководство пользователя
• Ctrl + Shift + P - Открыть параметры
• Ctrl + Q - Выход из приложения''',
                'guide_shortcuts_tips_title': '💡 Советы по Горячим Клавишам',
                'guide_shortcuts_tips_content': '''• Горячие клавиши работают везде в приложении
• Вы можете использовать прописные и строчные буквы
• Escape всегда очищает текущий поиск
• F1 - ваша клавиша быстрой помощи''',
                'guide_shortcuts_workflow_title': '⚡ Быстрый Рабочий Процесс',
                'guide_shortcuts_workflow_content': 'Горячие клавиши можно настроить в окне Параметры. Откройте окно Параметры из меню или нажмите Ctrl + Shift + P, чтобы изменить горячие клавиши в соответствии с вашими предпочтениями.',
                'guide_shortcuts_open_settings': 'Открыть параметры',
                
                # Guide subtitle
                'guide_subtitle': 'Все, что вам нужно знать для использования Avilon',
                
                # Цели в представлении игры
                'objectives': 'Цели',
                'no_objectives': 'Нет целей',
                'new_objective': 'Новая цель',
                'write_objective': 'Напишите цель:',
                'add_objective': 'Добавить цель',
                
                # Описание игры и метаданные
                'game_description': 'Описание (опционально):',
                'description': 'Описание',
                'added_date': 'Дата добавления',
                'play_time': 'Время игры',
                'days': 'дней',
                'day': 'день',
                'hours': 'часов',
                'hour': 'час',
                'minutes': 'минут',
                'minute': 'минута',
                'never_opened': 'Никогда не открыто',
                
                # Splash Screen
                'splash_tagline': 'БИБЛИОТЕКА ИГР  •  КАРТЫ  •  РУКОВОДСТВА',
                'splash_subtitle': 'Менеджер библиотеки карт',
                'splash_version': f'версия {APP_VERSION}',
                'splash_initializing': 'Запуск...',
                'splash_init_components': '🔧 Инициализация компонентов...',
                'splash_loading_config': '⚙️ Загрузка конфигурации...',
                'splash_verifying_files': '📁 Проверка файлов...',
                'splash_setting_interface': '🎨 Настройка интерфейса...',
                'splash_preparing_library': '🎮 Подготовка библиотеки игр...',
                'splash_indexing_content': '🔍 Индексирование содержимого...',
                'splash_final_touches': '✨ Применение финальных штрихов...',
                'splash_ready': '🚀 Готово к запуску!',
                
                # Горячие клавиши
                'keybinds_label': 'Горячие клавиши',
                'keybinds_desc': 'Настройте свои горячие клавиши',
                'command': 'Команда',
                'add_game_label': 'Добавить игру',
                'search_label': 'Поиск',
                'clear_search_label': 'Очистить поиск',
                'refresh_label': 'Обновить',
                'help_label': 'Руководство пользователя',
                'favorites_label': 'Избранное',
                'reset': 'Восстановить по умолчанию',
                'capture_keybind': 'Нажмите комбинацию клавиш...',
                'capture_cancel': '(Нажмите ESC для отмены)',
                'capture_button': '🎹 Захватить'
            },
            
            'ja': {
                # Menus
                'file_menu': 'ファイル',
                'view_menu': '表示',
                'help_menu': 'ヘルプ',
                'config_menu': '設定',
                'about_menu': 'について',
                'exit_menu': '終了',
                'search_menu': '検索',
                'toggle_favorites_menu': 'お気に入り切替',
                'refresh_list_menu': 'リスト更新',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': 'ゲームを追加',
                'export_games': 'ゲームをエクスポート',
                'import_games': 'ゲームをインポート',
                'export_game_dialog_title': 'エクスポートするゲームを選択',
                'import_game_dialog_title': 'ゲームをインポート',

                'export_button': '選択したゲームをエクスポート',
                'import_button': 'ゲームをインポート',
                'exported_successfully': 'ゲームのエクスポートに成功しました',
                'imported_successfully': 'ゲームのインポートに成功しました',
                'export_failed': 'ゲームのエクスポートに失敗しました',
                'import_failed': 'ゲームのインポートに失敗しました',
                'add_game_button': '+ ゲームを追加',
                'library': 'ライブラリ',
                'games_count': 'ゲーム',
                'game_singular': 'ゲーム',
                'no_games': 'ライブラリにゲームがありません。\n「ファイル」→「ゲームを追加」から始めてください。',
                'no_favorites': 'お気に入りのゲームはありません。',
                'no_games_search': '検索に一致するゲームが見つかりません',
                'no_recent_games': '開いたゲームがここに表示されます。',
                'search_placeholder': 'ゲームを検索... (お気に入りは常に表示)',
                
                # Add game form
                'add_game_title': '新しいゲームを追加',
                'game_name': 'ゲーム名:',
                'game_image': 'ゲーム画像:',
                'browse_image': '画像を参照',
                'map_content': 'マップパス/URL:',
                'map_type_label': 'マップタイプ:',
                'map_type_image': '画像',
                'map_type_web': 'ウェブサイト',
                'browse_map': '参照',
                'save': '保存',
                'cancel': 'キャンセル',
                'save_changes': '変更を保存',
                
                # Messages
                'error': 'エラー',
                'success': '成功',
                'game_saved': 'ゲームが正常に保存されました',
                'fill_required_fields': '必須項目をすべて入力してください',
                'invalid_image': '無効な画像形式',
                'invalid_url': '無効なURL',
                'select_image': '画像を選択',
                'select_map': 'マップを選択',
                'image_files': '画像ファイル',
                'all_files': 'すべてのファイル',
                
                # About window
                'about_title': 'Avilonについて',
                'about_description': 'Avilonは一人で設計・プログラムされたプログラムで、お気に入りのゲームのマップを管理できます',
                'close': '閉じる',
                
                # Configuration
                'config_title': '設定',
                'language_label': '言語:',
                'theme_label': 'テーマ:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': 'スレート',
                'theme_dark': 'ダーク',
                'theme_light': 'ライト',
                'theme_blue': 'ブルー',
                'theme_green': 'グリーン',
                'theme_cyberpunk': 'サイバーパンク',
                'theme_gaming_rgb': 'ゲーミングRGB',
                'theme_retro_arcade': 'レトロアーケード',
                'theme_midnight_gaming': 'ミッドナイトゲーミング',
                'theme_esports': 'eスポーツ',
                'apply': '適用',
                'config_saved': '設定が正常に保存されました',
                
                # Game buttons
                'view_map': 'マップを表示',
                'edit': '編集',
                'delete': '削除',
                'delete_game': 'ゲームを削除',
                'edit_game': 'ゲームを編集',
                'no_image': '画像なし',
                'confirm_delete': 'このゲームを削除してもよろしいですか？',
                'confirm_title': '確認',
                'yes': 'はい',
                'no': 'いいえ',
                
                # Edit game
                'edit_game_title': 'ゲームを編集',
                
                # Window titles
                'map_window_title': 'マップ',
                
                # Favorites system
                'all_games': 'すべて',
                'favorites': 'お気に入り',
                'recent': '最近',
                'add_to_favorites': 'お気に入りに追加',
                'remove_from_favorites': 'お気に入りから削除',
                
                # Startup
                'startup_label': 'システム起動時に起動:',
                'startup_enabled': 'システム起動時にプログラムを起動するよう設定しました',
                'startup_disabled': 'プログラムが自動起動から削除されました',
                'startup_error': '自動起動の設定でエラーが発生しました',
                
                # Configuration sections
                'config_section_language_desc': 'インターフェース言語を選択',
                'config_section_theme_desc': 'アプリケーションのビジュアルテーマを選択',
                'config_section_startup_desc': 'システム起動時にAvilonを自動起動',
                'startup_auto_start_label': 'システム起動時に自動起動',
                
                # User Guide
                'how_to_use_menu': '使い方',
                'tutorial_menu': 'チュートリアルを見る',
                'report_bug_menu': 'エラーを報告',
                'user_guide_title': 'ユーザーガイド - Avilon の使い方',
                'guide_tab_games': 'ゲーム',
                'guide_tab_maps': 'マップ',
                'guide_tab_features': '機能',
                'guide_tab_tips': 'ヒント',
                
                # Games tab
                'guide_games_title': '🎮 ゲーム管理',
                'guide_games_add_title': '📝 ゲームを追加する方法:',
                'guide_games_add_content': '''1. メニューの「ファイル」→「ゲームを追加」に進みます
2. ゲーム名を入力します
3. ゲーム説明を入力します(オプション)
4. 画像を選択します(必須):
   • サポートされている形式: PNG、JPG、JPEG、BMP、GIF
   • 推奨: 250x280ピクセル
5. マップを設定します(「マップ」タブを参照)
6. 「保存」をクリックします''',
                'guide_games_manage_title': '⚙️ 既存ゲームを管理する:',
                'guide_games_manage_content': '''• ⭐ をクリックしてお気に入りのマークを付ける/削除する
• 「編集」してゲームデータを変更する
• 「削除」してゲームをライブラリから削除する''',
                
                # Maps tab
                'guide_maps_title': '🗺️ マップ設定',
                'guide_maps_types_title': '📋 サポートされているマップタイプ:',
                'guide_maps_image_title': '🖼️ 画像マップ:',
                'guide_maps_image_content': '''• 形式: PNG、JPG、JPEG、BMP、GIF
• 機能: ズーム、パン、全画面表示
• 静的なゲームマップに最適''',
                'guide_maps_web_title': '🌐 ウェブマップ(iframe):',
                'guide_maps_web_content': '''• 有効なURL (http://またはhttps://)
• インタラクティブなオンラインマップ
• ゲームウィキ、ウェブガイドなど
• 統合ウィンドウで開きます''',
                
                # Features tab
                'guide_features_title': '✨ 主な機能',
                'guide_features_search_title': '🔍 検索システム:',
                'guide_features_search_content': '''• ゲーム名で検索
• お気に入りは常に表示されたままです
• フィルタ: 「すべて」と「お気に入り」''',
                'guide_features_themes_title': '🎨 テーマとカスタマイズ:',
                'guide_features_themes_content': '''• 10種類の利用可能なテーマ: スレート、ダーク、ライト、ブルー、グリーン、サイバーパンク、ゲーミングRGB、レトロアーケード、ミッドナイトゲーミング、eスポーツ
• 複数言語サポート
• 設定は自動的に保存されます''',
                'guide_features_main_content': '''• カバー画像、説明、追加日を備えたゲームライブラリ
• ゲームを開くと: マップ（画像またはWebページ）と目的リストを表示
• フィルタ: 「すべて」「お気に入り」「最近」と名前検索
• ZIPファイルによるゲームのエクスポートとインポート
• ライブラリをクラウドで同期できるアカウント（任意）''',
                'guide_features_startup_title': '🚀 自動起動:',
                'guide_features_startup_content': '''• 設定から設定可能
• 有効な場合、システム起動時に開始します
• 簡単な有効/無効切り替え''',
                
                # Tips tab
                'guide_tips_title': '💡 ヒントとコツ',
                'guide_tips_organization_title': '📚 組織:',
                'guide_tips_organization_content': '''• ゲームに説明的な名前を使用する
• よく使うゲームをお気に入りにマークする
• 画像をカテゴリ別に整理する''',
                'guide_tips_images_title': '🖼️ 画像のベストプラクティス:',
                'guide_tips_images_content': '''• 高解像度の画像を使用する
• 推奨サイズ: 250x280ピクセル
• 非常に大きな画像を避ける(>5MB)''',
                'guide_tips_maps_title': '🗺️ マップのヒント:',
                'guide_tips_maps_content': '''• ウェブマップの場合、URLがアクセス可能であることを確認
• 大きな画像マップはズームできます
• 可能な限りインタラクティブなマップを使用する''',
                
                # Keyboard Shortcuts tab
                'guide_tab_shortcuts': 'キーボードショートカット',
                'guide_shortcuts_title': '⌨️ キーボードショートカット',
                'guide_shortcuts_subtitle': 'これらの便利なキーボードショートカットで作業を高速化してください',
                'guide_shortcuts_games_title': '🎮 ゲーム管理',
                'guide_shortcuts_games_content': '''• Ctrl + N - 新しいゲームを追加
• Ctrl + F - ゲームを検索
• Escape - 検索をクリア
• F5 - ゲームリストを更新
• Ctrl + Shift + F - お気に入り表示を切り替える''',
                'guide_shortcuts_navigation_title': '🧭 ナビゲーションと設定',
                'guide_shortcuts_navigation_content': '''• F1 - ユーザーガイドを開く
• Ctrl + Shift + P - 設定を開く
• Ctrl + Q - アプリケーションを終了する''',
                'guide_shortcuts_tips_title': '💡 ショートカットのヒント',
                'guide_shortcuts_tips_content': '''• ショートカットはアプリケーション全体で動作します
• 大文字と小文字の両方を使用できます
• Escapeキーは常に現在の検索をクリアします
• F1は素早いヘルプキーです''',
                'guide_shortcuts_workflow_title': '⚡ クイックワークフロー',
                'guide_shortcuts_workflow_content': 'キーボードショートカットは設定ウィンドウでカスタマイズできます。メニューから設定ウィンドウを開くか、Ctrl + Shift + P を押して、ショートカットを設定に合わせて変更してください。',
                'guide_shortcuts_open_settings': '設定を開く',
                
                # Guide subtitle
                'guide_subtitle': 'Avilon を使用するために知っておくべきすべてのこと',
                
                # ゲームプレゼンテーションの目的
                'objectives': '目的',
                'no_objectives': '目的なし',
                'new_objective': '新しい目的',
                'write_objective': '目的を記述してください:',
                'add_objective': '目的を追加',
                
                # ゲームの説明とメタデータ
                'game_description': '説明（オプション）:',
                'description': '説明',
                'added_date': '追加日',
                'play_time': 'プレイ時間',
                'days': '日',
                'day': '日',
                'hours': '時間',
                'hour': '時間',
                'minutes': '分',
                'minute': '分',
                'never_opened': 'まだ開かれていません',
                
                # Splash Screen
                'splash_tagline': 'ゲームライブラリ  •  マップ  •  ガイド',
                'splash_subtitle': 'マップライブラリマネージャー',
                'splash_version': f'バージョン {APP_VERSION}',
                'splash_initializing': '起動中...',
                'splash_init_components': '🔧 コンポーネントの初期化...',
                'splash_loading_config': '⚙️ 設定の読み込み...',
                'splash_verifying_files': '📁 ファイルの確認...',
                'splash_setting_interface': '🎨 インターフェースの設定...',
                'splash_preparing_library': '🎮 ゲームライブラリの準備...',
                'splash_indexing_content': '🔍 コンテンツのインデックス作成...',
                'splash_final_touches': '✨ 最後の仕上げを適用...',
                'splash_ready': '🚀 起動準備完了!',
                
                # キーボードショートカット
                'keybinds_label': 'キーボードショートカット',
                'keybinds_desc': 'キーボードショートカットをカスタマイズする',
                'command': 'コマンド',
                'add_game_label': 'ゲーム追加',
                'search_label': '検索',
                'clear_search_label': '検索をクリア',
                'refresh_label': '更新',
                'help_label': 'ユーザーガイド',
                'favorites_label': 'お気に入り',
                'reset': 'デフォルトにリセット',
                'capture_keybind': 'キーの組み合わせを押してください...',
                'capture_cancel': '(キャンセルするにはESCを押してください)',
                'capture_button': '🎹 キャプチャ'
            },
            
            'zh': {
                # Menus
                'file_menu': '文件',
                'view_menu': '查看',
                'help_menu': '帮助',
                'config_menu': '设置',
                'about_menu': '关于',
                'exit_menu': '退出',
                'search_menu': '搜索',
                'toggle_favorites_menu': '切换收藏夹',
                'refresh_list_menu': '刷新列表',
                
                # Main window
                'window_title': 'Avilon',
                'add_game': '添加游戏',
                'export_games': '导出游戏',
                'import_games': '导入游戏',
                'export_game_dialog_title': '选择要导出的游戏',
                'import_game_dialog_title': '导入游戏',

                'export_button': '导出所选',
                'import_button': '导入游戏',
                'exported_successfully': '游戏导出成功',
                'imported_successfully': '游戏导入成功',
                'export_failed': '导出游戏失败',
                'import_failed': '导入游戏失败',
                'add_game_button': '+ 添加游戏',
                'library': '游戏库',
                'games_count': '游戏',
                'game_singular': '游戏',
                'no_games': '您的游戏库中没有游戏。\n请前往"文件"→"添加游戏"开始。',
                'no_favorites': '你还没有收藏的游戏。',
                'no_games_search': '未找到与您的搜索相符的游戏',
                'no_recent_games': '打开过的游戏会显示在这里。',
                'search_placeholder': '搜索游戏... (收藏夹始终可见)',
                
                # Add game form
                'add_game_title': '添加新游戏',
                'game_name': '游戏名称:',
                'game_image': '游戏图像:',
                'browse_image': '浏览图像',
                'map_content': '地图路径/URL:',
                'map_type_label': '地图类型:',
                'map_type_image': '图像',
                'map_type_web': '网站',
                'browse_map': '浏览',
                'save': '保存',
                'cancel': '取消',
                'save_changes': '保存更改',
                
                # Messages
                'error': '错误',
                'success': '成功',
                'game_saved': '游戏保存成功',
                'fill_required_fields': '请填写所有必填字段',
                'invalid_image': '无效的图像格式',
                'invalid_url': '无效的URL',
                'select_image': '选择图像',
                'select_map': '选择地图',
                'image_files': '图像文件',
                'all_files': '所有文件',
                
                # About window
                'about_title': '关于Avilon',
                'about_description': 'Avilon是一个由单人设计和编程的程序，您可以在其中管理您最喜欢的游戏地图',
                'close': '关闭',
                
                # Configuration
                'config_title': '设置',
                'language_label': '语言:',
                'theme_label': '主题:',
                'spanish': 'Español',
                'english': 'English',
                'french': 'Français',
                'german': 'Deutsch',
                'italian': 'Italiano',
                'portuguese': 'Português',
                'dutch': 'Nederlands',
                'russian': 'Русский',
                'japanese': '日本語',
                'chinese': '中文',
                'theme_slate': '板岩',
                'theme_dark': '深色',
                'theme_light': '浅色',
                'theme_blue': '蓝色',
                'theme_green': '绿色',
                'theme_cyberpunk': '赛博朋克',
                'theme_gaming_rgb': '游戏RGB',
                'theme_retro_arcade': '复古街机',
                'theme_midnight_gaming': '午夜游戏',
                'theme_esports': '电子竞技',
                'apply': '应用',
                'config_saved': '设置保存成功',
                
                # Game buttons
                'view_map': '查看地图',
                'edit': '编辑',
                'delete': '删除',
                'delete_game': '删除游戏',
                'edit_game': '编辑游戏',
                'no_image': '无图像',
                'confirm_delete': '您确定要删除这个游戏吗？',
                'confirm_title': '确认',
                'yes': '是',
                'no': '否',
                
                # Edit game
                'edit_game_title': '编辑游戏',
                
                # Window titles
                'map_window_title': '地图',
                
                # Favorites system
                'all_games': '全部',
                'favorites': '收藏夹',
                'recent': '最近',
                'add_to_favorites': '添加到收藏夹',
                'remove_from_favorites': '从收藏夹中删除',
                
                # Startup
                'startup_label': '随系统启动:',
                'startup_enabled': '程序已配置为随系统启动',
                'startup_disabled': '程序已从自动启动中删除',
                'startup_error': '配置自动启动时出错',
                
                # Configuration sections
                'config_section_language_desc': '选择界面语言',
                'config_section_theme_desc': '选择应用的视觉主题',
                'config_section_startup_desc': '随系统自动启动Avilon',
                'startup_auto_start_label': '随系统自动启动',
                
                # User Guide
                'how_to_use_menu': '如何使用',
                'tutorial_menu': '查看教程',
                'report_bug_menu': '报告错误',
                'user_guide_title': '用户指南 - 如何使用 Avilon',
                'guide_tab_games': '游戏',
                'guide_tab_maps': '地图',
                'guide_tab_features': '功能',
                'guide_tab_tips': '提示',
                
                # Games tab
                'guide_games_title': '🎮 游戏管理',
                'guide_games_add_title': '📝 如何添加游戏:',
                'guide_games_add_content': '''1. 转到菜单"文件"→"添加游戏"
2. 输入游戏名称
3. 输入游戏描述(可选)
4. 选择一张图像(必需):
   • 支持的格式: PNG、JPG、JPEG、BMP、GIF
   • 建议: 250x280 像素
5. 配置地图(请参见"地图"标签页)
6. 单击"保存"''',
                'guide_games_manage_title': '⚙️ 管理现有游戏:',
                'guide_games_manage_content': '''• 单击 ⭐ 标记/取消标记为收藏
• "编辑"来修改游戏数据
• "删除"从库中移除游戏''',
                
                # Maps tab
                'guide_maps_title': '🗺️ 地图配置',
                'guide_maps_types_title': '📋 支持的地图类型:',
                'guide_maps_image_title': '🖼️ 图像地图:',
                'guide_maps_image_content': '''• 格式: PNG、JPG、JPEG、BMP、GIF
• 功能: 缩放、平移、全屏显示
• 理想用于静态游戏地图''',
                'guide_maps_web_title': '🌐 网络地图(iframe):',
                'guide_maps_web_content': '''• 任何有效的 URL(http:// 或 https://)
• 交互式在线地图
• 游戏 Wiki、网络指南等
• 在集成窗口中打开''',
                
                # Features tab
                'guide_features_title': '✨ 主要功能',
                'guide_features_search_title': '🔍 搜索系统:',
                'guide_features_search_content': '''• 按游戏名称搜索
• 收藏夹始终保持可见
• 筛选: "全部"和"收藏夹"''',
                'guide_features_themes_title': '🎨 主题和自定义:',
                'guide_features_themes_content': '''• 10 个可用主题: 板岩、深色、浅色、蓝色、绿色、赛博朋克、游戏RGB、复古街机、午夜游戏、电子竞技
• 支持多种语言
• 设置自动保存''',
                'guide_features_main_content': '''• 带封面、描述和添加日期的游戏库
• 打开游戏后: 查看其地图（图片或网页）和目标列表
• 筛选: "全部"、"收藏夹"和"最近"，以及按名称搜索
• 以 ZIP 文件导出和导入游戏
• 可选账户，用于将游戏库同步到云端''',
                'guide_features_startup_title': '🚀 自动启动:',
                'guide_features_startup_content': '''• 可从设置配置
• 如果启用，将随系统启动
• 轻松启用/禁用''',
                
                # Tips tab
                'guide_tips_title': '💡 提示和技巧',
                'guide_tips_organization_title': '📚 组织:',
                'guide_tips_organization_content': '''• 为游戏使用描述性名称
• 将常用游戏标记为收藏
• 按类别组织图像''',
                'guide_tips_images_title': '🖼️ 图像最佳实践:',
                'guide_tips_images_content': '''• 使用高分辨率图像
• 推荐尺寸: 250x280 像素
• 避免非常大的图像 (>5MB)''',
                'guide_tips_maps_title': '🗺️ 地图提示:',
                'guide_tips_maps_content': '''• 对于网络地图,请验证 URL 是否可访问
• 大型图像地图可以缩放
• 尽可能使用交互式地图''',
                
                # Keyboard Shortcuts tab
                'guide_tab_shortcuts': '键盘快捷键',
                'guide_shortcuts_title': '⌨️ 键盘快捷键',
                'guide_shortcuts_subtitle': '使用这些有用的键盘快捷键加快您的工作速度',
                'guide_shortcuts_games_title': '🎮 游戏管理',
                'guide_shortcuts_games_content': '''• Ctrl + N - 添加新游戏
• Ctrl + F - 搜索游戏
• Escape - 清除搜索
• F5 - 刷新游戏列表
• Ctrl + Shift + F - 切换收藏夹视图''',
                'guide_shortcuts_navigation_title': '🧭 导航和设置',
                'guide_shortcuts_navigation_content': '''• F1 - 打开用户指南
• Ctrl + Shift + P - 打开设置
• Ctrl + Q - 退出应用程序''',
                'guide_shortcuts_tips_title': '💡 快捷键提示',
                'guide_shortcuts_tips_content': '''• 快捷键在应用程序的任何地方都可以使用
• 您可以使用大写和小写
• Escape 键始终清除当前搜索
• F1 是您的快速帮助键''',
                'guide_shortcuts_workflow_title': '⚡ 快速工作流程',
                'guide_shortcuts_workflow_content': '可以在设置窗口中自定义键盘快捷键。从菜单打开设置窗口或按 Ctrl + Shift + P 根据您的偏好修改快捷键。',
                'guide_shortcuts_open_settings': '打开设置',
                
                # Guide subtitle
                'guide_subtitle': '您需要了解的有关使用 Avilon 的所有信息',
                
                # 游戏呈现中的目标
                'objectives': '目标',
                'no_objectives': '没有目标',
                'new_objective': '新目标',
                'write_objective': '写下目标:',
                'add_objective': '添加目标',
                
                # 游戏描述和元数据
                'game_description': '描述（可选）:',
                'description': '描述',
                'added_date': '添加日期',
                'play_time': '游戏时间',
                'days': '天',
                'day': '天',
                'hours': '小时',
                'hour': '小时',
                'minutes': '分钟',
                'minute': '分钟',
                'never_opened': '从未打开',
                
                # Splash Screen
                'splash_tagline': '游戏库  •  地图  •  指南',
                'splash_subtitle': '地图库管理器',
                'splash_version': f'版本 {APP_VERSION}',
                'splash_initializing': '正在启动...',
                'splash_init_components': '🔧 初始化组件...',
                'splash_loading_config': '⚙️ 加载配置...',
                'splash_verifying_files': '📁 验证文件...',
                'splash_setting_interface': '🎨 设置界面...',
                'splash_preparing_library': '🎮 准备游戏库...',
                'splash_indexing_content': '🔍 索引内容...',
                'splash_final_touches': '✨ 应用最后的调整...',
                'splash_ready': '🚀 准备启动！',
                
                # 键盘快捷键
                'keybinds_label': '键盘快捷键',
                'keybinds_desc': '自定义您的键盘快捷键',
                'command': '命令',
                'add_game_label': '添加游戏',
                'search_label': '搜索',
                'clear_search_label': '清除搜索',
                'refresh_label': '刷新',
                'help_label': '用户指南',
                'favorites_label': '收藏夹',
                'reset': '恢复默认值',
                'capture_keybind': '按下键盘组合...',
                'capture_cancel': '(按ESC取消)',
                'capture_button': '🎹 捕获'
            }
        }
    
    def load_config(self):
        """Cargar configuración desde archivo"""
        try:
            import json
            with open(self.config_file, 'r', encoding='utf-8') as f:
                config = json.load(f)
                return config
        except:
            return {'language': 'es', 'theme': 'slate', 'startup': False}  # Configuración por defecto
    
    def save_config(self, sync=True):
        """Guardar configuración a archivo"""
        try:
            import json
            config = {
                'language': self.current_language,
                'theme': self.current_theme,
                'startup': getattr(self, 'startup_enabled', False),
                'keybinds': getattr(self, 'keybinds', self.default_keybinds.copy()),
                'tutorial_completed': getattr(self, 'tutorial_completed', True)
            }
            with open(self.config_file, 'w', encoding='utf-8') as f:
                json.dump(config, f, ensure_ascii=False, indent=4)
            if sync:
                self.push_to_cloud()
        except Exception as e:
            print(f"Error saving config: {e}")
    
    def get_text(self, key):
        """Obtener texto traducido"""
        # Asegurar que las traducciones estén cargadas
        if not hasattr(self, 'translations') or not self.translations:
            self.translations = self.load_translations()
        
        translation = self.translations.get(self.current_language, {}).get(key, None)
        
        # Si no se encuentra la traducción, intentar con el idioma por defecto
        if translation is None:
            translation = self.translations.get('es', {}).get(key, key)
        
        return translation

    def get_tutorial_copy(self):
        """Return first-run onboarding text in the selected UI language."""
        copy = {
            'es': {
                'title': 'Te damos la bienvenida a Avilon',
                'back': 'Atrás', 'next': 'Continuar', 'skip': 'Omitir',
                'finish': 'Empezar a usar Avilon', 'guide': 'Abrir la guía',
                'steps': [
                    ('Tu biblioteca de juegos',
                     'Avilon reúne en un solo lugar los juegos y los recursos que consultas mientras juegas. Añade tus títulos para empezar a organizar tu biblioteca.'),
                    ('Añade tus juegos',
                     'Abre Archivo → Añadir juego. Ponle un nombre, añade una imagen y, si quieres, una descripción. Puedes editar o eliminar cada juego cuando quieras.'),
                    ('Guarda mapas y guías',
                     'Añade un mapa como imagen o como página web. Abre un juego para ver sus recursos y consultar su mapa o guía.'),
                    ('Encuentra lo que buscas',
                     'Usa Todos para ver tu biblioteca, Favoritos para tus juegos destacados y Recientes para volver rápidamente a los juegos que has abierto. También puedes buscar por nombre.'),
                    ('¿Necesitas ayuda?',
                     'Si tienes cualquier duda sobre Avilon, abre la Guía de usuario desde el menú Ayuda. Allí encontrarás instrucciones y consejos para cada función.'),
                ],
            },
            'en': {
                'title': 'Welcome to Avilon',
                'back': 'Back', 'next': 'Continue', 'skip': 'Skip',
                'finish': 'Start using Avilon', 'guide': 'Open the user guide',
                'steps': [
                    ('Your game library',
                     'Avilon brings together the games and resources you use while playing. Add your titles to start organizing your library.'),
                    ('Add your games',
                     'Choose File → Add Game. Enter a name, add an image, and optionally write a description. You can edit or remove a game at any time.'),
                    ('Keep maps and guides close',
                     'Add a map as an image or a web page. Open a game to view its resources and access its map or guide.'),
                    ('Find what you need',
                     'Use All for your library, Favorites for highlighted games, and Recent to return to games you have opened. You can also search by name.'),
                    ('Need a hand?',
                     'If you have any questions about Avilon, open the User Guide from the Help menu. It has instructions and tips for the app.'),
                ],
            },
            'fr': {
                'title': 'Bienvenue dans Avilon',
                'back': 'Retour', 'next': 'Continuer', 'skip': 'Passer',
                'finish': 'Commencer avec Avilon', 'guide': 'Ouvrir le guide',
                'steps': [
                    ('Votre bibliothèque de jeux', 'Avilon rassemble les jeux et ressources que vous utilisez. Ajoutez vos jeux pour organiser votre bibliothèque.'),
                    ('Ajoutez vos jeux', 'Choisissez Fichier → Ajouter un jeu. Saisissez un nom, ajoutez une image et, si vous le souhaitez, une description.'),
                    ('Gardez cartes et guides à portée de main', 'Ajoutez une carte sous forme d’image ou de page web. Ouvrez un jeu pour accéder à sa carte ou à son guide.'),
                    ('Trouvez rapidement vos jeux', 'Utilisez Tous, Favoris et Récents pour parcourir votre bibliothèque. Vous pouvez aussi rechercher un jeu par son nom.'),
                    ('Besoin d’aide ?', 'Pour toute question, ouvrez le Guide utilisateur depuis le menu Aide. Vous y trouverez des explications et des conseils.'),
                ],
            },
            'de': {
                'title': 'Willkommen bei Avilon',
                'back': 'Zurück', 'next': 'Weiter', 'skip': 'Überspringen',
                'finish': 'Avilon starten', 'guide': 'Benutzerhandbuch öffnen',
                'steps': [
                    ('Deine Spielebibliothek', 'Avilon bündelt deine Spiele und hilfreichen Ressourcen. Füge Spiele hinzu, um deine Bibliothek zu organisieren.'),
                    ('Spiele hinzufügen', 'Wähle Datei → Spiel hinzufügen. Vergib einen Namen, füge ein Bild und optional eine Beschreibung hinzu.'),
                    ('Karten und Anleitungen speichern', 'Füge Karten als Bild oder Webseite hinzu. Öffne ein Spiel, um auf seine Karte oder Anleitung zuzugreifen.'),
                    ('Finde deine Spiele schnell', 'Nutze Alle, Favoriten und Zuletzt, um deine Bibliothek zu filtern. Du kannst auch nach Namen suchen.'),
                    ('Brauchst du Hilfe?', 'Bei Fragen öffne das Benutzerhandbuch über das Menü Hilfe. Dort findest du Anleitungen und Tipps.'),
                ],
            },
            'it': {
                'title': 'Benvenuto in Avilon',
                'back': 'Indietro', 'next': 'Continua', 'skip': 'Salta',
                'finish': 'Inizia a usare Avilon', 'guide': 'Apri la guida',
                'steps': [
                    ('La tua raccolta di giochi', 'Avilon riunisce giochi e risorse utili. Aggiungi i tuoi titoli per organizzare la raccolta.'),
                    ('Aggiungi i tuoi giochi', 'Scegli File → Aggiungi gioco. Inserisci un nome, un’immagine e, se vuoi, una descrizione.'),
                    ('Tieni mappe e guide a portata di mano', 'Aggiungi una mappa come immagine o pagina web. Apri un gioco per consultare la mappa o la guida.'),
                    ('Trova subito i tuoi giochi', 'Usa Tutti, Preferiti e Recenti per filtrare la raccolta. Puoi anche cercare per nome.'),
                    ('Ti serve aiuto?', 'Per qualsiasi dubbio, apri la Guida utente dal menu Aiuto. Troverai istruzioni e suggerimenti.'),
                ],
            },
            'pt': {
                'title': 'Boas-vindas ao Avilon',
                'back': 'Voltar', 'next': 'Continuar', 'skip': 'Ignorar',
                'finish': 'Começar a usar o Avilon', 'guide': 'Abrir o guia',
                'steps': [
                    ('A sua biblioteca de jogos', 'O Avilon reúne os jogos e recursos que usa enquanto joga. Adicione títulos para organizar a biblioteca.'),
                    ('Adicione os seus jogos', 'Escolha Arquivo → Adicionar jogo. Insira um nome, uma imagem e, se quiser, uma descrição.'),
                    ('Guarde mapas e guias', 'Adicione um mapa como imagem ou página web. Abra um jogo para consultar o mapa ou guia.'),
                    ('Encontre os seus jogos', 'Use Todos, Favoritos e Recentes para filtrar a biblioteca. Também pode pesquisar pelo nome.'),
                    ('Precisa de ajuda?', 'Se tiver dúvidas, abra o Guia do utilizador no menu Ajuda. Encontrará instruções e sugestões.'),
                ],
            },
            'nl': {
                'title': 'Welkom bij Avilon',
                'back': 'Terug', 'next': 'Verder', 'skip': 'Overslaan',
                'finish': 'Avilon gebruiken', 'guide': 'Gebruikersgids openen',
                'steps': [
                    ('Je gamebibliotheek', 'Avilon verzamelt je games en handige bronnen. Voeg games toe om je bibliotheek te organiseren.'),
                    ('Voeg je games toe', 'Kies Bestand → Game toevoegen. Vul een naam in, voeg een afbeelding toe en eventueel een beschrijving.'),
                    ('Bewaar kaarten en gidsen', 'Voeg een kaart toe als afbeelding of webpagina. Open een game om de kaart of gids te bekijken.'),
                    ('Vind je games snel terug', 'Gebruik Alle, Favorieten en Recent om je bibliotheek te filteren. Zoeken op naam kan ook.'),
                    ('Hulp nodig?', 'Open bij vragen de Gebruikersgids via het menu Help. Daar vind je uitleg en tips.'),
                ],
            },
            'ru': {
                'title': 'Добро пожаловать в Avilon',
                'back': 'Назад', 'next': 'Далее', 'skip': 'Пропустить',
                'finish': 'Начать работу', 'guide': 'Открыть руководство',
                'steps': [
                    ('Ваша игровая библиотека', 'Avilon объединяет игры и полезные материалы. Добавьте игры, чтобы упорядочить библиотеку.'),
                    ('Добавьте игры', 'Выберите Файл → Добавить игру. Укажите название, изображение и при желании описание.'),
                    ('Сохраняйте карты и руководства', 'Добавьте карту как изображение или веб-страницу. Откройте игру, чтобы посмотреть её материалы.'),
                    ('Быстро находите игры', 'Используйте Все, Избранное и Недавние для фильтрации библиотеки. Также доступен поиск по названию.'),
                    ('Нужна помощь?', 'Откройте Руководство пользователя в меню Справка. Там есть инструкции и советы.'),
                ],
            },
            'ja': {
                'title': 'Avilon へようこそ',
                'back': '戻る', 'next': '次へ', 'skip': 'スキップ',
                'finish': 'Avilon を使い始める', 'guide': 'ユーザーガイドを開く',
                'steps': [
                    ('ゲームライブラリ', 'Avilon ではゲームと便利な情報をまとめて管理できます。まずゲームを追加しましょう。'),
                    ('ゲームを追加', '「ファイル」→「ゲームを追加」を選び、名前と画像を設定します。説明は任意です。'),
                    ('マップやガイドを保存', '画像またはウェブページとしてマップを追加できます。ゲームを開くと関連情報を確認できます。'),
                    ('ゲームをすばやく検索', '「すべて」「お気に入り」「最近」を使って表示を切り替えたり、名前で検索したりできます。'),
                    ('困ったときは', '使い方で迷ったら「ヘルプ」メニューのユーザーガイドをご覧ください。各機能の説明があります。'),
                ],
            },
            'zh': {
                'title': '欢迎使用 Avilon',
                'back': '上一步', 'next': '继续', 'skip': '跳过',
                'finish': '开始使用 Avilon', 'guide': '打开用户指南',
                'steps': [
                    ('你的游戏库', 'Avilon 将游戏和常用资源集中管理。添加游戏即可开始整理你的游戏库。'),
                    ('添加游戏', '选择“文件”→“添加游戏”，填写名称并添加图片；描述为可选项。'),
                    ('保存地图和指南', '地图可以图片或网页形式添加。打开游戏即可查看相关地图和指南。'),
                    ('快速找到游戏', '使用“全部”“收藏”和“最近”筛选游戏，也可以按名称搜索。'),
                    ('需要帮助？', '如有疑问，请从“帮助”菜单打开用户指南，查看功能说明和使用技巧。'),
                ],
            },
        }
        return copy.get(self.current_language, copy['en'])

    def show_first_run_tutorial(self, force=False):
        """Present the onboarding wizard on first launch or when requested."""
        if (self.tutorial_completed and not force) or not self.root.winfo_exists():
            return

        copy = self.get_tutorial_copy()
        pages = copy['steps']
        current_step = [0]
        dialog = tk.Toplevel(self.root)
        dialog.title(copy['title'])
        dialog.configure(bg=self.colors['bg_dark'])
        dialog.resizable(True, True)
        dialog.transient(self.root)
        self.apply_window_icon(dialog)
        _, _, dialog_width, dialog_height = center_window_on_primary_monitor(dialog, 760, 640)
        dialog.minsize(min(640, dialog_width), min(540, dialog_height))

        shell = tk.Frame(dialog, bg=self.colors['bg_dark'])
        shell.pack(fill=tk.BOTH, expand=True, padx=34, pady=24)

        brand = tk.Label(
            shell, text='AVILON', bg=self.colors['bg_dark'],
            fg=self.colors['accent'], font=(self.ui_font_family, 11, 'bold'),
        )
        brand.pack(anchor=tk.W)
        title = tk.Label(
            shell, text=copy['title'], bg=self.colors['bg_dark'],
            fg=self.colors['text_primary'], font=(self.ui_font_family, 22, 'bold'),
            anchor=tk.W, justify=tk.LEFT,
        )
        title.pack(anchor=tk.W, pady=(7, 4))
        step_label = tk.Label(
            shell, bg=self.colors['bg_dark'], fg=self.colors['text_muted'],
            font=(self.ui_font_family, 9),
        )
        step_label.pack(anchor=tk.W, pady=(0, 20))

        card = tk.Frame(shell, bg=self.colors['bg_light'], padx=26, pady=24)
        card.pack(fill=tk.BOTH, expand=True)
        icon = tk.Label(
            card, bg=self.colors['bg_light'], fg=self.colors['accent'],
            font=(self.ui_font_family, 28, 'bold'),
        )
        icon.pack(anchor=tk.W)
        page_title = tk.Label(
            card, bg=self.colors['bg_light'], fg=self.colors['text_primary'],
            font=(self.ui_font_family, 16, 'bold'), anchor=tk.W, justify=tk.LEFT,
        )
        page_title.pack(anchor=tk.W, pady=(12, 8))
        page_body = tk.Label(
            card, bg=self.colors['bg_light'], fg=self.colors['text_secondary'],
            font=(self.ui_font_family, 11), anchor=tk.W, justify=tk.LEFT,
            wraplength=max(360, dialog_width - 150),
        )
        page_body.pack(anchor=tk.W, fill=tk.X)

        footer = tk.Frame(shell, bg=self.colors['bg_dark'])
        footer.pack(fill=tk.X, pady=(18, 0))
        back_button = tk.Button(
            footer, text=copy['back'], command=lambda: change_step(-1),
            bg=self.colors['bg_light'], fg=self.colors['text_primary'],
            activebackground=self.colors['bg_medium'], activeforeground=self.colors['text_primary'],
            relief='flat', bd=0, highlightthickness=0, padx=16, pady=9,
            font=(self.ui_font_family, 10, 'bold'), cursor='hand2',
        )
        back_button.pack(side=tk.LEFT)
        skip_button = tk.Button(
            footer, text=copy['skip'], command=lambda: finish_tutorial(),
            bg=self.colors['bg_dark'], fg=self.colors['text_muted'],
            activebackground=self.colors['bg_dark'], activeforeground=self.colors['text_primary'],
            relief='flat', bd=0, highlightthickness=0, padx=16, pady=9,
            font=(self.ui_font_family, 10), cursor='hand2',
        )
        skip_button.pack(side=tk.RIGHT, padx=(8, 0))
        next_button = tk.Button(
            footer, command=lambda: change_step(1),
            bg=self.colors['accent'], fg=self.colors['bg_dark'],
            activebackground=self.colors['accent_hover'], activeforeground=self.colors['bg_dark'],
            relief='flat', bd=0, highlightthickness=0, padx=18, pady=9,
            font=(self.ui_font_family, 10, 'bold'), cursor='hand2',
        )
        next_button.pack(side=tk.RIGHT)

        def finish_tutorial(open_guide=False):
            self.tutorial_completed = True
            self.save_config()
            try:
                if dialog.grab_current() == dialog:
                    dialog.grab_release()
                dialog.destroy()
            except tk.TclError:
                pass
            if open_guide and self.root.winfo_exists():
                self.root.after_idle(self.show_user_guide_dialog)

        def change_step(delta):
            new_step = current_step[0] + delta
            if new_step < 0:
                return
            if new_step >= len(pages):
                finish_tutorial()
                return
            current_step[0] = new_step
            render_step()

        def render_step():
            index = current_step[0]
            page_title.configure(text=pages[index][0])
            page_body.configure(text=pages[index][1])
            icon.configure(text=f'{index + 1:02d}')
            step_label.configure(
                text=f"{index + 1} / {len(pages)}"
            )
            back_button.configure(state=tk.NORMAL if index else tk.DISABLED)
            skip_button.pack_forget()
            next_button.pack_forget()
            if index == len(pages) - 1:
                next_button.configure(
                    text=copy['guide'],
                    command=lambda: finish_tutorial(open_guide=True),
                )
                next_button.pack(side=tk.RIGHT)
            else:
                skip_button.pack(side=tk.RIGHT, padx=(8, 0))
                next_button.configure(text=copy['next'], command=lambda: change_step(1))
                next_button.pack(side=tk.RIGHT)

        dialog.protocol('WM_DELETE_WINDOW', finish_tutorial)
        dialog.bind('<Escape>', lambda event: finish_tutorial())
        dialog.bind('<Left>', lambda event: change_step(-1))
        dialog.bind('<Right>', lambda event: change_step(1))
        dialog.bind(
            '<Configure>',
            lambda event: page_body.configure(
                wraplength=max(360, event.width - 150)
            ) if event.widget is dialog else None,
            add='+',
        )
        render_step()
        dialog.wait_visibility()
        dialog.grab_set()
        dialog.focus_force()
    
    def _get_linux_autostart_file(self):
        config_home = os.environ.get('XDG_CONFIG_HOME', '')
        if not config_home or not os.path.isabs(config_home):
            config_home = os.path.expanduser('~/.config')
        return os.path.join(config_home, 'autostart', 'avilon.desktop')

    def set_startup_registry(self, enable):
        """Configurar el inicio automático en Windows o en el autostart XDG."""
        if sys.platform.startswith('linux'):
            desktop_file = self._get_linux_autostart_file()
            autostart_dir = os.path.dirname(desktop_file)
            try:
                if enable:
                    os.makedirs(autostart_dir, exist_ok=True)
                    if getattr(sys, 'frozen', False):
                        command_parts = [os.path.abspath(sys.executable)]
                    else:
                        launcher = shutil.which('avilon')
                        if launcher:
                            command_parts = [os.path.abspath(launcher)]
                        else:
                            command_parts = [
                                os.path.abspath(sys.executable),
                                os.path.abspath(__file__),
                            ]
                    command = ' '.join(desktop_entry_quote(part) for part in command_parts)
                    desktop_file_contents = (
                            '[Desktop Entry]\n'
                            'Type=Application\n'
                            'Name=AVILON\n'
                            'Comment=Game library, maps, and guides\n'
                            f'Exec={command}\n'
                            f'TryExec={desktop_entry_quote(command_parts[0])}\n'
                            'Terminal=false\n'
                            'StartupNotify=false\n'
                            'Hidden=false\n'
                            'X-GNOME-Autostart-enabled=true\n'
                        )
                    temporary_file = desktop_file + '.tmp'
                    try:
                        with open(temporary_file, 'w', encoding='utf-8') as desktop:
                            desktop.write(desktop_file_contents)
                        os.replace(temporary_file, desktop_file)
                    finally:
                        if os.path.exists(temporary_file):
                            os.remove(temporary_file)
                else:
                    try:
                        os.remove(desktop_file)
                    except FileNotFoundError:
                        pass
                self.startup_enabled = enable
                return True
            except OSError as e:
                print(f"Error al configurar el inicio automático de Linux: {e}")
                return False

        if winreg is None:
            print("El inicio automático no está disponible en este sistema.")
            return False

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        app_name = "Avilon"
        key = None
        
        try:
            # Obtener la ruta del ejecutable actual
            if getattr(sys, 'frozen', False):
                app_path = subprocess.list2cmdline([os.path.abspath(sys.executable)])
            else:
                app_path = subprocess.list2cmdline([
                    os.path.abspath(sys.executable), os.path.abspath(__file__)
                ])
            
            print(f"Configurando inicio automático: {enable}")
            print(f"Ruta del ejecutable: {app_path}")
            
            # Abrir la clave del registro
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_ALL_ACCESS)
            
            if enable:
                # Agregar entrada al registro
                winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, app_path)
                self.startup_enabled = True
                return True
            else:
                try:
                    # Eliminar entrada del registro
                    winreg.DeleteValue(key, app_name)
                    self.startup_enabled = False
                    return True
                except FileNotFoundError:
                    # La entrada no existe, no es un error
                    self.startup_enabled = False
                    return True
                    
        except Exception as e:
            print(f"Error al configurar inicio automático: {e}")
            return False
        finally:
            try:
                winreg.CloseKey(key)
            except:
                pass
    
    def check_startup_status(self):
        """Verificar el inicio automático en Windows o en el autostart XDG."""
        if sys.platform.startswith('linux'):
            desktop_file = self._get_linux_autostart_file()
            self.startup_enabled = False
            try:
                with open(desktop_file, 'r', encoding='utf-8') as desktop:
                    entry = {}
                    for line in desktop:
                        key, separator, value = line.rstrip('\n').partition('=')
                        if separator:
                            entry[key] = value

                command = shlex.split(entry.get('Exec', ''))
                try_exec = shlex.split(entry.get('TryExec', ''))
                if (
                    entry.get('Type') == 'Application'
                    and entry.get('Hidden', 'false').lower() != 'true'
                    and entry.get('X-GNOME-Autostart-enabled', 'true').lower() != 'false'
                    and command
                ):
                    executable = command[0].replace('%%', '%')
                    startup_target = command[1].replace('%%', '%') if len(command) > 1 else None
                    self.startup_enabled = (
                        os.path.isfile(executable) and os.access(executable, os.X_OK)
                        and (
                            not try_exec
                            or (
                                os.path.isfile(try_exec[0].replace('%%', '%'))
                                and os.access(try_exec[0].replace('%%', '%'), os.X_OK)
                            )
                        )
                        and (startup_target is None or os.path.isfile(startup_target))
                    )
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as e:
                print(f"Error al verificar el inicio automático de Linux: {e}")
            return self.startup_enabled

        if winreg is None:
            return False
        
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        app_name = "Avilon"
        key = None
        
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ)
            try:
                value, _ = winreg.QueryValueEx(key, app_name)
                print(f"Entrada encontrada en registro: {value}")
                # The Run value may contain both a quoted executable and script path.
                if value.startswith('"'):
                    closing_quote = value.find('"', 1)
                    exe_path = value[1:closing_quote] if closing_quote > 1 else value
                else:
                    exe_path = value.split(maxsplit=1)[0]
                if os.path.exists(exe_path):
                    print(f"Ejecutable confirmado en: {exe_path}")
                    return True
                else:
                    print(f"ADVERTENCIA: Ejecutable no encontrado en: {exe_path}")
                    # Limpiar entrada inválida del registro
                    try:
                        winreg.DeleteValue(key, app_name)
                        print("Entrada inválida eliminada del registro")
                    except:
                        pass
                    return False
            except FileNotFoundError:
                print("No hay entrada en el registro para inicio automático")
                return False
        except Exception as e:
            print(f"Error al verificar estado de inicio automático: {e}")
            return False
        finally:
            try:
                winreg.CloseKey(key)
            except:
                pass
    
    def load_themes(self):
        """Cargar todos los temas disponibles"""
        return {
            'slate': {
                'name': 'Slate',
                'bg_dark': '#0b1020',
                'bg_light': '#151d2e',
                'bg_medium': '#202b40',
                'sidebar': '#0f1728',
                'accent': '#59d8e8',
                'accent_hover': '#3fc2d4',
                'text': '#edf3fc',
                'text_primary': '#f4f7fc',
                'text_secondary': '#c3cede',
                'text_muted': '#91a1b7',
                'success': '#42d6a4',
                'danger': '#f06b78',
                'warning': '#f1a85b'
            },
            'dark': {
                'name': 'Dark',
                'bg_dark': '#1a1a1a',
                'bg_light': '#2a2a2a',
                'bg_medium': '#3a3a3a',
                'sidebar': '#1a1a1a',
                'accent': '#4a9eff',
                'accent_hover': '#3a8eef',
                'text': '#ffffff',
                'text_primary': '#ffffff',
                'text_secondary': '#cccccc',
                'text_muted': '#cccccc',
                'success': '#00aa00',
                'danger': '#ff4444',
                'warning': '#ffaa00'
            },
            'light': {
                'name': 'Light',
                'bg_dark': '#f5f5f5',
                'bg_light': '#ffffff',
                'bg_medium': '#e5e5e5',
                'sidebar': '#e8e8e8',
                'accent': '#0066cc',
                'accent_hover': '#0055bb',
                'text': '#333333',
                'text_primary': '#333333',
                'text_secondary': '#666666',
                'text_muted': '#666666',
                'success': '#008800',
                'danger': '#cc0000',
                'warning': '#cc8800'
            },
            'blue': {
                'name': 'Blue',
                'bg_dark': '#1e3a8a',
                'bg_light': '#3b82f6',
                'bg_medium': '#2563eb',
                'sidebar': '#1e3a8a',
                'accent': '#60a5fa',
                'accent_hover': '#4f95f9',
                'text': '#ffffff',
                'text_primary': '#ffffff',
                'text_secondary': '#bfdbfe',
                'text_muted': '#bfdbfe',
                'success': '#10b981',
                'danger': '#ef4444',
                'warning': '#f59e0b'
            },
            'green': {
                'name': 'Green',
                'bg_dark': '#064e3b',
                'bg_light': '#059669',
                'bg_medium': '#047857',
                'sidebar': '#064e3b',
                'accent': '#34d399',
                'accent_hover': '#22c785',
                'text': '#ffffff',
                'text_primary': '#ffffff',
                'text_secondary': '#a7f3d0',
                'text_muted': '#a7f3d0',
                'success': '#10b981',
                'danger': '#ef4444',
                'warning': '#f59e0b'
            },
            'cyberpunk': {
                'name': 'Cyberpunk',
                'bg_dark': '#0a0a0f',
                'bg_light': '#1a1a2e',
                'bg_medium': '#16213e',
                'sidebar': '#0f0f1a',
                'accent': '#ff00ff',
                'accent_hover': '#e600e6',
                'text': "#FFFFFF",
                'text_primary': "#FFFFFF",
                'text_secondary': '#cccccc',
                'text_muted': '#aaaaaa',
                'success': '#00ff88',
                'danger': '#ff4466',
                'warning': '#ffdd00',
                'animated': True,
                'pulse_color': '#ff00ff',
                'glow_effect': True
            },
            'gaming_rgb': {
                'name': 'Gaming RGB',
                'bg_dark': '#0d1117',
                'bg_light': '#21262d',
                'bg_medium': '#30363d',
                'sidebar': '#0d1117',
                'accent': '#ff6b35',
                'accent_hover': '#f92672',
                'text': '#ffffff',
                'text_primary': '#ffffff',
                'text_secondary': '#cccccc',
                'text_muted': '#999999',
                'success': '#50fa7b',
                'danger': '#ff5555',
                'warning': '#ffb86c',
                'animated': True,
                'rainbow_cycle': True,
                'rgb_colors': ['#ff0000', '#ff8800', '#ffff00', '#00ff00', '#0088ff', '#0000ff', '#8800ff']
            },
            'retro_arcade': {
                'name': 'Retro Arcade',
                'bg_dark': '#1a0033',
                'bg_light': '#330066',
                'bg_medium': '#4d0099',
                'sidebar': '#1a0033',
                'accent': '#ffff00',
                'accent_hover': '#e6e600',
                'text': '#ffffff',
                'text_primary': '#ffffff',
                'text_secondary': '#dddddd',
                'text_muted': '#bbbbbb',
                'success': '#00ff44',
                'danger': '#ff4444',
                'warning': '#ffaa00',
                'animated': True,
                'neon_glow': True,
                'arcade_colors': ['#ffff00', '#ff9900', '#ff0088']
            },
            'midnight_gaming': {
                'name': 'Midnight Gaming',
                'bg_dark': '#000000',
                'bg_light': '#1c1c1c',
                'bg_medium': '#2d2d2d',
                'sidebar': '#0a0a0a',
                'accent': '#00d4ff',
                'accent_hover': '#00bfef',
                'text': '#ffffff',
                'text_primary': '#ffffff',
                'text_secondary': '#cccccc',
                'text_muted': '#999999',
                'success': '#00cc66',
                'danger': '#ff4466',
                'warning': '#ffaa00',
                'animated': True,
                'starfield_effect': True,
                'midnight_colors': ['#00d4ff', '#0088ff', '#004499']
            },
            'esports': {
                'name': 'Esports',
                'bg_dark': '#0f1419',
                'bg_light': '#1e2328',
                'bg_medium': '#282c34',
                'sidebar': '#0f1419',
                'accent': '#c9aa71',
                'accent_hover': '#b8965a',
                'text': '#ffffff',
                'text_primary': '#ffffff',
                'text_secondary': '#cccccc',
                'text_muted': '#999999',
                'success': '#0ec879',
                'danger': '#e74c3c',
                'warning': '#f39c12',
                'animated': True,
                'competitive_glow': True,
                'esports_colors': ['#c9aa71', '#d4af37', '#ffd700']
            }
        }
    
    def start_theme_animations(self):
        """Iniciar animaciones específicas del tema"""
        if self.colors.get('animated', False):
            self.animation_running = True
            if self.colors.get('rainbow_cycle', False):
                self.animate_rgb_cycle()
            elif self.colors.get('pulse_color', False):
                self.animate_pulse_effect()
            elif self.colors.get('neon_glow', False):
                self.animate_neon_glow()
            elif self.colors.get('starfield_effect', False):
                self.animate_starfield()
            elif self.colors.get('competitive_glow', False):
                self.animate_competitive_glow()
    
    def stop_theme_animations(self):
        """Detener todas las animaciones del tema"""
        self.animation_running = False
        if self.animation_after_id:
            self.root.after_cancel(self.animation_after_id)
            self.animation_after_id = None
    
    def animate_rgb_cycle(self):
        """Animación RGB cíclica para Gaming RGB"""
        if not self.animation_running:
            return
            
        rgb_colors = self.colors.get('rgb_colors', ['#ff0000', '#00ff00', '#0000ff'])
        current_color = rgb_colors[self.rgb_index % len(rgb_colors)]
        
        # Aplicar color actual a elementos específicos
        try:
            # Actualizar color de acento dinámicamente
            if hasattr(self, 'search_bar_frame'):
                self.search_bar_frame.config(highlightcolor=current_color)
            
            # Actualizar botones de filtro si existen
            if hasattr(self, 'filter_all_button'):
                self.filter_all_button.config(fg=current_color)
            if hasattr(self, 'filter_favorites_button'):
                self.filter_favorites_button.config(fg=current_color)
                
        except:
            pass
        
        self.rgb_index += 1
        self.animation_after_id = self.root.after(500, self.animate_rgb_cycle)
    
    def animate_pulse_effect(self):
        """Efecto de pulso para Cyberpunk"""
        if not self.animation_running:
            return
            
        import math
        self.pulse_alpha = (math.sin(self.pulse_alpha + 0.2) + 1) / 2
        pulse_color = self.colors.get('pulse_color', '#ff00ff')
        
        # Aplicar efecto de pulso
        try:
            if hasattr(self, 'title_label'):
                alpha = int(self.pulse_alpha * 255)
                # Crear efecto de resplandor variando la intensidad
                glow_color = f"#{hex(min(255, int(self.pulse_alpha * 255)))[2:].zfill(2)}00{hex(min(255, int(self.pulse_alpha * 255)))[2:].zfill(2)}"
                
        except:
            pass
        
        self.animation_after_id = self.root.after(100, self.animate_pulse_effect)
    
    def animate_neon_glow(self):
        """Efecto neón para Retro Arcade"""
        if not self.animation_running:
            return
            
        import math
        self.glow_intensity = (math.sin(self.glow_intensity + 0.3) + 1) / 2
        arcade_colors = self.colors.get('arcade_colors', ['#ffff00', '#ff9900', '#ff0088'])
        current_color = arcade_colors[int(self.glow_intensity * len(arcade_colors)) % len(arcade_colors)]
        
        # Aplicar efecto neón
        try:
            if hasattr(self, 'library_label'):
                self.library_label.config(fg=current_color)
        except:
            pass
        
        self.animation_after_id = self.root.after(200, self.animate_neon_glow)
    
    def animate_starfield(self):
        """Efecto de campo de estrellas para Midnight Gaming"""
        if not self.animation_running:
            return
            
        midnight_colors = self.colors.get('midnight_colors', ['#00d4ff', '#0088ff', '#004499'])
        import random
        current_color = random.choice(midnight_colors)
        
        # Crear efecto sutil de parpadeo
        try:
            if hasattr(self, 'games_count_label'):
                if random.random() > 0.7:  # 30% chance de cambio
                    self.games_count_label.config(fg=current_color)
        except:
            pass
        
        self.animation_after_id = self.root.after(1000, self.animate_starfield)
    
    def animate_competitive_glow(self):
        """Efecto de resplandor competitivo para Esports"""
        if not self.animation_running:
            return
            
        import math
        glow_cycle = (math.sin(self.glow_intensity + 0.15) + 1) / 2
        esports_colors = self.colors.get('esports_colors', ['#c9aa71', '#d4af37', '#ffd700'])
        color_index = int(glow_cycle * len(esports_colors)) % len(esports_colors)
        current_color = esports_colors[color_index]
        
        # Aplicar resplandor dorado sutil
        try:
            if hasattr(self, 'search_entry'):
                if glow_cycle > 0.5:
                    self.search_entry.config(insertbackground=current_color)
        except:
            pass
        
        self.glow_intensity += 0.1
        self.animation_after_id = self.root.after(300, self.animate_competitive_glow)
    
    def create_menu_bar(self):
        """Crear barra de menú"""
        self.menubar = tk.Menu(self.root, tearoff=0)
        self.root.config(menu=self.menubar)
        self._apply_menu_colors()
        
        # Menú Archivo
        file_menu = tk.Menu(self.menubar, tearoff=0)
        self.menubar.add_cascade(label=self.get_text('file_menu'), menu=file_menu)
        file_menu.add_command(label=self.get_text('add_game'), command=self.show_add_game_dialog, accelerator="Ctrl+N")
        file_menu.add_command(label=self.get_text('export_games'), command=self.show_export_games_dialog)
        file_menu.add_command(label=self.get_text('import_games'), command=self.show_import_games_dialog)
        file_menu.add_command(label=self.get_text('config_menu'), command=self.show_config_dialog, accelerator="Ctrl+Shift+P")
        file_menu.add_command(label=self.get_text('exit_menu'), command=self.on_closing, accelerator="Ctrl+Q")
        
        # Menú Ver
        view_menu = tk.Menu(self.menubar, tearoff=0)
        self.menubar.add_cascade(label=self.get_text('view_menu'), menu=view_menu)
        view_menu.add_command(label=self.get_text('search_menu'), command=self.focus_search_bar, accelerator="Ctrl+F")
        view_menu.add_command(label=self.get_text('toggle_favorites_menu'), command=self.toggle_favorites_filter, accelerator="Ctrl+Shift+F")
        view_menu.add_command(label=self.get_text('refresh_list_menu'), command=self.refresh_games_display, accelerator="F5")
        
        # Menú Ayuda
        help_menu = tk.Menu(self.menubar, tearoff=0)
        self.menubar.add_cascade(label=self.get_text('help_menu'), menu=help_menu)
        help_menu.add_command(
            label=self.get_text('tutorial_menu'),
            command=lambda: self.show_first_run_tutorial(force=True),
        )
        help_menu.add_command(label=self.get_text('how_to_use_menu'), command=self.show_user_guide_dialog, accelerator="F1")
        help_menu.add_command(label=self.get_text('report_bug_menu'), command=self.open_contact_page)
        help_menu.add_command(label=self.get_text('about_menu'), command=self.show_about_dialog)

        # La cuenta se gestiona desde «Mi perfil» (barra lateral).
        self.app_menus = (self.menubar, file_menu, view_menu, help_menu)
        self._apply_menu_colors()
        if not getattr(self, '_menu_move_binding_set', False):
            self.root.bind('<Configure>', self._close_menus_on_window_move, add='+')
            self._menu_move_binding_set = True

    def _close_menus_on_window_move(self, event):
        if event.widget is not self.root:
            return
        for menu in getattr(self, 'app_menus', ())[1:]:
            try:
                menu.unpost()
            except tk.TclError:
                pass
        try:
            self.menubar.activate(-1)
        except tk.TclError:
            pass

    def _apply_menu_colors(self):
        menu_options = {
            'background': self.colors['bg_light'],
            'foreground': self.colors['text_primary'],
            'activebackground': self.colors['bg_medium'],
            'activeforeground': self.colors['accent'],
            'disabledforeground': self.colors['text_muted'],
            'borderwidth': 0,
            'activeborderwidth': 0,
            'relief': 'flat',
            'font': (self.ui_font_family, 10),
        }
        for menu in getattr(self, 'app_menus', (self.menubar,)):
            try:
                menu.configure(**menu_options)
            except tk.TclError:
                continue
    
    def show_about_dialog(self):
        """Mostrar ventana Acerca de"""
        about_window = tk.Toplevel(self.root)
        about_window.withdraw()  # Ocultar la ventana inicialmente
        about_window.title(self.get_text('about_title'))
        about_window.geometry("520x360")
        about_window.configure(bg=self.colors['bg_dark'])
        about_window.resizable(False, False)
        self.apply_window_icon(about_window)
        
        # Centrar la ventana
        about_window.transient(self.root)
        about_window.grab_set()
        
        # Frame principal
        main_frame = ttk.Frame(about_window, style='Dark.TFrame')
        main_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=20)
        
        # Título
        title_label = ttk.Label(main_frame, 
                               text="Avilon", 
                               style='Dark.TLabel',
                               font=('Arial', 18, 'bold'))
        title_label.pack(pady=(0, 15))
        
        # Descripción
        description_label = ttk.Label(main_frame,
                                     text=self.get_text('about_description'),
                                     style='Dark.TLabel',
                                     font=('Arial', 10),
                                     wraplength=350,
                                     justify='center')
        description_label.pack(pady=(0, 10))
        
        # Versión
        version_label = ttk.Label(main_frame,
                                 text=f"Versión {APP_VERSION}",
                                 style='Dark.TLabel',
                                 font=('Arial', 9, 'italic'))
        version_label.pack(pady=(0, 15))
        
        # Logo
        try:
            # Cargar y mostrar el logo
            from PIL import Image, ImageTk, ImageDraw
            if self.icon_path and os.path.exists(self.icon_path):
                logo_image = Image.open(self.icon_path)
                # Redimensionar el logo si es necesario (mantener proporciones)
                logo_image = logo_image.resize((64, 64), Image.Resampling.LANCZOS)
                logo_photo = ImageTk.PhotoImage(logo_image)
                
                logo_label = tk.Label(main_frame,
                                     image=logo_photo,
                                     bg=self.colors['bg_dark'])
                logo_label.image = logo_photo  # Mantener referencia
                logo_label.pack(pady=(5, 15))
            
        except ImportError:
            # Si PIL no está disponible, intentar con el método nativo de Tkinter
            try:
                # Tkinter no soporta .ico directamente, pero podemos intentarlo
                logo_photo = tk.PhotoImage(file="logo.ico")
                logo_label = tk.Label(main_frame,
                                     image=logo_photo,
                                     bg=self.colors['bg_dark'])
                logo_label.image = logo_photo
                logo_label.pack(pady=(5, 15))
            except:
                # Si no se puede cargar el logo, mostrar texto alternativo
                logo_text = tk.Label(main_frame,
                                    text="🎮",
                                    bg=self.colors['bg_dark'],
                                    fg=self.colors['text'],
                                    font=('Arial', 24))
                logo_text.pack(pady=(5, 15))
        except:
            # Si hay cualquier otro error al cargar el logo
            logo_text = tk.Label(main_frame,
                                text="🎮",
                                bg=self.colors['bg_dark'],
                                fg=self.colors['text'],
                                font=('Arial', 24))
            logo_text.pack(pady=(5, 15))
        
        # Centrar la ventana en el monitor principal
        about_window.update_idletasks()
        center_window_on_primary_monitor(
            about_window,
            520,
            360,
        )
        
        # Mostrar la ventana una vez que está completamente configurada
        about_window.deiconify()
    
    def open_contact_page(self):
        """Abrir la página de contacto en el navegador predeterminado"""
        try:
            webbrowser.open('https://avilon.es/contacto')
        except Exception as e:
            messagebox.showerror(self.get_text('error'), f"No se pudo abrir la página: {e}")
    
    # --- Presentación de la ventana de exportación (solo aspecto visual) ---------
    EXPORT_COVER_SIZE = (140, 128)

    @staticmethod
    def _export_luminance(color):
        value = color.lstrip('#')
        channels = []
        for i in (0, 2, 4):
            c = int(value[i:i + 2], 16) / 255
            channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    def _export_contrast(self, first, second):
        a, b = self._export_luminance(first), self._export_luminance(second)
        return (max(a, b) + 0.05) / (min(a, b) + 0.05)

    def _export_palette(self):
        """Colores de la ventana de exportación derivados del tema activo."""
        colors = self.colors
        base = colors.get('bg_dark', '#1a1a1a')
        text = colors.get('text_primary', colors.get('text', '#ffffff'))
        muted = colors.get('text_muted', text)
        accent = colors.get('accent', text)
        light = self._search_is_light(base)
        if light:
            surface = colors.get('bg_light', '#ffffff')
            surface_hover = self.blend_colors(text, surface, 0.04)
            border = self.blend_colors(text, base, 0.16)
            border_hover = self.blend_colors(text, base, 0.34)
        else:
            surface = self.blend_colors(text, base, 0.05)
            surface_hover = self.blend_colors(text, base, 0.09)
            border = self.blend_colors(text, base, 0.12)
            border_hover = self.blend_colors(text, base, 0.26)
        # Texto sobre el acento: el de mejor contraste entre claro y oscuro
        on_accent = max(('#ffffff', '#10131a'), key=lambda ink: self._export_contrast(ink, accent))
        # Texto secundario legible sobre las tarjetas
        secondary = muted
        if self._export_contrast(secondary, surface_hover) < 4.5:
            secondary = self.blend_colors(text, muted, 0.5)
        return {
            'base': base,
            'surface': surface,
            'surface_hover': surface_hover,
            'surface_selected': self.blend_colors(accent, surface, 0.10),
            'tile': self.blend_colors(text, surface, 0.06),
            'border': border,
            'border_hover': border_hover,
            'separator': self.blend_colors(text, base, 0.10),
            'text': text,
            'muted': secondary,
            'accent': accent,
            'accent_hover': self.blend_colors(text, accent, 0.14),
            # Pulsado: el acento se aleja del color del texto para no perder contraste
            'accent_pressed': self.blend_colors('#000000' if on_accent == '#ffffff' else '#ffffff', accent, 0.18),
            'on_accent': on_accent,
            'checkbox': self.blend_colors(text, surface, 0.45),
            'badge': self.blend_colors(accent, base, 0.16),
        }

    def _export_rounded_photo(self, width, height, radius, fill, outline=None, outline_width=0):
        """Rectángulo redondeado suavizado con esquinas transparentes (con caché)."""
        def draw():
            scale = self._SEARCH_SUPERSAMPLE
            big = Image.new('RGBA', (width * scale, height * scale), (0, 0, 0, 0))
            pen = ImageDraw.Draw(big)
            box = (0, 0, width * scale - 1, height * scale - 1)
            if outline and outline_width:
                pen.rounded_rectangle(box, radius=radius * scale, fill=outline)
                inset = round(outline_width * scale)
                box = (inset, inset, width * scale - 1 - inset, height * scale - 1 - inset)
                pen.rounded_rectangle(box, radius=max(0, radius * scale - inset), fill=fill)
            else:
                pen.rounded_rectangle(box, radius=radius * scale, fill=fill)
            return big.resize((width, height), Image.Resampling.LANCZOS)
        return self._search_photo(('export-rect', width, height, radius, fill, outline, outline_width), draw)

    def _export_checkbox_photos(self, palette):
        """Casilla sin marcar (contorno) y marcada (acento con ✓), suavizadas."""
        size = 18

        def unchecked():
            scale = self._SEARCH_SUPERSAMPLE
            big = Image.new('RGBA', (size * scale, size * scale), (0, 0, 0, 0))
            pen = ImageDraw.Draw(big)
            pen.rounded_rectangle((scale, scale, (size - 1) * scale, (size - 1) * scale),
                                  radius=5 * scale, outline=palette['checkbox'], width=round(1.6 * scale))
            return big.resize((size, size), Image.Resampling.LANCZOS)

        def checked():
            scale = self._SEARCH_SUPERSAMPLE
            big = Image.new('RGBA', (size * scale, size * scale), (0, 0, 0, 0))
            pen = ImageDraw.Draw(big)
            pen.rounded_rectangle((scale, scale, (size - 1) * scale, (size - 1) * scale),
                                  radius=5 * scale, fill=palette['accent'])
            points = [(5.0 * scale, 9.4 * scale), (7.8 * scale, 12.2 * scale), (13.2 * scale, 6.4 * scale)]
            pen.line(points, fill=palette['on_accent'], width=round(2.1 * scale), joint='curve')
            return big.resize((size, size), Image.Resampling.LANCZOS)

        return (self._search_photo(('export-check-off', palette['checkbox']), unchecked),
                self._search_photo(('export-check-on', palette['accent'], palette['on_accent']), checked))

    def _export_cover_photo(self, source, box_w=None):
        """Portada ajustada (sin recortar) al hueco de la tarjeta, con esquinas redondeadas."""
        box_w = box_w or self.EXPORT_COVER_SIZE[0]
        box_h = self.EXPORT_COVER_SIZE[1]
        image = source.copy()
        image.thumbnail((box_w, box_h), Image.Resampling.LANCZOS)
        scale = self._SEARCH_SUPERSAMPLE
        mask = Image.new('L', (image.width * scale, image.height * scale), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, image.width * scale - 1, image.height * scale - 1),
                                               radius=8 * scale, fill=255)
        mask = mask.resize(image.size, Image.Resampling.LANCZOS)
        alpha = Image.composite(image.getchannel('A'), Image.new('L', image.size, 0), mask)
        image.putalpha(alpha)
        return ImageTk.PhotoImage(image, master=self.root)

    def _export_button(self, parent, text, command, kind, palette, height=38, min_width=140, font_size=10,
                       text_padding=52):
        """Botón redondeado (tk.Button con imagen) con estados normal, hover y pulsado."""
        font = (self.ui_font_family, font_size, 'bold')
        width = max(min_width, tkFont.Font(root=self.root, font=font).measure(text) + text_padding)
        if kind == 'primary':
            states = {
                'normal': (palette['accent'], None),
                'hover': (palette['accent_hover'], None),
                'pressed': (palette['accent_pressed'], None),
            }
            foreground = palette['on_accent']
        else:
            states = {
                'normal': (palette['surface'], palette['border']),
                'hover': (palette['surface_hover'], palette['border_hover']),
                'pressed': (palette['base'], palette['border_hover']),
            }
            foreground = palette['text']
        images = {name: self._export_rounded_photo(width, height, min(10, height // 3), fill, outline, 1 if outline else 0)
                  for name, (fill, outline) in states.items()}
        button = tk.Button(parent,
                           text=text,
                           image=images['normal'],
                           compound='center',
                           fg=foreground,
                           activeforeground=foreground,
                           bg=palette['base'],
                           activebackground=palette['base'],
                           font=font,
                           relief='flat',
                           overrelief='flat',
                           bd=0,
                           highlightthickness=0,
                           padx=0,
                           pady=0,
                           cursor='hand2',
                           command=command)
        button.export_images = images
        pointer = {'inside': False}

        def show(state):
            try:
                button.configure(image=images[state])
            except tk.TclError:
                pass

        def on_enter(event):
            pointer['inside'] = True
            show('hover')

        def on_leave(event):
            pointer['inside'] = False
            show('normal')

        button.bind('<Enter>', on_enter, add='+')
        button.bind('<Leave>', on_leave, add='+')
        button.bind('<ButtonPress-1>', lambda event: show('pressed'), add='+')
        button.bind('<ButtonRelease-1>', lambda event: show('hover' if pointer['inside'] else 'normal'), add='+')
        return button

    def show_export_games_dialog(self):
        """Mostrar diálogo para seleccionar juegos a exportar con vista de grid"""
        if not self.games:
            messagebox.showinfo(self.get_text('info'), self.get_text('no_games'))
            return

        palette = self._export_palette()
        export_window = tk.Toplevel(self.root)
        export_window.withdraw()
        export_window.title(self.get_text('export_game_dialog_title'))
        export_window.geometry("1500x850")
        export_window.configure(bg=palette['base'])
        export_window.resizable(True, True)
        export_window.minsize(1000, 600)
        self.apply_window_icon(export_window)

        export_window.transient(self.root)
        export_window.grab_set()

        main_frame = tk.Frame(export_window, bg=palette['base'])
        main_frame.pack(fill=tk.BOTH, expand=True)

        # Cabecera: título a la izquierda y contador de seleccionados a la derecha
        header_frame = tk.Frame(main_frame, bg=palette['base'])
        header_frame.pack(fill='x', padx=32, pady=(26, 18))

        title_label = tk.Label(header_frame,
                              text=self.get_text('export_game_dialog_title'),
                              bg=palette['base'],
                              fg=palette['text'],
                              font=(self.ui_font_family, 18, 'bold'))
        title_label.pack(side='left', anchor='w')

        counter_label = tk.Label(header_frame,
                                 bg=palette['base'],
                                 fg=palette['muted'],
                                 compound='center',
                                 bd=0,
                                 font=(self.ui_font_family, 10, 'bold'))
        counter_label.pack(side='right', anchor='e')

        tk.Frame(main_frame, bg=palette['separator'], height=1).pack(fill='x')

        # Pie con los botones (se reserva antes que la cuadrícula para que siempre quepa)
        buttons_frame = tk.Frame(main_frame, bg=palette['base'])
        buttons_frame.pack(fill='x', padx=0, pady=0, side='bottom')
        tk.Frame(buttons_frame, bg=palette['separator'], height=1).pack(fill='x', side='top')

        buttons_container = tk.Frame(buttons_frame, bg=palette['base'])
        buttons_container.pack(fill='x', padx=32, pady=16)

        games_container = tk.Frame(main_frame, bg=palette['base'])
        games_container.pack(fill=tk.BOTH, expand=True, padx=22, pady=(8, 8))

        canvas = tk.Canvas(games_container, bg=palette['base'], highlightthickness=0)
        scrollable_frame = tk.Frame(canvas, bg=palette['base'])

        def on_frame_configure(e):
            canvas.configure(scrollregion=canvas.bbox('all'))
            canvas_width = canvas.winfo_width()
            if canvas_width > 1:
                canvas.itemconfig(canvas_window, width=canvas_width)

        def on_canvas_configure(e):
            canvas_width = canvas.winfo_width()
            if canvas_width > 1:
                canvas.itemconfig(canvas_window, width=canvas_width)

        scrollable_frame.bind('<Configure>', on_frame_configure)
        canvas.bind('<Configure>', on_canvas_configure)
        canvas_window = canvas.create_window((0, 0), window=scrollable_frame, anchor='nw')

        scroll_active = [True]

        def on_canvas_enter(event):
            scroll_active[0] = True
            canvas.focus_set()

        def on_canvas_leave(event):
            scroll_active[0] = False

        def on_mousewheel(event):
            if scroll_active[0]:
                scrollregion = canvas.cget('scrollregion')
                if scrollregion:
                    try:
                        _, _, _, content_height = map(float, scrollregion.split())
                        canvas_height = canvas.winfo_height()

                        # Solo permitir scroll si el contenido es más alto que el canvas
                        if content_height > canvas_height:
                            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
                    except (ValueError, AttributeError):
                        pass
                return "break"

        canvas.bind("<Enter>", on_canvas_enter)
        canvas.bind("<Leave>", on_canvas_leave)
        canvas.bind("<MouseWheel>", on_mousewheel)

        game_vars = {}

        games_grid_frame = tk.Frame(scrollable_frame, bg=palette['base'])
        games_grid_frame.pack(fill='x', padx=10, pady=10)

        scrollable_frame.bind("<Enter>", on_canvas_enter)
        scrollable_frame.bind("<Leave>", on_canvas_leave)
        scrollable_frame.bind("<MouseWheel>", on_mousewheel)
        games_grid_frame.bind("<Enter>", on_canvas_enter)
        games_grid_frame.bind("<Leave>", on_canvas_leave)
        games_grid_frame.bind("<MouseWheel>", on_mousewheel)

        cols = 8
        for col in range(cols):
            # Columnas del mismo ancho aunque las portadas tengan tamaños distintos
            games_grid_frame.grid_columnconfigure(col, weight=1, uniform='export_cards')

        for idx, game in enumerate(self.games):
            game_vars[game['name']] = tk.BooleanVar(value=False)
            row = idx // cols
            col = idx % cols
            self.create_export_game_card(games_grid_frame, game, game_vars[game['name']], row, col, scroll_active, canvas, on_mousewheel, on_canvas_enter, on_canvas_leave)

        # Configurar las filas del grid
        num_rows = (len(self.games) + cols - 1) // cols if self.games else 0
        for row in range(num_rows):
            games_grid_frame.grid_rowconfigure(row, weight=0)

        canvas.pack(side='left', fill='both', expand=True)

        def refresh_counter(*args):
            """Solo presentación: «seleccionados / total» en la cabecera."""
            try:
                if not counter_label.winfo_exists():
                    return
                selected = sum(1 for var in game_vars.values() if var.get())
                text = f"✓  {selected} / {len(game_vars)}"
                font = tkFont.Font(root=self.root, font=(self.ui_font_family, 10, 'bold'))
                width = font.measure(text) + 30
                if selected:
                    fill, outline, foreground = palette['badge'], palette['accent'], palette['text']
                else:
                    fill, outline, foreground = palette['surface'], palette['border'], palette['muted']
                badge = self._export_rounded_photo(width, 30, 15, fill, outline, 1)
                counter_label.configure(text=text, image=badge, fg=foreground)
                counter_label.image = badge
            except tk.TclError:
                pass

        for var in game_vars.values():
            var.trace_add('write', refresh_counter)
        refresh_counter()

        def export_selected():
            selected_games = [g for g in self.games if game_vars[g['name']].get()]
            if not selected_games:
                messagebox.showwarning(self.get_text('warning'), self.get_text('no_games'))
                return

            file_path = filedialog.asksaveasfilename(
                defaultextension=".zip",
                filetypes=[("ZIP files", "*.zip"), ("All files", "*.*")],
                initialfile="exported_games.zip"
            )

            if file_path:
                try:
                    self.export_games_to_file(selected_games, file_path)
                    messagebox.showinfo(self.get_text('success'), self.get_text('exported_successfully'))
                    export_window.destroy()
                except Exception as e:
                    messagebox.showerror(self.get_text('error'), f"{self.get_text('export_failed')}: {str(e)}")

        cancel_btn = self._export_button(buttons_container, self.get_text('cancel'),
                                         export_window.destroy, 'secondary', palette)
        cancel_btn.pack(side='right', padx=(10, 0))

        export_btn = self._export_button(buttons_container, self.get_text('export_button'),
                                         export_selected, 'primary', palette)
        export_btn.pack(side='right', padx=5)

        export_window.update_idletasks()
        x = (export_window.winfo_screenwidth() - 1500) // 2
        y = (export_window.winfo_screenheight() - 850) // 2
        export_window.geometry(f"1500x850+{x}+{y}")
        export_window.deiconify()

    def create_export_game_card(self, parent, game, game_var, row, col, scroll_active=None, canvas=None, on_mousewheel=None, on_canvas_enter=None, on_canvas_leave=None):
        """Crear tarjeta de juego para diálogo de exportación con layout grid"""
        palette = self._export_palette()
        card_container = tk.Frame(parent, bg=palette['base'])
        card_container.grid(row=row, column=col, padx=8, pady=8, sticky='nsew')

        if on_canvas_enter and on_canvas_leave:
            card_container.bind("<Enter>", on_canvas_enter)
            card_container.bind("<Leave>", on_canvas_leave)

        if on_mousewheel:
            card_container.bind("<MouseWheel>", on_mousewheel)

        card_frame = tk.Frame(card_container, bg=palette['surface'], highlightthickness=1, relief='flat', bd=0,
                              highlightbackground=palette['border'], highlightcolor=palette['border'])
        card_frame.pack(fill='both', expand=True)

        # Franja de acento visible cuando el juego está seleccionado (como en la biblioteca)
        accent_strip = tk.Frame(card_frame, bg=palette['surface'], height=3)
        accent_strip.pack(fill='x')

        top_frame = tk.Frame(card_frame, bg=palette['surface'], height=self.EXPORT_COVER_SIZE[1] + 16)
        top_frame.pack(fill='x', padx=0, pady=0)
        top_frame.pack_propagate(False)

        try:
            cover_source = Image.open(game['image_path']).convert('RGBA')
            photo = self._export_cover_photo(cover_source)

            image_label = tk.Label(top_frame,
                                  image=photo,
                                  bg=palette['surface'],
                                  bd=0,
                                  highlightthickness=0,
                                  cursor='hand2')
            image_label.image = photo
            image_label.pack(fill='both', expand=True, padx=10, pady=(8, 8))
        except Exception as e:
            cover_source = None
            tile = self._export_rounded_photo(self.EXPORT_COVER_SIZE[0], self.EXPORT_COVER_SIZE[1], 8, palette['tile'])
            placeholder = tk.Label(top_frame,
                                  text="🎮",
                                  image=tile,
                                  compound='center',
                                  bg=palette['surface'],
                                  fg=palette['muted'],
                                  font=(self.ui_font_family, 30),
                                  bd=0,
                                  highlightthickness=0,
                                  cursor='hand2')
            placeholder.image = tile
            placeholder.pack(fill='both', expand=True, padx=10, pady=(8, 8))
            image_label = placeholder

        cover_width = [self.EXPORT_COVER_SIZE[0]]

        def fit_cover(event):
            # Solo presentación: la portada se ajusta al ancho real de la tarjeta
            width = max(48, min(self.EXPORT_COVER_SIZE[0], event.width - 20))
            if width == cover_width[0]:
                return
            cover_width[0] = width
            try:
                if cover_source is not None:
                    photo = self._export_cover_photo(cover_source, width)
                else:
                    photo = self._export_rounded_photo(width, self.EXPORT_COVER_SIZE[1], 8, palette['tile'])
                image_label.config(image=photo)
                image_label.image = photo
            except Exception:
                pass

        top_frame.bind('<Configure>', fit_cover, add='+')

        content_frame = tk.Frame(card_frame, bg=palette['surface'])
        content_frame.pack(fill='both', expand=True, padx=12, pady=(2, 12))

        unchecked_photo, checked_photo = self._export_checkbox_photos(palette)
        checkbox = tk.Checkbutton(content_frame,
                                 variable=game_var,
                                 image=unchecked_photo,
                                 selectimage=checked_photo,
                                 indicatoron=False,
                                 bg=palette['surface'],
                                 fg=palette['text'],
                                 activebackground=palette['surface'],
                                 activeforeground=palette['text'],
                                 selectcolor=palette['surface'],
                                 relief='flat',
                                 offrelief='flat',
                                 overrelief='flat',
                                 bd=0,
                                 highlightthickness=0,
                                 padx=0,
                                 pady=0,
                                 cursor='hand2')
        checkbox.image = (unchecked_photo, checked_photo)
        checkbox.pack(side='left', anchor='n', padx=(0, 10), pady=(1, 0))

        text_frame = tk.Frame(content_frame, bg=palette['surface'], cursor='hand2')
        text_frame.pack(side='left', fill='both', expand=True)

        name_label = tk.Label(text_frame,
                             text=game['name'][:22] + "..." if len(game['name']) > 22 else game['name'],
                             bg=palette['surface'],
                             fg=palette['text'],
                             font=(self.ui_font_family, 10, 'bold'),
                             anchor='w',
                             justify='left',
                             cursor='hand2',
                             wraplength=150)
        name_label.pack(fill='x', anchor='w', pady=(0, 3))

        description = game.get('description', '')
        desc_preview = description[:45] + "..." if len(description) > 45 else description
        desc_label = tk.Label(text_frame,
                             text=desc_preview if desc_preview else "—",
                             bg=palette['surface'],
                             fg=palette['muted'],
                             font=(self.ui_font_family, 8),
                             anchor='w',
                             justify='left',
                             cursor='hand2',
                             wraplength=150)
        desc_label.pack(fill='x', anchor='w', pady=(0, 0))

        def fit_text(event):
            # Solo presentación: ajustar las líneas al ancho real de la tarjeta
            wrap = max(60, event.width - 2)
            if int(name_label.cget('wraplength')) != wrap:
                name_label.config(wraplength=wrap)
                desc_label.config(wraplength=wrap)

        text_frame.bind('<Configure>', fit_text, add='+')

        def toggle_checkbox(event=None):
            game_var.set(not game_var.get())

        hovered = [False]

        def paint_card():
            """Solo presentación: colores según hover y selección."""
            try:
                if not card_frame.winfo_exists():
                    return
                selected = bool(game_var.get())
            except tk.TclError:
                return
            if selected:
                background = palette['surface_selected']
                border = palette['accent']
            elif hovered[0]:
                background = palette['surface_hover']
                border = palette['border_hover']
            else:
                background = palette['surface']
                border = palette['border']
            card_frame.config(bg=background, highlightbackground=border, highlightcolor=border)
            accent_strip.config(bg=palette['accent'] if selected else background)
            for widget in (top_frame, content_frame, text_frame, image_label):
                widget.config(bg=background)
            name_label.config(bg=background)
            desc_label.config(bg=background)
            checkbox.config(bg=background, activebackground=background, selectcolor=background)

        def on_card_enter(event):
            hovered[0] = True
            paint_card()

        def on_card_leave(event):
            hovered[0] = False
            paint_card()

        def on_card_hover_enter(event):
            on_card_enter(event)

        def on_card_hover_leave(event):
            on_card_leave(event)

        game_var.trace_add('write', lambda *args: paint_card())

        card_frame.bind("<Enter>", on_card_hover_enter)
        card_frame.bind("<Leave>", on_card_hover_leave)
        accent_strip.bind("<Enter>", on_card_hover_enter)
        accent_strip.bind("<Leave>", on_card_hover_leave)
        top_frame.bind("<Enter>", on_card_hover_enter)
        top_frame.bind("<Leave>", on_card_hover_leave)
        image_label.bind("<Enter>", on_card_hover_enter)
        image_label.bind("<Leave>", on_card_hover_leave)
        name_label.bind("<Enter>", on_card_hover_enter)
        name_label.bind("<Leave>", on_card_hover_leave)
        content_frame.bind("<Enter>", on_card_hover_enter)
        content_frame.bind("<Leave>", on_card_hover_leave)
        text_frame.bind("<Enter>", on_card_hover_enter)
        text_frame.bind("<Leave>", on_card_hover_leave)
        checkbox.bind("<Enter>", on_card_hover_enter)
        checkbox.bind("<Leave>", on_card_hover_leave)
        desc_label.bind("<Enter>", on_card_hover_enter)
        desc_label.bind("<Leave>", on_card_hover_leave)

        if on_mousewheel:
            card_frame.bind("<MouseWheel>", on_mousewheel)
            accent_strip.bind("<MouseWheel>", on_mousewheel)
            top_frame.bind("<MouseWheel>", on_mousewheel)
            image_label.bind("<MouseWheel>", on_mousewheel)
            name_label.bind("<MouseWheel>", on_mousewheel)
            content_frame.bind("<MouseWheel>", on_mousewheel)
            text_frame.bind("<MouseWheel>", on_mousewheel)
            checkbox.bind("<MouseWheel>", on_mousewheel)
            desc_label.bind("<MouseWheel>", on_mousewheel)

        def on_text_click(event):
            toggle_checkbox()

        image_label.bind("<Button-1>", on_text_click)
        name_label.bind("<Button-1>", on_text_click)
        desc_label.bind("<Button-1>", on_text_click)
    
    def export_games_to_file(self, games, file_path):
        """Exportar juegos a archivo ZIP"""
        import zipfile
        import json
        import os
        
        with zipfile.ZipFile(file_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for game in games:
                map_content = game.get('map_content', '')
                map_type = game.get('map_type', 'image')
                
                game_data = {
                    'name': game['name'],
                    'description': game.get('description', ''),
                    'map_type': map_type,
                    'map_content': map_content,
                    'favorite': game.get('favorite', False),
                    'last_opened_at': game.get('last_opened_at')
                }
                
                zipf.writestr(f"{game['name']}/game_data.json", json.dumps(game_data, ensure_ascii=False, indent=2))
                
                if os.path.exists(game['image_path']):
                    zipf.write(game['image_path'], arcname=f"{game['name']}/image{os.path.splitext(game['image_path'])[1]}")
                
                if map_type == 'image' and map_content and os.path.exists(map_content):
                    zipf.write(map_content, arcname=f"{game['name']}/map{os.path.splitext(map_content)[1]}")
    
    def show_import_games_dialog(self):
        """Mostrar diálogo para importar juegos"""
        file_path = filedialog.askopenfilename(
            filetypes=[("ZIP files", "*.zip"), ("All files", "*.*")],
            title=self.get_text('import_game_dialog_title')
        )
        
        if file_path:
            try:
                if not self.import_games_from_file(file_path):
                    return
                messagebox.showinfo(self.get_text('success'), self.get_text('imported_successfully'))
                self.refresh_games_display()
            except Exception as e:
                messagebox.showerror(self.get_text('error'), f"{self.get_text('import_failed')}: {str(e)}")
    
    def import_games_from_file(self, file_path):
        """Importar juegos desde archivo ZIP"""
        import zipfile
        import json
        import os
        from PIL import Image
        original_games = self.games.copy()
        
        with zipfile.ZipFile(file_path, 'r') as zipf:
            for folder in set([name.split('/')[0] for name in zipf.namelist()]):
                if folder:
                    try:
                        game_data_str = zipf.read(f"{folder}/game_data.json").decode('utf-8')
                        game_data = json.loads(game_data_str)
                        
                        games_dir = os.path.join(os.path.dirname(self.config_file), 'games_images')
                        os.makedirs(games_dir, exist_ok=True)
                        
                        image_files = [f for f in zipf.namelist() if f.startswith(f"{folder}/image")]
                        
                        if image_files:
                            image_file = image_files[0]
                            image_data = zipf.read(image_file)
                            image_path = os.path.join(games_dir, f"{game_data['name']}{os.path.splitext(image_file)[1]}")
                            with open(image_path, 'wb') as img_file:
                                img_file.write(image_data)
                        else:
                            image_path = ""
                        
                        map_content = game_data.get('map_content', '')
                        map_type = game_data.get('map_type', 'image')
                        
                        if map_type == 'image':
                            map_files = [f for f in zipf.namelist() if f.startswith(f"{folder}/map")]
                            if map_files:
                                map_file = map_files[0]
                                map_data = zipf.read(map_file)
                                map_path = os.path.join(games_dir, f"{game_data['name']}_map{os.path.splitext(map_file)[1]}")
                                with open(map_path, 'wb') as map_img_file:
                                    map_img_file.write(map_data)
                                map_content = map_path
                        
                        new_game = {
                            'name': game_data['name'],
                            'description': game_data.get('description', ''),
                            'image_path': image_path,
                            'map_type': map_type,
                            'map_content': map_content,
                            'favorite': game_data.get('favorite', False),
                            'last_opened_at': game_data.get('last_opened_at'),
                            'tasks': [],
                            'date_added': datetime.now().isoformat()
                        }
                        
                        if new_game['name'] not in [g['name'] for g in self.games]:
                            self.games.append(new_game)
                    except Exception as e:
                        print(f"Error importing game from {folder}: {e}")
        
        if not self.save_games():
            self.games = original_games
            return False
        return True
    
    # --- Presentación de la guía de usuario (solo aspecto visual) --------------
    GUIDE_SIDEBAR_WIDTH = 240

    def _guide_palette(self):
        """Colores de la guía derivados del tema activo (sobre la paleta de exportación)."""
        palette = dict(self._export_palette())
        base, surface, text, accent = palette['base'], palette['surface'], palette['text'], palette['accent']
        body = self.blend_colors(text, surface, 0.86)
        if self._export_contrast(body, surface) < 7:
            body = text
        tip_fill = self.blend_colors(accent, surface, 0.07)
        palette.update({
            'body': body,
            'tip_fill': tip_fill,
            'tip_border': self.blend_colors(accent, surface, 0.45),
            'icon_tile': self.blend_colors(accent, surface, 0.16),
            'key_bg': self.blend_colors(text, surface, 0.10),
            'sidebar': self.blend_colors(text, base, 0.03) if not self._search_is_light(base) else palette['surface'],
            'nav_hover': self.blend_colors(text, base, 0.07),
            'nav_selected': self.blend_colors(accent, base, 0.16),
            'scroll_thumb': self.blend_colors(text, base, 0.28),
            'scroll_thumb_hover': self.blend_colors(text, base, 0.40),
        })
        if self._export_contrast(palette['muted'], palette['nav_selected']) < 4.5:
            palette['muted'] = self.blend_colors(text, palette['muted'], 0.5)
        if self._export_contrast(body, tip_fill) < 7:
            palette['body'] = text
        return palette

    def _guide_emoji_font(self, size):
        return ('Segoe UI Emoji', size) if sys.platform == 'win32' else (self.ui_font_family, size)

    @staticmethod
    def _guide_split_title(title):
        """Separar el emoji inicial (si lo hay) del texto de un título."""
        words = title.split(maxsplit=1)
        if len(words) == 2 and not any(char.isalnum() for char in words[0]):
            return words[0], words[1]
        return None, title

    def _guide_panel(self, parent, fill, border, background, radius=12):
        """Panel con esquinas redondeadas suavizadas y borde fino (nueve piezas).

        Devuelve (exterior, interior, repintar(fill, border)).
        """
        outer = tk.Frame(parent, bg=background, bd=0, highlightthickness=0)
        outer.grid_columnconfigure(1, weight=1)
        outer.grid_rowconfigure(1, weight=1)
        corners = {key: tk.Label(outer, bd=0, highlightthickness=0, bg=background)
                   for key in ('nw', 'ne', 'sw', 'se')}
        edges = {
            'n': tk.Frame(outer, height=radius, bd=0, highlightthickness=0),
            's': tk.Frame(outer, height=radius, bd=0, highlightthickness=0),
            'w': tk.Frame(outer, width=radius, bd=0, highlightthickness=0),
            'e': tk.Frame(outer, width=radius, bd=0, highlightthickness=0),
        }
        lines = {
            'n': tk.Frame(edges['n'], height=1, bd=0), 's': tk.Frame(edges['s'], height=1, bd=0),
            'w': tk.Frame(edges['w'], width=1, bd=0), 'e': tk.Frame(edges['e'], width=1, bd=0),
        }
        lines['n'].pack(side=tk.TOP, fill=tk.X)
        lines['s'].pack(side=tk.BOTTOM, fill=tk.X)
        lines['w'].pack(side=tk.LEFT, fill=tk.Y)
        lines['e'].pack(side=tk.RIGHT, fill=tk.Y)
        for frame in edges.values():
            frame.pack_propagate(False)
        inner = tk.Frame(outer, bd=0, highlightthickness=0)
        corners['nw'].grid(row=0, column=0)
        edges['n'].grid(row=0, column=1, sticky='ew')
        corners['ne'].grid(row=0, column=2)
        edges['w'].grid(row=1, column=0, sticky='ns')
        inner.grid(row=1, column=1, sticky='nsew')
        edges['e'].grid(row=1, column=2, sticky='ns')
        corners['sw'].grid(row=2, column=0)
        edges['s'].grid(row=2, column=1, sticky='ew')
        corners['se'].grid(row=2, column=2)

        def paint(new_fill, new_border):
            full = self._export_rounded_photo(radius * 2, radius * 2, radius, new_fill, new_border, 1)
            photos = self.__dict__.setdefault('_guide_corner_cache', {})
            for key, box in (('nw', (0, 0)), ('ne', (radius, 0)), ('sw', (0, radius)), ('se', (radius, radius))):
                cache_key = (radius, new_fill, new_border, key)
                photo = photos.get(cache_key)
                if photo is None:
                    if len(photos) > 160:
                        photos.clear()
                    image = ImageTk.getimage(full).crop((box[0], box[1], box[0] + radius, box[1] + radius))
                    photo = ImageTk.PhotoImage(image, master=self.root)
                    photos[cache_key] = photo
                corners[key].configure(image=photo)
                corners[key].image = photo
            for frame in edges.values():
                frame.configure(bg=new_fill)
            for line in lines.values():
                line.configure(bg=new_border)
            inner.configure(bg=new_fill)

        paint(fill, border)
        return outer, inner, paint

    def _guide_icon_tile(self, parent, icon, palette, background, size=40, font_size=17):
        """Icono (emoji) sobre una baldosa redondeada teñida con el acento."""
        tile = self._export_rounded_photo(size, size, size // 4, palette['icon_tile'])
        label = tk.Label(parent, text=icon, image=tile, compound='center', bg=background,
                         fg=palette['accent'], font=self._guide_emoji_font(font_size),
                         bd=0, highlightthickness=0)
        label.image = tile
        return label

    def _guide_scrollbar(self, parent, command):
        palette = self._guide_palette()
        return GuideScrollbar(parent, command, palette['base'], palette['scroll_thumb'],
                              palette['scroll_thumb_hover'])

    def _guide_page(self, parent, title, subtitle):
        """Página desplazable de un apartado con su encabezado; devuelve (canvas, barra, contenido)."""
        palette = self._guide_palette()
        parent.configure(bg=palette['base'])
        canvas = tk.Canvas(parent, bg=palette['base'], highlightthickness=0, bd=0)
        scrollbar = self._guide_scrollbar(parent, canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg=palette['base'])
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollable_frame._guide_cards = []
        parent._guide_canvas = canvas
        parent._guide_content = scrollable_frame

        intro_frame = tk.Frame(scrollable_frame, bg=palette['base'])
        intro_frame.pack(fill=tk.X, pady=(28, 18), padx=32)
        icon, text = self._guide_split_title(title)
        if icon:
            self._guide_icon_tile(intro_frame, icon, palette, palette['base'], size=46, font_size=20).pack(
                side=tk.LEFT, anchor='n', padx=(0, 16))
        text_frame = tk.Frame(intro_frame, bg=palette['base'])
        text_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)
        intro_title = tk.Label(text_frame, text=text, bg=palette['base'], fg=palette['text'],
                               font=(self.ui_font_family, 19, 'bold'), anchor='w', justify='left')
        intro_title.pack(fill=tk.X, anchor='w')
        intro_subtitle = tk.Label(text_frame, text=subtitle, bg=palette['base'], fg=palette['muted'],
                                  font=(self.ui_font_family, 11), anchor='w', justify='left')
        intro_subtitle.pack(fill=tk.X, anchor='w', pady=(3, 0))

        def fit(event):
            for label in (intro_title, intro_subtitle):
                if int(label.cget('wraplength')) != max(200, event.width):
                    label.configure(wraplength=max(200, event.width))
        text_frame.bind('<Configure>', fit, add='+')
        tk.Frame(scrollable_frame, bg=palette['separator'], height=1).pack(fill=tk.X, padx=32, pady=(0, 10))
        return canvas, scrollbar, scrollable_frame

    def show_user_guide_dialog(self):
        """Mostrar ventana de Guía de Usuario con diseño ultra moderno"""
        palette = self._guide_palette()
        guide_window = tk.Toplevel(self.root)
        guide_window.withdraw()  # Ocultar la ventana inicialmente
        guide_window.title(self.get_text('user_guide_title'))
        guide_width = max(640, min(1100, guide_window.winfo_screenwidth() - 80))
        guide_height = max(520, min(800, guide_window.winfo_screenheight() - 100))
        guide_window.geometry(f"{guide_width}x{guide_height}")
        guide_window.configure(bg=palette['base'])
        guide_window.resizable(True, True)
        self.apply_window_icon(guide_window)
        guide_window.minsize(min(800, guide_width), min(600, guide_height))

        # Centrar la ventana
        guide_window.transient(self.root)

        # Importar el módulo ttk para las pestañas
        from tkinter import ttk

        # Cabecera: icono, título y descripción breve
        header_frame = tk.Frame(guide_window, bg=palette['base'])
        header_frame.pack(fill=tk.X, padx=28, pady=(22, 18))
        self._guide_icon_tile(header_frame, "📚", palette, palette['base'], size=52, font_size=22).pack(
            side=tk.LEFT, padx=(0, 16))
        header_text = tk.Frame(header_frame, bg=palette['base'])
        header_text.pack(side=tk.LEFT, fill=tk.X, expand=True)
        header_title = tk.Label(header_text, text=self.get_text('user_guide_title'),
                                bg=palette['base'], fg=palette['text'],
                                font=(self.ui_font_family, 20, 'bold'), anchor='w', justify='left')
        header_title.pack(fill=tk.X, anchor='w')
        header_subtitle = tk.Label(header_text, text=self.get_text('guide_subtitle'),
                                   bg=palette['base'], fg=palette['muted'],
                                   font=(self.ui_font_family, 11), anchor='w', justify='left')
        header_subtitle.pack(fill=tk.X, anchor='w', pady=(2, 0))

        def fit_header(event):
            for label in (header_title, header_subtitle):
                if int(label.cget('wraplength')) != max(200, event.width):
                    label.configure(wraplength=max(200, event.width))
        header_text.bind('<Configure>', fit_header, add='+')
        tk.Frame(guide_window, bg=palette['separator'], height=1).pack(fill=tk.X)

        # Cuerpo: índice lateral y contenido
        main_container = tk.Frame(guide_window, bg=palette['base'])
        main_container.pack(fill=tk.BOTH, expand=True)

        sidebar = tk.Frame(main_container, bg=palette['sidebar'], width=self.GUIDE_SIDEBAR_WIDTH)
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        sidebar.pack_propagate(False)
        tk.Frame(main_container, bg=palette['separator'], width=1).pack(side=tk.LEFT, fill=tk.Y)

        # Crear el Notebook con estilo personalizado sin afectar el tema global
        notebook = ttk.Notebook(main_container)
        notebook.pack(fill=tk.BOTH, expand=True)

        # Guardar el tema actual para restaurarlo después
        style = ttk.Style()
        original_theme = style.theme_use()

        # Configurar estilos únicos solo para esta ventana
        try:
            # Las pestañas se sustituyen por el índice lateral: el cuaderno solo
            # muestra la página seleccionada, sin bordes.
            style.configure('GuideWindow.TNotebook',
                           background=palette['base'],
                           bordercolor=palette['base'],
                           lightcolor=palette['base'],
                           darkcolor=palette['base'],
                           borderwidth=0,
                           tabmargins=[0, 0, 0, 0])
            style.layout('GuideWindow.TNotebook', [('Notebook.client', {'sticky': 'nswe'})])
            style.layout('GuideWindow.TNotebook.Tab', [])

            notebook.configure(style='GuideWindow.TNotebook')

        except Exception as e:
            # Si hay error con los estilos, usar el notebook básico
            print(f"Warning: Could not apply custom styles: {e}")

        # Función para restaurar tema cuando se cierre la ventana
        def on_guide_window_close():
            try:
                # Restaurar el tema original
                style.theme_use(original_theme)
            except:
                pass
            guide_window.destroy()

        guide_window.protocol("WM_DELETE_WINDOW", on_guide_window_close)

        # Crear las pestañas con iconos mejorados
        games_frame = tk.Frame(notebook, bg=palette['base'])
        notebook.add(games_frame, text="🎮  " + self.get_text('guide_tab_games').upper())

        maps_frame = tk.Frame(notebook, bg=palette['base'])
        notebook.add(maps_frame, text="🗺️  " + self.get_text('guide_tab_maps').upper())

        features_frame = tk.Frame(notebook, bg=palette['base'])
        notebook.add(features_frame, text="✨  " + self.get_text('guide_tab_features').upper())

        tips_frame = tk.Frame(notebook, bg=palette['base'])
        notebook.add(tips_frame, text="💡  " + self.get_text('guide_tab_tips').upper())

        # Nueva pestaña de atajos de teclado
        shortcuts_frame = tk.Frame(notebook, bg=palette['base'])
        notebook.add(shortcuts_frame, text="⌨️  " + self.get_text('guide_tab_shortcuts').upper())

        # Crear contenido moderno para cada pestaña
        self.create_modern_guide_games_tab(games_frame)
        self.create_modern_guide_maps_tab(maps_frame)
        self.create_modern_guide_features_tab(features_frame)
        self.create_modern_guide_tips_tab(tips_frame)
        self.create_modern_guide_shortcuts_tab(shortcuts_frame)

        # Índice lateral: un apartado por pestaña y, bajo el activo, sus secciones
        sections = [
            (games_frame, "🎮", self.get_text('guide_tab_games')),
            (maps_frame, "🗺️", self.get_text('guide_tab_maps')),
            (features_frame, "✨", self.get_text('guide_tab_features')),
            (tips_frame, "💡", self.get_text('guide_tab_tips')),
            (shortcuts_frame, "⌨️", self.get_text('guide_tab_shortcuts')),
        ]
        self._build_guide_sidebar(sidebar, notebook, sections, palette)

        # Agregar animación de entrada
        self.animate_guide_window_entrance(guide_window)

        # Centrar la ventana en la pantalla (con el tamaño calculado arriba:
        # la ventana aún está oculta y su tamaño real todavía no se conoce)
        guide_window.update_idletasks()
        center_window_on_primary_monitor(
            guide_window, guide_width, guide_height
        )

        # Mostrar la ventana con efecto fade-in
        guide_window.deiconify()
        guide_window.wait_visibility()
        guide_window.grab_set()
        guide_window.attributes('-alpha', 0.0)
        self.fade_in_window(guide_window)

    def _build_guide_sidebar(self, sidebar, notebook, sections, palette):
        """Índice lateral de la guía: selecciona la página del cuaderno y lleva a cada sección."""
        font = (self.ui_font_family, 11)
        font_selected = (self.ui_font_family, 11, 'bold')
        sub_font = (self.ui_font_family, 10)
        tk.Frame(sidebar, bg=palette['sidebar'], height=14).pack(fill=tk.X)
        items = []

        def scroll_to(page, card):
            canvas = getattr(page, '_guide_canvas', None)
            content = getattr(page, '_guide_content', None)
            if canvas is None or content is None:
                return
            try:
                total = max(1, content.winfo_height())
                canvas.yview_moveto(max(0.0, (card.winfo_y() - 12) / total))
            except tk.TclError:
                pass

        def open_section(page, card=None):
            notebook.select(page)
            if card is not None:
                sidebar.after_idle(lambda: scroll_to(page, card))

        def paint():
            try:
                current = notebook.select()
            except tk.TclError:
                return
            for item in items:
                selected = str(item['page']) == current
                background = palette['nav_selected'] if selected else (
                    palette['nav_hover'] if item['hover'] else palette['sidebar'])
                item['row'].configure(bg=background)
                item['bar'].configure(bg=palette['accent'] if selected else background)
                item['icon'].configure(bg=background)
                item['text'].configure(bg=background, fg=palette['text'] if selected else palette['muted'],
                                       font=font_selected if selected else font)
                if selected:
                    item['subs'].pack(fill=tk.X, after=item['row'], pady=(2, 8))
                else:
                    item['subs'].pack_forget()

        for page, icon, name in sections:
            row = tk.Frame(sidebar, bg=palette['sidebar'], cursor='hand2')
            row.pack(fill=tk.X, padx=10, pady=1)
            bar = tk.Frame(row, bg=palette['sidebar'], width=3)
            bar.pack(side=tk.LEFT, fill=tk.Y)
            icon_label = tk.Label(row, text=icon, bg=palette['sidebar'], fg=palette['accent'],
                                  font=self._guide_emoji_font(13), width=2, cursor='hand2')
            icon_label.pack(side=tk.LEFT, padx=(10, 6), pady=8)
            text_label = tk.Label(row, text=name, bg=palette['sidebar'], fg=palette['muted'], font=font,
                                  anchor='w', justify='left', cursor='hand2',
                                  wraplength=self.GUIDE_SIDEBAR_WIDTH - 90)
            text_label.pack(side=tk.LEFT, fill=tk.X, expand=True, pady=8)
            subs = tk.Frame(sidebar, bg=palette['sidebar'])
            content = getattr(page, '_guide_content', None)
            for card_title, card in getattr(content, '_guide_cards', []):
                sub = tk.Label(subs, text=card_title, bg=palette['sidebar'], fg=palette['muted'], font=sub_font,
                               anchor='w', justify='left', cursor='hand2',
                               wraplength=self.GUIDE_SIDEBAR_WIDTH - 80)
                sub.pack(fill=tk.X, padx=(56, 14), pady=3)
                sub.bind('<Enter>', lambda event, w=sub: w.configure(fg=palette['accent']))
                sub.bind('<Leave>', lambda event, w=sub: w.configure(fg=palette['muted']))
                sub.bind('<Button-1>', lambda event, p=page, c=card: open_section(p, c))
            item = {'page': page, 'row': row, 'bar': bar, 'icon': icon_label, 'text': text_label,
                    'subs': subs, 'hover': False}
            items.append(item)

            def set_hover(value, item=item):
                item['hover'] = value
                paint()

            for widget in (row, bar, icon_label, text_label):
                widget.bind('<Enter>', lambda event, h=set_hover: h(True))
                widget.bind('<Leave>', lambda event, h=set_hover: h(False))
                widget.bind('<Button-1>', lambda event, p=page: open_section(p))

        notebook.bind('<<NotebookTabChanged>>', lambda event: paint(), add='+')
        paint()

    def animate_guide_window_entrance(self, window):
        """Animación de entrada suave para la ventana de guía"""
        def animate_scale(scale=0.95):
            if scale <= 1.0:
                # No hay una forma directa de escalar en tkinter, así que usamos el efecto de transparencia
                window.after(20, lambda: animate_scale(scale + 0.01))
        
        animate_scale()
    
    def fade_in_window(self, window, alpha=0.0):
        """Efecto fade-in para ventanas"""
        if alpha < 1.0:
            window.attributes('-alpha', alpha)
            window.after(30, lambda: self.fade_in_window(window, alpha + 0.05))
        else:
            window.attributes('-alpha', 1.0)

    def configure_guide_scrolling(self, parent, canvas, scrollbar, scrollable_frame):
        """Configurar scroll para rueda de Linux/Wayland, X11 y eventos MouseWheel."""
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        window_item = canvas.create_window((0, 0), window=scrollable_frame, anchor='nw')

        def update_scroll_region(_event=None):
            canvas.configure(scrollregion=canvas.bbox('all'))

        def resize_content(event):
            canvas.itemconfigure(window_item, width=event.width)
            update_scroll_region()

        def scroll(event):
            units = mousewheel_units(event)
            if units:
                canvas.yview_scroll(units, 'units')
            return 'break'

        scrollable_frame.bind('<Configure>', update_scroll_region, add='+')
        canvas.bind('<Configure>', resize_content, add='+')

        widgets = [canvas]
        while widgets:
            widget = widgets.pop()
            for sequence in ('<MouseWheel>', '<Button-4>', '<Button-5>'):
                widget.bind(sequence, scroll, add='+')
            widgets.extend(widget.winfo_children())

    def blend_colors(self, color1, color2, alpha):
        """Mezclar dos colores para crear gradiente"""
        # Convertir colores hex a RGB
        def hex_to_rgb(hex_color):
            hex_color = hex_color.lstrip('#')
            return tuple(int(hex_color[i:i+2], 16) for i in (0, 2, 4))
        
        def rgb_to_hex(rgb):
            return '#{:02x}{:02x}{:02x}'.format(int(rgb[0]), int(rgb[1]), int(rgb[2]))
        
        rgb1 = hex_to_rgb(color1)
        rgb2 = hex_to_rgb(color2)
        
        # Mezclar colores
        mixed_rgb = (
            rgb1[0] * alpha + rgb2[0] * (1 - alpha),
            rgb1[1] * alpha + rgb2[1] * (1 - alpha),
            rgb1[2] * alpha + rgb2[2] * (1 - alpha)
        )
        
        return rgb_to_hex(mixed_rgb)
    
    def _guide_fill_text(self, text_widget, content, palette, variant):
        """Insertar el contenido tal cual, con estilos para listas, pasos y atajos."""
        body_font = (self.ui_font_family, 11)
        text_widget.tag_configure('para', spacing1=2, spacing2=3, spacing3=6)
        text_widget.tag_configure('item', lmargin1=0, lmargin2=20, spacing1=2, spacing2=3, spacing3=6)
        text_widget.tag_configure('subitem', lmargin1=14, lmargin2=34, spacing1=0, spacing2=2, spacing3=4,
                                  foreground=palette['muted'], font=(self.ui_font_family, 10))
        text_widget.tag_configure('mark', foreground=palette['accent'], font=(self.ui_font_family, 11, 'bold'))
        text_widget.tag_configure('key', background=palette['key_bg'], foreground=palette['text'],
                                  font=(self.ui_font_family, 10, 'bold'))
        lines = content.split('\n')
        for index, line in enumerate(lines):
            newline = '\n' if index < len(lines) - 1 else ''
            numbered = re.match(r'^(\s*)(\d+\.)(\s)', line)
            bulleted = re.match(r'^(\s*)(•)(\s)', line)
            if numbered or bulleted:
                match = numbered or bulleted
                nested = bool(match.group(1))
                block = 'subitem' if nested else 'item'
                start = text_widget.index('end-1c')
                text_widget.insert('end', line + newline, block)
                mark_start = f"{start}+{len(match.group(1))}c"
                text_widget.tag_add('mark', mark_start, f"{mark_start}+{len(match.group(2))}c")
                if variant == 'shortcuts' and bulleted and not nested:
                    key = re.match(r'^•\s(.+?)\s-\s', line)
                    if key:
                        key_start = f"{start}+2c"
                        text_widget.tag_add('key', key_start, f"{key_start}+{len(key.group(1))}c")
            else:
                text_widget.insert('end', line + newline, 'para')
        text_widget.configure(font=body_font)

    def _guide_autosize_text(self, text_widget, holder):
        """Ajustar la altura del contenedor al texto envuelto (sin cortes ni huecos)."""
        def resize(event=None):
            try:
                result = text_widget.count('1.0', 'end', 'update', 'ypixels')
            except tk.TclError:
                return
            if isinstance(result, tuple):
                result = result[0] if result else 0
            height = int(result or 0) + 2
            if height > 2 and int(holder.cget('height')) != height:
                holder.configure(height=height)
        text_widget.bind('<Configure>', resize, add='+')
        holder.after_idle(resize)

    def create_modern_card(self, parent, icon, title, content, icon_bg=None, action_button=None, icon_font_size=20,
                           variant=None):
        """Crear una tarjeta moderna e interactiva para la guía"""
        palette = self._guide_palette()
        tip = variant == 'tip'
        fill = palette['tip_fill'] if tip else palette['surface']
        border = palette['tip_border'] if tip else palette['border']
        border_hover = palette['accent'] if tip else palette['border_hover']

        # Frame contenedor principal con margen
        container_frame = tk.Frame(parent, bg=palette['base'])
        container_frame.pack(fill=tk.X, padx=32, pady=8)

        # Panel redondeado con borde fino
        card_frame, panel_inner, paint_panel = self._guide_panel(container_frame, fill, border, palette['base'])
        card_frame.pack(fill=tk.X)

        if tip:
            # Bloque destacado: franja de acento a la izquierda
            tk.Frame(panel_inner, bg=palette['accent'], width=3).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 4))

        # Padding interno
        inner_frame = tk.Frame(panel_inner, bg=fill)
        inner_frame.pack(fill=tk.BOTH, expand=True, padx=(10, 12), pady=(6, 8))

        # Header con icono y título
        header_frame = tk.Frame(inner_frame, bg=fill)
        header_frame.pack(fill=tk.X, pady=(0, 10))

        icon_label = self._guide_icon_tile(header_frame, icon, palette, fill,
                                           size=40, font_size=max(13, icon_font_size - 4))
        icon_label.pack(side=tk.LEFT, padx=(0, 14))

        # Título principal (sin el emoji inicial: ya lo muestra el icono)
        _, title_text = self._guide_split_title(title)
        title_label = tk.Label(header_frame, text=title_text.rstrip(':').rstrip(),
                              bg=fill,
                              fg=palette['text'],
                              font=(self.ui_font_family, 14, 'bold'),
                              anchor='w', justify='left')
        title_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        def fit_title(event):
            wrap = max(120, event.width - 70)
            if int(title_label.cget('wraplength')) != wrap:
                title_label.configure(wraplength=wrap)
        header_frame.bind('<Configure>', fit_title, add='+')

        # Contenido: el texto original, con listas y pasos bien sangrados
        content_frame = tk.Frame(inner_frame, bg=fill, height=60)
        content_frame.pack(fill=tk.X, padx=(54, 0))
        content_frame.pack_propagate(False)
        content_text = tk.Text(content_frame,
                              wrap=tk.WORD,
                              bg=fill,
                              fg=palette['body'],
                              font=(self.ui_font_family, 11),
                              relief='flat',
                              bd=0,
                              highlightthickness=0,
                              padx=0,
                              pady=0,
                              height=1,
                              cursor='arrow',
                              selectbackground=palette['accent'],
                              selectforeground=palette['on_accent'],
                              inactiveselectbackground=palette['key_bg'])
        content_text.pack(fill=tk.BOTH, expand=True)
        self._guide_fill_text(content_text, content, palette, variant)
        content_text.config(state='disabled')  # Solo lectura
        self._guide_autosize_text(content_text, content_frame)

        # Botón de acción opcional
        if action_button:
            button_frame = tk.Frame(inner_frame, bg=fill)
            button_frame.pack(fill=tk.X, pady=(12, 0), padx=(54, 0))

            button_palette = dict(palette)
            button_palette['base'] = fill
            action_btn = self._export_button(button_frame, action_button['text'],
                                             action_button.get('command', lambda: None),
                                             'primary', button_palette)
            action_btn.pack(side=tk.LEFT)

        # Efecto hover para toda la tarjeta: solo el borde
        def on_card_enter(event):
            paint_panel(fill, border_hover)

        def on_card_leave(event):
            try:
                x, y = card_frame.winfo_pointerxy()
                widget = card_frame.winfo_containing(x, y)
            except (tk.TclError, KeyError):
                widget = None
            while widget is not None:
                if widget is card_frame:
                    return
                widget = getattr(widget, 'master', None)
            paint_panel(fill, border)

        card_frame.bind('<Enter>', on_card_enter)
        card_frame.bind('<Leave>', on_card_leave)

        parent.__dict__.setdefault('_guide_cards', []).append((title_text.rstrip(':').rstrip(), container_frame))
        return card_frame

    def create_professional_card(self, parent, icon, title, content, icon_bg=None):
        """Crear una tarjeta profesional para la guía"""
        if icon_bg is None:
            icon_bg = self.colors['accent']
            
        # Frame principal de la tarjeta
        card_frame = tk.Frame(parent, bg=self.colors['bg_medium'], relief='flat', bd=0)
        card_frame.pack(fill=tk.X, padx=20, pady=10)
        
        # Crear efecto de sombra/elevación
        shadow_frame = tk.Frame(parent, bg='#1a1a1a', height=2)
        shadow_frame.pack(fill=tk.X, padx=22, pady=(0, 2))
        
        # Frame interno con padding
        inner_frame = tk.Frame(card_frame, bg=self.colors['bg_medium'])
        inner_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=20)
        
        # Header de la tarjeta con icono
        header_frame = tk.Frame(inner_frame, bg=self.colors['bg_medium'])
        header_frame.pack(fill=tk.X, pady=(0, 15))
        
        # Icono circular
        icon_canvas = tk.Canvas(header_frame, width=50, height=50, bg=self.colors['bg_medium'], highlightthickness=0)
        icon_canvas.pack(side=tk.LEFT, padx=(0, 15))
        
        # Dibujar círculo de fondo para el icono
        icon_canvas.create_oval(5, 5, 45, 45, fill=icon_bg, outline='', width=0)
        icon_canvas.create_text(25, 25, text=icon, fill='white', font=('Segoe UI', 18, 'bold'))
        
        # Título de la tarjeta
        title_label = tk.Label(header_frame, text=title,
                              bg=self.colors['bg_medium'],
                              fg=self.colors['text'],
                              font=('Segoe UI', 14, 'bold'))
        title_label.pack(side=tk.LEFT, anchor='w')
        
        # Contenido de la tarjeta
        content_frame = tk.Frame(inner_frame, bg=self.colors['bg_medium'])
        content_frame.pack(fill=tk.BOTH, expand=True)
        
        content_text = tk.Text(content_frame,
                              wrap=tk.WORD,
                              bg=self.colors['bg_light'],
                              fg=self.colors['text'],
                              font=('Segoe UI', 10),
                              relief='flat',
                              padx=20,
                              pady=15,
                              height=6,
                              cursor='arrow')
        content_text.pack(fill=tk.BOTH, expand=True)
        content_text.insert('1.0', content)
        content_text.config(state='disabled')
        
        return card_frame
    
    def create_guide_games_tab_professional(self, parent):
        """Crear el contenido profesional de la pestaña Juegos"""
        # Frame principal con scroll
        canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg=self.colors['bg_dark'])
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Título con descripción
        intro_frame = tk.Frame(scrollable_frame, bg=self.colors['bg_dark'])
        intro_frame.pack(fill=tk.X, pady=20, padx=30)
        
        intro_text = tk.Label(intro_frame,
                             text="Aprende a gestionar tu biblioteca de juegos de forma eficiente",
                             bg=self.colors['bg_dark'],
                             fg=self.colors['text_secondary'],
                             font=('Segoe UI', 12),
                             wraplength=800)
        intro_text.pack()
        
        # Tarjeta: Agregar juegos
        self.create_professional_card(
            scrollable_frame,
            "📝",
            self.get_text('guide_games_add_title'),
            self.get_text('guide_games_add_content'),
            '#4f46e5'  # Color azul
        )
        
        # Tarjeta: Gestionar juegos
        self.create_professional_card(
            scrollable_frame,
            "⚙️",
            self.get_text('guide_games_manage_title'),
            self.get_text('guide_games_manage_content'),
            '#059669'  # Color verde
        )
        
        # Empaquetar canvas y scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configurar scroll con rueda del ratón - sistema mejorado
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            return "break"
        
        # Sistema de scroll mejorado - bind directo al canvas y sus hijos
        def bind_mousewheel_recursive(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel_recursive(child)
        
        # Aplicar scroll a todo el árbol de widgets
        bind_mousewheel_recursive(canvas)
        bind_mousewheel_recursive(scrollable_frame)
        
        # También bind directo al canvas principal
        canvas.bind("<MouseWheel>", _on_mousewheel)
    
    def create_guide_maps_tab_professional(self, parent):
        """Crear el contenido profesional de la pestaña Mapas"""
        # Frame principal con scroll
        canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg=self.colors['bg_dark'])
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Título con descripción
        intro_frame = tk.Frame(scrollable_frame, bg=self.colors['bg_dark'])
        intro_frame.pack(fill=tk.X, pady=20, padx=30)
        
        intro_text = tk.Label(intro_frame,
                             text="Configura mapas de imagen y web para tener acceso rápido a la información de tus juegos",
                             bg=self.colors['bg_dark'],
                             fg=self.colors['text_secondary'],
                             font=('Segoe UI', 12),
                             wraplength=800)
        intro_text.pack()
        
        # Tarjeta: Mapas de imagen
        self.create_professional_card(
            scrollable_frame,
            "🖼️",
            self.get_text('guide_maps_image_title'),
            self.get_text('guide_maps_image_content'),
            '#dc2626'  # Color rojo
        )
        
        # Tarjeta: Mapas web
        self.create_professional_card(
            scrollable_frame,
            "🌐",
            self.get_text('guide_maps_web_title'),
            self.get_text('guide_maps_web_content'),
            '#2563eb'  # Color azul fuerte
        )
        
        # Empaquetar canvas y scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configurar scroll con rueda del ratón - sistema mejorado
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            return "break"
        
        # Sistema de scroll mejorado - bind directo al canvas y sus hijos
        def bind_mousewheel_recursive(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel_recursive(child)
        
        # Aplicar scroll a todo el árbol de widgets
        bind_mousewheel_recursive(canvas)
        bind_mousewheel_recursive(scrollable_frame)
        
        # También bind directo al canvas principal
        canvas.bind("<MouseWheel>", _on_mousewheel)
    
    def create_guide_features_tab_professional(self, parent):
        """Crear el contenido profesional de la pestaña Características"""
        # Frame principal con scroll
        canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg=self.colors['bg_dark'])
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Título con descripción
        intro_frame = tk.Frame(scrollable_frame, bg=self.colors['bg_dark'])
        intro_frame.pack(fill=tk.X, pady=20, padx=30)
        
        intro_text = tk.Label(intro_frame,
                             text="Descubre todas las características que hacen de Avilon una herramienta potente y personalizable",
                             bg=self.colors['bg_dark'],
                             fg=self.colors['text_secondary'],
                             font=('Segoe UI', 12),
                             wraplength=800)
        intro_text.pack()
        
        # Tarjeta: Sistema de búsqueda
        self.create_professional_card(
            scrollable_frame,
            "🔍",
            self.get_text('guide_features_search_title'),
            self.get_text('guide_features_search_content'),
            '#7c3aed'  # Color púrpura
        )
        
        # Tarjeta: Temas y personalización
        self.create_professional_card(
            scrollable_frame,
            "🎨",
            self.get_text('guide_features_themes_title'),
            self.get_text('guide_features_themes_content'),
            '#ea580c'  # Color naranja
        )
        
        # Tarjeta: Inicio automático
        self.create_professional_card(
            scrollable_frame,
            "🚀",
            self.get_text('guide_features_startup_title'),
            self.get_text('guide_features_startup_content'),
            '#0891b2'  # Color cyan
        )
        
        # Empaquetar canvas y scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configurar scroll con rueda del ratón - sistema mejorado
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            return "break"
        
        # Sistema de scroll mejorado - bind directo al canvas y sus hijos
        def bind_mousewheel_recursive(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel_recursive(child)
        
        # Aplicar scroll a todo el árbol de widgets
        bind_mousewheel_recursive(canvas)
        bind_mousewheel_recursive(scrollable_frame)
        
        # También bind directo al canvas principal
        canvas.bind("<MouseWheel>", _on_mousewheel)
    
    def create_guide_tips_tab_professional(self, parent):
        """Crear el contenido profesional de la pestaña Consejos"""
        # Frame principal con scroll
        canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg=self.colors['bg_dark'])
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Título con descripción
        intro_frame = tk.Frame(scrollable_frame, bg=self.colors['bg_dark'])
        intro_frame.pack(fill=tk.X, pady=20, padx=30)
        
        intro_text = tk.Label(intro_frame,
                             text="Consejos prácticos para aprovechar al máximo Avilon y optimizar tu experiencia",
                             bg=self.colors['bg_dark'],
                             fg=self.colors['text_secondary'],
                             font=('Segoe UI', 12),
                             wraplength=800)
        intro_text.pack()
        
        # Tarjeta: Organización
        self.create_professional_card(
            scrollable_frame,
            "📚",
            self.get_text('guide_tips_organization_title'),
            self.get_text('guide_tips_organization_content'),
            '#16a34a'  # Color verde claro
        )
        
        # Tarjeta: Mejores prácticas para imágenes
        self.create_professional_card(
            scrollable_frame,
            "🖼️",
            self.get_text('guide_tips_images_title'),
            self.get_text('guide_tips_images_content'),
            '#c026d3'  # Color magenta
        )
        
        # Tarjeta: Consejos para mapas
        self.create_professional_card(
            scrollable_frame,
            "🗺️",
            self.get_text('guide_tips_maps_title'),
            self.get_text('guide_tips_maps_content'),
            '#0369a1'  # Color azul oscuro
        )
        
        # Empaquetar canvas y scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configurar scroll con rueda del ratón - sistema mejorado
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            return "break"
        
        # Sistema de scroll mejorado - bind directo al canvas y sus hijos
        def bind_mousewheel_recursive(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel_recursive(child)
        
        # Aplicar scroll a todo el árbol de widgets
        bind_mousewheel_recursive(canvas)
        bind_mousewheel_recursive(scrollable_frame)
        
        # También bind directo al canvas principal
        canvas.bind("<MouseWheel>", _on_mousewheel)
    
    def create_guide_games_tab(self, parent):
        """Crear el contenido de la pestaña Juegos"""
        # Frame principal con scroll
        canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas, style='Dark.TFrame')
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Título principal
        title_label = ttk.Label(scrollable_frame, 
                               text=self.get_text('guide_games_title'),
                               style='Dark.TLabel',
                               font=('Segoe UI', 16, 'bold'))
        title_label.pack(pady=(10, 20), padx=20, anchor='w')
        
        # Sección: Agregar juegos
        add_title = ttk.Label(scrollable_frame,
                             text=self.get_text('guide_games_add_title'),
                             style='Dark.TLabel',
                             font=('Segoe UI', 12, 'bold'))
        add_title.pack(pady=(0, 10), padx=20, anchor='w')
        
        add_content = tk.Text(scrollable_frame,
                             height=7,
                             wrap=tk.WORD,
                             bg=self.colors['bg_light'],
                             fg=self.colors['text'],
                             font=('Segoe UI', 10),
                             relief='flat',
                             padx=15,
                             pady=10)
        add_content.pack(fill=tk.X, padx=20, pady=(0, 20))
        add_content.insert('1.0', self.get_text('guide_games_add_content'))
        add_content.config(state='disabled')
        
        # Sección: Gestionar juegos
        manage_title = ttk.Label(scrollable_frame,
                                text=self.get_text('guide_games_manage_title'),
                                style='Dark.TLabel',
                                font=('Segoe UI', 12, 'bold'))
        manage_title.pack(pady=(0, 10), padx=20, anchor='w')
        
        manage_content = tk.Text(scrollable_frame,
                                height=5,
                                wrap=tk.WORD,
                                bg=self.colors['bg_light'],
                                fg=self.colors['text'],
                                font=('Segoe UI', 10),
                                relief='flat',
                                padx=15,
                                pady=10)
        manage_content.pack(fill=tk.X, padx=20, pady=(0, 20))
        manage_content.insert('1.0', self.get_text('guide_games_manage_content'))
        manage_content.config(state='disabled')
        
        # Empaquetar canvas y scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configurar scroll con rueda del ratón - sistema mejorado
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            return "break"
        
        # Sistema de scroll mejorado - bind directo al canvas y sus hijos
        def bind_mousewheel_recursive(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel_recursive(child)
        
        # Aplicar scroll a todo el árbol de widgets
        bind_mousewheel_recursive(canvas)
        bind_mousewheel_recursive(scrollable_frame)
        
        # También bind directo al canvas principal
        canvas.bind("<MouseWheel>", _on_mousewheel)
    
    def create_guide_maps_tab(self, parent):
        """Crear el contenido de la pestaña Mapas"""
        # Frame principal con scroll
        canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas, style='Dark.TFrame')
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Título principal
        title_label = ttk.Label(scrollable_frame, 
                               text=self.get_text('guide_maps_title'),
                               style='Dark.TLabel',
                               font=('Segoe UI', 16, 'bold'))
        title_label.pack(pady=(10, 20), padx=20, anchor='w')
        
        # Tipos de mapas
        types_title = ttk.Label(scrollable_frame,
                               text=self.get_text('guide_maps_types_title'),
                               style='Dark.TLabel',
                               font=('Segoe UI', 12, 'bold'))
        types_title.pack(pady=(0, 15), padx=20, anchor='w')
        
        # Mapas de imagen
        image_title = ttk.Label(scrollable_frame,
                               text=self.get_text('guide_maps_image_title'),
                               style='Dark.TLabel',
                               font=('Segoe UI', 11, 'bold'))
        image_title.pack(pady=(0, 5), padx=20, anchor='w')
        
        image_content = tk.Text(scrollable_frame,
                               height=4,
                               wrap=tk.WORD,
                               bg=self.colors['bg_light'],
                               fg=self.colors['text'],
                               font=('Segoe UI', 10),
                               relief='flat',
                               padx=15,
                               pady=10)
        image_content.pack(fill=tk.X, padx=20, pady=(0, 15))
        image_content.insert('1.0', self.get_text('guide_maps_image_content'))
        image_content.config(state='disabled')
        
        # Mapas web
        web_title = ttk.Label(scrollable_frame,
                             text=self.get_text('guide_maps_web_title'),
                             style='Dark.TLabel',
                             font=('Segoe UI', 11, 'bold'))
        web_title.pack(pady=(0, 5), padx=20, anchor='w')
        
        web_content = tk.Text(scrollable_frame,
                             height=5,
                             wrap=tk.WORD,
                             bg=self.colors['bg_light'],
                             fg=self.colors['text'],
                             font=('Segoe UI', 10),
                             relief='flat',
                             padx=15,
                             pady=10)
        web_content.pack(fill=tk.X, padx=20, pady=(0, 20))
        web_content.insert('1.0', self.get_text('guide_maps_web_content'))
        web_content.config(state='disabled')
        
        # Empaquetar canvas y scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configurar scroll con rueda del ratón - sistema mejorado
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            return "break"
        
        # Sistema de scroll mejorado - bind directo al canvas y sus hijos
        def bind_mousewheel_recursive(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel_recursive(child)
        
        # Aplicar scroll a todo el árbol de widgets
        bind_mousewheel_recursive(canvas)
        bind_mousewheel_recursive(scrollable_frame)
        
        # También bind directo al canvas principal
        canvas.bind("<MouseWheel>", _on_mousewheel)
    
    def create_guide_features_tab(self, parent):
        """Crear el contenido de la pestaña Características"""
        # Frame principal con scroll
        canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas, style='Dark.TFrame')
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Título principal
        title_label = ttk.Label(scrollable_frame, 
                               text=self.get_text('guide_features_title'),
                               style='Dark.TLabel',
                               font=('Segoe UI', 16, 'bold'))
        title_label.pack(pady=(10, 20), padx=20, anchor='w')
        
        # Sistema de búsqueda
        search_title = ttk.Label(scrollable_frame,
                                text=self.get_text('guide_features_search_title'),
                                style='Dark.TLabel',
                                font=('Segoe UI', 11, 'bold'))
        search_title.pack(pady=(0, 5), padx=20, anchor='w')
        
        search_content = tk.Text(scrollable_frame,
                                height=4,
                                wrap=tk.WORD,
                                bg=self.colors['bg_light'],
                                fg=self.colors['text'],
                                font=('Segoe UI', 10),
                                relief='flat',
                                padx=15,
                                pady=10)
        search_content.pack(fill=tk.X, padx=20, pady=(0, 15))
        search_content.insert('1.0', self.get_text('guide_features_search_content'))
        search_content.config(state='disabled')
        
        # Temas
        themes_title = ttk.Label(scrollable_frame,
                                text=self.get_text('guide_features_themes_title'),
                                style='Dark.TLabel',
                                font=('Segoe UI', 11, 'bold'))
        themes_title.pack(pady=(0, 5), padx=20, anchor='w')
        
        themes_content = tk.Text(scrollable_frame,
                                height=4,
                                wrap=tk.WORD,
                                bg=self.colors['bg_light'],
                                fg=self.colors['text'],
                                font=('Segoe UI', 10),
                                relief='flat',
                                padx=15,
                                pady=10)
        themes_content.pack(fill=tk.X, padx=20, pady=(0, 15))
        themes_content.insert('1.0', self.get_text('guide_features_themes_content'))
        themes_content.config(state='disabled')
        
        # Inicio automático
        startup_title = ttk.Label(scrollable_frame,
                                 text=self.get_text('guide_features_startup_title'),
                                 style='Dark.TLabel',
                                 font=('Segoe UI', 11, 'bold'))
        startup_title.pack(pady=(0, 5), padx=20, anchor='w')
        
        startup_content = tk.Text(scrollable_frame,
                                 height=4,
                                 wrap=tk.WORD,
                                 bg=self.colors['bg_light'],
                                 fg=self.colors['text'],
                                 font=('Segoe UI', 10),
                                 relief='flat',
                                 padx=15,
                                 pady=10)
        startup_content.pack(fill=tk.X, padx=20, pady=(0, 20))
        startup_content.insert('1.0', self.get_text('guide_features_startup_content'))
        startup_content.config(state='disabled')
        
        # Empaquetar canvas y scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configurar scroll con rueda del ratón - sistema mejorado
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            return "break"
        
        # Sistema de scroll mejorado - bind directo al canvas y sus hijos
        def bind_mousewheel_recursive(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel_recursive(child)
        
        # Aplicar scroll a todo el árbol de widgets
        bind_mousewheel_recursive(canvas)
        bind_mousewheel_recursive(scrollable_frame)
        
        # También bind directo al canvas principal
        canvas.bind("<MouseWheel>", _on_mousewheel)
    
    def create_guide_tips_tab(self, parent):
        """Crear el contenido de la pestaña Consejos"""
        # Frame principal con scroll
        canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable_frame = ttk.Frame(canvas, style='Dark.TFrame')
        
        scrollable_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        
        canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        
        # Título principal
        title_label = ttk.Label(scrollable_frame, 
                               text=self.get_text('guide_tips_title'),
                               style='Dark.TLabel',
                               font=('Segoe UI', 16, 'bold'))
        title_label.pack(pady=(10, 20), padx=20, anchor='w')
        
        # Organización
        org_title = ttk.Label(scrollable_frame,
                             text=self.get_text('guide_tips_organization_title'),
                             style='Dark.TLabel',
                             font=('Segoe UI', 11, 'bold'))
        org_title.pack(pady=(0, 5), padx=20, anchor='w')
        
        org_content = tk.Text(scrollable_frame,
                             height=4,
                             wrap=tk.WORD,
                             bg=self.colors['bg_light'],
                             fg=self.colors['text'],
                             font=('Segoe UI', 10),
                             relief='flat',
                             padx=15,
                             pady=10)
        org_content.pack(fill=tk.X, padx=20, pady=(0, 15))
        org_content.insert('1.0', self.get_text('guide_tips_organization_content'))
        org_content.config(state='disabled')
        
        # Imágenes
        images_title = ttk.Label(scrollable_frame,
                                text=self.get_text('guide_tips_images_title'),
                                style='Dark.TLabel',
                                font=('Segoe UI', 11, 'bold'))
        images_title.pack(pady=(0, 5), padx=20, anchor='w')
        
        images_content = tk.Text(scrollable_frame,
                                height=4,
                                wrap=tk.WORD,
                                bg=self.colors['bg_light'],
                                fg=self.colors['text'],
                                font=('Segoe UI', 10),
                                relief='flat',
                                padx=15,
                                pady=10)
        images_content.pack(fill=tk.X, padx=20, pady=(0, 15))
        images_content.insert('1.0', self.get_text('guide_tips_images_content'))
        images_content.config(state='disabled')
        
        # Mapas
        maps_title = ttk.Label(scrollable_frame,
                              text=self.get_text('guide_tips_maps_title'),
                              style='Dark.TLabel',
                              font=('Segoe UI', 11, 'bold'))
        maps_title.pack(pady=(0, 5), padx=20, anchor='w')
        
        maps_content = tk.Text(scrollable_frame,
                              height=4,
                              wrap=tk.WORD,
                              bg=self.colors['bg_light'],
                              fg=self.colors['text'],
                              font=('Segoe UI', 10),
                              relief='flat',
                              padx=15,
                              pady=10)
        maps_content.pack(fill=tk.X, padx=20, pady=(0, 20))
        maps_content.insert('1.0', self.get_text('guide_tips_maps_content'))
        maps_content.config(state='disabled')
        
        # Empaquetar canvas y scrollbar
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        
        # Configurar scroll con rueda del ratón - sistema mejorado
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1*(event.delta/120)), "units")
            return "break"
        
        # Sistema de scroll mejorado - bind directo al canvas y sus hijos
        def bind_mousewheel_recursive(widget):
            widget.bind("<MouseWheel>", _on_mousewheel)
            for child in widget.winfo_children():
                bind_mousewheel_recursive(child)
        
        # Aplicar scroll a todo el árbol de widgets
        bind_mousewheel_recursive(canvas)
        bind_mousewheel_recursive(scrollable_frame)
        
        # También bind directo al canvas principal
        canvas.bind("<MouseWheel>", _on_mousewheel)
    
    def create_modern_guide_games_tab(self, parent):
        """Crear el contenido moderno de la pestaña Juegos"""
        # Página desplazable con su encabezado (título y descripción)
        canvas, scrollbar, scrollable_frame = self._guide_page(
            parent, self.get_text('guide_games_title'), self.get_text('guide_subtitle'))
        
        # Tarjeta: Agregar juegos nuevos
        self.create_modern_card(
            scrollable_frame,
            "➕",
            self.get_text('guide_games_add_title'),
            self.get_text('guide_games_add_content'),
            '#10b981',  # Verde moderno
            {
                'text': self.get_text('add_game_button'),
                'command': self.show_add_game_dialog
            }
        )
        
        # Tarjeta: Organizar biblioteca
        self.create_modern_card(
            scrollable_frame,
            "📚",
            self.get_text('guide_games_manage_title'),
            self.get_text('guide_games_manage_content'),
            '#3b82f6',  # Azul moderno
        )
        
        # Tarjeta: Gestión avanzada - usando contenido existente
        self.create_modern_card(
            scrollable_frame,
            "⚙️",
            self.get_text('guide_features_title'),
            self.get_text('guide_features_main_content'),
            '#8b5cf6',  # Púrpura moderno
        )
        
        self.configure_guide_scrolling(parent, canvas, scrollbar, scrollable_frame)
    
    def create_modern_guide_maps_tab(self, parent):
        """Crear el contenido moderno de la pestaña Mapas"""
        # Página desplazable con su encabezado (título y descripción)
        canvas, scrollbar, scrollable_frame = self._guide_page(
            parent, self.get_text('guide_maps_title'), self.get_text('guide_subtitle'))
        
        # Tarjeta: Mapas de imagen
        self.create_modern_card(
            scrollable_frame,
            "🖼️",
            self.get_text('guide_maps_image_title'),
            self.get_text('guide_maps_image_content'),
            '#f59e0b',  # Ámbar
        )
        
        # Tarjeta: Mapas web
        self.create_modern_card(
            scrollable_frame,
            "🌐",
            self.get_text('guide_maps_web_title'),
            self.get_text('guide_maps_web_content'),
            '#ef4444',  # Rojo moderno
        )
        
        # Tarjeta: Consejos para mapas
        self.create_modern_card(
            scrollable_frame,
            "🔍",
            self.get_text('guide_tips_maps_title'),
            self.get_text('guide_tips_maps_content'),
            '#06b6d4',  # Cian
            variant='tip'
        )
        
        self.configure_guide_scrolling(parent, canvas, scrollbar, scrollable_frame)
    
    def create_modern_guide_features_tab(self, parent):
        """Crear el contenido moderno de la pestaña Características"""
        # Página desplazable con su encabezado (título y descripción)
        canvas, scrollbar, scrollable_frame = self._guide_page(
            parent, self.get_text('guide_features_title'), self.get_text('guide_subtitle'))
        
        # Tarjeta: Sistema de búsqueda
        self.create_modern_card(
            scrollable_frame,
            "🔍",
            self.get_text('guide_features_search_title'),
            self.get_text('guide_features_search_content'),
            '#8b5cf6',  # Púrpura
        )
        
        # Tarjeta: Temas personalizables
        self.create_modern_card(
            scrollable_frame,
            "🎨",
            self.get_text('guide_features_themes_title'),
            self.get_text('guide_features_themes_content'),
            '#10b981',  # Verde
            {
                'text': self.get_text('config_button'),
                'command': self.show_config_dialog
            }
        )
        
        # Tarjeta: Consejos para imágenes
        self.create_modern_card(
            scrollable_frame,
            "🖼️",
            self.get_text('guide_tips_images_title'),
            self.get_text('guide_tips_images_content'),
            '#f59e0b',  # Ámbar
            variant='tip'
        )
        
        self.configure_guide_scrolling(parent, canvas, scrollbar, scrollable_frame)
    
    def create_modern_guide_tips_tab(self, parent):
        """Crear el contenido moderno de la pestaña Consejos"""
        # Página desplazable con su encabezado (título y descripción)
        canvas, scrollbar, scrollable_frame = self._guide_page(
            parent, self.get_text('guide_tips_title'), self.get_text('guide_subtitle'))
        
        # Tarjeta: Organización eficiente
        self.create_modern_card(
            scrollable_frame,
            "📋",
            self.get_text('guide_tips_organization_title'),
            self.get_text('guide_tips_organization_content'),
            '#3b82f6',  # Azul
            variant='tip'
        )
        
        # Tarjeta: Mejores prácticas para imágenes
        self.create_modern_card(
            scrollable_frame,
            "🖼️",
            self.get_text('guide_tips_images_title'),
            self.get_text('guide_tips_images_content'),
            '#ef4444',  # Rojo
            variant='tip'
        )
        
        # Tarjeta: Consejos para mapas
        self.create_modern_card(
            scrollable_frame,
            "🗺️",
            self.get_text('guide_tips_maps_title'),
            self.get_text('guide_tips_maps_content'),
            '#10b981',  # Verde
            icon_font_size=16,
            variant='tip'
        )
        
        self.configure_guide_scrolling(parent, canvas, scrollbar, scrollable_frame)

    def create_modern_guide_shortcuts_tab(self, parent):
        """Crear el contenido moderno de la pestaña Atajos de Teclado"""
        # Página desplazable con su encabezado (título y descripción)
        canvas, scrollbar, scrollable_frame = self._guide_page(
            parent, self.get_text('guide_shortcuts_title'), self.get_text('guide_shortcuts_subtitle'))
        
        # Tarjeta: Atajos principales
        self.create_modern_card(
            scrollable_frame,
            "🎮",
            self.get_text('guide_shortcuts_games_title'),
            self.get_text('guide_shortcuts_games_content'),
            '#3b82f6',  # Azul
            variant='shortcuts'
        )
        
        # Tarjeta: Atajos de navegación
        self.create_modern_card(
            scrollable_frame,
            "🧭",
            self.get_text('guide_shortcuts_navigation_title'),
            self.get_text('guide_shortcuts_navigation_content'),
            '#8b5cf6',  # Púrpura
            variant='shortcuts'
        )
        
        # Tarjeta: Consejos de uso
        self.create_modern_card(
            scrollable_frame,
            "💡",
            self.get_text('guide_shortcuts_tips_title'),
            self.get_text('guide_shortcuts_tips_content'),
            '#10b981',  # Verde
            variant='tip'
        )
        
        # Tarjeta: Productividad
        self.create_modern_card(
            scrollable_frame,
            "⚡",
            self.get_text('guide_shortcuts_workflow_title'),
            self.get_text('guide_shortcuts_workflow_content'),
            '#f59e0b',  # Amarillo/Naranja
            action_button={
                'text': self.get_text('guide_shortcuts_open_settings'),
                'command': self.show_config_dialog
            }
        )
        
        self.configure_guide_scrolling(parent, canvas, scrollbar, scrollable_frame)

    # --- Presentación de la ventana de Configuración (solo aspecto visual) -----
    def _config_palette(self):
        """Colores de Configuración derivados del tema activo (sobre la paleta de la guía)."""
        palette = dict(self._guide_palette())
        text = palette['text']
        field = palette['base']
        palette.update({
            'field': field,
            'field_hover': self.blend_colors(text, field, 0.05),
            'field_border': palette['border'],
            'field_border_hover': palette['border_hover'],
        })
        # Botones secundarios dentro de las tarjetas: relleno propio para distinguirse
        palette['card_button'] = dict(palette, base=palette['surface'],
                                      surface=self.blend_colors(text, palette['surface'], 0.07),
                                      surface_hover=self.blend_colors(text, palette['surface'], 0.13))
        return palette

    def _config_wrap(self, frame, *labels, margin=0):
        """Ajustar el ancho de línea de las etiquetas al de su contenedor."""
        def fit(event):
            wrap = max(120, event.width - margin)
            for label in labels:
                if int(label.cget('wraplength')) != wrap:
                    label.configure(wraplength=wrap)
        frame.bind('<Configure>', fit, add='+')

    def _config_field(self, parent, palette, background):
        """Campo redondeado (borde fino) con estados normal, hover y foco."""
        outer, inner, paint = self._guide_panel(parent, palette['field'], palette['field_border'], background,
                                                radius=8)
        state = {'hover': False, 'focus': False}

        def refresh():
            if state['focus']:
                border = palette['accent']
            elif state['hover']:
                border = palette['field_border_hover']
            else:
                border = palette['field_border']
            try:
                paint(palette['field'], border)
            except tk.TclError:
                pass

        def watch(widget):
            def on_enter(event):
                state['hover'] = True
                refresh()

            def on_leave(event):
                state['hover'] = False
                refresh()

            def on_focus_in(event):
                state['focus'] = True
                refresh()

            def on_focus_out(event):
                state['focus'] = False
                refresh()

            widget.bind('<Enter>', on_enter, add='+')
            widget.bind('<Leave>', on_leave, add='+')
            widget.bind('<FocusIn>', on_focus_in, add='+')
            widget.bind('<FocusOut>', on_focus_out, add='+')

        return outer, inner, watch

    def _config_style_combobox(self, combo, palette):
        """Lista desplegable del combo con los colores del tema (solo este combo)."""
        combo.configure(font=(self.ui_font_family, 10))
        try:
            popdown = combo.tk.eval(f'ttk::combobox::PopdownWindow {combo}')
            listbox = f'{popdown}.f.l'
            combo.tk.call(listbox, 'configure',
                          '-background', palette['surface'],
                          '-foreground', palette['text'],
                          '-selectbackground', palette['accent'],
                          '-selectforeground', palette['on_accent'],
                          '-font', (self.ui_font_family, 10),
                          '-borderwidth', 0,
                          '-highlightthickness', 0,
                          '-activestyle', 'none')
            combo.tk.call(f'{popdown}.f', 'configure', '-background', palette['border'])
        except tk.TclError:
            pass

    def _config_theme_choices(self):
        """Los 10 temas de AVILON con su nombre en el idioma actual."""
        return [(code, self.get_text(f'theme_{code}')) for code in (
            'slate', 'dark', 'light', 'blue', 'green',
            'cyberpunk', 'gaming_rgb', 'retro_arcade', 'midnight_gaming', 'esports')]

    def show_config_dialog(self):
        """Mostrar ventana de configuración con diseño profesional"""
        palette = self._config_palette()
        card_fill = palette['surface']
        config_window = tk.Toplevel(self.root)
        config_window.withdraw()  # Ocultar la ventana inicialmente
        config_window.title(self.get_text('config_title'))
        center_window_on_primary_monitor(config_window, 780, 820)
        config_window.configure(bg=palette['base'])
        config_window.resizable(True, True)  # Permitir redimensionar para mayor flexibilidad
        self.apply_window_icon(config_window)

        # Centrar la ventana
        config_window.transient(self.root)

        main_frame = tk.Frame(config_window, bg=palette['base'])
        main_frame.pack(fill=tk.BOTH, expand=True, padx=28, pady=(22, 18))

        # Cabecera: icono y título alineados a la izquierda
        header_frame = tk.Frame(main_frame, bg=palette['base'])
        header_frame.pack(fill=tk.X, pady=(0, 16))
        self._guide_icon_tile(header_frame, "⚙️", palette, palette['base'], size=46, font_size=20).pack(
            side=tk.LEFT, padx=(0, 14))

        title_label = tk.Label(header_frame,
                              text=self.get_text('config_title'),
                              bg=palette['base'],
                              fg=palette['text'],
                              font=(self.ui_font_family, 20, 'bold'),
                              anchor='w')
        title_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        separator1 = tk.Frame(main_frame, bg=palette['separator'], height=1)
        separator1.pack(fill=tk.X, pady=(0, 16))

        settings_style = ttk.Style(config_window)
        settings_style.configure(
            'Settings.TCombobox',
            fieldbackground=palette['field'],
            background=palette['field'],
            foreground=palette['text'],
            arrowcolor=palette['accent'],
            bordercolor=palette['field'],
            lightcolor=palette['field'],
            darkcolor=palette['field'],
            arrowsize=14,
            padding=(8, 6),
            font=(self.ui_font_family, 10),
        )
        settings_style.map(
            'Settings.TCombobox',
            fieldbackground=[('readonly', palette['field'])],
            background=[('pressed', palette['field']), ('active', palette['field']), ('readonly', palette['field'])],
            foreground=[('readonly', palette['text'])],
            selectbackground=[('readonly', palette['field'])],
            selectforeground=[('readonly', palette['text'])],
            bordercolor=[('focus', palette['field']), ('active', palette['field'])],
            lightcolor=[('focus', palette['field']), ('active', palette['field'])],
            darkcolor=[('focus', palette['field']), ('active', palette['field'])],
            arrowcolor=[('pressed', palette['text']), ('active', palette['text'])],
        )

        settings_area = tk.Frame(main_frame, bg=palette['base'])
        settings_area.pack(fill=tk.BOTH, expand=True)
        settings_canvas = tk.Canvas(
            settings_area,
            bg=palette['base'],
            highlightthickness=0,
            bd=0,
        )
        settings_scrollbar = GuideScrollbar(
            settings_area, settings_canvas.yview, palette['base'],
            palette['scroll_thumb'], palette['scroll_thumb_hover']
        )
        settings_content = tk.Frame(settings_canvas, bg=palette['base'])
        settings_content.bind(
            '<Configure>',
            lambda _event: settings_canvas.configure(
                scrollregion=settings_canvas.bbox('all')
            ),
        )
        settings_canvas_window = settings_canvas.create_window(
            (0, 0), window=settings_content, anchor='nw'
        )
        settings_canvas.configure(yscrollcommand=settings_scrollbar.set)
        settings_canvas.bind(
            '<Configure>',
            lambda event: settings_canvas.itemconfigure(
                settings_canvas_window, width=event.width
            ),
        )
        settings_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        settings_scrollbar.pack(side=tk.RIGHT, fill=tk.Y, padx=(6, 0))

        # === SECCIÓN DE IDIOMA ===
        language_card = self.create_config_card(settings_content)

        # Combobox para seleccionar idioma
        languages = [
            ('es', self.get_text('spanish')),
            ('en', self.get_text('english')),
            ('fr', self.get_text('french')),
            ('de', self.get_text('german')),
            ('it', self.get_text('italian')),
            ('pt', self.get_text('portuguese')),
            ('nl', self.get_text('dutch')),
            ('ru', self.get_text('russian')),
            ('ja', self.get_text('japanese')),
            ('zh', self.get_text('chinese'))
        ]

        # Variable para almacenar solo el código del idioma
        self.temp_language = tk.StringVar(value=self.current_language)

        language_field, language_field_inner, watch_language = self._config_field(language_card, palette, card_fill)
        language_combo = ttk.Combobox(language_field_inner,
                                     state='readonly',
                                     width=25,
                                     style='Settings.TCombobox')
        self._config_style_combobox(language_combo, palette)
        watch_language(language_combo)

        # Configurar valores y selección actual
        lang_display_values = {lang[0]: lang[1] for lang in languages}
        language_combo['values'] = list(lang_display_values.values())
        language_combo.set(lang_display_values.get(self.current_language, self.get_text('spanish')))

        # Manejar cambio de selección de idioma
        def on_language_change(event):
            selected_display = language_combo.get()
            for code, display in lang_display_values.items():
                if display == selected_display:
                    self.temp_language.set(code)
                    break

        language_combo.bind('<<ComboboxSelected>>', on_language_change)
        language_icon = self._guide_icon_tile(language_card, '🌐', palette, card_fill, size=42, font_size=17)
        language_icon.pack(side=tk.LEFT, anchor='n', padx=(0, 14), pady=2)
        language_info = tk.Frame(language_card, bg=card_fill)
        language_info.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 14))
        language_title = tk.Label(
            language_info,
            text=self.get_text('language_label'),
            bg=card_fill,
            fg=palette['text'],
            font=(self.ui_font_family, 12, 'bold'),
            anchor='w', justify='left',
        )
        language_title.pack(fill=tk.X, anchor='w')
        language_desc = tk.Label(
            language_info,
            text=self.get_text('config_section_language_desc'),
            bg=card_fill,
            fg=palette['muted'],
            font=(self.ui_font_family, 10),
            anchor='w', justify='left',
        )
        language_desc.pack(fill=tk.X, anchor='w', pady=(3, 0))
        self._config_wrap(language_info, language_title, language_desc)
        language_combo.pack(fill=tk.X, padx=2, pady=1)
        language_field.pack(side=tk.RIGHT, anchor='center')
        language_field.pack_configure(before=language_icon)

        # === SECCIÓN DE TEMA ===
        theme_card = self.create_config_card(settings_content)

        # Combobox para seleccionar tema
        themes = self._config_theme_choices()

        # Variable para almacenar solo el código del tema
        self.temp_theme = tk.StringVar(value=self.current_theme)

        theme_field, theme_field_inner, watch_theme = self._config_field(theme_card, palette, card_fill)
        theme_combo = ttk.Combobox(theme_field_inner,
                                  state='readonly',
                                  width=25,
                                  style='Settings.TCombobox')
        self._config_style_combobox(theme_combo, palette)
        watch_theme(theme_combo)

        # Configurar valores y selección actual
        theme_display_values = {theme[0]: theme[1] for theme in themes}
        theme_combo['values'] = list(theme_display_values.values())
        theme_combo.set(theme_display_values.get(self.current_theme, self.get_text('theme_slate')))

        # Manejar cambio de selección de tema
        def on_theme_change(event):
            selected_display = theme_combo.get()
            for code, display in theme_display_values.items():
                if display == selected_display:
                    self.temp_theme.set(code)
                    break

        theme_combo.bind('<<ComboboxSelected>>', on_theme_change)
        theme_icon = self._guide_icon_tile(theme_card, '🎨', palette, card_fill, size=42, font_size=17)
        theme_icon.pack(side=tk.LEFT, anchor='n', padx=(0, 14), pady=2)
        theme_info = tk.Frame(theme_card, bg=card_fill)
        theme_info.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 14))
        theme_title = tk.Label(
            theme_info,
            text=self.get_text('theme_label'),
            bg=card_fill,
            fg=palette['text'],
            font=(self.ui_font_family, 12, 'bold'),
            anchor='w', justify='left',
        )
        theme_title.pack(fill=tk.X, anchor='w')
        theme_desc = tk.Label(
            theme_info,
            text=self.get_text('config_section_theme_desc'),
            bg=card_fill,
            fg=palette['muted'],
            font=(self.ui_font_family, 10),
            anchor='w', justify='left',
        )
        theme_desc.pack(fill=tk.X, anchor='w', pady=(3, 0))
        self._config_wrap(theme_info, theme_title, theme_desc)
        theme_combo.pack(fill=tk.X, padx=2, pady=1)
        theme_field.pack(side=tk.RIGHT, anchor='center')
        theme_field.pack_configure(before=theme_icon)

        # === SECCIÓN DE INICIO AUTOMÁTICO ===
        self.create_config_section(settings_content, "🚀", self.get_text('startup_label'),
                                  self.get_text('config_section_startup_desc'))

        startup_card = self.create_config_card(settings_content)

        # Variable para el checkbox del inicio automático
        actual_startup_status = self.check_startup_status()
        self.temp_startup = tk.BooleanVar(value=actual_startup_status)

        # Frame contenedor para el checkbox con hover mejorado
        startup_option_frame = tk.Frame(startup_card, bg=card_fill)
        startup_option_frame.pack(fill=tk.X)

        # CHECKBOX con diseño integrado (casilla dibujada, marcada con el acento)
        def spaced(photo):
            # Margen transparente a la derecha de la casilla, para separarla del texto
            image = ImageTk.getimage(photo)
            wider = Image.new('RGBA', (image.width + 10, image.height), (0, 0, 0, 0))
            wider.paste(image, (0, 0))
            return ImageTk.PhotoImage(wider, master=self.root)

        unchecked_photo, checked_photo = (spaced(photo) for photo in self._export_checkbox_photos(palette))
        startup_checkbox = tk.Checkbutton(startup_option_frame,
                                         text=self.get_text('startup_auto_start_label'),
                                         variable=self.temp_startup,
                                         image=unchecked_photo,
                                         selectimage=checked_photo,
                                         compound='left',
                                         indicatoron=False,
                                         bg=card_fill,
                                         fg=palette['text'],
                                         selectcolor=card_fill,
                                         activebackground=card_fill,
                                         activeforeground=palette['accent'],
                                         font=(self.ui_font_family, 11),
                                         relief='flat',
                                         offrelief='flat',
                                         overrelief='flat',
                                         borderwidth=0,
                                         highlightthickness=0,
                                         highlightbackground=card_fill,
                                         highlightcolor=card_fill,
                                         padx=2,
                                         pady=4,
                                         cursor='hand2',
                                         anchor='w',
                                         justify='left')
        startup_checkbox.image = (unchecked_photo, checked_photo)
        startup_checkbox.pack(fill=tk.X)
        self._config_wrap(startup_option_frame, startup_checkbox, margin=40)

        # === SECCIÓN DE ATAJOS DE TECLADO ===
        self.create_config_section(settings_content, "⌨️", self.get_text('keybinds_label') if 'keybinds_label' in self.translations.get(self.current_language, {}) else 'Atajos de teclado',
                                  self.get_text('keybinds_desc') if 'keybinds_desc' in self.translations.get(self.current_language, {}) else 'Personaliza los atajos de teclado')

        keybinds_card = self.create_config_card(settings_content)

        keybinds_descriptions = {
            'add_game': self.get_text('add_game_label'),
            'config': self.get_text('config_menu'),
            'help': self.get_text('help_label'),
            'search': self.get_text('search_label'),
            'clear_search': self.get_text('clear_search_label'),
            'refresh': self.get_text('refresh_label'),
            'favorites': self.get_text('favorites_label'),
            'exit': self.get_text('exit_menu')
        }

        self.temp_keybinds = {}

        keybind_widgets = tk.Frame(keybinds_card, bg=card_fill)
        keybind_widgets.pack(fill=tk.BOTH, expand=True)

        header_frame = tk.Frame(keybind_widgets, bg=card_fill)
        header_frame.pack(fill=tk.X, pady=(0, 8))
        header_frame.grid_columnconfigure(0, weight=1)
        header_frame.grid_columnconfigure(1, weight=0)

        header_label = tk.Label(header_frame, text=self.get_text('keybinds_label'), bg=card_fill, fg=palette['muted'], font=(self.ui_font_family, 9, 'bold'))
        header_label.grid(row=0, column=0, sticky='w', padx=(2, 5))

        header_command = tk.Label(header_frame, text=self.get_text('command'), bg=card_fill, fg=palette['muted'], font=(self.ui_font_family, 9, 'bold'))
        header_command.grid(row=0, column=1, sticky='e', padx=8)

        reset_keybinds_btn = self._export_button(header_frame, '↻',
                                                 lambda: self.reset_keybinds_to_default(self.temp_keybinds),
                                                 'secondary', palette['card_button'],
                                                 height=32, min_width=36, font_size=12, text_padding=20)
        reset_keybinds_btn.grid(row=0, column=2, padx=(5, 0))

        for index, (key_id, desc) in enumerate(keybinds_descriptions.items()):
            tk.Frame(keybind_widgets, bg=palette['separator'], height=1).pack(fill=tk.X)
            keybind_row = tk.Frame(
                keybind_widgets,
                bg=card_fill,
                highlightthickness=0,
            )
            keybind_row.pack(fill=tk.X)
            keybind_row.grid_columnconfigure(0, weight=1)

            label = tk.Label(keybind_row, text=desc, bg=card_fill, fg=palette['text'], font=(self.ui_font_family, 10), anchor='w', justify='left')
            label.grid(row=0, column=0, sticky='ew', padx=(2, 10), pady=9)

            self.temp_keybinds[key_id] = tk.StringVar(value=self.keybinds.get(key_id, self.default_keybinds.get(key_id, '')))

            key_field, key_field_inner, watch_key = self._config_field(keybind_row, palette, card_fill)
            entry = tk.Entry(key_field_inner, textvariable=self.temp_keybinds[key_id], bg=palette['field'], fg=palette['text'], font=(self.ui_font_family, 10, 'bold'), state='readonly', relief='flat', borderwidth=0, highlightthickness=0, width=18, justify='center', readonlybackground=palette['field'], selectbackground=palette['accent'], selectforeground=palette['on_accent'])
            entry.pack(fill=tk.X, padx=2, pady=2)
            watch_key(entry)
            key_field.grid(row=0, column=1, padx=5, pady=8)

            capture_btn = self._export_button(keybind_row, self.get_text('capture_button'),
                                              lambda k=key_id: self.capture_keybind_dialog(k, config_window),
                                              'secondary', palette['card_button'],
                                              height=32, min_width=0, font_size=9, text_padding=28)
            capture_btn.grid(row=0, column=2, padx=(5, 0), pady=8)

        button_container = tk.Frame(main_frame, bg=palette['base'])
        # El pie se reserva antes que el área desplazable para que siempre quepa
        button_container.pack(side=tk.BOTTOM, fill=tk.X, pady=(16, 0), before=settings_area)
        tk.Frame(button_container, bg=palette['separator'], height=1).pack(
            side=tk.TOP, fill=tk.X, pady=(0, 14)
        )

        # BOTÓN CANCELAR - secundario redondeado
        cancel_btn = self._export_button(button_container, self.get_text('cancel'),
                                         config_window.destroy, 'secondary', palette,
                                         min_width=120)
        cancel_btn.pack(side=tk.RIGHT, padx=(10, 0))

        # BOTÓN GUARDAR CAMBIOS - principal redondeado
        save_btn = self._export_button(button_container, self.get_text('save_changes'),
                                       lambda: self.apply_config_changes(config_window, language_combo, theme_combo,
                                                                   lang_display_values, theme_display_values,
                                                                   title_label,
                                                            save_btn, cancel_btn),
                                       'primary', palette, min_width=150)
        save_btn.pack(side=tk.RIGHT)

        # Los estados normal, hover y pulsado de los botones los gestiona _export_button

        def scroll_settings(event):
            units = mousewheel_units(event)
            if units:
                settings_canvas.yview_scroll(units, 'units')
            return 'break'

        def bind_settings_scroll(widget):
            widget.bind('<MouseWheel>', scroll_settings, add='+')
            widget.bind('<Button-4>', scroll_settings, add='+')
            widget.bind('<Button-5>', scroll_settings, add='+')
            for child in widget.winfo_children():
                bind_settings_scroll(child)

        bind_settings_scroll(settings_content)
        settings_canvas.bind('<MouseWheel>', scroll_settings, add='+')
        settings_canvas.bind('<Button-4>', scroll_settings, add='+')
        settings_canvas.bind('<Button-5>', scroll_settings, add='+')

        # Bind para Enter - hacer click en guardar
        def on_enter_press(event):
            self.apply_config_changes(config_window, language_combo, theme_combo,
                                    lang_display_values, theme_display_values,
                                    title_label,
                                    save_btn, cancel_btn)

        config_window.bind('<Return>', on_enter_press)

        # Mostrar la ventana una vez que está completamente configurada
        config_window.deiconify()
        config_window.after_idle(config_window.grab_set)

    def capture_keybind_dialog(self, key_id, parent_window):
        """Abrir diálogo para capturar combinación de teclas"""
        capture_window = tk.Toplevel(parent_window)
        capture_window.withdraw()
        capture_window.title(self.get_text('config_title'))
        capture_window.geometry("400x150")
        capture_window.configure(bg=self.colors['bg_dark'])
        capture_window.resizable(False, False)
        self.apply_window_icon(capture_window)
        
        capture_window.transient(parent_window)
        capture_window.grab_set()
        
        capture_text = self.get_text('capture_keybind') if 'capture_keybind' in self.translations.get(self.current_language, {}) else 'Presiona la combinación de teclas...'
        cancel_text = self.get_text('capture_cancel') if 'capture_cancel' in self.translations.get(self.current_language, {}) else '(Presiona ESC para cancelar)'
        
        label = tk.Label(capture_window, 
                        text=capture_text,
                        bg=self.colors['bg_dark'],
                        fg=self.colors['text_primary'],
                        font=('Segoe UI', 14, 'bold'),
                        pady=20)
        label.pack()
        
        info_label = tk.Label(capture_window,
                             text=cancel_text,
                             bg=self.colors['bg_dark'],
                             fg=self.colors['text_secondary'],
                             font=('Segoe UI', 10))
        info_label.pack()
        
        captured_keys = {'control': False, 'shift': False, 'alt': False, 'keys': []}
        
        def on_key_press(event):
            captured_keys['keys'] = []
            
            if event.state & 0x0004:
                captured_keys['control'] = True
            if event.state & 0x0001:
                captured_keys['shift'] = True
            if event.state & 0x0008:
                captured_keys['alt'] = True
            
            keysym = event.keysym.lower()
            
            if keysym == 'escape':
                capture_window.destroy()
                return
            
            if keysym not in ['control_l', 'control_r', 'shift_l', 'shift_r', 'alt_l', 'alt_r']:
                captured_keys['keys'].append(event.keysym)
            
            if keysym not in ['control_l', 'control_r', 'shift_l', 'shift_r', 'alt_l', 'alt_r']:
                keybind_str = self._format_keybind(captured_keys)
                self.temp_keybinds[key_id].set(keybind_str)
                capture_window.destroy()
        
        capture_window.bind('<KeyPress>', on_key_press)
        
        x = (capture_window.winfo_screenwidth() - capture_window.winfo_width()) // 2
        y = (capture_window.winfo_screenheight() - capture_window.winfo_height()) // 2
        capture_window.geometry(f"+{x}+{y}")
        
        capture_window.update_idletasks()
        capture_window.deiconify()
        capture_window.focus_set()
    
    def _format_keybind(self, captured_keys):
        """Formatear la combinación de teclas en formato Tkinter"""
        parts = []
        
        if captured_keys['control']:
            parts.append('Control')
        if captured_keys['shift']:
            parts.append('Shift')
        if captured_keys['alt']:
            parts.append('Alt')
        
        if captured_keys['keys']:
            key = captured_keys['keys'][0]
            if key.startswith('F') and len(key) > 1 and key[1:].isdigit():
                parts.append(key)
            elif key in ['space', 'Tab', 'Return', 'Escape']:
                parts.append(key)
            else:
                parts.append(key.lower() if len(key) == 1 else key)
        
        if parts:
            return '<' + '-'.join(parts) + '>'
        return ''
    
    def create_config_section(self, parent, icon, title, description):
        """Crear una sección de configuración con título e icono"""
        palette = self._config_palette()
        section_frame = tk.Frame(parent, bg=palette['base'])
        section_frame.pack(fill=tk.X, pady=(14, 10))
        
        # Frame para el título con icono
        title_frame = tk.Frame(section_frame, bg=palette['base'])
        title_frame.pack(fill=tk.X)
        
        # Icono sobre una baldosa redondeada teñida con el acento
        icon_label = self._guide_icon_tile(title_frame, icon, palette, palette['base'], size=34, font_size=14)
        icon_label.pack(side=tk.LEFT, anchor='n', padx=(0, 12))
        
        # Contenedor para título y descripción
        text_frame = tk.Frame(title_frame, bg=palette['base'])
        text_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)
        
        # Título
        title_label = tk.Label(text_frame,
                              text=title,
                              bg=palette['base'],
                              fg=palette['text'],
                              font=(self.ui_font_family, 12, 'bold'),
                              anchor='w', justify='left')
        title_label.pack(fill=tk.X, anchor='w')
        
        # Descripción
        desc_label = tk.Label(text_frame,
                             text=description,
                             bg=palette['base'],
                             fg=palette['muted'],
                             font=(self.ui_font_family, 10),
                             anchor='w', justify='left')
        desc_label.pack(fill=tk.X, anchor='w', pady=(2, 0))
        self._config_wrap(text_frame, title_label, desc_label)
        
        return section_frame
    
    def create_config_card(self, parent):
        """Crear una tarjeta de configuración estilizada"""
        palette = self._config_palette()
        card_outer, card_inner, _paint = self._guide_panel(parent, palette['surface'], palette['border'],
                                                           palette['base'])
        card_outer.pack(fill=tk.X, pady=(0, 12))

        # Margen interior: el contenido de la tarjeta se coloca aquí
        card_frame = tk.Frame(card_inner, bg=palette['surface'])
        card_frame.pack(fill=tk.BOTH, expand=True, padx=(6, 6), pady=(6, 6))
        
        return card_frame
    
    def reset_keybinds_to_default(self, temp_keybinds):
        """Restablecer atajos de teclado a los valores predeterminados"""
        for key_id, default_key in self.default_keybinds.items():
            if key_id in temp_keybinds:
                temp_keybinds[key_id].set(default_key)
    
    def apply_config_changes(self, config_window, language_combo=None, theme_combo=None, 
                           lang_display_values=None, theme_display_values=None,
                           title_label=None, save_btn=None, cancel_btn=None):
        """Aplicar cambios de configuración"""
        # Obtener los valores usando las variables temporales
        new_language = self.temp_language.get()
        new_theme = self.temp_theme.get()
        new_startup = self.temp_startup.get()
        
        changes_made = False
        startup_message = ""
        language_changed = False
        
        if new_language != self.current_language:
            self.current_language = new_language
            changes_made = True
            language_changed = True
            
        if new_theme != self.current_theme:
            # Detener animaciones del tema anterior
            self.stop_theme_animations()
            self.current_theme = new_theme
            changes_made = True
            # Actualizar colores y reiniciar animaciones
            self.colors = self.themes[self.current_theme]
            self.start_theme_animations()
        
        # Manejar cambios en el inicio automático
        current_startup_status = self.check_startup_status()
        if new_startup != current_startup_status:
            if self.set_startup_registry(new_startup):
                changes_made = True
                if new_startup:
                    startup_message = self.get_text('startup_enabled')
                else:
                    startup_message = self.get_text('startup_disabled')
            else:
                startup_message = self.get_text('startup_error')
        
        # Manejar cambios en atajos de teclado
        if hasattr(self, 'temp_keybinds'):
            try:
                for key_id, var in self.temp_keybinds.items():
                    new_keybind = var.get().strip()
                    current_keybind = self.keybinds.get(key_id, '')
                    if new_keybind and new_keybind != current_keybind:
                        self.keybinds[key_id] = new_keybind
                        changes_made = True
                
                if changes_made:
                    self.setup_keyboard_shortcuts()
            except Exception as e:
                print(f"Error updating keybinds: {e}")
        
        if changes_made:
            self.save_config()
            
            # Si cambió el idioma, actualizar la ventana de configuración primero
            if language_changed and title_label and save_btn and cancel_btn:
                # Actualizar título de la ventana
                config_window.title(self.get_text('config_title'))
                
                # Actualizar etiquetas principales
                title_label.configure(text=self.get_text('config_title'))
                
                # Actualizar botones
                save_btn.configure(text=self.get_text('save_changes'))
                cancel_btn.configure(text=self.get_text('cancel'))
                
                # Actualizar comboboxes si están disponibles
                if language_combo and lang_display_values:
                    # Actualizar valores del combo de idiomas
                    languages = [
                        ('es', self.get_text('spanish')),
                        ('en', self.get_text('english')),
                        ('fr', self.get_text('french')),
                        ('de', self.get_text('german')),
                        ('it', self.get_text('italian')),
                        ('pt', self.get_text('portuguese')),
                        ('nl', self.get_text('dutch')),
                        ('ru', self.get_text('russian')),
                        ('ja', self.get_text('japanese')),
                        ('zh', self.get_text('chinese'))
                    ]
                    updated_lang_values = {lang[0]: lang[1] for lang in languages}
                    language_combo['values'] = list(updated_lang_values.values())
                    language_combo.set(updated_lang_values.get(self.current_language, self.get_text('spanish')))
                
                if theme_combo and theme_display_values:
                    # Actualizar valores del combo de temas
                    themes = self._config_theme_choices()
                    updated_theme_values = {theme[0]: theme[1] for theme in themes}
                    theme_combo['values'] = list(updated_theme_values.values())
                    theme_combo.set(updated_theme_values.get(self.current_theme, self.get_text('theme_slate')))
                
                # Actualizar toda la interfaz principal
                self.refresh_interface()
            
            # Preparar mensaje de confirmación
            config_message = self.get_text('config_saved')
            if startup_message:
                config_message += f"\n{startup_message}"
            
            # Mostrar mensaje de confirmación
            import tkinter.messagebox as messagebox
            messagebox.showinfo(self.get_text('success'), config_message)
            
            # Cerrar ventana de configuración solo después de actualizar todo
            config_window.destroy()
            
            # Si no hubo cambio de idioma, actualizar la interfaz
            if not language_changed:
                self.refresh_interface()
        else:
            # Si solo se cambió el inicio automático sin otros cambios
            if startup_message:
                import tkinter.messagebox as messagebox
                messagebox.showinfo(self.get_text('success'), startup_message)
            config_window.destroy()
    
    def refresh_interface(self):
        """Actualizar toda la interfaz con el nuevo idioma y tema"""
        # Recargar traducciones por si cambió el idioma
        self.translations = self.load_translations()
        
        # Reconfigurar estilos con el nuevo tema
        self.setup_styles()
        
        # Actualizar color de fondo de la ventana principal
        self.root.configure(bg=self.colors['bg_dark'])
        
        # Actualizar título de la ventana con el nuevo idioma
        self.root.title('AVILON')
        
        # Limpiar la barra de menú actual
        self.root.config(menu="")
        
        # Recrear la barra de menú con las nuevas traducciones
        self.create_menu_bar()
        
        # Actualizar la interfaz principal
        # Destruir y recrear los elementos principales (el perfil se vuelve a
        # abrir si estaba abierto, con el idioma y el tema nuevos)
        view, self.profile_view = getattr(self, 'profile_view', None), None
        if view is not None:
            view.destroy()
        for widget in self.root.winfo_children():
            if isinstance(widget, ttk.Frame):
                widget.destroy()
        
        # Recrear la interfaz
        self.create_main_interface()
        self.refresh_games_display()
        
        # Actualizar colores de la barra de búsqueda después de recrear la interfaz
        self.root.after(100, self.update_search_bar_colors)
    
    def create_main_interface(self):
        """Crear la interfaz principal"""
        main_frame = ttk.Frame(self.root, style='Dark.TFrame')
        main_frame.pack(fill=tk.BOTH, expand=True)
        self.create_content_area(main_frame)
    
    def create_content_area(self, parent):
        """Crear área de contenido principal"""
        content_frame = ttk.Frame(parent, style='Dark.TFrame')
        content_frame.pack(fill=tk.BOTH, expand=True)

        self.navigation_sidebar = tk.Frame(
            content_frame,
            bg=self.sidebar_color,
            width=72,
            borderwidth=0,
            highlightthickness=0,
            relief=tk.FLAT,
        )
        self.navigation_sidebar.pack(side=tk.LEFT, anchor=tk.NW)
        self.create_filter_buttons(self.navigation_sidebar)

        workspace_frame = ttk.Frame(content_frame, style='Dark.TFrame')
        self.workspace_frame = workspace_frame
        workspace_frame.pack(
            side=tk.LEFT,
            fill=tk.BOTH,
            expand=True,
            padx=(28, 28),
            pady=(22, 18),
        )
        
        header_frame = ttk.Frame(workspace_frame, style='Dark.TFrame')
        header_frame.pack(fill=tk.X, pady=(0, 18))
        self.header_frame = header_frame

        brand_frame = ttk.Frame(header_frame, style='Dark.TFrame')
        brand_frame.pack(fill=tk.X, pady=(0, 8))
        brand_frame.configure(height=36)
        brand_frame.pack_propagate(False)
        self.create_search_bar(brand_frame)
        # La cuenta y el estado de sincronización se consultan en «Mi perfil»
        # (barra lateral); encima de la biblioteca solo quedan los juegos.

        self.create_scrollable_games_area(workspace_frame)
        self.profile_view = None
        if getattr(self, 'active_view', 'library') == 'profile':
            self.active_view = 'library'
            self.show_profile_view()

    def confirm_manual_update(self):
        """Pedir confirmación antes de iniciar una actualización manual."""
        if not self.available_update:
            return

        if self.update_window and self.update_window._window_exists():
            self.update_window.root.lift()
            return

        confirmed = messagebox.askyesno(
            "Actualizar AVILON",
            (
                "Hay una nueva versión de AVILON "
                f"({self.available_update['version']}).\n\n"
                "¿Quieres descargarla e instalarla ahora?"
            ),
            parent=self.root,
        )
        if not confirmed:
            return

        def update_window_closed():
            self.update_window = None
            if (
                hasattr(self, 'update_button')
                and self.update_button.winfo_exists()
            ):
                self.update_button.configure(state="normal")

        if hasattr(self, 'update_button') and self.update_button.winfo_exists():
            self.update_button.configure(state="disabled")

        self.update_window = UpdateWindow(
            self.available_update,
            on_later=update_window_closed,
            parent=self.root,
            on_prepare_install=self.on_closing,
        )
        self.update_window.show()
    
    def create_filter_buttons(self, parent):
        """Crear la navegación vertical de filtros con iconos sin etiquetas."""
        self.filter_frame = tk.Frame(
            parent,
            bg=self.sidebar_color,
            padx=0,
            pady=0,
        )
        self.filter_frame.pack(fill=tk.X, padx=11, pady=(16, 12))

        # «Mi perfil»: primer elemento de la navegación, justo encima de la biblioteca.
        self.profile_button = tk.Canvas(
            self.filter_frame,
            width=48,
            height=48,
            bg=self.sidebar_color,
            highlightthickness=0,
            bd=0,
            cursor='hand2',
            takefocus=True,
        )
        self.profile_button.pack(pady=5)
        self._profile_button_hover = False
        self.profile_button.bind('<Button-1>', lambda event: self.show_profile_view())
        self.profile_button.bind('<Return>', lambda event: self.show_profile_view())
        self.profile_button.bind('<Enter>', lambda event: self._set_profile_button_hover(True))
        self.profile_button.bind('<Leave>', lambda event: self._set_profile_button_hover(False))
        self._sidebar_tooltips = [Tooltip(self.profile_button, lambda: self.ct('profile_tooltip'),
                                          lambda: self.colors, (self.ui_font_family, 9))]
        self.sidebar_separator = tk.Frame(self.filter_frame, bg=self.colors['bg_medium'], height=1, width=28)
        self.sidebar_separator.pack(pady=(4, 4))

        self.filter_buttons = {}
        filter_options = (
            ('all', 'all_button'),
            ('favorites', 'favorites_button'),
            ('recent', 'recent_button'),
        )
        for filter_name, attribute_name in filter_options:
            button = tk.Canvas(
                self.filter_frame,
                width=48,
                height=48,
                bg=self.sidebar_color,
                highlightthickness=0,
                bd=0,
                cursor='hand2',
                takefocus=True,
            )
            button.pack(pady=5)
            button.bind(
                '<Button-1>',
                lambda event, selected=filter_name: self.set_favorites_filter(selected),
            )
            button.bind(
                '<Enter>',
                lambda event, item=button: self._set_filter_button_hover(item, True),
            )
            button.bind(
                '<Leave>',
                lambda event, item=button: self._set_filter_button_hover(item, False),
            )
            button.bind(
                '<Return>',
                lambda event, selected=filter_name: self.set_favorites_filter(selected),
            )
            self.filter_buttons[filter_name] = button
            setattr(self, attribute_name, button)
            label_key = {'all': 'all_games'}.get(filter_name, filter_name)
            self._sidebar_tooltips.append(Tooltip(button, lambda key=label_key: self.get_text(key),
                                                  lambda: self.colors, (self.ui_font_family, 9)))

        self._refresh_filter_button_styles()

    def _set_filter_button_hover(self, button, hovered):
        filter_name = next(
            (
                name for name, filter_button in self.filter_buttons.items()
                if filter_button is button
            ),
            None,
        )
        if filter_name:
            self._draw_filter_button(filter_name, hovered)

    def _draw_filter_button(self, filter_name, hovered=False):
        """Dibujar el icono y el estado de selección de un filtro."""
        button = self.filter_buttons.get(filter_name)
        if not button or not button.winfo_exists():
            return

        selected = self.favorites_filter == filter_name and getattr(self, 'active_view', 'library') != 'profile'
        background = (
            self.colors['bg_medium'] if selected
            else self.colors['bg_light'] if hovered
            else self.sidebar_color
        )
        icon_color = self.colors['accent'] if selected else self.colors['text_secondary']
        button.configure(bg=self.sidebar_color)
        button.delete('all')

        if selected:
            button.create_rectangle(
                0, 9, 4, 39,
                fill=self.colors['accent'],
                outline='',
            )
        button.create_polygon(
            7, 5, 41, 5, 45, 9, 45, 39, 41, 43, 7, 43, 3, 39, 3, 9,
            smooth=True,
            fill=background,
            outline='',
        )

        if filter_name == 'all':
            for x1, y1, x2, y2 in (
                (14, 15, 21, 33),
                (22, 12, 29, 33),
                (30, 17, 36, 33),
            ):
                button.create_rectangle(
                    x1, y1, x2, y2,
                    fill='',
                    outline=icon_color,
                    width=2,
                )
            button.create_line(13, 35, 37, 35, fill=icon_color, width=2)
        elif filter_name == 'favorites':
            button.create_polygon(
                24, 12, 27.5, 20, 36, 20.8, 29.5, 26.4,
                31.5, 35, 24, 30.5, 16.5, 35, 18.5, 26.4,
                12, 20.8, 20.5, 20,
                fill='',
                outline=icon_color,
                width=2,
            )
        else:
            button.create_oval(
                14, 13, 34, 33,
                outline=icon_color,
                width=2,
            )
            button.create_line(24, 17, 24, 23, fill=icon_color, width=2)
            button.create_line(24, 23, 29, 26, fill=icon_color, width=2)

    def _refresh_filter_button_styles(self):
        self._draw_profile_button()
        if not getattr(self, 'filter_buttons', None):
            return
        for filter_name in self.filter_buttons:
            self._draw_filter_button(filter_name)

    # ------------------------------------------------------------------
    # «Mi perfil»
    # ------------------------------------------------------------------
    def _set_profile_button_hover(self, hovered):
        self._profile_button_hover = hovered
        self._draw_profile_button()

    def _draw_profile_button(self):
        """Avatar de la barra lateral, con los mismos estados que los filtros."""
        button = getattr(self, 'profile_button', None)
        if button is None or not button.winfo_exists():
            return
        selected = getattr(self, 'active_view', 'library') == 'profile'
        hovered = getattr(self, '_profile_button_hover', False)
        background = (
            self.colors['bg_medium'] if selected
            else self.colors['bg_light'] if hovered
            else self.sidebar_color
        )
        button.configure(bg=self.sidebar_color)
        button.delete('all')
        if selected:
            button.create_rectangle(0, 9, 4, 39, fill=self.colors['accent'], outline='')
        button.create_polygon(
            7, 5, 41, 5, 45, 9, 45, 39, 41, 43, 7, 43, 3, 39, 3, 9,
            smooth=True, fill=background, outline='',
        )
        logged_in = bool(self.cloud is not None and self.cloud.logged_in)
        ring = self.colors['accent'] if (selected or hovered) else None
        photo = self._current_profile_media().get('avatar') if logged_in else None
        images = profile_avatar_images(self, 30, logged_in, ring, background, photo_path=photo)
        button.create_image(24, 24, image=images)
        if logged_in and not photo:
            button.create_text(24, 24, text=profile_initials(self.cloud.display_name),
                               fill='#D7CAAD', font=(self.ui_font_family, 10, 'bold'))

    # -- Foto y portada del perfil (Supabase: profiles + avilon-media) -----------
    def _current_profile_media(self):
        """Imágenes del perfil de la cuenta abierta (copia local; sin red)."""
        cloud = self.cloud
        if cloud is None or not cloud.logged_in:
            return {}
        user_id = cloud.user_id
        cached = self.__dict__.get('_profile_media_cache')
        if not cached or cached[0] != user_id:
            try:
                media = cloud.profile_media(user_id)
            except (OSError, ValueError):
                media = {}
            cached = (user_id, media)
            self._profile_media_cache = cached
        return cached[1]

    def _set_profile_media(self, media, user_id):
        """Nuevas imágenes del perfil (tras descargarlas o cambiarlas): redibujar."""
        cloud = self.cloud
        if cloud is None or not cloud.logged_in or cloud.user_id != user_id or media is None:
            return
        self._profile_media_cache = (user_id, media)
        self._draw_profile_button()
        self._refresh_profile_view()

    def _request_profile_media(self):
        """Traer de la nube la foto y la portada (por si cambiaron en otro equipo o en la web)."""
        cloud = self.cloud
        if cloud is None or not cloud.logged_in or getattr(self, '_closing', False):
            return
        refresh = getattr(cloud, 'refresh_profile_media', None)
        if refresh is None or getattr(self, '_profile_media_fetching', None) == cloud.user_id:
            return
        user_id = cloud.user_id
        self._profile_media_fetching = user_id

        def done(media, error):
            if getattr(self, '_profile_media_fetching', None) == user_id:
                self._profile_media_fetching = None
            if error is None:
                self._set_profile_media(media, user_id)
            elif self.cloud is not None and self.cloud.user_id == user_id:
                print(f"No se pudieron consultar las imágenes del perfil: {error}")

        if not refresh(done):
            self._profile_media_fetching = None

    def show_profile_view(self):
        """Mostrar «Mi perfil» en el área de trabajo (una sola vez; si ya está, se actualiza)."""
        workspace = getattr(self, 'workspace_frame', None)
        if workspace is None or not workspace.winfo_exists():
            return None
        view = getattr(self, 'profile_view', None)
        if getattr(self, 'active_view', 'library') == 'profile' and view is not None:
            view.refresh()
            self._request_profile_data()
            return view
        self.active_view = 'profile'
        self.header_frame.pack_forget()
        self.canvas.pack_forget()
        self.profile_view = ProfileView(workspace, self)
        self.profile_view.frame.pack(fill=tk.BOTH, expand=True)
        self._refresh_filter_button_styles()
        self._request_profile_data()
        self._request_profile_media()
        return self.profile_view

    def show_library_view(self):
        """Volver a la biblioteca (sin recargarla: los juegos no cambian)."""
        if getattr(self, 'active_view', 'library') != 'profile':
            return
        self.active_view = 'library'
        view, self.profile_view = getattr(self, 'profile_view', None), None
        if view is not None:
            view.destroy()
        self.header_frame.pack(fill=tk.X, pady=(0, 18))
        self.canvas.pack(side="left", fill="both", expand=True)
        self._refresh_filter_button_styles()

    def _refresh_profile_view(self):
        view = getattr(self, 'profile_view', None)
        if view is not None and getattr(self, 'active_view', 'library') == 'profile':
            try:
                view.refresh()
            except tk.TclError:
                pass

    def _request_profile_data(self):
        """Pedir a Supabase la verificación del correo y la fecha de creación (una vez por cuenta)."""
        cloud = self.cloud
        if cloud is None or not cloud.logged_in or getattr(self, '_profile_fetching', False):
            return
        user_id = cloud.user_id
        if getattr(self, '_profile_fetched_for', None) == user_id:
            return
        self._profile_fetching = True

        def done(profile, error):
            self._profile_fetching = False
            if error is None and profile and profile.get('id') == user_id:
                self._profile_fetched_for = user_id
            elif error is not None and self.cloud.user_id == user_id:
                print(f"No se pudieron consultar los datos de la cuenta: {error}")
            self._refresh_profile_view()
            if self.cloud.logged_in and self.cloud.user_id != user_id and \
                    getattr(self, 'active_view', 'library') == 'profile':
                self._request_profile_data()   # la cuenta cambió mientras tanto

        if not cloud.refresh_profile(done):
            self._profile_fetching = False
        else:
            self._refresh_profile_view()
    
    def create_search_bar(self, parent):
        """Crear barra de búsqueda mejorada con efectos y transiciones"""
        # Variable para el texto de búsqueda
        self.search_var = tk.StringVar()
        self.search_var.trace_add('write', self.on_search_change)
        
        container = ttk.Frame(parent, style='Dark.TFrame')
        container.pack(side=tk.RIGHT)

        if self.available_update:
            self.update_button = tk.Button(
                container,
                text="↓",
                font=(self.ui_font_family, 17, 'bold'),
                bg=self.colors['bg_dark'],
                fg='#2ea043',
                activebackground=self.colors['bg_medium'],
                activeforeground='#3fb950',
                relief='flat',
                bd=0,
                width=2,
                cursor='hand2',
                command=self.confirm_manual_update,
            )
            self.update_button.pack(side=tk.RIGHT, anchor=tk.N, padx=(0, 2))
            self.update_button.bind(
                '<Enter>',
                lambda event: self.update_button.configure(
                    fg='#3fb950',
                    bg=self.colors['bg_medium'],
                ),
            )
            self.update_button.bind(
                '<Leave>',
                lambda event: self.update_button.configure(
                    fg='#2ea043',
                    bg=self.colors['bg_dark'],
                ),
            )

        self.search_toggle_button = tk.Canvas(
            container,
            width=36,
            height=36,
            bg=self.colors['bg_dark'],
            highlightthickness=0,
            bd=0,
            cursor='hand2',
        )
        self._draw_search_toggle_icon(self.colors['text_primary'])
        self.search_toggle_button.bind('<Button-1>', lambda event: self.toggle_search_bar())
        self.search_toggle_button.bind(
            '<Enter>',
            lambda event: self._draw_search_toggle_icon(self.colors['accent']),
        )
        self.search_toggle_button.bind(
            '<Leave>',
            lambda event: self._draw_search_toggle_icon(self.colors['text_primary']),
        )
        self.search_toggle_button.pack(side=tk.RIGHT, anchor=tk.N, pady=(0, 8))
        
        palette = self._search_palette()

        # Campo con forma de píldora: el fondo (relleno y borde suavizados) es
        # una imagen dibujada en un lienzo y los controles van encima.
        self.search_bar_frame = tk.Canvas(container,
                                          width=self.SEARCH_FIELD_HEIGHT * 9,
                                          height=self.SEARCH_FIELD_HEIGHT,
                                          bg=palette['base'],
                                          relief='flat',
                                          bd=0,
                                          highlightthickness=0)
        self.search_bar_visible = False
        self._search_field_state = 'normal'
        self._search_clear_hovered = False
        self._search_field_bg_item = self.search_bar_frame.create_image(0, 0, anchor='nw')

        inner_frame = tk.Frame(self.search_bar_frame, bg=palette['fill'], bd=0, highlightthickness=0)
        self._search_inner_frame = inner_frame
        self.search_bar_frame.create_window(self.SEARCH_FIELD_PAD_LEFT,
                                            self.SEARCH_FIELD_HEIGHT // 2,
                                            anchor='w', window=inner_frame)

        # Lupa dibujada (suavizada), con el mismo trazo que el botón de la cabecera
        self.search_icon = tk.Canvas(inner_frame,
                                     width=self.SEARCH_ICON_SIZE,
                                     height=self.SEARCH_ICON_SIZE,
                                     bg=palette['fill'],
                                     bd=0,
                                     highlightthickness=0)
        self.search_icon.pack(side=tk.LEFT, padx=(0, 8))

        # Campo de entrada: mismo fondo que la píldora; cursor y selección del tema
        insert_color, select_bg, select_fg = self._search_entry_theme_colors()
        self.search_entry = tk.Entry(inner_frame,
                                    textvariable=self.search_var,
                                    font=(self.ui_font_family, 10),
                                    width=36,
                                    bg=palette['fill'],
                                    fg=palette['text'],
                                    insertbackground=insert_color,
                                    insertwidth=2,
                                    selectbackground=select_bg,
                                    selectforeground=select_fg,
                                    relief='flat',
                                    bd=0,
                                    highlightthickness=0)
        self.search_entry.pack(side=tk.LEFT)

        # Botón limpiar: aspa discreta, sin recuadro; se resalta cuando hay texto
        self.clear_button = tk.Button(inner_frame,
                                     text="✕",
                                     font=(self.ui_font_family, 9),
                                     bg=palette['fill'],
                                     fg=palette['clear_idle'],
                                     activebackground=palette['fill'],
                                     activeforeground=palette['focus'],
                                     relief='flat',
                                     bd=0,
                                     highlightthickness=0,
                                     padx=0,
                                     pady=0,
                                     width=2,
                                     cursor='hand2',
                                     command=self.clear_search)
        self.clear_button.pack(side=tk.LEFT, padx=(6, 0))

        # Solo presentación: ajustar el ancho de la píldora y el aspa al contenido
        inner_frame.bind('<Configure>', lambda event: self._layout_search_field(), add='+')
        self.search_var.trace_add('write', lambda *args: self._refresh_search_clear_button())
        self.root.after_idle(self._layout_search_field)
        
        # Configurar placeholder y efectos
        self.setup_search_effects()
        self.setup_search_placeholder()
        if not getattr(self, '_search_click_binding_set', False):
            self.root.bind_all('<Button-1>', self._on_global_search_click, add='+')
            self._search_click_binding_set = True

    def toggle_search_bar(self):
        if self.search_bar_visible:
            self.close_search_bar()
        else:
            self.open_search_bar()

    def _draw_search_toggle_icon(self, color):
        if not hasattr(self, 'search_toggle_button') or not self.search_toggle_button.winfo_exists():
            return
        self.search_toggle_button.delete('all')
        self.search_toggle_button.create_oval(
            8, 7, 21, 20,
            outline=color,
            width=2,
        )
        self.search_toggle_button.create_line(
            19, 18, 27, 26,
            fill=color,
            width=2,
            capstyle=tk.ROUND,
        )

    # --- Presentación de la barra de búsqueda (solo aspecto visual) -------------
    SEARCH_FIELD_HEIGHT = 36
    SEARCH_FIELD_PAD_LEFT = 14
    SEARCH_FIELD_PAD_RIGHT = 8
    SEARCH_ICON_SIZE = 16
    _SEARCH_SUPERSAMPLE = 4

    @staticmethod
    def _search_is_light(color):
        try:
            value = color.lstrip('#')
            red, green, blue = (int(value[i:i + 2], 16) for i in (0, 2, 4))
        except (AttributeError, ValueError):
            return False
        return (0.299 * red + 0.587 * green + 0.114 * blue) > 150

    def _search_palette(self):
        """Colores de la barra derivados del tema activo."""
        colors = self.colors
        base = colors.get('bg_dark', '#1a1a1a')
        text = colors.get('text_primary', colors.get('text', '#ffffff'))
        muted = colors.get('text_muted', text)
        accent = colors.get('accent', text)
        if self._search_is_light(base):
            fill = colors.get('bg_light', '#ffffff')
            fill_active = fill
            border = self.blend_colors(text, base, 0.16)
            border_hover = self.blend_colors(text, base, 0.32)
        else:
            fill = self.blend_colors(text, base, 0.06)
            fill_active = self.blend_colors(text, base, 0.09)
            border = self.blend_colors(text, base, 0.13)
            border_hover = self.blend_colors(text, base, 0.26)
        return {
            'base': base,
            'fill': fill,
            'fill_active': fill_active,
            'border': border,
            'border_hover': border_hover,
            'focus': accent,
            'text': text,
            'placeholder': muted,
            'icon': muted,
            'clear': muted,
            'clear_idle': self.blend_colors(muted, fill, 0.4),
        }

    def _search_entry_theme_colors(self):
        """Cursor y selección del campo de búsqueda para cada tema."""
        theme_colors = {
            'light': ('#333333', '#0078d4', '#ffffff'),
            'dark': ('#ffffff', '#4a9eff', '#ffffff'),
            'blue': ('#ffffff', '#60a5fa', '#ffffff'),
            'green': ('#ffffff', '#34d399', '#ffffff'),
            'cyberpunk': ('#ff00ff', '#ff00ff', '#000000'),
            'gaming_rgb': ('#ff6b35', '#ff6b35', '#ffffff'),
            'retro_arcade': ('#ffff00', '#ffff00', '#1a0033'),
            'midnight_gaming': ('#00d4ff', '#00d4ff', '#000000'),
            'esports': ('#c9aa71', '#c9aa71', '#0f1419'),
        }
        if self.current_theme == 'slate':
            return self.colors['accent'], self.colors['accent'], '#0b1020'
        return theme_colors.get(self.current_theme, ('#333333', '#0078d4', '#ffffff'))

    def _search_photo(self, key, draw):
        """PhotoImage suavizada (dibujada a mayor escala y reducida), con caché."""
        cache = self.__dict__.setdefault('_search_image_cache', {})
        photo = cache.get(key)
        if photo is None:
            if len(cache) > 48:
                cache.clear()
            image = draw()
            photo = ImageTk.PhotoImage(image, master=self.root)
            cache[key] = photo
        return photo

    def _search_field_image(self, width, height, fill, border, border_width, base):
        def draw():
            scale = self._SEARCH_SUPERSAMPLE
            big = Image.new('RGB', (width * scale, height * scale), base)
            pen = ImageDraw.Draw(big)
            radius = height * scale // 2
            pen.rounded_rectangle((0, 0, width * scale - 1, height * scale - 1),
                                  radius=radius, fill=border)
            inset = max(1, round(border_width * scale))
            pen.rounded_rectangle((inset, inset, width * scale - 1 - inset, height * scale - 1 - inset),
                                  radius=radius - inset, fill=fill)
            return big.resize((width, height), Image.Resampling.LANCZOS)
        return self._search_photo(('field', width, height, fill, border, border_width, base), draw)

    def _draw_search_field_icon(self, color):
        """Dibujar la lupa del campo con el color indicado."""
        icon = getattr(self, 'search_icon', None)
        if icon is None or not icon.winfo_exists():
            return
        background = icon.cget('bg')
        size = self.SEARCH_ICON_SIZE

        def draw():
            scale = self._SEARCH_SUPERSAMPLE
            big = Image.new('RGB', (size * scale, size * scale), background)
            pen = ImageDraw.Draw(big)
            stroke = round(1.8 * scale)
            pen.ellipse((1.5 * scale, 1.5 * scale, 11.2 * scale, 11.2 * scale),
                        outline=color, width=stroke)
            start, end = 10.0 * scale, 14.4 * scale
            pen.line((start, start, end, end), fill=color, width=stroke)
            cap = stroke / 2
            pen.ellipse((end - cap, end - cap, end + cap, end + cap), fill=color)
            return big.resize((size, size), Image.Resampling.LANCZOS)

        photo = self._search_photo(('icon', size, color, background), draw)
        icon.delete('all')
        icon.create_image(0, 0, anchor='nw', image=photo)
        icon.image = photo

    def _search_pointer_inside(self):
        try:
            x, y = self.root.winfo_pointerxy()
            widget = self.root.winfo_containing(x, y)
        except (tk.TclError, KeyError):
            return False
        while widget is not None:
            if widget is self.search_bar_frame:
                return True
            widget = getattr(widget, 'master', None)
        return False

    def _search_has_focus(self):
        try:
            return self.root.focus_get() is self.search_entry
        except (tk.TclError, KeyError):
            return False

    def _apply_search_field_state(self, state=None, border=None):
        """Redibujar la píldora en estado normal, hover o focus."""
        if state is not None:
            self._search_field_state = state
        canvas = getattr(self, 'search_bar_frame', None)
        if canvas is None or not canvas.winfo_exists():
            return
        state = getattr(self, '_search_field_state', 'normal')
        palette = self._search_palette()
        fill = palette['fill'] if state == 'normal' else palette['fill_active']
        if border is None:
            border = {'hover': palette['border_hover'], 'focus': palette['focus']}.get(state, palette['border'])
        border_width = 1.5 if border == palette['focus'] else 1.0
        width = max(int(canvas.cget('width')), self.SEARCH_FIELD_HEIGHT)
        canvas.configure(bg=palette['base'])
        photo = self._search_field_image(width, self.SEARCH_FIELD_HEIGHT, fill, border,
                                         border_width, palette['base'])
        canvas.itemconfigure(self._search_field_bg_item, image=photo)
        canvas.image = photo
        for widget in (getattr(self, '_search_inner_frame', None), self.search_icon, self.search_entry):
            if widget is not None and widget.winfo_exists():
                widget.configure(bg=fill)
        if self.clear_button.winfo_exists():
            self.clear_button.configure(bg=fill, activebackground=fill, activeforeground=palette['focus'])
        self._draw_search_field_icon(palette['focus'] if state in ('hover', 'focus') else palette['icon'])
        self._refresh_search_clear_button()

    def _layout_search_field(self):
        """Ajustar el ancho de la píldora al contenido y redibujarla."""
        canvas = getattr(self, 'search_bar_frame', None)
        inner = getattr(self, '_search_inner_frame', None)
        if canvas is None or inner is None or not canvas.winfo_exists():
            return
        width = inner.winfo_reqwidth() + self.SEARCH_FIELD_PAD_LEFT + self.SEARCH_FIELD_PAD_RIGHT
        if width > self.SEARCH_FIELD_HEIGHT and int(canvas.cget('width')) != width:
            canvas.configure(width=width)
        self._apply_search_field_state()

    def _refresh_search_clear_button(self):
        """Aspa tenue con el campo vacío y visible cuando hay texto que borrar."""
        button = getattr(self, 'clear_button', None)
        if button is None or not button.winfo_exists():
            return
        palette = self._search_palette()
        has_text = (not getattr(self, 'is_placeholder_active', True)
                    and bool(self.search_entry.get()))
        if getattr(self, '_search_clear_hovered', False):
            color = palette['text']
        else:
            color = palette['clear'] if has_text else palette['clear_idle']
        button.configure(fg=color)

    def open_search_bar(self):
        if not self.search_bar_visible and self.search_bar_frame.winfo_exists():
            self.search_bar_frame.pack(side=tk.RIGHT, padx=(0, 8))
            self.search_bar_visible = True
        self.search_entry.focus_set()

    def close_search_bar(self):
        if self.search_bar_visible and self.search_bar_frame.winfo_exists():
            self.search_bar_frame.pack_forget()
            self.search_bar_visible = False

    def _on_global_search_click(self, event):
        if not getattr(self, 'search_bar_visible', False):
            return

        widget = event.widget
        while widget is not None:
            if widget is self.search_bar_frame or widget is self.search_toggle_button:
                return
            widget = getattr(widget, 'master', None)

        self.root.after_idle(self.close_search_bar)
    
    def set_favorites_filter(self, filter_type):
        """Establecer el filtro de biblioteca activo."""
        self.show_library_view()
        self.favorites_filter = filter_type
        
        # Actualizar colores de botones
        if hasattr(self, 'all_button') and self.all_button.winfo_exists():
            self._refresh_filter_button_styles()
        
        # Actualizar contadores
        self.update_filter_button_counters()
        
        # Actualizar visualización de juegos
        self.refresh_games_display()
    
    def update_search_bar_colors(self):
        """Actualizar colores de la barra de búsqueda según el tema actual"""
        if hasattr(self, 'search_toggle_button') and self.search_toggle_button.winfo_exists():
            self.search_toggle_button.configure(bg=self.colors['bg_dark'])
            self._draw_search_toggle_icon(self.colors['text_primary'])

        if hasattr(self, 'navigation_sidebar') and self.navigation_sidebar.winfo_exists():
            self.navigation_sidebar.configure(
                bg=self.sidebar_color,
            )
            self.filter_frame.configure(bg=self.sidebar_color)
            self._refresh_filter_button_styles()

        if hasattr(self, 'update_button') and self.update_button.winfo_exists():
            self.update_button.configure(bg=self.colors['bg_dark'])

        if hasattr(self, 'search_entry') and self.search_entry.winfo_exists():
            # Texto, cursor y selección según el tema (el texto de ayuda va atenuado)
            palette = self._search_palette()
            insert_color, select_bg, select_fg = self._search_entry_theme_colors()
            self.search_entry.configure(
                fg=palette['placeholder'] if getattr(self, 'is_placeholder_active', False) else palette['text'],
                insertbackground=insert_color,
                selectbackground=select_bg,
                selectforeground=select_fg
            )
            # Píldora, lupa y botón limpiar con los colores del tema
            self._apply_search_field_state()
    
    def setup_search_effects(self):
        """Configurar efectos visuales para la barra de búsqueda"""
        # Efectos de hover para el frame de búsqueda
        def on_search_hover_enter(event):
            if not self._search_has_focus():
                self._apply_search_field_state('hover')

        def on_search_hover_leave(event):
            # Al pasar del lienzo al campo o al aspa el puntero sigue dentro
            if not self._search_has_focus() and not self._search_pointer_inside():
                self._apply_search_field_state('normal')

        # Efectos de focus
        def on_search_focus_enter(event):
            self._apply_search_field_state('focus')
            self.on_search_focus_in(event)

        def on_search_focus_leave(event):
            self._apply_search_field_state('hover' if self._search_pointer_inside() else 'normal')
            self.on_search_focus_out(event)

        # Efectos para el botón limpiar
        def on_clear_hover_enter(event):
            self._search_clear_hovered = True
            self._refresh_search_clear_button()

        def on_clear_hover_leave(event):
            self._search_clear_hovered = False
            self._refresh_search_clear_button()

        def on_clear_click(event):
            self.clear_button.config(fg=self.colors['accent'])
        
        # Manejar escritura directa (sin necesidad de hacer click primero)
        def on_key_press(event):
            # Si hay placeholder activo y el usuario empieza a escribir
            if self.is_placeholder_active and event.char.isprintable():
                self.remove_placeholder()
                # No bloquear el evento, permitir que el carácter se escriba
                return None
            elif event.keysym == 'BackSpace' and not self.is_placeholder_active:
                # Si se borra todo el contenido, podríamos restaurar placeholder después
                self.root.after(1, self.check_empty_field)
                
        def on_key_release(event):
            # Verificar si el campo está vacío después de una pulsación de tecla
            if not self.is_placeholder_active:
                self.root.after(1, self.check_empty_field)
        
        # Bind eventos
        self.search_bar_frame.bind('<Enter>', on_search_hover_enter)
        self.search_bar_frame.bind('<Leave>', on_search_hover_leave)
        self.search_entry.bind('<FocusIn>', on_search_focus_enter)
        self.search_entry.bind('<FocusOut>', on_search_focus_leave)
        self.search_entry.bind('<KeyPress>', on_key_press)
        self.search_entry.bind('<KeyRelease>', on_key_release)
        self.clear_button.bind('<Enter>', on_clear_hover_enter)
        self.clear_button.bind('<Leave>', on_clear_hover_leave)
        self.clear_button.bind('<Button-1>', on_clear_click)
        
        # Efecto de pulsación suave en Enter
        def on_enter_key(event):
            self.animate_search_pulse()
            
        self.search_entry.bind('<Return>', on_enter_key)
    
    def setup_search_placeholder(self):
        """Configurar el sistema de placeholder mejorado"""
        self.placeholder_text = self.get_text('search_placeholder') if hasattr(self, 'get_text') else "Buscar juegos..."
        self.is_placeholder_active = True
        
        # Configurar placeholder inicial
        self.search_entry.insert(0, self.placeholder_text)
        self.search_entry.config(fg=self._search_palette()['placeholder'])
        self._refresh_search_clear_button()
        
        # Variable para rastrear el estado del placeholder
        self.search_focused = False
    
    def remove_placeholder(self):
        """Eliminar el placeholder cuando el usuario empiece a escribir"""
        if self.is_placeholder_active:
            self.search_entry.delete(0, tk.END)
            self.search_entry.config(fg=self._search_palette()['text'])
            self.is_placeholder_active = False
            self._refresh_search_clear_button()
    
    def restore_placeholder(self):
        """Restaurar el placeholder cuando el campo esté vacío"""
        if not self.is_placeholder_active and not self.search_entry.get().strip():
            self.search_entry.delete(0, tk.END)
            self.search_entry.insert(0, self.placeholder_text)
            self.search_entry.config(fg=self._search_palette()['placeholder'])
            self.is_placeholder_active = True
            self._refresh_search_clear_button()
    
    def check_empty_field(self):
        """Verificar si el campo está vacío y restaurar placeholder si es necesario"""
        if not self.is_placeholder_active and not self.search_entry.get().strip():
            # Solo restaurar placeholder si el campo no tiene foco
            if self.search_entry != self.root.focus_get():
                self.restore_placeholder()
    
    def animate_search_icon(self, icon, color):
        """Animar el ícono de búsqueda con transición de color"""
        try:
            self._draw_search_field_icon(color)
        except tk.TclError:
            pass
    
    def animate_search_pulse(self):
        """Crear efecto de pulsación en la barra de búsqueda"""
        # Borde de acento durante un instante y vuelta al estado actual
        accent_color = self.colors['accent']
        colors = [accent_color, accent_color, accent_color, None]
        
        def pulse_step(step=0):
            if step < len(colors):
                try:
                    self._apply_search_field_state(border=colors[step])
                except tk.TclError:
                    return
                self.root.after(50, lambda: pulse_step(step + 1))
        
        pulse_step()
    
    def on_search_focus_in(self, event):
        """Manejar cuando el campo de búsqueda recibe el foco con efectos"""
        self.search_focused = True
    # Solo eliminar placeholder si está activo, pero no automáticamente
        # Esperar a que el usuario empiece a escribir
        
            
    def on_search_focus_out(self, event):
        """Manejar cuando el campo de búsqueda pierde el foco con efectos"""
        self.search_focused = False
        
        # Restaurar placeholder si el campo está vacío
        if not self.is_placeholder_active and not self.search_entry.get().strip():
            # Animación de aparición del placeholder
            self.animate_placeholder_fade_in()
            self.restore_placeholder()
    
    def clear_search(self):
        """Limpiar la búsqueda con efectos de animación"""
        # Efecto de pulsación en el botón
        self.animate_clear_button_press()
        
        # Limpiar el contenido
        self.search_var.set('')
        self.search_entry.delete(0, tk.END)
        
        # Restaurar placeholder con animación
        self.animate_placeholder_fade_in()
        self.restore_placeholder()
        
        # Actualizar la vista de juegos para mostrar todos
        self.refresh_games_display()
        
        # Focus en el campo con efecto
        self.search_entry.focus()
        self.animate_search_pulse()
    
    def animate_placeholder_fade_out(self):
        """Animar desaparición del placeholder"""
        palette = self._search_palette()
        colors = [self.blend_colors(palette['placeholder'], palette['fill_active'], amount)
                  for amount in (1.0, 0.75, 0.5, 0.25, 0.0)]
        
        def fade_step(step=0):
            if step < len(colors) and hasattr(self, 'search_entry'):
                try:
                    self.search_entry.config(fg=colors[step])
                    self.root.after(30, lambda: fade_step(step + 1))
                except:
                    pass
        
        fade_step()
    
    def animate_placeholder_fade_in(self):
        """Animar aparición del placeholder"""
        palette = self._search_palette()
        colors = [self.blend_colors(palette['placeholder'], palette['fill_active'], amount)
                  for amount in (0.2, 0.4, 0.6, 0.8, 1.0)]
        
        def fade_step(step=0):
            if step < len(colors) and hasattr(self, 'search_entry'):
                try:
                    self.search_entry.config(fg=colors[step])
                    self.root.after(30, lambda: fade_step(step + 1))
                except:
                    pass
        
        fade_step()
    
    def animate_clear_button_press(self):
        """Animar pulsación del botón limpiar"""
        # Destello breve del aspa con el color de acento
        self.clear_button.config(fg=self.colors['accent'])
        self.root.after(200, self._refresh_search_clear_button)
    
    def on_search_change(self, *args):
        """Manejar cambios en el texto de búsqueda con efectos mejorados"""
        search_text = self.search_var.get()
        
        # Si hay placeholder activo, ignorar cambios hasta que se escriba algo real
        if self.is_placeholder_active:
            return
            
        # Solo procesar búsquedas reales
        if search_text.strip():
            # Efecto sutil de typing
            self.animate_typing_effect()
            self.refresh_games_display()
        else:
            # Si se borra todo el texto, mostrar todos los juegos
            self.refresh_games_display()
    
    def animate_typing_effect(self):
        """Efecto sutil mientras se escribe"""
        try:
            # Brillo sutil en el ícono mientras se escribe
            self._draw_search_field_icon(self.colors['accent'])
            self.root.after(300, self._apply_search_field_state)
        except:
            pass
    
    def create_scrollable_games_area(self, parent):
        """Crear área scrollable para los juegos"""
        # Canvas sin scrollbar visible pero con funcionalidad de scroll
        self.canvas = tk.Canvas(parent, bg=self.colors['bg_dark'], 
                               highlightthickness=0)
        self.scrollable_frame = ttk.Frame(self.canvas, style='Dark.TFrame')
        
        self.scrollable_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )
        
        self.games_canvas_window = self.canvas.create_window(
            (0, 0), window=self.scrollable_frame, anchor="nw"
        )
        self.canvas.bind('<Configure>', self._resize_games_canvas_content)
        self.canvas.bind('<Configure>', self._on_games_canvas_resize, add='+')
        
        self.canvas.pack(side="left", fill="both", expand=True)
        
        # Bind mousewheel para scroll sin barra visible
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel, add='+')
        self.canvas.bind_all("<Button-4>", self._on_mousewheel, add='+')
        self.canvas.bind_all("<Button-5>", self._on_mousewheel, add='+')

    def _resize_games_canvas_content(self, event):
        self.canvas.itemconfigure(self.games_canvas_window, width=event.width)

    def _on_games_canvas_resize(self, event):
        required_columns = max(1, event.width // 294)
        if required_columns == getattr(self, '_game_grid_columns', 0):
            return

        if getattr(self, '_game_grid_refresh_pending', False):
            return
        self._game_grid_refresh_pending = True
        self.root.after_idle(self._reflow_game_cards)

    def _reflow_game_cards(self):
        self._game_grid_refresh_pending = False
        viewport_width = self.canvas.winfo_width()
        if viewport_width <= 1:
            return

        columns = max(1, viewport_width // 294)
        previous_columns = getattr(self, '_game_grid_columns', 0)
        if columns == previous_columns:
            return

        for column in range(previous_columns):
            self.scrollable_frame.grid_columnconfigure(column, weight=0, uniform='')
        for column in range(columns):
            self.scrollable_frame.grid_columnconfigure(
                column, weight=1, uniform='game-cards'
            )

        cards = [
            widget for widget in self.scrollable_frame.winfo_children()
            if widget.winfo_manager() == 'grid'
        ]
        for index, card in enumerate(cards):
            card.grid_configure(row=index // columns, column=index % columns)

        for row in range((len(cards) + columns - 1) // columns):
            self.scrollable_frame.grid_rowconfigure(row, weight=0)

        self._game_grid_columns = columns

    def _on_mousewheel(self, event):
        """Handle mousewheel scrolling"""
        if getattr(self, 'active_view', 'library') == 'profile' and getattr(self, 'profile_view', None):
            self.profile_view.scroll(mousewheel_units(event))
            return
        # Solo permitir scroll si el contenido es más grande que el canvas
        scrollregion = self.canvas.cget('scrollregion')
        if scrollregion:
            try:
                _, _, _, content_height = map(float, scrollregion.split())
                canvas_height = self.canvas.winfo_height()
                
                # Solo permitir scroll si el contenido es más alto que el canvas
                if content_height > canvas_height:
                    self.canvas.yview_scroll(mousewheel_units(event), "units")
            except (ValueError, AttributeError):
                pass
    
    def setup_hover_effects(self, card_frame, name_label):
        """Configurar efectos hover para las cartas de juego"""
        # Obtener color hover dinámico
        if self.current_theme == 'light':
            hover_color = '#e8e8e8'
        else:
            hover_color = '#4f545c'
            
        # Configurar eventos hover para el frame y todos sus hijos
        def on_enter(event):
            # Cambiar color de fondo del frame al hacer hover
            card_frame.configure(style='GameHover.TFrame')
            # Cambiar también el fondo del nombre para que coincida
            name_label.configure(bg=hover_color)
            
        def on_leave(event):
            # Restaurar color original
            card_frame.configure(style='Game.TFrame')
            # Restaurar fondo original del nombre
            name_label.configure(bg=self.colors['bg_light'])
            
        # Bind eventos al frame principal
        card_frame.bind('<Enter>', on_enter)
        card_frame.bind('<Leave>', on_leave)
        
        # Bind eventos a todos los widgets hijos para mantener el efecto
        def bind_to_children(widget):
            widget.bind('<Enter>', on_enter)
            widget.bind('<Leave>', on_leave)
            for child in widget.winfo_children():
                bind_to_children(child)
        
        bind_to_children(card_frame)
    
    def setup_hover_effects_enhanced(
        self, card_frame, name_label, image_container=None, accent_bar=None
    ):
        """Aplicar a toda la tarjeta un hover uniforme con transición suave."""
        surface_color = self.colors['bg_light']
        accent_color = self.colors['accent']
        name_hover_color = accent_color if self.current_theme == 'light' else '#7dd3fc'

        def blend_color(start, end, amount):
            start_rgb = tuple(int(start[index:index + 2], 16) for index in (1, 3, 5))
            end_rgb = tuple(int(end[index:index + 2], 16) for index in (1, 3, 5))
            channels = tuple(
                round(first + (last - first) * amount)
                for first, last in zip(start_rgb, end_rgb)
            )
            return '#{:02x}{:02x}{:02x}'.format(*channels)

        hover_surface = blend_color(surface_color, accent_color, 0.08)
        resting_border = blend_color(self.colors['bg_dark'], surface_color, 0.55)
        surface_widgets = []

        def collect_surface_widgets(widget):
            if isinstance(widget, (tk.Frame, tk.Label)):
                surface_widgets.append(widget)
            for child in widget.winfo_children():
                collect_surface_widgets(child)

        collect_surface_widgets(card_frame)
        current = {
            'surface': surface_color,
            'border': resting_border,
            'title': self.colors['text_primary'],
            'hovered': False,
            'after_id': None,
            'generation': 0,
            'destroyed': False,
        }

        def apply_colors(surface, border, title):
            for widget in surface_widgets:
                try:
                    widget.configure(bg=surface)
                except tk.TclError:
                    continue
            try:
                card_frame.configure(
                    highlightbackground=border,
                    highlightcolor=border
                )
                if accent_bar:
                    accent_bar.configure(bg=border)
                name_label.configure(fg=title)
            except tk.TclError:
                return
            current.update(surface=surface, border=border, title=title)

        def animate_hover(is_hovered):
            if current['destroyed']:
                return
            current['hovered'] = is_hovered
            current['generation'] += 1
            generation = current['generation']
            if current['after_id'] is not None:
                try:
                    card_frame.after_cancel(current['after_id'])
                except tk.TclError:
                    pass
                current['after_id'] = None

            start = (current['surface'], current['border'], current['title'])
            end = (
                hover_surface if is_hovered else surface_color,
                accent_color if is_hovered else resting_border,
                name_hover_color if is_hovered else self.colors['text_primary'],
            )
            steps = 7

            def animate_step(step):
                if current['destroyed'] or generation != current['generation']:
                    return
                amount = step / steps
                colors = tuple(
                    blend_color(first, last, amount)
                    for first, last in zip(start, end)
                )
                apply_colors(*colors)
                if step < steps:
                    try:
                        current['after_id'] = card_frame.after(
                            18, lambda: animate_step(step + 1)
                        )
                    except tk.TclError:
                        current['after_id'] = None
                else:
                    current['after_id'] = None

            animate_step(1)

        def is_pointer_over_card():
            try:
                pointer_x, pointer_y = card_frame.winfo_pointerxy()
                widget = card_frame.winfo_containing(pointer_x, pointer_y)
                while widget is not None:
                    if widget == card_frame:
                        return True
                    widget = widget.master
            except tk.TclError:
                return False
            return False

        def on_enter(_event):
            if not current['hovered']:
                animate_hover(True)

        def on_leave(_event):
            try:
                card_frame.after_idle(
                    lambda: animate_hover(False)
                    if (
                        current['hovered']
                        and not current['destroyed']
                        and not is_pointer_over_card()
                    )
                    else None
                )
            except tk.TclError:
                pass

        def on_destroy(event):
            if event.widget != card_frame:
                return
            current['destroyed'] = True
            if current['after_id'] is not None:
                try:
                    card_frame.after_cancel(current['after_id'])
                except tk.TclError:
                    pass

        card_frame.configure(
            highlightthickness=1,
            highlightbackground=resting_border,
            highlightcolor=resting_border,
        )

        def bind_hover_to_tree(widget):
            widget.bind('<Enter>', on_enter, add='+')
            widget.bind('<Leave>', on_leave, add='+')
            for child in widget.winfo_children():
                bind_hover_to_tree(child)

        bind_hover_to_tree(card_frame)
        if image_container:
            bind_hover_to_tree(image_container)
        card_frame.bind('<Destroy>', on_destroy, add='+')
    
    def show_add_game_dialog(self):
        """Mostrar diálogo para añadir juego"""
        dialog = tk.Toplevel(self.root)
        dialog.title(self.get_text('add_game_title'))
        dialog.configure(bg=self.colors['bg_dark'])
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(True, True)
        self.apply_window_icon(dialog)
        center_window_on_primary_monitor(dialog, 720, 760)
        
        # Variables
        self.game_name_var = tk.StringVar()
        self.game_image_path = tk.StringVar()
        self.map_type_var = tk.StringVar(value="image")
        self.map_content_var = tk.StringVar()
        self.game_description_var = tk.StringVar()
        
        # Crear formulario
        self.create_add_game_form(dialog)
    
    def create_add_game_form(self, parent):
        """Crear formulario para añadir juego"""
        # Frame principal del formulario
        form_frame = ttk.Frame(parent, style='Dark.TFrame')
        form_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=20)
        
        # Título
        title_label = ttk.Label(form_frame, text=self.get_text('add_game_title'),
                               style='Dark.TLabel',
                               font=('Segoe UI', 16, 'bold'))
        title_label.pack(pady=(0, 20))
        
        # Nombre del juego
        name_label = ttk.Label(form_frame, text=self.get_text('game_name'),
                              style='Dark.TLabel')
        name_label.pack(anchor=tk.W, pady=(0, 5))
        
        name_entry = tk.Entry(form_frame, textvariable=self.game_name_var,
                             bg=self.colors['bg_light'], fg=self.colors['text'],
                             font=('Segoe UI', 10), relief='flat',
                             insertbackground=self.colors['text'])
        name_entry.pack(fill=tk.X, pady=(0, 15), ipady=8)
        
        # Descripción del juego
        description_label = ttk.Label(form_frame, text=self.get_text('game_description'),
                                     style='Dark.TLabel')
        description_label.pack(anchor=tk.W, pady=(0, 5))
        
        description_entry = tk.Entry(form_frame, textvariable=self.game_description_var,
                                    bg=self.colors['bg_light'], fg=self.colors['text'],
                                    font=('Segoe UI', 10), relief='flat',
                                    insertbackground=self.colors['text'])
        description_entry.pack(fill=tk.X, pady=(0, 15), ipady=8)
        
        # Imagen del juego
        image_label = ttk.Label(form_frame, text=self.get_text('game_image'),
                               style='Dark.TLabel')
        image_label.pack(anchor=tk.W, pady=(0, 5))
        
        image_frame = ttk.Frame(form_frame, style='Dark.TFrame')
        image_frame.pack(fill=tk.X, pady=(0, 15))
        
        image_entry = tk.Entry(image_frame, textvariable=self.game_image_path,
                              bg=self.colors['bg_light'], fg=self.colors['text'],
                              font=('Segoe UI', 10), relief='flat',
                              insertbackground=self.colors['text'],
                              state='readonly',
                              readonlybackground=self.colors['bg_light'])
        image_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=8)
        
        browse_button = ttk.Button(image_frame, text=self.get_text('browse_map'),
                                  command=self.browse_image)
        browse_button.pack(side=tk.RIGHT, padx=(10, 0))
        
        # Tipo de mapa
        map_type_label = ttk.Label(form_frame, text=self.get_text('map_type_label'),
                                  style='Dark.TLabel')
        map_type_label.pack(anchor=tk.W, pady=(0, 5))
        
        map_type_frame = ttk.Frame(form_frame, style='Dark.TFrame')
        map_type_frame.pack(fill=tk.X, pady=(0, 15))
        
        def toggle_browse_button():
            """Mostrar/ocultar botón examinar y controlar estado de entrada según tipo de mapa"""
            if self.map_type_var.get() == "image":
                self.add_game_browse_button.pack(side=tk.RIGHT, padx=(10, 0))
                map_content_entry.config(
                    state='readonly',
                    readonlybackground=self.colors['bg_light'],
                )
            else:
                self.add_game_browse_button.pack_forget()
                map_content_entry.config(state='normal', bg=self.colors['bg_light'], fg=self.colors['text'])
        
        image_radio = tk.Radiobutton(map_type_frame, text=self.get_text('map_type_image'),
                                    variable=self.map_type_var, value="image",
                                    command=toggle_browse_button,
                                    bg=self.colors['bg_dark'], fg=self.colors['text'],
                                    selectcolor=self.colors['bg_light'],
                                    activebackground=self.colors['bg_dark'])
        image_radio.pack(side=tk.LEFT)
        
        iframe_radio = tk.Radiobutton(map_type_frame, text=self.get_text('map_type_web'),
                                     variable=self.map_type_var, value="iframe",
                                     command=toggle_browse_button,
                                     bg=self.colors['bg_dark'], fg=self.colors['text'],
                                     selectcolor=self.colors['bg_light'],
                                     activebackground=self.colors['bg_dark'])
        iframe_radio.pack(side=tk.LEFT, padx=(20, 0))
        
        # Contenido del mapa
        map_content_label = ttk.Label(form_frame, text=self.get_text('map_content'),
                                     style='Dark.TLabel')
        map_content_label.pack(anchor=tk.W, pady=(0, 5))
        
        map_content_frame = ttk.Frame(form_frame, style='Dark.TFrame')
        map_content_frame.pack(fill=tk.X, pady=(0, 20))
        
        map_content_entry = tk.Entry(map_content_frame, textvariable=self.map_content_var,
                                    bg=self.colors['bg_light'], fg=self.colors['text'],
                                    font=('Segoe UI', 10), relief='flat',
                                    insertbackground=self.colors['text'],
                                    readonlybackground=self.colors['bg_light'])
        map_content_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=8)
        
        self.add_game_browse_button = ttk.Button(map_content_frame, text=self.get_text('browse_map'),
                                      command=self.browse_map_content)
        self.add_game_browse_button.pack(side=tk.RIGHT, padx=(10, 0))
        toggle_browse_button()
        
        # Botones
        button_frame = ttk.Frame(form_frame, style='Dark.TFrame')
        button_frame.pack(fill=tk.X)
        
        cancel_button = ttk.Button(button_frame, text=self.get_text('cancel'),
                                  command=parent.destroy)
        cancel_button.pack(side=tk.RIGHT, padx=(10, 0))
        
        save_button = ttk.Button(button_frame, text=self.get_text('save'),
                                style='Accent.TButton',
                                command=lambda: self.save_game(parent))
        save_button.pack(side=tk.RIGHT)
        
        # Bind Enter para guardar
        parent.bind('<Return>', lambda event: self.save_game(parent))
        
        # Enfocar automáticamente el campo de nombre al abrir
        name_entry.after(100, name_entry.focus_set)
    
    def browse_image(self):
        """Explorar imagen para el juego"""
        filename = filedialog.askopenfilename(
            title="Seleccionar imagen del juego",
            filetypes=[("Archivos de imagen", "*.png *.jpg *.jpeg *.gif *.bmp")]
        )
        if filename:
            self.game_image_path.set(filename)
    
    def browse_map_content(self):
        """Explorar contenido del mapa"""
        if self.map_type_var.get() == "image":
            filename = filedialog.askopenfilename(
                title="Seleccionar imagen del mapa",
                filetypes=[("Archivos de imagen", "*.png *.jpg *.jpeg *.gif *.bmp")]
            )
            if filename:
                self.map_content_var.set(filename)
        else:
            # Para iframe, permitir entrada manual de URL
            url = simpledialog.askstring("URL del mapa", "Introduce la URL (debe comenzar con http:// o https://):")
            if url:
                self.map_content_var.set(url)
    
    def validate_image_file(self, file_path):
        """Validar que el archivo sea una imagen válida"""
        if not file_path:
            return False, "No se ha seleccionado ningún archivo"
        
        if not os.path.exists(file_path):
            return False, "El archivo no existe"
        
        # Verificar extensión
        valid_extensions = ['.png', '.jpg', '.jpeg', '.gif', '.bmp']
        file_ext = os.path.splitext(file_path)[1].lower()
        if file_ext not in valid_extensions:
            return False, f"Formato de imagen no válido. Use: {', '.join(valid_extensions)}"
        
        # Intentar abrir la imagen para verificar que es válida
        try:
            with Image.open(file_path) as img:
                img.verify()  # Verificar que la imagen no esté corrupta
            return True, "Imagen válida"
        except Exception as e:
            return False, f"La imagen está corrupta o no es válida: {str(e)}"
    
    def copy_image_to_local(self, source_path, game_name, image_type="game"):
        """Copiar imagen al directorio local del programa"""
        if not source_path or not os.path.exists(source_path):
            return None
        
        try:
            # Obtener extensión original
            file_ext = os.path.splitext(source_path)[1].lower()
            
            # Crear nombre único para evitar conflictos
            timestamp = str(time.time_ns())
            safe_game_name = "".join(c for c in game_name if c.isalnum() or c in (' ', '-', '_')).rstrip()
            safe_game_name = safe_game_name.replace(' ', '_')[:30]  # Limitar longitud
            
            new_filename = f"{safe_game_name}_{image_type}_{timestamp}{file_ext}"
            destination_path = os.path.join(self.images_dir, new_filename)
            
            # Copiar archivo
            import shutil
            shutil.copy2(source_path, destination_path)
            
            return destination_path
        except Exception as e:
            print(f"Error copiando imagen: {str(e)}")
            return None
    
    def create_default_image(self, width=250, height=280, text="Sin imagen"):
        """Crear imagen por defecto profesional con gradientes y diseño moderno"""
        try:
            # Crear imagen con gradiente elegante según el tema
            img = Image.new('RGB', (width, height), color='#2f3136')
            try:
                from PIL import ImageDraw, ImageFont
                draw = ImageDraw.Draw(img)
                
                # Crear gradiente vertical sutil
                if self.current_theme == 'light':
                    top_color = (240, 240, 245)
                    bottom_color = (220, 220, 230)
                    icon_color = (100, 100, 120)
                    text_color = (80, 80, 100)
                else:
                    top_color = (55, 60, 70)
                    bottom_color = (35, 40, 50)
                    icon_color = (150, 150, 170)
                    text_color = (200, 200, 220)
                
                # Dibujar gradiente
                for y in range(height):
                    blend_factor = y / height
                    r = int(top_color[0] * (1 - blend_factor) + bottom_color[0] * blend_factor)
                    g = int(top_color[1] * (1 - blend_factor) + bottom_color[1] * blend_factor)
                    b = int(top_color[2] * (1 - blend_factor) + bottom_color[2] * blend_factor)
                    draw.line([(0, y), (width, y)], fill=(r, g, b))
                
                # Dibujar ícono de juego grande centrado
                icon_size = min(width, height) // 4
                icon_x = width // 2
                icon_y = height // 2 - 20
                
                # Dibujar controlador de juego estilizado
                controller_width = icon_size
                controller_height = icon_size // 2
                controller_x = icon_x - controller_width // 2
                controller_y = icon_y - controller_height // 2
                
                # Cuerpo del controlador
                draw.rounded_rectangle(
                    [controller_x, controller_y, 
                     controller_x + controller_width, controller_y + controller_height],
                    radius=controller_height // 4,
                    fill=icon_color,
                    outline=(icon_color[0] + 30, icon_color[1] + 30, icon_color[2] + 30),
                    width=2
                )
                
                # Botones del controlador
                button_size = controller_height // 6
                for i in range(4):
                    btn_x = controller_x + controller_width // 3 + (i % 2) * button_size * 2
                    btn_y = controller_y + controller_height // 4 + (i // 2) * button_size * 2
                    draw.ellipse([btn_x, btn_y, btn_x + button_size, btn_y + button_size], 
                               fill=(icon_color[0] + 40, icon_color[1] + 40, icon_color[2] + 40))
                
                # D-pad
                dpad_size = controller_height // 5
                dpad_x = controller_x + controller_width // 6
                dpad_y = controller_y + controller_height // 3
                
                # Cruz del D-pad
                draw.rectangle([dpad_x + dpad_size//3, dpad_y, 
                              dpad_x + 2*dpad_size//3, dpad_y + dpad_size], 
                             fill=(icon_color[0] + 40, icon_color[1] + 40, icon_color[2] + 40))
                draw.rectangle([dpad_x, dpad_y + dpad_size//3, 
                              dpad_x + dpad_size, dpad_y + 2*dpad_size//3], 
                             fill=(icon_color[0] + 40, icon_color[1] + 40, icon_color[2] + 40))
                
                # Texto del nombre del juego
                try:
                    # Intentar fuentes más modernas
                    font_title = ImageFont.truetype("segoeui.ttf", 14)
                    font_subtitle = ImageFont.truetype("segoeui.ttf", 10)
                except:
                    try:
                        font_title = ImageFont.truetype("arial.ttf", 14)
                        font_subtitle = ImageFont.truetype("arial.ttf", 10)
                    except:
                        font_title = ImageFont.load_default()
                        font_subtitle = ImageFont.load_default()
                
                # Título principal
                title_bbox = draw.textbbox((0, 0), text, font=font_title)
                title_width = title_bbox[2] - title_bbox[0]
                title_x = (width - title_width) // 2
                title_y = icon_y + icon_size + 20
                
                draw.text((title_x, title_y), text, fill=text_color, font=font_title)
                
                # Subtítulo
                subtitle = "🎮 Imagen no disponible"
                subtitle_bbox = draw.textbbox((0, 0), subtitle, font=font_subtitle)
                subtitle_width = subtitle_bbox[2] - subtitle_bbox[0]
                subtitle_x = (width - subtitle_width) // 2
                subtitle_y = title_y + 25
                
                draw.text((subtitle_x, subtitle_y), subtitle, 
                         fill=(text_color[0] - 40, text_color[1] - 40, text_color[2] - 40), 
                         font=font_subtitle)
                
                # Marco decorativo sutil
                border_color = (icon_color[0] + 20, icon_color[1] + 20, icon_color[2] + 20)
                draw.rectangle([2, 2, width-3, height-3], outline=border_color, width=1)
                
            except ImportError:
                # Fallback si PIL no está completo
            
                pass
            
            return ImageTk.PhotoImage(img)
        except Exception as e:
            print(f"Error creando imagen por defecto: {str(e)}")
            return None
    
    def cleanup_unused_images(self):
        """Limpiar imágenes no utilizadas del directorio local"""
        if not os.path.exists(self.images_dir):
            return
        
        try:
            # Obtener todas las rutas de imágenes utilizadas actualmente
            used_images = set()
            for game in self.games:
                image_path = game.get('image_path', '')
                map_content = game.get('map_content', '')
                
                # Agregar imagen del juego si está en el directorio local
                if image_path and is_path_within(image_path, self.images_dir):
                    used_images.add(os.path.basename(image_path))
                
                # Agregar imagen del mapa si es de tipo imagen y está en el directorio local
                if (game.get('map_type') == 'image' and map_content and
                    is_path_within(map_content, self.images_dir)):
                    used_images.add(os.path.basename(map_content))
            
            # Obtener todas las imágenes en el directorio local
            local_images = set()
            for filename in os.listdir(self.images_dir):
                if filename.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.bmp')):
                    local_images.add(filename)
            
            # Eliminar imágenes no utilizadas
            unused_images = local_images - used_images
            for unused_image in unused_images:
                unused_path = os.path.join(self.images_dir, unused_image)
                try:
                    os.remove(unused_path)
                    print(f"Imagen no utilizada eliminada: {unused_image}")
                except Exception as e:
                    print(f"Error eliminando imagen {unused_image}: {str(e)}")
                    
        except Exception as e:
            print(f"Error durante la limpieza de imágenes: {str(e)}")
    
    def migrate_existing_games(self):
        """Migrar juegos existentes para usar el directorio local de imágenes"""
        changes_made = False
        
        for i, game in enumerate(self.games):
            try:
                # Migrar imagen del juego si no está en el directorio local
                image_path = game.get('image_path', '')
                if image_path and not image_path.startswith(self.images_dir) and os.path.exists(image_path):
                    new_image_path = self.copy_image_to_local(image_path, game['name'], "game")
                    if new_image_path and new_image_path != image_path:
                        self.games[i]['image_path'] = new_image_path
                        changes_made = True
                        print(f"Migrada imagen del juego '{game['name']}'")
                
                # Migrar imagen del mapa si es de tipo imagen y no está en el directorio local
                map_content = game.get('map_content', '')
                if (game.get('map_type') == 'image' and map_content and 
                    not map_content.startswith(self.images_dir) and os.path.exists(map_content)):
                    new_map_path = self.copy_image_to_local(map_content, game['name'], "map")
                    if new_map_path and new_map_path != map_content:
                        self.games[i]['map_content'] = new_map_path
                        changes_made = True
                        print(f"Migrada imagen del mapa del juego '{game['name']}'")
                
                # Añadir campo favorite si no existe
                if 'favorite' not in game:
                    self.games[i]['favorite'] = False
                    changes_made = True
                        
            except Exception as e:
                print(f"Error migrando juego '{game.get('name', 'Sin nombre')}': {str(e)}")
        
        # Guardar cambios si se hicieron migraciones
        if changes_made:
            if self.save_games():
                print("Migración completada")
    
    def validate_url(self, url):
        """Validar que la URL sea válida"""
        if not url:
            return False, "No se ha introducido ninguna URL"
        
        # Verificar que empiece con http:// o https://
        if not url.startswith(('http://', 'https://')):
            return False, "La URL debe comenzar con http:// o https://"
        
        # Validar formato básico de URL
        try:
            result = urllib.parse.urlparse(url)
            if not all([result.scheme, result.netloc]):
                return False, "Formato de URL no válido"
            return True, "URL válida"
        except Exception as e:
            return False, f"URL no válida: {str(e)}"
    
    def save_game(self, dialog):
        """Guardar juego nuevo con validaciones mejoradas"""
        name = self.game_name_var.get().strip()
        image_path = self.game_image_path.get().strip()
        map_type = self.map_type_var.get()
        map_content = self.map_content_var.get().strip()
        
        # Validación del nombre
        if not name:
            messagebox.showerror("Campo obligatorio", "El nombre del juego es obligatorio")
            return
        
        if len(name) < 2:
            messagebox.showerror("Nombre inválido", "El nombre del juego debe tener al menos 2 caracteres")
            return
        
        # Validación de la imagen del juego
        if not image_path:
            messagebox.showerror("Campo obligatorio", "Debe seleccionar una imagen para el juego")
            return
        
        is_valid_image, image_message = self.validate_image_file(image_path)
        if not is_valid_image:
            messagebox.showerror("Imagen inválida", f"Error en la imagen del juego:\n{image_message}")
            return
        
        # Validación del contenido del mapa
        if not map_content:
            messagebox.showerror("Campo obligatorio", "Debe especificar el contenido del mapa")
            return
        
        if map_type == "image":
            # Validar imagen del mapa
            is_valid_map_image, map_image_message = self.validate_image_file(map_content)
            if not is_valid_map_image:
                messagebox.showerror("Imagen del mapa inválida", f"Error en la imagen del mapa:\n{map_image_message}")
                return
        else:
            # Validar URL del iframe
            is_valid_url, url_message = self.validate_url(map_content)
            if not is_valid_url:
                messagebox.showerror("URL inválida", f"Error en la URL del mapa:\n{url_message}")
                return
        
        # Verificar que no existe ya un juego con el mismo nombre
        for existing_game in self.games:
            if existing_game['name'].lower() == name.lower():
                messagebox.showerror("Juego duplicado", f"Ya existe un juego llamado '{name}'")
                return
        
        # Copiar imagen del juego al directorio local
        local_image_path = self.copy_image_to_local(image_path, name, "game")
        if not local_image_path:
            messagebox.showerror("Error", "No se pudo copiar la imagen del juego")
            return
        
        # Copiar imagen del mapa si es de tipo imagen
        local_map_content = map_content
        if map_type == "image":
            local_map_content = self.copy_image_to_local(map_content, name, "map")
            if not local_map_content:
                messagebox.showerror("Error", "No se pudo copiar la imagen del mapa")
                return
        
        # Crear objeto juego
        game = {
            'name': name,
            'image_path': local_image_path,
            'map_type': map_type,
            'map_content': local_map_content,
            'favorite': False,
            'tasks': [],
            'description': self.game_description_var.get().strip() if hasattr(self, 'game_description_var') else '',
            'date_added': datetime.now().isoformat(),
            'total_play_time': 0
        }
        
        # Añadir a la lista
        self.games.append(game)
        
        # Guardar en archivo
        if not self.save_games():
            self.games.remove(game)
            return
        
        # Actualizar interfaz
        self.refresh_games_display()
        
        # Cerrar diálogo
        dialog.destroy()
        
        messagebox.showinfo(self.get_text('success'), self.get_text('game_saved'))
    
    def refresh_games_display(self):
        """Actualizar la visualización de juegos"""
        # Limpiar referencias a widgets destruidos
        self.game_card_widgets = {}
        
        # Actualizar contadores en botones de filtro
        self.update_filter_button_counters()
        # Limpiar frame scrollable
        for widget in self.scrollable_frame.winfo_children():
            widget.destroy()
        
        # Obtener juegos filtrados
        filtered_games = self.get_filtered_games()
        
        if not filtered_games:
            # Mostrar mensaje si no hay juegos (ya sea porque no hay juegos o por el filtro)
            if (
                self.favorites_filter == 'favorites'
                and not any(game.get('favorite', False) for game in self.games)
            ):
                message = self.get_text('no_favorites')
            elif not self.games:
                message = self.get_text('no_games') if hasattr(self, 'get_text') else "No hay juegos agregados"
            elif (
                self.favorites_filter == 'recent'
                and not any(game.get('last_opened_at') for game in self.games)
            ):
                message = self.get_text('no_recent_games')
            else:
                message = self.get_text('no_games_search')
            
            no_games_label = ttk.Label(self.scrollable_frame,
                                      text=message,
                                      style='Dark.TLabel',
                                      foreground=self.colors['text_secondary'],
                                      font=(self.ui_font_family, 13),
                                      justify='center')
            no_games_label.pack(pady=72, expand=True, anchor='center')
            return
        
        # Choose a column count from the actual game viewport, not the window width.
        row = 0
        col = 0

        viewport_width = self.canvas.winfo_width()
        if viewport_width <= 1:
            viewport_width = 294
        max_cols = max(1, viewport_width // 294)
        self.game_card_image_width = 238
        self.game_card_image_height = 268

        for c in range(getattr(self, '_game_grid_columns', 0)):
            self.scrollable_frame.grid_columnconfigure(c, weight=0, uniform='')
        for c in range(max_cols):
            self.scrollable_frame.grid_columnconfigure(c, weight=1, uniform='game-cards')
        self._game_grid_columns = max_cols
        
        for i, game in enumerate(filtered_games):
            self.create_game_card(self.scrollable_frame, game, row, col)
            
            col += 1
            if col >= max_cols:
                col = 0
                row += 1
        
        # Keep card rows at their natural height; the outer canvas handles vertical scrolling.
        for r in range(row + 1):
            self.scrollable_frame.grid_rowconfigure(r, weight=0)
    
    def get_filtered_games(self):
        """Obtener juegos filtrados con prioridad para favoritos"""
        if self.favorites_filter == 'recent':
            recent_games = [
                game for game in self.games
                if game.get('last_opened_at')
            ]

            def last_opened_timestamp(game):
                try:
                    return datetime.fromisoformat(game['last_opened_at']).timestamp()
                except (TypeError, ValueError, OSError, OverflowError):
                    return 0

            recent_games.sort(key=last_opened_timestamp, reverse=True)
            if (
                hasattr(self, 'search_var')
                and self.search_var
                and not getattr(self, 'is_placeholder_active', True)
            ):
                search_text = self.search_var.get().strip().casefold()
                if search_text:
                    recent_games = [
                        game for game in recent_games
                        if search_text in game.get('name', '').casefold()
                    ]
            return recent_games

        # Si estamos en modo "solo favoritos", mostrar solo esos
        if hasattr(self, 'favorites_filter') and self.favorites_filter == "favorites":
            filtered_games = [game for game in self.games if game.get('favorite', False)]
            
            # Aplicar búsqueda dentro de favoritos si hay texto
            if (hasattr(self, 'search_var') and self.search_var and 
                hasattr(self, 'is_placeholder_active') and not self.is_placeholder_active):
                
                search_text = self.search_var.get().strip().lower()
                if search_text:
                    filtered_games = [game for game in filtered_games 
                                    if search_text in game.get('name', '').lower()]
            
            return filtered_games
        
        # Modo "todos" con prioridad para favoritos
        all_games = self.games.copy()
        
        # Separar favoritos y no favoritos
        favorites = [game for game in all_games if game.get('favorite', False)]
        non_favorites = [game for game in all_games if not game.get('favorite', False)]
        
        # Si hay búsqueda activa
        if (hasattr(self, 'search_var') and self.search_var and 
            hasattr(self, 'is_placeholder_active') and not self.is_placeholder_active):
            
            search_text = self.search_var.get().strip().lower()
            if search_text:
                # Separar favoritos que coinciden y que no coinciden
                matching_favorites = [game for game in favorites 
                                    if search_text in game.get('name', '').lower()]
                non_matching_favorites = [game for game in favorites 
                                        if search_text not in game.get('name', '').lower()]
                
                # Solo no-favoritos que coinciden
                matching_non_favorites = [game for game in non_favorites 
                                        if search_text in game.get('name', '').lower()]
                
                # Orden: Favoritos que coinciden → Favoritos que no coinciden → No-favoritos que coinciden
                return matching_favorites + non_matching_favorites + matching_non_favorites
        
        # Sin búsqueda: Favoritos primero, luego el resto
        return favorites + non_favorites
    
    def create_rounded_image(self, image, size, radius=15):
        """Crear imagen con bordes redondeados"""
        image = image.resize(size, Image.Resampling.LANCZOS)
        
        mask = Image.new('L', size, 0)
        draw = ImageDraw.Draw(mask)
        draw.rounded_rectangle([(0, 0), size], radius=radius, fill=255)
        
        image.putalpha(mask)
        return image

    def create_game_card(self, parent, game, row, col):
        """Crear tarjeta de juego con diseño profesional y moderno"""
        main_container = tk.Frame(parent, bg=self.colors['bg_dark'])
        main_container.grid(row=row, column=col, padx=12, pady=12)

        card_frame = tk.Frame(
            main_container,
            bg=self.colors['bg_light'],
            highlightthickness=1,
            highlightbackground=self.colors['bg_medium'],
            highlightcolor=self.colors['accent'],
        )
        card_frame.pack(fill='both', expand=True)
        
        header_frame = tk.Frame(card_frame, bg=self.colors['bg_light'], height=56)
        header_frame.pack(fill='x', padx=0, pady=0)
        header_frame.pack_propagate(False)

        accent_bar = tk.Frame(header_frame, bg=self.colors['accent'], height=3)
        accent_bar.place(x=0, y=0, relwidth=1, height=3)
        
        name_label = tk.Label(header_frame, 
                             text=game['name'],
                             bg=self.colors['bg_light'],
                             fg=self.colors['text_primary'],
                             font=(self.ui_font_family, 11, 'bold'),
                             cursor='hand2',
                             anchor='center',
                             justify='center',
                             wraplength=max(120, getattr(self, 'game_card_image_width', 238) - 90))
        name_label.place(relx=0.5, rely=0.5, anchor='center', relwidth=1, relheight=1)
        name_label.bind("<Button-1>", lambda e, g=game: self.show_game_presentation(g))
        
        is_favorite = game.get('favorite', False)
        star_color = '#FFD700' if is_favorite else '#A0A0A0'
        star_text = '★' if is_favorite else '☆'
        
        favorite_star = tk.Label(header_frame,
                               text=star_text,
                               font=(self.ui_font_family, 16, 'bold'),
                               fg=star_color,
                               bg=self.colors['bg_light'],
                               cursor='hand2',
                               width=3)
        favorite_star.place(relx=1, rely=0.5, anchor='e', x=-8)
        
        if game['name'] not in self.game_card_widgets:
            self.game_card_widgets[game['name']] = {}
        self.game_card_widgets[game['name']]['favorite_star'] = favorite_star
        
        def on_star_enter(event):
            if game.get('favorite', False):
                favorite_star.config(fg='#FF8C00')
            else:
                favorite_star.config(fg='#FFD700')
        
        def on_star_leave(event):
            current_favorite = game.get('favorite', False)
            star_color = '#FFD700' if current_favorite else '#A0A0A0'
            favorite_star.config(fg=star_color)
        
        favorite_star.bind("<Enter>", on_star_enter)
        favorite_star.bind("<Leave>", on_star_leave)
        favorite_star.bind("<Button-1>", lambda e, g=game, star=favorite_star: self.toggle_favorite(g, star))
        
        image_container = tk.Frame(card_frame, bg=self.colors['bg_light'])
        image_container.pack(pady=(8, 2), padx=12)
        
        try:
            image = Image.open(game['image_path'])
            image_width = getattr(self, 'game_card_image_width', 238)
            image_height = getattr(self, 'game_card_image_height', 268)
            rounded_image = self.create_rounded_image(
                image, (image_width, image_height), radius=12
            )
            photo = ImageTk.PhotoImage(rounded_image)
            
            image_label = tk.Label(image_container, 
                                  image=photo, 
                                  bg=self.colors['bg_light'],
                                  cursor='hand2',
                                  bd=0,
                                  highlightthickness=0)
            image_label.image = photo
            image_label.pack(padx=1, pady=1)
            image_label.bind("<Button-1>", lambda e, g=game: self.show_game_presentation(g))
            
        except Exception as e:
            default_photo = self.create_default_image(238, 268, 
                                                    game['name'][:15] + "..." if len(game['name']) > 15 else game['name'])
            
            if default_photo:
                placeholder_label = tk.Label(image_container, 
                                            image=default_photo,
                                            bg=self.colors['bg_light'],
                                            cursor='hand2',
                                            bd=0,
                                            highlightthickness=0)
                placeholder_label.image = default_photo
            else:
                placeholder_label = tk.Label(image_container, 
                                            text="🎮\n" + self.get_text('no_image'),
                                            bg=self.colors['bg_medium'],
                                            fg=self.colors['text_muted'],
                                            font=(self.ui_font_family, 18),
                                            width=max(16, image_width // 8),
                                            height=max(10, image_height // 16),
                                            bd=0,
                                            highlightthickness=0)
            
            placeholder_label.pack(padx=1, pady=1)
            placeholder_label.bind("<Button-1>", lambda e, g=game: self.show_game_presentation(g))
        
        buttons_frame = tk.Frame(card_frame, bg=self.colors['bg_light'])
        buttons_frame.pack(fill='x', padx=12, pady=(8, 12))
        
        edit_button = tk.Button(buttons_frame, 
                               text=self.get_text('edit_game'),
                               bg=self.colors['bg_medium'],
                               fg=self.colors['text_primary'],
                               font=(self.ui_font_family, 9, 'bold'),
                               relief='flat',
                               bd=0,
                               borderwidth=0,
                               highlightthickness=0,
                               overrelief='flat',
                               cursor='hand2',
                               pady=10,
                               activebackground=self.colors['accent'],
                               activeforeground='#0b1020',
                               command=lambda g=game: self.edit_game(g))
        edit_button.pack(side='left', fill='x', expand=True, padx=(0, 6))
        
        delete_button = tk.Button(buttons_frame, 
                                 text=self.get_text('delete_game'),
                                 bg=self.colors['bg_medium'],
                                 fg=self.colors['text_primary'],
                                 font=(self.ui_font_family, 9, 'bold'),
                                 relief='flat',
                                 bd=0,
                                 borderwidth=0,
                                 highlightthickness=0,
                                 overrelief='flat',
                                 cursor='hand2',
                                 pady=10,
                                 activebackground=self.colors['danger'],
                                 activeforeground='white',
                                 command=lambda g=game: self.delete_game(g))
        delete_button.pack(side='right', fill='x', expand=True, padx=(6, 0))
        
        def on_edit_enter(event):
            edit_button.config(bg=self.colors['accent'], fg='#0b1020')
        
        def on_edit_leave(event):
            edit_button.config(bg=self.colors['bg_medium'], fg=self.colors['text_primary'])
            
        def on_delete_enter(event):
            delete_button.config(bg=self.colors['danger'])
        
        def on_delete_leave(event):
            delete_button.config(bg=self.colors['bg_medium'])
        
        edit_button.bind("<Enter>", on_edit_enter)
        edit_button.bind("<Leave>", on_edit_leave)
        delete_button.bind("<Enter>", on_delete_enter)
        delete_button.bind("<Leave>", on_delete_leave)
        
        self.setup_hover_effects_enhanced(
            card_frame,
            name_label,
            image_container,
            accent_bar,
        )
    
    def toggle_favorite(self, game, favorite_star=None):
        """Alternar estado de favorito de un juego con efectos visuales"""
        # Cambiar estado de favorito
        current_favorite = game.get('favorite', False)
        game['favorite'] = not current_favorite
        
        # Guardar cambios
        if not self.save_games():
            game['favorite'] = current_favorite
            return
        
        # Actualizar la estrella visualmente
        star_color = '#FFD700' if game['favorite'] else '#A0A0A0'
        star_text = '★' if game['favorite'] else '☆'
        
        # Actualizar el widget que se pasó (puede ser de tarjeta o presentación)
        stars_to_animate = []
        if favorite_star:
            favorite_star.config(fg=star_color, text=star_text)
            stars_to_animate.append(favorite_star)
        
        # Sincronizar con la tarjeta del juego si existe en el diccionario
        if game['name'] in self.game_card_widgets:
            card_star = self.game_card_widgets[game['name']].get('favorite_star')
            if card_star:
                card_star.config(fg=star_color, text=star_text)
                if card_star not in stars_to_animate:
                    stars_to_animate.append(card_star)

        for star in stars_to_animate:
            self.animate_favorite_star(star, game['favorite'], star_color)
        
        # Actualizar visualización solo si estamos filtrando por favoritos
        # De lo contrario, el juego seguirá visible en la lista
        if hasattr(self, 'favorites_filter') and self.favorites_filter == "favorites":
            self.refresh_games_display()
        
        # Actualizar contadores en botones de filtro si existen
        self.update_filter_button_counters()

    def animate_favorite_star(self, favorite_star, is_favorite, final_color):
        """Give the favorite toggle a brief pulse without changing its final size."""
        try:
            original_font = favorite_star.cget('font')
            font = tkFont.Font(root=self.root, font=original_font)
            font_info = font.actual()
            family = font_info['family']
            base_size = abs(int(font_info['size']))
            weight = font_info['weight']
        except tk.TclError:
            return

        pulse_color = '#FFD700' if is_favorite else '#FF8C00'
        frames = (
            (base_size + 5, pulse_color),
            (base_size + 2, pulse_color),
            (base_size, final_color),
        )

        def show_frame(index):
            if not favorite_star.winfo_exists():
                return
            if index == len(frames):
                favorite_star.config(font=original_font, fg=final_color)
                return

            size, color = frames[index]
            favorite_star.config(
                font=(family, size, weight),
                fg=color,
            )
            self.root.after(70, lambda: show_frame(index + 1))

        show_frame(0)
    
    def show_temporary_message(self, message, is_favorite):
        """Mostrar mensaje temporal de feedback al usuario"""
        # Crear ventana temporal (invisible inicialmente)
        temp_window = tk.Toplevel(self.root)
        temp_window.withdraw()
        temp_window.title("")
        temp_window.geometry("300x80")
        temp_window.resizable(False, False)
        temp_window.transient(self.root)
        
        # Configurar colores según si es favorito o no
        bg_color = '#4CAF50' if is_favorite else '#FF9800'  # Verde para agregar, naranja para quitar
        
        temp_window.configure(bg=bg_color)
        
        # Mensaje
        label = tk.Label(temp_window, 
                        text=message,
                        bg=bg_color,
                        fg='white',
                        font=('Segoe UI', 10, 'bold'),
                        wraplength=280)
        label.pack(expand=True)
        
        # Quitar decoraciones de ventana
        temp_window.overrideredirect(True)
        
        # Centrar la ventana
        temp_window.update_idletasks()
        x = (temp_window.winfo_screenwidth() // 2) - (300 // 2)
        y = (temp_window.winfo_screenheight() // 2) - (80 // 2)
        temp_window.geometry(f"300x80+{x}+{y}")
        
        # Mostrar la ventana después de estar lista
        temp_window.deiconify()
        
        # Auto-cerrar después de 2 segundos
        temp_window.after(2000, temp_window.destroy)
    
    def update_filter_button_counters(self):
        """Actualizar el estado visual de los iconos de navegación."""
        self._refresh_filter_button_styles()
        self._refresh_profile_view()

    def record_game_opened(self, game):
        """Persist the timestamp used to order recently opened games."""
        previous_last_opened = game.get('last_opened_at')
        game['last_opened_at'] = datetime.now().astimezone().isoformat(timespec='seconds')
        if not self.save_games():
            if previous_last_opened is None:
                game.pop('last_opened_at', None)
            else:
                game['last_opened_at'] = previous_last_opened
            return False
        self.update_filter_button_counters()
        if self.favorites_filter == 'recent':
            self.refresh_games_display()
        return True
    
    def show_game_presentation(self, game):
        """Mostrar ventana de presentación del juego con opciones de abrir mapa o guía"""
        self.record_game_opened(game)

        presentation_window = tk.Toplevel(self.root)
        presentation_window.withdraw()
        presentation_window.transient(self.root)
        presentation_window.title(game['name'])
        presentation_window.resizable(True, True)
        
        self.apply_window_icon(presentation_window)
        presentation_window.configure(bg=self.colors['bg_dark'])
        
        style = ttk.Style()
        style.configure(
            "Presentation.Horizontal.TProgressbar",
            background=self.colors['accent'],
            troughcolor=self.colors['bg_dark'],
            borderwidth=0,
            lightcolor=self.colors['accent'],
            darkcolor=self.colors['accent'],
            relief='flat'
        )
        
        _, _, monitor_width, monitor_height = get_primary_monitor_bounds(presentation_window)
        requested_width = min(1150, max(800, monitor_width - 80))
        requested_height = min(750, max(600, monitor_height - 100))
        _, _, window_width, window_height = center_window_on_primary_monitor(
            presentation_window, requested_width, requested_height
        )
        presentation_window.minsize(min(900, window_width), min(620, window_height))
        
        main_frame = tk.Frame(presentation_window, bg=self.colors['bg_dark'])
        main_frame.pack(fill='both', expand=True, padx=28, pady=24)
        
        content_frame = tk.Frame(main_frame, bg=self.colors['bg_dark'])
        content_frame.pack(fill='both', expand=True, pady=(0, 18))
        
        left_panel = tk.Frame(
            content_frame,
            bg=self.colors['bg_dark'],
            padx=10,
            pady=8,
        )
        left_panel.pack(side='left', fill='y', expand=False, padx=(0, 20))
        
        image_label = None
        last_height = [0]
        
        def update_image_size(event=None):
            """Actualizar tamaño de imagen según el tamaño de la ventana"""
            if image_label is None or not hasattr(image_label, 'winfo_exists') or not image_label.winfo_exists():
                return
            
            window_height = presentation_window.winfo_height()
            if window_height < 100:
                return
            
            if abs(window_height - last_height[0]) < 30:
                return
            
            last_height[0] = window_height
            max_img_height = int((window_height - 120) * 0.9)
            aspect_ratio = 220 / 290
            img_height = min(290, max(150, max_img_height))
            img_width = int(img_height * aspect_ratio)
            
            try:
                original_image = Image.open(game['image_path'])
                resized_image = original_image.resize((img_width, img_height), Image.Resampling.LANCZOS)
                new_photo = ImageTk.PhotoImage(resized_image)
                image_label.config(image=new_photo)
                image_label.image = new_photo
            except Exception:
                pass
        
        try:
            def create_rounded_image_with_border(image_path, width, height, border_size=3, corner_radius=15):
                """Crear imagen con esquinas redondeadas y marco"""
                image = Image.open(image_path)
                image = image.resize((width, height), Image.Resampling.LANCZOS)
                
                border_color = self.colors.get('accent', '#4a7fd7')
                border_rgb = tuple(int(border_color[i:i+2], 16) for i in (1, 3, 5))
                
                bordered_img = Image.new('RGB', 
                    (width + border_size * 2, height + border_size * 2), 
                    border_rgb)
                bordered_img.paste(image, (border_size, border_size))
                
                mask = Image.new('L', bordered_img.size, 0)
                draw = ImageDraw.Draw(mask)
                draw.rounded_rectangle(
                    [(0, 0), bordered_img.size],
                    radius=corner_radius,
                    fill=255
                )
                
                rounded_img = Image.new('RGBA', bordered_img.size)
                rounded_img.paste(bordered_img, (0, 0))
                rounded_img.putalpha(mask)
                
                return rounded_img
            
            rounded_image = create_rounded_image_with_border(
                game['image_path'], 220, 290, border_size=0, corner_radius=15
            )
            photo = ImageTk.PhotoImage(rounded_image)
            
            image_frame = tk.Frame(
                left_panel,
                bg=self.colors['accent'],
                padx=2,
                pady=2,
            )
            image_frame.pack(pady=(0, 16))
            
            image_label = tk.Label(
                image_frame,
                image=photo,
                bg=self.colors['accent'],
                highlightthickness=0,
                highlightcolor=self.colors['accent'],
                highlightbackground=self.colors['bg_medium']
            )
            image_label.image = photo
            image_label.pack()
            
            if game.get('description', '').strip():
                description_label = tk.Label(
                    left_panel,
                    text=game.get('description', ''),
                    font=('Segoe UI', 10),
                    fg=self.colors['text_muted'],
                    bg=self.colors['bg_dark'],
                    wraplength=220,
                    justify='left'
                )
                description_label.pack(fill='x', pady=(0, 4))
            
            presentation_window.bind('<Configure>', update_image_size)
            
        except Exception as e:
            placeholder_label = tk.Label(
                left_panel,
                text="🎮",
                font=('Segoe UI', 60),
                bg=self.colors['bg_light'],
                fg=self.colors['text_muted']
            )
            placeholder_label.pack(pady=(0, 20), expand=True)
        
        right_panel = tk.Frame(
            content_frame,
            bg=self.colors['bg_dark'],
            padx=12,
            pady=12,
        )
        right_panel.pack(side='left', fill='both', expand=True)
        
        title_frame = tk.Frame(right_panel, bg=self.colors['bg_dark'])
        title_frame.pack(fill='x', pady=(0, 12))

        game_title_frame = tk.Frame(title_frame, bg=self.colors['bg_dark'])
        game_title_frame.pack(fill='x')

        title_group = tk.Frame(game_title_frame, bg=self.colors['bg_dark'])
        title_group.pack(anchor='center')
        
        title_label = tk.Label(
            title_group,
            text=game['name'],
            font=('Segoe UI', 30, 'bold'),
            fg=self.colors['text_primary'],
            bg=self.colors['bg_dark'],
            wraplength=max(400, window_width - 500),
            justify='center',
            anchor='center',
        )
        title_label.pack(side='left')
        
        is_favorite = game.get('favorite', False)
        star_color = '#FFD700' if is_favorite else '#B0B0B0'
        star_text = '★' if is_favorite else '☆'
        
        favorite_star = tk.Label(
            title_group,
            text=star_text,
            font=('Segoe UI', 21, 'bold'),
            fg=star_color,
            bg=self.colors['bg_dark'],
            cursor='hand2',
        )
        favorite_star.pack(side='left', padx=(8, 0))
        
        def on_star_enter(event):
            if game.get('favorite', False):
                favorite_star.config(fg='#FF6B35', text='★')
            else:
                favorite_star.config(fg='#FFD700', text='★')
        
        def on_star_leave(event):
            current_favorite = game.get('favorite', False)
            star_color = '#FFD700' if current_favorite else '#B0B0B0'
            star_text = '★' if current_favorite else '☆'
            favorite_star.config(fg=star_color, text=star_text)
        
        favorite_star.bind("<Enter>", on_star_enter)
        favorite_star.bind("<Leave>", on_star_leave)
        favorite_star.bind("<Button-1>", lambda e, g=game, star=favorite_star: self.toggle_favorite(g, star))
        
        if 'date_added' in game:
            try:
                date_obj = datetime.fromisoformat(game['date_added'])
                formatted_date = date_obj.strftime('%d/%m/%Y')
                date_label = tk.Label(
                    right_panel,
                    text=f"{self.get_text('added_date')}: {formatted_date}",
                    font=('Segoe UI', 10),
                    fg=self.colors['text_muted'],
                    bg=self.colors['bg_dark']
                )
                date_label.pack(anchor='center', pady=(0, 18))
            except Exception:
                pass
        
        def add_task():
            add_task_window = tk.Toplevel(presentation_window)
            add_task_window.title(self.get_text('new_objective'))
            add_task_window.configure(bg=self.colors['bg_dark'])
            add_task_window.resizable(False, False)
            add_task_window.transient(presentation_window)
            
            self.apply_window_icon(add_task_window)
            
            _, _, dialog_width, dialog_height = center_window_on_primary_monitor(
                add_task_window, 480, 230
            )
            add_task_window.minsize(dialog_width, dialog_height)
            
            content_frame_task = tk.Frame(add_task_window, bg=self.colors['bg_dark'])
            content_frame_task.pack(fill='both', expand=True, padx=26, pady=24)
            
            label = tk.Label(
                content_frame_task,
                text=self.get_text('write_objective'),
                font=('Segoe UI', 10),
                fg=self.colors['text_primary'],
                bg=self.colors['bg_dark']
            )
            label.pack(anchor='w', pady=(0, 10))
            
            entry = tk.Entry(
                content_frame_task,
                font=('Segoe UI', 10),
                bg=self.colors['bg_medium'],
                fg=self.colors['text_primary'],
                insertbackground=self.colors['accent'],
                relief='flat',
                bd=1
            )
            entry.pack(fill='x', pady=(0, 8), ipady=5)
            entry.focus()
            
            buttons_frame_task = tk.Frame(content_frame_task, bg=self.colors['bg_dark'])
            buttons_frame_task.pack(fill='x', pady=(12, 0))
            
            def save_task():
                task_text = entry.get().strip()
                if task_text:
                    if 'tasks' not in game:
                        game['tasks'] = []
                    game['tasks'].append({'text': task_text, 'done': False})
                    if not self.save_games():
                        game['tasks'].pop()
                        return
                    refresh_tasks_display()
                    add_task_window.destroy()
            
            def on_cancel():
                add_task_window.destroy()
            
            save_btn = tk.Button(
                buttons_frame_task,
                text=self.get_text('save'),
                font=('Segoe UI', 10, 'bold'),
                fg='white',
                bg=self.colors['accent'],
                relief='flat',
                cursor='hand2',
                bd=0,
                borderwidth=0,
                highlightthickness=0,
                overrelief='flat',
                command=save_task
            )
            save_btn.pack(side='right', padx=(8, 0), ipadx=10, ipady=5)
            
            cancel_btn = tk.Button(
                buttons_frame_task,
                text=self.get_text('cancel'),
                font=('Segoe UI', 10, 'bold'),
                fg=self.colors['text_primary'],
                bg=self.colors['bg_medium'],
                relief='flat',
                cursor='hand2',
                bd=0,
                borderwidth=0,
                highlightthickness=0,
                overrelief='flat',
                command=on_cancel
            )
            cancel_btn.pack(side='right', padx=5, ipadx=10, ipady=5)
            
            self._add_hover_effect(save_btn, self.colors['accent'], 
                                 self.colors.get('accent_hover', '#5b7fde'))
            self._add_hover_effect(cancel_btn, self.colors['bg_medium'], 
                                 self.colors.get('bg_light', '#505050'))
            
            entry.bind('<Return>', lambda e: save_task())
            add_task_window.bind('<Escape>', lambda e: on_cancel())
            add_task_window.grab_set()
            entry.focus_set()
        
        tasks_header_frame = tk.Frame(right_panel, bg=self.colors['bg_dark'])
        tasks_header_frame.pack(fill='x', pady=(8, 12))
        
        tasks_label = tk.Label(
            tasks_header_frame,
            text=self.get_text('objectives').upper(),
            font=('Segoe UI', 15, 'bold'),
            fg=self.colors['text_primary'],
            bg=self.colors['bg_dark'],
            anchor='center',
        )
        tasks_label.place(relx=0.5, rely=0.5, anchor='center')
        
        add_task_button = tk.Button(
            tasks_header_frame,
            text="+",
            font=('Segoe UI', 10, 'bold'),
            fg=(
                self.colors['text_primary']
                if self.current_theme == 'light'
                else self.colors['bg_dark']
            ),
            bg=self.colors['accent'],
            relief='flat',
            cursor='hand2',
            bd=0,
            borderwidth=0,
            highlightthickness=0,
            overrelief='flat',
            activebackground=self.colors['accent_hover'],
            activeforeground=(
                self.colors['text_primary']
                if self.current_theme == 'light'
                else self.colors['bg_dark']
            ),
            padx=8,
            pady=2,
            command=add_task
        )
        add_task_button.pack(side='right', padx=(12, 0))
        
        self._add_hover_effect(add_task_button, self.colors['accent'], 
                             self.colors.get('accent_hover', '#5b7fde'))
        
        progress_frame = tk.Frame(right_panel, bg=self.colors['bg_dark'])
        progress_frame.pack(fill='x', pady=(0, 16))
        
        progress_bar = tk.Canvas(
            progress_frame,
            height=7,
            bg=self.colors['bg_dark'],
            highlightthickness=0,
        )
        progress_bar.pack(fill='x', padx=0)
        progress_track = progress_bar.create_rectangle(
            0, 0, 1, 7,
            fill=self.colors['bg_dark'],
            outline='',
        )
        progress_value = progress_bar.create_rectangle(
            0, 0, 0, 7,
            fill=self.colors['accent'],
            outline='',
        )

        def render_progress(value):
            width = max(1, progress_bar.winfo_width())
            progress_bar.coords(progress_track, 0, 0, width, 7)
            progress_bar.coords(progress_value, 0, 0, width * value / 100, 7)

        progress_bar.bind(
            '<Configure>',
            lambda event: render_progress(
                int(progress_bar.coords(progress_value)[2] / max(1, event.width) * 100)
                if progress_bar.coords(progress_value) else 0
            ),
        )
        
        progress_label = tk.Label(
            progress_frame,
            text="0/0 (0%)",
            font=('Segoe UI', 9),
            fg=self.colors['text_muted'],
            bg=self.colors['bg_dark']
        )
        progress_label.pack(anchor='e', padx=2, pady=(2, 0))
        
        tasks_frame = tk.Frame(right_panel, bg=self.colors['bg_dark'])
        tasks_frame.pack(fill='both', expand=True, padx=0, pady=(0, 4))
        
        canvas = tk.Canvas(tasks_frame, bg=self.colors['bg_dark'], highlightthickness=0, cursor='arrow')
        scrollbar = ttk.Scrollbar(tasks_frame, orient='vertical', command=canvas.yview)
        scrollable_frame = tk.Frame(canvas, bg=self.colors['bg_dark'])
        
        def on_frame_configure(e):
            canvas.configure(scrollregion=canvas.bbox('all'))
            update_scrollbar_visibility()
        
        def on_canvas_configure(e):
            canvas.itemconfig(canvas_window, width=e.width)
            update_scrollbar_visibility()
        
        def update_scrollbar_visibility():
            scrollbar.pack_forget()
        
        scrollable_frame.bind('<Configure>', on_frame_configure)
        
        canvas_window = canvas.create_window((0, 0), window=scrollable_frame, anchor='nw')
        canvas.bind('<Configure>', on_canvas_configure)
        canvas.configure(yscrollcommand=scrollbar.set)
        
        def _on_mousewheel(event):
            try:
                if canvas.bbox('all') is None:
                    return "break"
                
                canvas_height = canvas.winfo_height()
                scroll_region_height = canvas.bbox('all')[3] - canvas.bbox('all')[1]
                
                if scroll_region_height > canvas_height:
                    canvas.yview_scroll(int(-1*(event.delta/120)), "units")
                
                return "break"
            except:
                return "break"
        
        def _bind_mousewheel_recursive(widget):
            widget.bind('<MouseWheel>', _on_mousewheel)
            for child in widget.winfo_children():
                _bind_mousewheel_recursive(child)
        
        canvas.bind('<MouseWheel>', _on_mousewheel)
        scrollable_frame.bind('<MouseWheel>', _on_mousewheel)
        
        canvas.pack(side='left', fill='both', expand=True)
        
        task_checkboxes = {}
        
        def update_progress_and_checkboxes():
            total_tasks = len(game.get('tasks', []))
            completed_tasks = sum(1 for task in game.get('tasks', []) if task.get('done', False))
            progress_percentage = int((completed_tasks / total_tasks * 100)) if total_tasks > 0 else 0
            render_progress(progress_percentage)
            progress_label.config(text=f"{completed_tasks}/{total_tasks} ({progress_percentage}%)")
            
            for idx, task in enumerate(game.get('tasks', [])):
                if idx in task_checkboxes:
                    indicator, checkbox = task_checkboxes[idx]
                    is_done = task.get('done', False)
                    indicator.delete('all')
                    indicator.create_oval(
                        2, 2, 19, 19,
                        outline=self.colors['accent'] if is_done else self.colors['text_muted'],
                        width=2,
                        fill=self.colors['accent'] if is_done else self.colors['bg_dark'],
                    )
                    if is_done:
                        indicator.create_line(6, 10, 9, 13, fill=self.colors['bg_dark'], width=2)
                        indicator.create_line(9, 13, 15, 7, fill=self.colors['bg_dark'], width=2)
                        checkbox.config(fg=self.colors['text_muted'], font=('Segoe UI', 10, 'overstrike'))
                    else:
                        checkbox.config(fg=self.colors['text_primary'], font=('Segoe UI', 10))
        
        def refresh_tasks_display():
            for widget in scrollable_frame.winfo_children():
                widget.destroy()
            task_checkboxes.clear()
            
            if not game.get('tasks', []):
                no_tasks_label = tk.Label(
                    scrollable_frame,
                    text=self.get_text('no_objectives'),
                    font=('Segoe UI', 11),
                    fg=self.colors['text_muted'],
                    bg=self.colors['bg_dark'],
                    pady=24,
                )
                no_tasks_label.pack(fill='x', padx=12, pady=20)
            else:
                for idx, task in enumerate(game.get('tasks', [])):
                    task_item_frame = tk.Frame(
                        scrollable_frame,
                        bg=self.colors['bg_light'],
                        highlightthickness=1,
                        highlightbackground=self.colors['bg_medium'],
                    )
                    task_item_frame.pack(fill='x', expand=True, padx=8, pady=4)

                    left_container = tk.Frame(task_item_frame, bg=self.colors['bg_light'])
                    left_container.pack(side='left', fill='both', expand=True, padx=12, pady=11)

                    indicator = tk.Canvas(
                        left_container,
                        width=21,
                        height=21,
                        bg=self.colors['bg_light'],
                        highlightthickness=0,
                        cursor='hand2',
                    )
                    indicator.pack(side='left', padx=(0, 12))

                    checkbox = tk.Label(
                        left_container,
                        text=task.get('text', ''),
                        font=('Segoe UI', 10),
                        fg=self.colors['text_muted'] if task.get('done') else self.colors['text_primary'],
                        bg=self.colors['bg_light'],
                        anchor='w',
                        justify='left',
                        wraplength=520,
                        cursor='hand2',
                    )
                    checkbox.pack(side='left', fill='x', expand=True)

                    def toggle_task(task_idx=idx):
                        previous_value = game['tasks'][task_idx].get('done', False)
                        game['tasks'][task_idx]['done'] = not previous_value
                        if not self.save_games():
                            game['tasks'][task_idx]['done'] = previous_value
                            return
                        update_progress_and_checkboxes()

                    indicator.bind('<Button-1>', lambda event, action=toggle_task: action())
                    checkbox.bind('<Button-1>', lambda event, action=toggle_task: action())

                    task_checkboxes[idx] = (indicator, checkbox)
                    
                    right_container = tk.Frame(task_item_frame, bg=self.colors['bg_light'])
                    right_container.pack(side='right', padx=5, pady=5)
                    
                    delete_btn = tk.Button(
                        right_container,
                        text="✕",
                        font=('Segoe UI', 10, 'bold'),
                        bg=self.colors['bg_light'],
                        fg=self.colors['danger'],
                        relief='flat',
                        bd=0,
                        borderwidth=0,
                        highlightthickness=0,
                        overrelief='flat',
                        activebackground=self.colors['bg_light'],
                        activeforeground=self.colors['danger'],
                        cursor='hand2',
                        padx=4,
                        pady=0,
                        command=lambda t_idx=idx: delete_task(t_idx)
                    )
                    delete_btn.pack()

                    def set_task_hover(event, row=task_item_frame, hovered=True):
                        row.configure(
                            highlightbackground=(
                                self.colors['accent'] if hovered else self.colors['bg_medium']
                            )
                        )

                    for item in (
                        task_item_frame,
                        left_container,
                        indicator,
                        checkbox,
                        right_container,
                        delete_btn,
                    ):
                        item.bind('<Enter>', set_task_hover)
                        item.bind(
                            '<Leave>',
                            lambda event, row=task_item_frame: row.configure(
                                highlightbackground=self.colors['bg_medium']
                            ),
                        )

                    delete_btn.bind(
                        '<Enter>',
                        lambda event, button=delete_btn: button.configure(
                            bg=self.colors['bg_light'],
                            fg=self.blend_colors(
                                self.colors['danger'], '#ffffff', 0.75
                            ),
                        ),
                        add='+',
                    )
                    delete_btn.bind(
                        '<Leave>',
                        lambda event, button=delete_btn: button.configure(
                            bg=self.colors['bg_light'],
                            fg=self.colors['danger'],
                        ),
                        add='+',
                    )

                update_progress_and_checkboxes()
            
            total_tasks = len(game.get('tasks', []))
            completed_tasks = sum(1 for task in game.get('tasks', []) if task.get('done', False))
            progress_percentage = int((completed_tasks / total_tasks * 100)) if total_tasks > 0 else 0
            
            render_progress(progress_percentage)
            progress_label.config(text=f"{completed_tasks}/{total_tasks} ({progress_percentage}%)")
            
            _bind_mousewheel_recursive(scrollable_frame)
        
        def delete_task(task_idx):
            if 'tasks' in game and task_idx < len(game['tasks']):
                removed_task = game['tasks'].pop(task_idx)
                if not self.save_games():
                    game['tasks'].insert(task_idx, removed_task)
                    return
                refresh_tasks_display()
        
        refresh_tasks_display()
        
        buttons_frame = tk.Frame(
            main_frame,
            bg=self.colors['bg_dark'],
        )
        buttons_frame.pack(fill='x', side='bottom', pady=(8, 0))
        
        center_buttons = tk.Frame(buttons_frame, bg=self.colors['bg_dark'])
        center_buttons.pack(side='right')
        
        button_style = {
            'font': ('Segoe UI', 11, 'bold'),
            'fg': (
                self.colors['text_primary']
                if self.current_theme == 'light'
                else self.colors['bg_dark']
            ),
            'relief': 'flat',
            'cursor': 'hand2',
            'pady': 11,
            'padx': 22,
            'bd': 0,
            'borderwidth': 0,
            'highlightthickness': 0,
            'overrelief': 'flat',
        }
        
        open_map_button = tk.Button(
            center_buttons,
            text=self.get_text('view_map'),
            bg=self.colors['accent'],
            **button_style,
            command=lambda: self.on_presentation_map_click(presentation_window, game)
        )
        open_map_button.pack(side='left', padx=(0, 15))
        
        close_button = tk.Button(
            center_buttons,
            text=self.get_text('close'),
            bg=self.colors['bg_medium'],
            font=('Segoe UI', 11, 'bold'),
            fg=self.colors['text_primary'],
            relief='flat',
            cursor='hand2',
            pady=11,
            padx=22,
            bd=0,
            borderwidth=0,
            highlightthickness=0,
            overrelief='flat',
            command=presentation_window.destroy
        )
        close_button.pack(side='left')
        
        self._add_hover_effect(open_map_button, self.colors['accent'], 
                             self.colors.get('accent_hover', '#5b7fde'))
        self._add_hover_effect(
            close_button,
            self.colors['bg_medium'],
            self.colors['bg_dark'],
        )
        
        def on_presentation_mousewheel(event):
            try:
                widget_at_cursor = presentation_window.winfo_containing(event.x_root, event.y_root)
                if widget_at_cursor is not None:
                    for w in [canvas, scrollable_frame] + list(scrollable_frame.winfo_children()):
                        if w == widget_at_cursor or w.winfo_containing(event.x_root, event.y_root) == w:
                            return "break"
                return "break"
            except:
                pass
        
        presentation_window.bind('<MouseWheel>', on_presentation_mousewheel)
        
        presentation_window.deiconify()
        presentation_window.wait_visibility()
        presentation_window.grab_set()
    
    def get_map_type_label(self, map_type):
        """Obtener etiqueta legible para el tipo de mapa"""
        map_types = {
            'local': self.get_text('map_type_local') if hasattr(self, 'get_text') else 'Mapa Local',
            'web': self.get_text('map_type_web') if hasattr(self, 'get_text') else 'Guía Web',
            'image': self.get_text('map_type_image') if hasattr(self, 'get_text') else 'Mapa de Imagen'
        }
        return map_types.get(map_type, 'Tipo Desconocido')
    
    def _add_hover_effect(self, button, normal_color, hover_color):
        """Agregar efecto hover a un botón"""
        def on_enter(event):
            button.config(bg=hover_color)
        def on_leave(event):
            button.config(bg=normal_color)
        button.bind("<Enter>", on_enter)
        button.bind("<Leave>", on_leave)
    
    def on_presentation_map_click(self, presentation_window, game):
        """Manejar clic en botón de abrir mapa desde presentación"""
        self._close_presentation_and_open_map(presentation_window, game)
    
    def on_presentation_guide_click(self, presentation_window, game):
        """Manejar clic en botón de abrir guía desde presentación"""
        self._close_presentation_and_open_map(presentation_window, game)

    def _close_presentation_and_open_map(self, presentation_window, game):
        """Liberar la captura modal antes de cambiar de Tk a la ventana GTK."""
        try:
            if presentation_window.grab_current() == presentation_window:
                presentation_window.grab_release()
        except tk.TclError:
            pass

        presentation_window.destroy()
        self.root.after_idle(lambda: self.open_game_map(game))

    def open_game_map(self, game):
        """Abrir ventana con el mapa del juego"""
        print(f"Abriendo mapa para {game['name']} - Tipo: {game['map_type']}")  # Debug
        
        if game['map_type'] == 'image':
            # Para imágenes, crear ventana tkinter normal
            map_window = tk.Toplevel(self.root)
            map_window.transient(self.root)
            map_window.title(f"{self.get_text('map_window_title')} - {game['name']}")
            center_window_on_primary_monitor(map_window, 1000, 700)
            map_window.configure(bg=self.colors['bg_dark'])
            
            # Configurar icono de la ventana del mapa
            self.apply_window_icon(map_window)
            
            self.show_image_map(map_window, game)
        else:
            # Para mapas web, ir directamente a webview sin crear ventana tkinter
            self.show_iframe_map_direct(game)
    
    def show_iframe_map_direct(self, game):
        """Abrir el mapa con el motor WebKitGTK nativo, no con el navegador externo."""
        try:
            import webview

            monitor_x, monitor_y, monitor_width, monitor_height = get_primary_monitor_bounds(self.root)
            window_width = min(1000, monitor_width)
            window_height = min(700, monitor_height)
            window_x = monitor_x + (monitor_width - window_width) // 2
            window_y = monitor_y + (monitor_height - window_height) // 2
            web_window = webview.create_window(
                title=f"{self.get_text('map_window_title')} - {game['name']}",
                url=game['map_content'],
                width=window_width,
                height=window_height,
                x=window_x,
                y=window_y,
                resizable=True,
                minimized=False,
                on_top=False,
                shadow=True,
                text_select=True,
                focus=True
            )

            if sys.platform.startswith('linux'):
                from gi.repository import GLib

                def focus_webview():
                    native_window = web_window.native
                    if native_window is None:
                        return False

                    icon_path = resource_path('logo.png')
                    if os.path.isfile(icon_path):
                        native_window.set_icon_from_file(icon_path)
                    native_window.present()
                    scrolled_window = native_window.get_child()
                    web_widget = scrolled_window.get_child() if scrolled_window else None
                    if web_widget is not None:
                        web_widget.grab_focus()
                    return False

                web_window.events.shown += lambda: GLib.idle_add(focus_webview)
                webview.start(debug=False, gui='gtk')
            else:
                webview.start(debug=False)
        except Exception as e:
            print(f"Error iniciando el visor web nativo: {e}")
            if sys.platform.startswith('linux'):
                details = (
                    "No se pudo iniciar el visor WebKitGTK.\n\n"
                    "En CachyOS/Arch instala los paquetes del sistema "
                    "'webkit2gtk-4.1' y 'python-gobject', y las dependencias Python "
                    "de requirements.txt.\n\n"
                    f"Detalle: {e}"
                )
            else:
                details = f"No se pudo iniciar el visor web integrado.\n\nDetalle: {e}"
            messagebox.showerror(self.get_text('error'), details, parent=self.root)

    def create_tkinter_map_window(self, game):
        """Informar de que no hay motor web integrado disponible."""
        map_window = tk.Toplevel(self.root)
        map_window.transient(self.root)
        map_window.title(f"{self.get_text('map_window_title')} - {game['name']}")
        center_window_on_primary_monitor(map_window, 1000, 700)
        map_window.configure(bg=self.colors['bg_dark'])
        self.apply_window_icon(map_window)
        self.show_webview_fallback_in_frame(map_window, game)
    
    def show_image_map(self, window, game):
        """Mostrar mapa o guía de imagen con controles de zoom y desplazamiento."""
        try:
            with Image.open(game['map_content']) as source:
                canvas = tk.Canvas(
                    window,
                    bg=self.colors['bg_dark'],
                    highlightthickness=0,
                    bd=0,
                )
                toolbar = tk.Frame(window, bg=self.colors['bg_dark'])
                toolbar.pack(side=tk.TOP, fill=tk.X, padx=18, pady=(12, 6))

                controls = tk.Frame(toolbar, bg=self.colors['bg_dark'])
                controls.pack(side=tk.RIGHT)
                canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

                original_image = source.convert('RGBA')
                original_width, original_height = original_image.size
                canvas.original_image = original_image
                canvas.current_scale = 1.0
                canvas.is_manual_zoom = False

                zoom_label = tk.Label(
                    controls,
                    text='100%',
                    bg=self.colors['bg_dark'],
                    fg=self.colors['text_secondary'],
                    font=(self.ui_font_family, 9),
                    width=6,
                )
                zoom_label.pack(side=tk.LEFT, padx=(4, 8))

                def render_image(scale, anchor=None):
                    scale = max(0.1, min(5.0, scale))
                    old_width = max(1, round(original_width * canvas.current_scale))
                    old_height = max(1, round(original_height * canvas.current_scale))
                    if anchor is None:
                        anchor_x = canvas.winfo_width() / 2
                        anchor_y = canvas.winfo_height() / 2
                    else:
                        anchor_x, anchor_y = anchor
                    image_x = canvas.canvasx(anchor_x) / old_width
                    image_y = canvas.canvasy(anchor_y) / old_height

                    scaled_width = max(1, round(original_width * scale))
                    scaled_height = max(1, round(original_height * scale))
                    resized = original_image.resize(
                        (scaled_width, scaled_height),
                        Image.Resampling.LANCZOS,
                    )
                    photo = ImageTk.PhotoImage(resized, master=canvas)
                    canvas.delete('map-image')
                    canvas.create_image(
                        0,
                        0,
                        anchor=tk.NW,
                        image=photo,
                        tags='map-image',
                    )
                    canvas.image = photo
                    canvas.current_scale = scale
                    canvas.configure(
                        scrollregion=(0, 0, scaled_width, scaled_height),
                    )
                    zoom_label.configure(text=f'{round(scale * 100)}%')
                    canvas.update_idletasks()
                    if scaled_width > 0:
                        canvas.xview_moveto(
                            max(0, min(1, (image_x * scaled_width - anchor_x) / scaled_width))
                        )
                    if scaled_height > 0:
                        canvas.yview_moveto(
                            max(0, min(1, (image_y * scaled_height - anchor_y) / scaled_height))
                        )

                def zoom_by(factor, event=None):
                    anchor = (event.x, event.y) if event is not None else None
                    canvas.is_manual_zoom = True
                    render_image(canvas.current_scale * factor, anchor)

                def fit_image():
                    width = max(1, canvas.winfo_width())
                    height = max(1, canvas.winfo_height())
                    scale = min(width / original_width, height / original_height, 1.0)
                    canvas.is_manual_zoom = False
                    render_image(scale)

                def make_zoom_button(text, command, accent=False):
                    button = tk.Button(
                        controls,
                        text=text,
                        command=command,
                        bg=self.colors['accent'] if accent else self.colors['bg_light'],
                        fg=self.colors['bg_dark'] if accent else self.colors['text_primary'],
                        activebackground=self.colors['accent_hover'],
                        activeforeground=self.colors['bg_dark'],
                        relief='flat',
                        bd=0,
                        highlightthickness=0,
                        font=(self.ui_font_family, 9, 'bold'),
                        padx=12,
                        pady=6,
                        cursor='hand2',
                    )
                    button.pack(side=tk.LEFT, padx=(6, 0))
                    return button

                make_zoom_button('−', lambda: zoom_by(1 / 1.2))
                make_zoom_button('+', lambda: zoom_by(1.2))
                fit_labels = {
                    'es': 'Ajustar',
                    'en': 'Fit',
                    'fr': 'Ajuster',
                    'de': 'Einpassen',
                    'it': 'Adatta',
                    'pt': 'Ajustar',
                    'nl': 'Passend',
                    'ru': 'По размеру',
                    'ja': 'フィット',
                    'zh': '适合',
                }
                make_zoom_button(
                    fit_labels.get(self.current_language, 'Fit'),
                    fit_image,
                    accent=True,
                )

                def resize_to_fit(event):
                    if event.widget is canvas and not canvas.is_manual_zoom:
                        fit_image()

                def on_mousewheel(event):
                    if event.state & 0x4:
                        if getattr(event, 'num', None) == 4:
                            direction = 1
                        elif getattr(event, 'num', None) == 5:
                            direction = -1
                        else:
                            direction = 1 if event.delta > 0 else -1
                        zoom_by(1.2 if direction > 0 else 1 / 1.2, event)
                        return 'break'

                    if getattr(event, 'num', None) == 4:
                        canvas.yview_scroll(-3, 'units')
                    elif getattr(event, 'num', None) == 5:
                        canvas.yview_scroll(3, 'units')
                    else:
                        units = -int(event.delta / 120) if abs(event.delta) >= 120 else (-1 if event.delta > 0 else 1)
                        canvas.yview_scroll(units, 'units')
                    return 'break'

                def start_pan(event):
                    canvas.scan_mark(event.x, event.y)

                def pan_image(event):
                    canvas.scan_dragto(event.x, event.y, gain=1)

                canvas.bind('<Configure>', resize_to_fit, add='+')
                canvas.bind('<MouseWheel>', on_mousewheel)
                canvas.bind('<Button-4>', on_mousewheel)
                canvas.bind('<Button-5>', on_mousewheel)
                canvas.bind('<Button-1>', start_pan)
                canvas.bind('<B1-Motion>', pan_image)
                canvas.bind('<Double-Button-1>', lambda event: fit_image())
                window.bind('<Control-plus>', lambda event: (zoom_by(1.2), 'break')[1])
                window.bind('<Control-equal>', lambda event: (zoom_by(1.2), 'break')[1])
                window.bind('<Control-minus>', lambda event: (zoom_by(1 / 1.2), 'break')[1])

                window.after_idle(fit_image)

        except Exception as e:
            # Si no se puede cargar la imagen del mapa, mostrar imagen por defecto
            default_photo = self.create_default_image(800, 600, f"Error: No se pudo cargar\nel mapa de {game['name']}")
            
            if default_photo:
                # Crear canvas para mostrar la imagen por defecto
                canvas = tk.Canvas(window, bg=self.colors['bg_dark'], highlightthickness=0)
                canvas.create_image(400, 300, image=default_photo)
                canvas.image = default_photo  # Mantener referencia
                canvas.pack(fill="both", expand=True)
            else:
                # Fallback a texto si no se puede crear la imagen por defecto
                error_label = ttk.Label(window, 
                                       text=f"Error al cargar imagen del mapa:\n{str(e)}\n\nVerifica que el archivo de imagen existe y es válido.",
                                       style='Dark.TLabel',
                                       justify='center')
                error_label.pack(expand=True)
    
    def show_iframe_map(self, window, game):
        """Mostrar el mapa con el motor web nativo de Avilon."""
        window.destroy()
        self.show_iframe_map_direct(game)
    
    def show_html_browser(self, window, game):
        """No usar motores HTML incompletos como sustituto de WebKit."""
        self.show_webview_fallback_in_frame(window, game)
    
    def show_simple_redirect(self, window, game):
        """No delegar mapas a un navegador externo ni mostrar iframes incompletos."""
        self.show_webview_fallback_in_frame(window, game)
    
    def show_webview_fallback_in_frame(self, container, game):
        """Mostrar el error del motor web sin abrir páginas en otro navegador."""
        # Limpiar contenedor
        for widget in container.winfo_children():
            widget.destroy()
        
        # Mensaje informativo
        info_label = tk.Label(container,
                             text="⚠️ Error al cargar el mapa web",
                             bg=self.colors['bg_dark'],
                             fg=self.colors['text'],
                             font=('Arial', 14, 'bold'))
        info_label.pack(pady=(50, 10))
        
        message = (
            "WebKitGTK no está instalado o no se pudo iniciar."
            if sys.platform.startswith('linux')
            else "El visor web integrado no está disponible."
        )
        reason_label = tk.Label(
            container,
            text=f"{message}\n\nInstala o repara el motor web integrado y vuelve a intentarlo.",
            bg=self.colors['bg_dark'],
            fg=self.colors['text_muted'],
            font=('Arial', 10),
            justify='center'
        )
        reason_label.pack(pady=(0, 20))
    
    def edit_game(self, game):
        """Mostrar diálogo para editar juego"""
        dialog = tk.Toplevel(self.root)
        dialog.title(self.get_text('edit_game_title'))
        dialog.geometry("600x550")
        dialog.configure(bg=self.colors['bg_dark'])
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(False, False)
        
        # Configurar icono del diálogo de edición
        self.apply_window_icon(dialog)
        
        # Centrar diálogo
        dialog.geometry("+{}+{}".format(
            self.root.winfo_rootx() + 300,
            self.root.winfo_rooty() + 125
        ))
        
        # Variables con valores actuales del juego
        self.edit_game_name_var = tk.StringVar(value=game['name'])
        self.edit_game_image_path = tk.StringVar(value=game['image_path'])
        self.edit_map_type_var = tk.StringVar(value=game['map_type'])
        self.edit_map_content_var = tk.StringVar(value=game['map_content'])
        self.edit_game_description_var = tk.StringVar(value=game.get('description', ''))
        self.edit_original_game = game
        
        # Configurar icono del diálogo de edición (segunda función)
        self.apply_window_icon(dialog)
        
        # Crear formulario de edición
        self.create_edit_game_form(dialog)
    
    def create_edit_game_form(self, parent):
        """Crear formulario para editar juego"""
        # Frame principal del formulario
        form_frame = ttk.Frame(parent, style='Dark.TFrame')
        form_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=20)
        
        # Título
        title_label = ttk.Label(form_frame, text=self.get_text('edit_game_title'),
                               style='Dark.TLabel',
                               font=('Segoe UI', 16, 'bold'))
        title_label.pack(pady=(0, 20))
        
        # Nombre del juego
        name_label = ttk.Label(form_frame, text=self.get_text('game_name'),
                              style='Dark.TLabel')
        name_label.pack(anchor=tk.W, pady=(0, 5))
        
        name_entry = tk.Entry(form_frame, textvariable=self.edit_game_name_var,
                             bg=self.colors['bg_light'], fg=self.colors['text'],
                             font=('Segoe UI', 10), relief='flat',
                             insertbackground=self.colors['text'])
        name_entry.pack(fill=tk.X, pady=(0, 15), ipady=8)
        
        # Imagen del juego
        image_label = ttk.Label(form_frame, text=self.get_text('game_image'),
                               style='Dark.TLabel')
        image_label.pack(anchor=tk.W, pady=(0, 5))
        
        image_frame = ttk.Frame(form_frame, style='Dark.TFrame')
        image_frame.pack(fill=tk.X, pady=(0, 15))
        
        image_entry = tk.Entry(image_frame, textvariable=self.edit_game_image_path,
                              bg=self.colors['bg_light'], fg=self.colors['text'],
                              font=('Segoe UI', 10), relief='flat',
                              insertbackground=self.colors['text'],
                              state='readonly',
                              readonlybackground=self.colors['bg_light'])
        image_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=8)
        
        browse_button = ttk.Button(image_frame, text=self.get_text('browse_map'),
                                  command=self.browse_edit_image)
        browse_button.pack(side=tk.RIGHT, padx=(10, 0))
        
        # Tipo de mapa
        map_type_label = ttk.Label(form_frame, text=self.get_text('map_type_label'),
                                  style='Dark.TLabel')
        map_type_label.pack(anchor=tk.W, pady=(0, 5))
        
        map_type_frame = ttk.Frame(form_frame, style='Dark.TFrame')
        map_type_frame.pack(fill=tk.X, pady=(0, 15))
        
        def toggle_edit_browse_button():
            """Mostrar/ocultar botón examinar y controlar estado de entrada según tipo de mapa"""
            if self.edit_map_type_var.get() == "image":
                self.edit_game_browse_button.pack(side=tk.RIGHT, padx=(10, 0))
                map_content_entry.config(
                    state='readonly',
                    readonlybackground=self.colors['bg_light'],
                )
            else:
                self.edit_game_browse_button.pack_forget()
                map_content_entry.config(state='normal', bg=self.colors['bg_light'], fg=self.colors['text'])
        
        image_radio = tk.Radiobutton(map_type_frame, text=self.get_text('map_type_image'),
                                    variable=self.edit_map_type_var, value="image",
                                    command=toggle_edit_browse_button,
                                    bg=self.colors['bg_dark'], fg=self.colors['text'],
                                    selectcolor=self.colors['bg_light'],
                                    activebackground=self.colors['bg_dark'])
        image_radio.pack(side=tk.LEFT)
        
        iframe_radio = tk.Radiobutton(map_type_frame, text=self.get_text('map_type_web'),
                                     variable=self.edit_map_type_var, value="iframe",
                                     command=toggle_edit_browse_button,
                                     bg=self.colors['bg_dark'], fg=self.colors['text'],
                                     selectcolor=self.colors['bg_light'],
                                     activebackground=self.colors['bg_dark'])
        iframe_radio.pack(side=tk.LEFT, padx=(20, 0))
        
        # Contenido del mapa
        map_content_label = ttk.Label(form_frame, text=self.get_text('map_content'),
                                     style='Dark.TLabel')
        map_content_label.pack(anchor=tk.W, pady=(0, 5))
        
        map_content_frame = ttk.Frame(form_frame, style='Dark.TFrame')
        map_content_frame.pack(fill=tk.X, pady=(0, 20))
        
        map_content_entry = tk.Entry(map_content_frame, textvariable=self.edit_map_content_var,
                                    bg=self.colors['bg_dark'], fg=self.colors['text'],
                                    font=('Segoe UI', 10), relief='flat',
                                    insertbackground=self.colors['text'],
                                    readonlybackground=self.colors['bg_light'])
        map_content_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=8)
        
        self.edit_game_browse_button = ttk.Button(map_content_frame, text=self.get_text('browse_map'),
                                      command=self.browse_edit_map_content)
        self.edit_game_browse_button.pack(side=tk.RIGHT, padx=(10, 0))
        
        # Establecer estado inicial del botón basado en el tipo de mapa actual
        toggle_edit_browse_button()
        
        # Botones
        button_frame = ttk.Frame(form_frame, style='Dark.TFrame')
        button_frame.pack(fill=tk.X)
        
        cancel_button = ttk.Button(button_frame, text=self.get_text('cancel'),
                                  command=parent.destroy)
        cancel_button.pack(side=tk.RIGHT, padx=(10, 0))
        
        save_button = ttk.Button(button_frame, text=self.get_text('save_changes'),
                                style='Accent.TButton',
                                command=lambda: self.save_edited_game(parent))
        save_button.pack(side=tk.RIGHT)
        
        # Bind Enter para guardar
        parent.bind('<Return>', lambda event: self.save_edited_game(parent))
    
    def browse_edit_image(self):
        """Explorar imagen para el juego (modo edición)"""
        filename = filedialog.askopenfilename(
            title="Seleccionar imagen del juego",
            filetypes=[("Archivos de imagen", "*.png *.jpg *.jpeg *.gif *.bmp")]
        )
        if filename:
            self.edit_game_image_path.set(filename)
    
    def browse_edit_map_content(self):
        """Explorar contenido del mapa (modo edición)"""
        if self.edit_map_type_var.get() == "image":
            filename = filedialog.askopenfilename(
                title="Seleccionar imagen del mapa",
                filetypes=[("Archivos de imagen", "*.png *.jpg *.jpeg *.gif *.bmp")]
            )
            if filename:
                self.edit_map_content_var.set(filename)
        else:
            # Para iframe, permitir entrada manual de URL
            url = simpledialog.askstring("URL del mapa", "Introduce la URL (debe comenzar con http:// o https://):")
            if url:
                self.edit_map_content_var.set(url)
    
    def save_edited_game(self, dialog):
        """Guardar cambios del juego editado"""
        # Validar campos
        name = self.edit_game_name_var.get().strip()
        if not name:
            messagebox.showerror("Error", "El nombre del juego no puede estar vacío")
            return
        
        image_path = self.edit_game_image_path.get().strip()
        map_content = self.edit_map_content_var.get().strip()
        map_type = self.edit_map_type_var.get()
        
        # Validar imagen si se cambió
        if image_path and image_path != self.edit_original_game['image_path']:
            is_valid, error_msg = self.validate_image_file(image_path)
            if not is_valid:
                messagebox.showerror("Error de imagen", error_msg)
                return
        
        # Validar contenido del mapa
        if not map_content:
            messagebox.showerror("Error", "Debe especificar el contenido del mapa")
            return
        
        if map_type == "image":
            is_valid, error_msg = self.validate_image_file(map_content)
            if not is_valid:
                messagebox.showerror("Error de mapa", error_msg)
                return
        elif map_type == "iframe":
            if not (map_content.startswith("http://") or map_content.startswith("https://")):
                messagebox.showerror("Error", "La URL debe comenzar con http:// o https://")
                return
        
        # Copiar imagen del juego si cambió
        local_image_path = image_path
        if image_path and image_path != self.edit_original_game['image_path']:
            local_image_path = self.copy_image_to_local(image_path, name, "game")
            if not local_image_path:
                messagebox.showerror("Error", "No se pudo copiar la nueva imagen del juego")
                return
        elif not image_path:
            # Si no se especificó imagen, mantener la original
            local_image_path = self.edit_original_game['image_path']
        
        # Copiar imagen del mapa si cambió y es de tipo imagen
        local_map_content = map_content
        if map_type == "image" and map_content != self.edit_original_game.get('map_content', ''):
            local_map_content = self.copy_image_to_local(map_content, name, "map")
            if not local_map_content:
                messagebox.showerror("Error", "No se pudo copiar la nueva imagen del mapa")
                return
        
        # Actualizar el juego en la lista preservando campos existentes
        game_index = self.games.index(self.edit_original_game)
        previous_game = self.games[game_index]
        self.games[game_index] = {
            'id': self.edit_original_game.get('id'),
            'name': name,
            'image_path': local_image_path,
            'map_type': map_type,
            'map_content': local_map_content,
            'favorite': self.edit_original_game.get('favorite', False),
            'tasks': self.edit_original_game.get('tasks', []),
            'description': self.edit_original_game.get('description', ''),
            'date_added': self.edit_original_game.get('date_added', datetime.now().isoformat()),
            'total_play_time': self.edit_original_game.get('total_play_time', 0),
            'last_opened_at': self.edit_original_game.get('last_opened_at')
        }
        
        # Guardar y actualizar la interfaz
        if not self.save_games():
            self.games[game_index] = previous_game
            return
        self.refresh_games_display()
        
        # Limpiar imágenes no utilizadas
        self.cleanup_unused_images()
        
        messagebox.showinfo("Éxito", f"Juego '{name}' actualizado correctamente")
        dialog.destroy()
    
    def delete_game(self, game):
        """Eliminar juego"""
        confirm_title = self.get_text('confirm_title')
        confirm_message = self.get_text('confirm_delete').replace('este juego', f"'{game['name']}'").replace('this game', f"'{game['name']}'")
        
        if messagebox.askyesno(confirm_title, confirm_message):
            game_index = self.games.index(game)
            # Borrado explícito: solo así se elimina después de la nube de esta cuenta.
            account = self.library_user if self.library_user == self._session_account() else None
            marked = bool(account) and self.cloud.mark_deleted(game, account)
            self.games.remove(game)
            if not self.save_games():
                self.games.insert(game_index, game)
                if marked:
                    self.cloud.unmark_deleted([game.get('id')], account)
                return
            self.refresh_games_display()
            
            # Limpiar imágenes no utilizadas después de eliminar
            self.cleanup_unused_images()
    
    def load_games(self):
        """Cargar juegos desde archivo JSON"""
        if os.path.exists(self.games_file):
            try:
                with open(self.games_file, 'r', encoding='utf-8') as f:
                    games = json.load(f)
                    for game in games:
                        if 'tasks' not in game:
                            game['tasks'] = []
                        if 'description' not in game:
                            game['description'] = ''
                        if 'date_added' not in game:
                            game['date_added'] = datetime.now().isoformat()
                        if 'total_play_time' not in game:
                            game['total_play_time'] = 0
                        game.setdefault('last_opened_at', None)
                    return games
            except Exception as e:
                print(f"Error cargando juegos: {e}")
                return []
        return []
    
    def save_games(self, sync=True):
        """Guardar juegos en el archivo local de la biblioteca y sincronizarlos con la nube."""
        ensure_game_ids(self.games)
        temporary_file = f"{self.games_file}.tmp"
        try:
            with open(temporary_file, 'w', encoding='utf-8') as output:
                json.dump(self.games, output, indent=2, ensure_ascii=False)
            os.replace(temporary_file, self.games_file)
            if sync:
                self.push_to_cloud()
            return True
        except OSError as error:
            try:
                os.remove(temporary_file)
            except FileNotFoundError:
                pass
            print(f"Error guardando juegos: {error}")
            messagebox.showerror(
                self.get_text('error'),
                f"No se pudo guardar la biblioteca local.\n\n{error}",
                parent=self.root
            )
            return False
    
    CLOUD_CLOSE_TIMEOUT = 8.0  # espera máxima a la sincronización al cerrar
    CLOUD_LOGOUT_TIMEOUT = 8.0  # ídem al cerrar sesión

    def _wait_cloud_before_exit(self, timeout):
        """Esperar a que termine la sincronización sin bloquear a Tk.

        Mientras se espera, el hilo principal atiende SOLO las llamadas a Tk que
        llegan de otros hilos (p. ej. la liberación de una imagen por el
        recolector de basura en el hilo de sincronización).  Si no se atendieran,
        ese hilo quedaría esperando al principal y el cierre tardaría todo el
        tiempo máximo.  No se procesan clics, teclas ni temporizadores de la app.
        """
        deadline = time.monotonic() + timeout
        while not self.cloud.wait_idle(timeout=0.02):
            if time.monotonic() >= deadline:
                return False
            try:
                while self.root.tk.dooneevent(_tkinter.FILE_EVENTS | _tkinter.DONT_WAIT):
                    pass
            except tk.TclError:
                return self.cloud.wait_idle(timeout=max(0.0, deadline - time.monotonic()))
        return True

    def on_closing(self):
        """Método llamado al cerrar la aplicación para limpiar recursos"""
        if getattr(self, '_closing', False):
            return
        self._closing = True
        self.stop_periodic_sync()
        if self.cloud is not None and self.cloud.logged_in:
            try:
                self.root.configure(cursor='watch')
                self.root.update_idletasks()
            except tk.TclError:
                pass
            self._wait_cloud_before_exit(self.CLOUD_CLOSE_TIMEOUT)
        if self.cloud is not None:
            try:
                self.cloud.shutdown(timeout=0.5)   # hilo de sincronización y reintentos
            except Exception as error:  # noqa: BLE001 - el cierre debe completarse
                print(f"No se pudo detener la sincronización: {error}")
        try:
            # Limpiar CEF si está inicializado
            try:
                from cefpython3 import cefpython as cef
                if cef.GetAppSetting("initialized"):
                    cef.Shutdown()
            except ImportError:
                pass
            except Exception as e:
                print(f"Error cerrando CEF: {e}")
        except Exception as e:
            print(f"Error en cleanup: {e}")
        finally:
            # Cerrar la aplicación
            self.root.quit()
            self.root.destroy()

    def edit_game(self, game):
        """Mostrar di�logo para editar juego"""
        dialog = tk.Toplevel(self.root)
        dialog.title(self.get_text('edit_game_title'))
        dialog.geometry("600x550")
        dialog.configure(bg=self.colors['bg_dark'])
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(False, False)
        
        self.apply_window_icon(dialog)
        
        # Centrar di�logo
        dialog.geometry("+{}+{}".format(
            self.root.winfo_rootx() + 300,
            self.root.winfo_rooty() + 125
        ))
        
        # Variables con valores actuales del juego
        self.edit_game_name_var = tk.StringVar(value=game['name'])
        self.edit_game_image_path = tk.StringVar(value=game['image_path'])
        self.edit_map_type_var = tk.StringVar(value=game['map_type'])
        self.edit_map_content_var = tk.StringVar(value=game['map_content'])
        self.edit_original_game = game
        
        # Crear formulario de edici�n
        self.create_edit_game_form(dialog)

def setup_recovery_links(argv):
    """Preparar la recepción de enlaces avilon://auth/recovery.

    Devuelve el repartidor de enlaces, o None si el enlace de la línea de
    órdenes ya se ha entregado a otra instancia de AVILON (este proceso debe
    terminar sin abrir ninguna ventana).
    """
    router = avilon_link.RecoveryLinkRouter()
    link = avilon_link.find_link_argument(argv[1:])
    try:
        channel = avilon_link.LinkChannel(prepare_app_data_dir())
    except OSError as error:
        print(f"No se pudo preparar la recepción de enlaces de AVILON: {error}")
        channel = None
    if channel is not None and link:
        # AVILON ya abierto: se le entrega el enlace.  Si no, se arranca otra
        # instancia SIN el enlace en sus argumentos y se le entrega después.
        if avilon_link.send_link(channel, link):
            return None
        if avilon_link.handoff_to_new_instance(channel, link, avilon_link.relaunch_command(argv)):
            return None
    if channel is not None:
        server = avilon_link.LinkServer(channel)
        if server.start(router.submit):
            atexit.register(server.close)
    if link:
        router.submit(link)   # no se pudo entregar: lo abre este mismo proceso
    if sys.platform == 'win32':
        avilon_link.register_windows_protocol(avilon_link.windows_launch_command())
    return router


def run_account_session(cloud, router, language, available_update=None, after_logout=False, on_root=None):
    """Una sesión de ventanas de AVILON: ventana de cuenta y/o biblioteca.

    Devuelve True si terminó porque el usuario cerró sesión (hay que volver a
    mostrar la ventana de cuenta) y False si se cerró la aplicación.
    ``on_root`` solo lo usan las pruebas para actuar sobre la ventana.
    """
    root = tk.Tk()
    root.withdraw()
    set_window_icon(root)
    state = {'logout': False}

    def cancel_pending_timers(event):
        # El bucle de eventos de Tcl es del hilo, no de la ventana: sin esto, los
        # temporizadores de esta sesión seguirían disparándose en la siguiente.
        if event.widget is not root:
            return
        try:
            for timer in root.tk.splitlist(root.tk.call('after', 'info')):
                root.after_cancel(timer)
        except tk.TclError:
            pass
    root.bind('<Destroy>', cancel_pending_timers, add='+')

    def request_logout():
        state['logout'] = True

    def launch():
        router.auth_window = None
        root.deiconify()
        router.manager = AvalonGameManager(root, available_update=available_update, cloud=cloud,
                                           on_logout=request_logout)

    # Con un enlace de recuperación pendiente se abre la ventana de cuenta
    # aunque se use el modo sin conexión (cerrarla abre la biblioteca).  Tras
    # cerrar sesión se muestra siempre; cerrarla entonces cierra AVILON.
    link_pending = router.has_pending()
    show_auth = cloud.configured and not cloud.logged_in and (
        after_logout or not cloud.offline_mode or link_pending)
    if show_auth:
        router.auth_window = AuthWindow(
            root,
            cloud,
            language=language,
            logo_path=resource_path('logo.png'),
            on_success=launch,
            on_offline=launch,
            on_close=launch if (cloud.offline_mode and not after_logout) else root.destroy,
            icon_setter=set_window_icon,
        )
    else:
        launch()

    def deliver_links():
        try:
            router.dispatch()
        except Exception as error:
            print(f"No se pudo abrir el enlace de recuperación: {error}")
        try:
            root.after(250, deliver_links)
        except tk.TclError:
            pass   # la ventana principal ya se ha cerrado
    root.after(250, deliver_links)
    if on_root is not None:
        on_root(root)
    root.mainloop()
    router.manager = None
    router.auth_window = None
    try:
        root.destroy()
    except tk.TclError:
        pass
    # Liberar aquí, en el hilo de Tk, las imágenes y variables de la sesión
    # anterior (nunca desde el hilo de sincronización).
    gc.collect()
    return state['logout']


def main():
    router = setup_recovery_links(sys.argv)
    if router is None:
        return

    def load_config_for_splash():
        """Cargar configuración antes del splash screen"""
        try:
            base_dir = prepare_app_data_dir()
            
            config_file = os.path.join(base_dir, "avilon_config.json")
            config = {'language': 'es', 'theme': 'slate', 'startup': False}
            
            if os.path.exists(config_file):
                import json
                with open(config_file, 'r', encoding='utf-8') as f:
                    loaded_config = json.load(f)
                    config.update(loaded_config)
            
            return config
        except Exception as e:
            print(f"Error loading config: {e}")
            return {'language': 'es', 'theme': 'slate', 'startup': False}
    
    def start_main_app():
        """Iniciar la biblioteca después del splash (pidiendo cuenta si hace falta).

        Al cerrar sesión se cierra la ventana principal y se vuelve a mostrar
        la ventana de cuenta, con el mismo servicio de nube (sin splash).
        """
        cloud = CloudService(prepare_app_data_dir())
        after_logout = False
        while True:
            session_language = load_config_for_splash().get('language', language) if after_logout else language
            after_logout = run_account_session(cloud, router, session_language,
                                               available_update=splash.update_info,
                                               after_logout=after_logout)
            if not after_logout:
                break
    
    config = load_config_for_splash()
    language = config.get('language', 'es')
    
    translations_temp = {}
    try:
        temp_app = AvalonGameManager.__new__(AvalonGameManager)
        translations_temp = temp_app.load_translations()
    except:
        pass
    
    splash = SplashScreen(language=language, translations=translations_temp,
                          theme=config.get('theme', 'slate'))

    def on_splash_complete():
        """Decidir qué hacer después del splash."""
        if splash.update_info:
            update_window = UpdateWindow(splash.update_info, on_later=start_main_app)
            update_window.show()
        else:
            start_main_app()


    splash.show(on_complete=on_splash_complete)

if __name__ == "__main__":
    main()
