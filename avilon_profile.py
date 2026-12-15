"""Sección «Mi perfil» de la ventana principal de AVILON.

Se muestra en el área de trabajo, en lugar de la biblioteca, al pulsar el
avatar de la barra lateral.  Solo enseña datos reales: los de la sesión de la
cuenta AVILON activa (Supabase Auth) y los de la biblioteca local.  Sin cuenta
muestra el modo local y ofrece abrir la ventana de inicio de sesión existente.

Las acciones reutilizan los métodos de la aplicación (``logout_cloud``,
``delete_account``, ``show_login_window``): aquí no hay otro sistema de sesión ni
de sincronización.  El estado interno de la sincronización (sincronizado,
pendientes, errores) es responsabilidad de AVILON y no se muestra aquí.
"""

import os
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from tkinter import filedialog, messagebox

from PIL import Image, ImageTk

from avilon_auth import PALETTE, _hex_to_rgb, _mix, _rounded_rect_image, release_tk_resource

# Identidad corporativa (la misma que la ventana de cuenta).
CORPORATE_BLUE = PALETTE["accent"]        # #1D416F
CORPORATE_BLUE_HOVER = PALETTE["accent_hover"]
CORPORATE_BLUE_ACTIVE = PALETTE["accent_active"]
CORPORATE_BEIGE = PALETTE["accent_2"]     # #D7CAAD

MAX_WIDTH = 880         # ancho máximo de la columna de contenido
TWO_COLUMNS_FROM = 700  # a partir de este ancho, tarjetas en dos columnas
OUTER_PAD = 4

MONTHS = {
    "es": ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
           "septiembre", "octubre", "noviembre", "diciembre"),
    "en": ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"),
}


def initials(name):
    """Hasta dos iniciales de un nombre («Gabriel» → «G», «Ana López» → «AL»)."""
    words = [word for word in (name or "").replace("_", " ").replace(".", " ").split() if word[:1].isalnum()]
    if not words:
        return "?"
    letters = words[0][:1] + (words[1][:1] if len(words) > 1 else "")
    return letters.upper()


def parse_timestamp(value):
    """Fecha ISO 8601 de Supabase («2026-12-11T20:19:34.408Z») → datetime, o None."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    if "." in text:
        # Python < 3.11 no admite más de 6 decimales: se recortan.
        head, _, tail = text.partition(".")
        digits = "".join(ch for ch in tail if ch.isdigit())
        zone = tail[len(digits):]
        text = f"{head}.{digits[:6].ljust(6, '0')}{zone}"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromisoformat(value[:10])
        except ValueError:
            return None


def format_date(value, language):
    moment = parse_timestamp(value)
    if moment is None:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    if language == "es":
        return f"{moment.day} de {MONTHS['es'][moment.month - 1]} de {moment.year}"
    if language == "en":
        return f"{MONTHS['en'][moment.month - 1]} {moment.day}, {moment.year}"
    return moment.strftime("%Y-%m-%d")


def _avatar_image(size, fill, ring=None, ring_width=0):
    """Círculo antialiasado (avatar) como imagen PIL."""
    return _rounded_rect_image(size, size, size // 2, _hex_to_rgb(fill) + (255,),
                               _hex_to_rgb(ring) + (255,) if ring else None, ring_width)


def _guest_avatar_image(size, background, figure):
    """Avatar genérico (silueta) para el modo sin cuenta."""
    from PIL import ImageDraw
    scale = 3
    big = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    s = size * scale
    draw.ellipse((0, 0, s - 1, s - 1), fill=_hex_to_rgb(background) + (255,))
    color = _hex_to_rgb(figure) + (255,)
    head = s * 0.19
    draw.ellipse((s / 2 - head, s * 0.22, s / 2 + head, s * 0.22 + 2 * head), fill=color)
    draw.pieslice((s * 0.2, s * 0.6, s * 0.8, s * 1.15), 180, 360, fill=color)
    mask = Image.new("L", big.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, s - 1, s - 1), fill=255)
    big.putalpha(Image.composite(big.split()[3], Image.new("L", big.size, 0), mask))
    return big.resize((size, size), Image.LANCZOS)


def _gradient(width, height, start, end):
    """Degradado horizontal rápido (una fila escalada)."""
    width = max(2, int(width))
    row = Image.new("RGB", (width, 1))
    sr, sg, sb = _hex_to_rgb(start)
    er, eg, eb = _hex_to_rgb(end)
    row.putdata([(int(sr + (er - sr) * t), int(sg + (eg - sg) * t), int(sb + (eb - sb) * t))
                 for t in (x / (width - 1) for x in range(width))])
    return row.resize((width, max(1, int(height))))


def profile_avatar_images(owner, size, logged_in, ring, background, photo_path=None):
    """Avatar pequeño de la barra lateral (en caché en ``owner``: se redibuja a menudo).

    Con ``photo_path`` (foto del perfil ya descargada) se muestra la foto.
    """
    cache = owner.__dict__.setdefault("_profile_avatar_cache", {})
    key = (size, logged_in, ring, background, photo_path)
    photo = cache.get(key)
    if photo is None:
        if len(cache) > 32:
            cache.clear()
        colors = owner.colors
        image = None
        if logged_in and photo_path:
            image = avatar_from_file(photo_path, size, ring=ring or background, ring_width=2 if ring else 1)
        if image is None and logged_in:
            image = _avatar_image(size, CORPORATE_BLUE, ring=ring or _mix(CORPORATE_BLUE, CORPORATE_BEIGE, 0.25),
                                  ring_width=2 if ring else 1)
        elif image is None:
            figure = colors["accent"] if ring else colors["text_secondary"]
            image = _guest_avatar_image(size, _mix(background, colors["text_secondary"], 0.12), figure)
            if ring:
                frame = _avatar_image(size, background, ring=ring, ring_width=2)
                frame.alpha_composite(_guest_avatar_image(size - 6, _mix(background, colors["text_secondary"], 0.12),
                                                          figure), (3, 3))
                image = frame
        photo = ImageTk.PhotoImage(image, master=getattr(owner, "root", None))
        cache[key] = photo
    return photo


class Tooltip:
    """Etiqueta flotante al dejar el ratón sobre un control (Linux y Windows)."""

    DELAY_MS = 450

    def __init__(self, widget, text_getter, colors_getter, font):
        self.widget = widget
        self.text_getter = text_getter if callable(text_getter) else (lambda: text_getter)
        self.colors_getter = colors_getter
        self.font = font
        self.window = None
        self._after = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")
        widget.bind("<Destroy>", self.hide, add="+")

    @property
    def text(self):
        return self.text_getter()

    def _schedule(self, _event=None):
        self._cancel()
        try:
            self._after = self.widget.after(self.DELAY_MS, self.show)
        except tk.TclError:
            self._after = None

    def _cancel(self):
        if self._after is not None:
            try:
                self.widget.after_cancel(self._after)
            except tk.TclError:
                pass
            self._after = None

    def show(self):
        self._after = None
        if self.window is not None or not self.widget.winfo_exists():
            return
        colors = self.colors_getter()
        try:
            window = tk.Toplevel(self.widget)
            window.wm_overrideredirect(True)
            try:
                window.wm_attributes("-topmost", True)
            except tk.TclError:
                pass
            label = tk.Label(window, text=self.text, bg=colors["bg_light"], fg=colors["text_primary"],
                             font=self.font, padx=10, pady=5, bd=0,
                             highlightthickness=1, highlightbackground=colors["bg_medium"])
            label.pack()
            x = self.widget.winfo_rootx() + self.widget.winfo_width() + 8
            y = self.widget.winfo_rooty() + self.widget.winfo_height() // 2 - 14
            window.wm_geometry(f"+{x}+{y}")
            self.window = window
        except tk.TclError:
            self.window = None

    def hide(self, _event=None):
        self._cancel()
        window, self.window = self.window, None
        if window is not None:
            try:
                window.destroy()
            except tk.TclError:
                pass


class PillButton:
    """Botón redondeado con estados normal, hover y pulsado (azul corporativo,
    secundario gris o de cierre de sesión)."""

    HEIGHT = 40

    def __init__(self, parent, text, command, kind, colors, font, bg, min_width=150):
        self.command = command
        self.kind = kind
        self.text = text
        measure = tkfont.Font(font=font).measure(text)
        self.width = max(min_width, measure + 48)
        self.canvas = tk.Canvas(parent, width=self.width, height=self.HEIGHT, bg=bg, highlightthickness=0,
                                bd=0, cursor="hand2", takefocus=1)
        w, h = self.width, self.HEIGHT
        if kind == "primary":
            fills = (CORPORATE_BLUE, CORPORATE_BLUE_HOVER, CORPORATE_BLUE_ACTIVE)
            outlines = (CORPORATE_BLUE_HOVER, _mix(CORPORATE_BLUE_HOVER, CORPORATE_BEIGE, 0.35), CORPORATE_BLUE)
            text_color = "#ffffff"
        elif kind == "destructive":
            # Acción irreversible: rojo sólido, distinto del «Cerrar sesión» (contorno).
            danger = colors.get("danger", "#f06b78")
            base = _mix(danger, "#000000", 0.38)
            fills = (base, _mix(base, "#ffffff", 0.08), _mix(base, "#000000", 0.2))
            outlines = (_mix(base, danger, 0.6), danger, base)
            text_color = "#ffffff"
        elif kind == "danger":
            danger = colors.get("danger", "#f06b78")
            fills = (bg, _mix(bg, danger, 0.12), _mix(bg, danger, 0.2))
            outlines = (_mix(bg, danger, 0.55), danger, danger)
            text_color = danger
        else:
            fills = (colors["bg_medium"], _mix(colors["bg_medium"], colors["text_primary"], 0.08),
                     _mix(colors["bg_medium"], "#000000", 0.15))
            outlines = (_mix(colors["bg_medium"], colors["text_primary"], 0.12),
                        _mix(colors["bg_medium"], CORPORATE_BEIGE, 0.45),
                        colors["bg_medium"])
            text_color = colors["text_primary"]
        self._images = {
            state: ImageTk.PhotoImage(_rounded_rect_image(w, h, 10, _hex_to_rgb(fill) + (255,),
                                                          _hex_to_rgb(outline) + (255,), 1))
            for state, fill, outline in zip(("normal", "hover", "pressed"), fills, outlines)
        }
        self.bg_item = self.canvas.create_image(0, 0, anchor="nw", image=self._images["normal"])
        self.text_item = self.canvas.create_text(w // 2, h // 2, text=text, fill=text_color, font=font)
        self._hover = False
        for sequence, handler in (("<Enter>", lambda _e: self._set("hover", True)),
                                  ("<Leave>", lambda _e: self._set("normal", False)),
                                  ("<ButtonPress-1>", lambda _e: self._set("pressed", self._hover)),
                                  ("<ButtonRelease-1>", self._release),
                                  ("<Return>", lambda _e: self.invoke()),
                                  ("<space>", lambda _e: self.invoke())):
            self.canvas.bind(sequence, handler)

    def _set(self, state, hover):
        self._hover = hover
        try:
            self.canvas.itemconfigure(self.bg_item, image=self._images[state])
        except tk.TclError:
            pass

    def _release(self, _event):
        inside = self._hover
        self._set("hover" if inside else "normal", inside)
        if inside:
            self.invoke()

    def invoke(self):
        if self.command:
            self.command()

    def disable(self):
        """Sin acción y atenuado (por ejemplo, mientras se elimina la cuenta)."""
        self.command = None
        try:
            self.canvas.configure(cursor="watch", takefocus=0)
            self.canvas.itemconfigure(self.text_item, fill="#c9c9d1")
        except tk.TclError:
            pass

    def release(self):
        for image in self._images.values():
            release_tk_resource(image)
        self._images = {}


# ---------------------------------------------------------------------------
# Foto y portada del perfil: validación y procesado de las imágenes
# ---------------------------------------------------------------------------
# La imagen elegida se valida aquí, el usuario la encuadra en el editor y se
# guarda ya recortada y reescalada (WebP).  Así la web y el escritorio reciben
# exactamente el mismo fichero, con un tamaño pequeño y predecible.
PROFILE_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
PROFILE_IMAGE_FORMATS = {"PNG", "JPEG", "MPO", "WEBP", "GIF", "BMP"}
PROFILE_IMAGE_MAX_FILE_MB = 20
PROFILE_IMAGE_MAX_MEGAPIXELS = 40
PROFILE_IMAGE_SPECS = {
    # tamaño guardado, tamaño mínimo de la imagen original
    "avatar": {"size": (512, 512), "min": (128, 128), "quality": 88},
    "banner": {"size": (1500, 500), "min": (600, 200), "quality": 85},
}


class ProfileImageError(Exception):
    """Imagen no válida: ``key`` es la clave del texto y ``params`` sus valores."""

    def __init__(self, key, **params):
        super().__init__(key)
        self.key = key
        self.params = params

    def text(self, translate):
        message = translate(self.key)
        for name, value in self.params.items():
            message = message.replace("{" + name + "}", str(value))
        return message


def load_profile_image(path, kind):
    """Abrir y validar una imagen elegida por el usuario.  Devuelve una imagen RGB/RGBA."""
    from PIL import ImageOps, UnidentifiedImageError
    spec = PROFILE_IMAGE_SPECS[kind]
    if not path or not os.path.isfile(path):
        raise ProfileImageError("profile_err_unreadable")
    if os.path.splitext(path)[1].lower() not in PROFILE_IMAGE_EXTENSIONS:
        raise ProfileImageError("profile_err_format")
    try:
        size = os.path.getsize(path)
    except OSError:
        raise ProfileImageError("profile_err_unreadable")
    if size == 0:
        raise ProfileImageError("profile_err_unreadable")
    if size > PROFILE_IMAGE_MAX_FILE_MB * 1024 * 1024:
        raise ProfileImageError("profile_err_too_big", mb=PROFILE_IMAGE_MAX_FILE_MB)
    try:
        with Image.open(path) as probe:
            if probe.format not in PROFILE_IMAGE_FORMATS:
                raise ProfileImageError("profile_err_format")
            width, height = probe.size
            # Se comprueba ANTES de decodificar (imágenes «bomba»).
            if width * height > PROFILE_IMAGE_MAX_MEGAPIXELS * 1_000_000:
                raise ProfileImageError("profile_err_too_many_pixels", mp=PROFILE_IMAGE_MAX_MEGAPIXELS)
            probe.verify()
        with Image.open(path) as source:
            source.seek(0)                      # GIF/WebP animados: primer fotograma
            image = ImageOps.exif_transpose(source)
            has_alpha = image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info)
            image = image.convert("RGBA" if has_alpha else "RGB")
            image.load()
    except ProfileImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ProfileImageError("profile_err_unreadable")
    min_w, min_h = spec["min"]
    if image.width < min_w or image.height < min_h:
        raise ProfileImageError("profile_err_too_small", w=min_w, h=min_h)
    return image


def cover_box(width, height, target_w, target_h, center=None):
    """Recorte centrado de (width, height) con la proporción de target (como CSS «cover»)."""
    ratio = target_w / target_h
    if width / height > ratio:
        crop_w, crop_h = height * ratio, height
    else:
        crop_w, crop_h = width, width / ratio
    cx, cy = center or (width / 2, height / 2)
    left = min(max(0, cx - crop_w / 2), width - crop_w)
    top = min(max(0, cy - crop_h / 2), height - crop_h)
    return (left, top, left + crop_w, top + crop_h)


def render_profile_image(image, kind, box):
    """Recortar ``box`` (coordenadas de la imagen) y codificar en WebP.  Devuelve (bytes, ".webp")."""
    import io
    spec = PROFILE_IMAGE_SPECS[kind]
    cropped = image.crop(tuple(int(round(v)) for v in box)).resize(spec["size"], Image.LANCZOS)
    if kind == "banner" and cropped.mode == "RGBA":
        background = Image.new("RGB", cropped.size, (0, 0, 0))
        background.paste(cropped, mask=cropped.split()[3])
        cropped = background
    buffer = io.BytesIO()
    cropped.save(buffer, "WEBP", quality=spec["quality"], method=4)
    return buffer.getvalue(), ".webp"


def circle_image(image, size):
    """Imagen cuadrada recortada en círculo suavizado (para el avatar)."""
    from PIL import ImageDraw
    image = image.convert("RGBA")
    box = cover_box(image.width, image.height, 1, 1)
    image = image.crop(tuple(int(round(v)) for v in box)).resize((size, size), Image.LANCZOS)
    scale = 4
    mask = Image.new("L", (size * scale, size * scale), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * scale - 1, size * scale - 1), fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)
    alpha = Image.composite(image.split()[3], Image.new("L", (size, size), 0), mask)
    image.putalpha(alpha)
    return image


def rounded_image(image, radius):
    """Esquinas redondeadas suavizadas en una imagen RGBA."""
    from PIL import ImageDraw
    image = image.convert("RGBA")
    scale = 4
    w, h = image.size
    mask = Image.new("L", (w * scale, h * scale), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * scale - 1, h * scale - 1), radius * scale, fill=255)
    mask = mask.resize((w, h), Image.LANCZOS)
    image.putalpha(Image.composite(image.split()[3], Image.new("L", (w, h), 0), mask))
    return image


def avatar_from_file(path, size, ring=None, ring_width=0):
    """Avatar redondo a partir de la foto guardada (None si no se puede leer)."""
    try:
        with Image.open(path) as source:
            photo = circle_image(source, size - 2 * ring_width)
    except (OSError, ValueError):
        return None
    if not ring_width:
        return photo
    frame = _avatar_image(size, ring, None, 0)
    frame.alpha_composite(photo, (ring_width, ring_width))
    return frame


def _palette_of(app):
    """Colores del tema activo (los mismos que usan las ventanas rediseñadas)."""
    getter = getattr(app, "_guide_palette", None)
    if callable(getter):
        try:
            return getter()
        except Exception:  # noqa: BLE001 - sin paleta: colores directos del tema
            pass
    colors = app.colors
    text = colors.get("text_primary", colors.get("text", "#ffffff"))
    return {"base": colors["bg_dark"], "surface": colors["bg_light"], "surface_hover": colors["bg_medium"],
            "border": colors["bg_medium"], "border_hover": colors.get("text_muted", text),
            "separator": colors["bg_medium"], "text": text, "muted": colors.get("text_muted", text),
            "accent": colors["accent"], "accent_hover": colors.get("accent_hover", colors["accent"]),
            "accent_pressed": colors.get("accent_hover", colors["accent"]), "on_accent": "#ffffff",
            "badge": colors["bg_medium"], "tile": colors["bg_medium"], "icon_tile": colors["bg_medium"],
            "body": text}


class CanvasAction:
    """Botón redondeado dibujado dentro de un lienzo (encabezado del perfil).

    Estados normal, hover y pulsado; ``invoke()`` como un botón de Tk.
    """

    HEIGHT = 32

    def __init__(self, canvas, x, y, text, command, palette, font, kind="secondary", anchor="nw",
                 overlay=False, icon=None):
        self.canvas = canvas
        self.command = command
        self.text = text
        self.enabled = True
        label = f"{icon}  {text}" if icon else text
        width = tkfont.Font(font=font).measure(label) + 30
        self.width = width
        tag = f"action{id(self)}"
        self.tag = tag
        if kind == "primary":
            fills = (palette["accent"], palette["accent_hover"], palette["accent_pressed"])
            outlines = fills
            ink = palette["on_accent"]
        elif overlay:
            base = palette["base"]
            fills = (_mix(base, palette["text"], 0.0), _mix(base, palette["text"], 0.12),
                     _mix(base, palette["text"], 0.2))
            outlines = (_mix(base, palette["text"], 0.25),) * 3
            ink = palette["text"]
        else:
            surface = palette["surface"]
            fills = (_mix(surface, palette["text"], 0.07), _mix(surface, palette["text"], 0.13),
                     _mix(surface, palette["text"], 0.19))
            outlines = (palette["border"], palette["border_hover"], palette["border_hover"])
            ink = palette["text"]
        alpha = 220 if overlay else 255
        self._images = {
            state: ImageTk.PhotoImage(_rounded_rect_image(width, self.HEIGHT, self.HEIGHT // 2,
                                                          _hex_to_rgb(fill) + (alpha,),
                                                          _hex_to_rgb(outline) + (255,), 1), master=canvas)
            for state, fill, outline in zip(("normal", "hover", "pressed"), fills, outlines)
        }
        if anchor == "ne":
            x -= width
        self.x, self.y = x, y
        self.bg_item = canvas.create_image(x, y, anchor="nw", image=self._images["normal"], tags=(tag,))
        self.text_item = canvas.create_text(x + width / 2, y + self.HEIGHT / 2, text=label, fill=ink,
                                            font=font, tags=(tag,))
        self._ink = ink
        self._muted = _mix(ink, fills[0], 0.5)
        self._hover = False
        canvas.tag_bind(tag, "<Enter>", self._enter)
        canvas.tag_bind(tag, "<Leave>", self._leave)
        canvas.tag_bind(tag, "<ButtonPress-1>", lambda _e: self._set("pressed"))
        canvas.tag_bind(tag, "<ButtonRelease-1>", self._release)

    def _set(self, state):
        if not self.enabled:
            state = "normal"
        try:
            self.canvas.itemconfigure(self.bg_item, image=self._images[state])
        except tk.TclError:
            pass

    def _enter(self, _event):
        self._hover = True
        self._set("hover")
        try:
            self.canvas.configure(cursor="hand2" if self.enabled else "arrow")
        except tk.TclError:
            pass

    def _leave(self, _event):
        self._hover = False
        self._set("normal")
        try:
            self.canvas.configure(cursor="")
        except tk.TclError:
            pass

    def _release(self, _event):
        inside = self._hover
        self._set("hover" if inside else "normal")
        if inside:
            self.invoke()

    def set_enabled(self, enabled):
        self.enabled = enabled
        try:
            self.canvas.itemconfigure(self.text_item, fill=self._ink if enabled else self._muted)
        except tk.TclError:
            pass

    def invoke(self):
        if self.enabled and self.command:
            self.command()

    def release(self):
        for image in self._images.values():
            release_tk_resource(image)
        self._images = {}


class ZoomSlider:
    """Deslizador horizontal dibujado con los colores del tema (zoom del editor)."""

    HEIGHT = 22

    def __init__(self, parent, palette, minimum, maximum, command, background):
        self.palette = palette
        self.minimum, self.maximum = minimum, maximum
        self.command = command
        self.value = minimum
        self.enabled = True
        self.canvas = tk.Canvas(parent, height=self.HEIGHT, bg=background, highlightthickness=0, bd=0,
                                cursor="hand2")
        self.canvas.bind("<Configure>", lambda _e: self.draw())
        self.canvas.bind("<ButtonPress-1>", self._drag)
        self.canvas.bind("<B1-Motion>", self._drag)

    def _x(self, value):
        width = max(40, self.canvas.winfo_width())
        return 9 + (width - 18) * (value - self.minimum) / (self.maximum - self.minimum)

    def draw(self):
        canvas, palette = self.canvas, self.palette
        canvas.delete("all")
        width = max(40, canvas.winfo_width())
        y = self.HEIGHT / 2
        x = self._x(self.value)
        canvas.create_line(9, y, width - 9, y, fill=palette["surface_hover"], width=4, capstyle="round")
        canvas.create_line(9, y, x, y, fill=palette["accent"] if self.enabled else palette["muted"], width=4,
                           capstyle="round")
        canvas.create_oval(x - 8, y - 8, x + 8, y + 8, fill=palette["accent"] if self.enabled else palette["muted"],
                           outline=palette["base"], width=2)

    def _drag(self, event):
        if not self.enabled:
            return
        width = max(40, self.canvas.winfo_width())
        fraction = min(1.0, max(0.0, (event.x - 9) / (width - 18)))
        self.command(self.minimum + fraction * (self.maximum - self.minimum))

    def set(self, value):
        self.value = min(self.maximum, max(self.minimum, value))
        self.draw()

    def set_enabled(self, enabled):
        self.enabled = enabled
        self.canvas.configure(cursor="hand2" if enabled else "arrow")
        self.draw()


class ProfileImageEditor:
    """Encuadre y vista previa de la foto o la portada antes de guardarla.

    Se arrastra la imagen para moverla y se acerca con la rueda del ratón o el
    control deslizante.  «Guardar» llama a ``on_save(datos, extensión, terminado)``;
    la ventana espera a ``terminado(error_texto_o_None)``: si hay error se queda
    abierta con el mensaje y el perfil no cambia.
    """

    FRAMES = {"avatar": (280, 280, 36), "banner": (540, 180, 28)}   # ancho, alto, margen
    MAX_ZOOM = 4.0

    def __init__(self, parent, app, kind, image, on_save, on_pick_other=None, avatar_path=None):
        self.app = app
        self.avatar_path = avatar_path
        self.kind = kind
        self.image = image
        self.on_save = on_save
        self.on_pick_other = on_pick_other
        self.palette = palette = _palette_of(app)
        self.font = app.ui_font_family
        self.busy = False
        self.closed = False
        frame_w, frame_h, margin = self.FRAMES[kind]
        self.frame_w, self.frame_h, self.margin = frame_w, frame_h, margin
        self.canvas_w, self.canvas_h = frame_w + 2 * margin, frame_h + 2 * margin
        # Copia reducida para dibujar rápido mientras se arrastra.
        self.display = image.copy()
        self.display.thumbnail((2000, 2000), Image.LANCZOS)
        self.display_ratio = self.display.width / image.width
        self.min_scale = max(frame_w / image.width, frame_h / image.height)
        self.zoom = 1.0
        self.center = [image.width / 2, image.height / 2]
        self._drag = None

        base = palette["base"]
        self.window = window = tk.Toplevel(parent)
        window.withdraw()
        title = app.ct("profile_editor_photo_title" if kind == "avatar" else "profile_editor_banner_title")
        window.title(title)
        window.configure(bg=base)
        window.resizable(False, False)
        window.transient(parent)
        try:
            app.apply_window_icon(window)
        except Exception:  # noqa: BLE001
            pass
        body = tk.Frame(window, bg=base)
        body.pack(fill=tk.BOTH, expand=True, padx=26, pady=(22, 20))
        tk.Label(body, text=title, bg=base, fg=palette["text"], font=(self.font, 15, "bold"),
                 anchor="w").pack(fill=tk.X)
        tk.Label(body, text=app.ct("profile_editor_hint"), bg=base, fg=palette["muted"], font=(self.font, 10),
                 anchor="w", justify="left", wraplength=self.canvas_w + (190 if kind == "avatar" else 0)
                 ).pack(fill=tk.X, pady=(4, 14))

        content = tk.Frame(body, bg=base)
        content.pack(fill=tk.X)
        self.crop_canvas = tk.Canvas(content, width=self.canvas_w, height=self.canvas_h, bg=base,
                                     highlightthickness=0, bd=0, cursor="fleur")
        self.crop_item = self.crop_canvas.create_image(0, 0, anchor="nw")
        self.crop_canvas.bind("<ButtonPress-1>", self._press)
        self.crop_canvas.bind("<B1-Motion>", self._motion)
        self.crop_canvas.bind("<MouseWheel>", self._wheel)
        self.crop_canvas.bind("<Button-4>", self._wheel)
        self.crop_canvas.bind("<Button-5>", self._wheel)

        preview_box = tk.Frame(content, bg=base)
        preview_label = tk.Label(preview_box, text=app.ct("profile_editor_preview").upper(), bg=base,
                                 fg=palette["muted"], font=(self.font, 8, "bold"), anchor="w")
        if kind == "avatar":
            self.crop_canvas.pack(side=tk.LEFT)
            preview_box.pack(side=tk.LEFT, fill=tk.Y, padx=(22, 0))
            preview_label.pack(fill=tk.X, pady=(0, 10))
            self.preview_canvas = tk.Canvas(preview_box, width=168, height=210, bg=base, highlightthickness=0, bd=0)
        else:
            self.crop_canvas.pack(fill=tk.X)
            preview_box.pack(fill=tk.X, pady=(14, 0))
            preview_label.pack(fill=tk.X, pady=(0, 8))
            self.preview_canvas = tk.Canvas(preview_box, width=self.canvas_w, height=118, bg=base,
                                            highlightthickness=0, bd=0)
        self.preview_canvas.pack(anchor="w")

        zoom_row = tk.Frame(body, bg=base)
        zoom_row.pack(fill=tk.X, pady=(14, 0))
        tk.Label(zoom_row, text=app.ct("profile_editor_zoom"), bg=base, fg=palette["muted"],
                 font=(self.font, 9, "bold")).pack(side=tk.LEFT, padx=(0, 10))
        self.zoom_scale = ZoomSlider(zoom_row, palette, 1.0, self.MAX_ZOOM, self._zoom_changed, base)
        self.zoom_scale.canvas.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.status = tk.Label(body, text="", bg=base, fg=palette["muted"], font=(self.font, 9),
                               anchor="w", justify="left", wraplength=self.canvas_w + 120)
        self.status.pack(fill=tk.X, pady=(12, 0))

        buttons = tk.Frame(body, bg=base)
        buttons.pack(fill=tk.X, pady=(10, 0))
        self.save_button = app._export_button(buttons, app.ct("profile_save"), self.save, "primary", palette,
                                              min_width=120)
        self.save_button.pack(side=tk.RIGHT)
        self.cancel_button = app._export_button(buttons, app.ct("profile_cancel"), self.close, "secondary", palette,
                                                min_width=110)
        self.cancel_button.pack(side=tk.RIGHT, padx=(0, 10))
        self.other_button = None
        if on_pick_other is not None:
            self.other_button = app._export_button(buttons, app.ct("profile_editor_other"), self.pick_other,
                                                   "secondary", palette, min_width=0, text_padding=36)
            self.other_button.pack(side=tk.LEFT)

        window.protocol("WM_DELETE_WINDOW", self.close)
        window.bind("<Escape>", lambda _e: self.close())
        window.bind("<Return>", lambda _e: self.save())
        self.redraw()

    # -- geometría -------------------------------------------------------------
    @property
    def scale(self):
        return self.min_scale * self.zoom

    def crop_box(self):
        """Recorte en coordenadas de la imagen original (lo que queda dentro del marco)."""
        crop_w, crop_h = self.frame_w / self.scale, self.frame_h / self.scale
        self._clamp(crop_w, crop_h)
        cx, cy = self.center
        return (cx - crop_w / 2, cy - crop_h / 2, cx + crop_w / 2, cy + crop_h / 2)

    def _clamp(self, crop_w, crop_h):
        width, height = self.image.width, self.image.height
        self.center[0] = min(max(self.center[0], crop_w / 2), width - crop_w / 2)
        self.center[1] = min(max(self.center[1], crop_h / 2), height - crop_h / 2)

    def _view_image(self):
        """Lo que se ve en el lienzo: la imagen, oscurecida fuera del marco."""
        from PIL import ImageDraw
        scale = self.scale
        left, top, right, bottom = self.crop_box()
        m = self.margin / scale
        region = (left - m, top - m, right + m, bottom + m)
        r = self.display_ratio
        background = Image.new("RGBA", (self.canvas_w, self.canvas_h), _hex_to_rgb(self.palette["base"]) + (255,))
        source = self.display.convert("RGBA").crop(tuple(int(round(v * r)) for v in region))
        source = source.resize((self.canvas_w, self.canvas_h), Image.BILINEAR)
        background.alpha_composite(source)
        # Fuera del marco: velo del color del fondo
        veil = Image.new("RGBA", background.size, _hex_to_rgb(self.palette["base"]) + (165,))
        mask = Image.new("L", background.size, 255)
        draw = ImageDraw.Draw(mask)
        frame = (self.margin, self.margin, self.margin + self.frame_w - 1, self.margin + self.frame_h - 1)
        if self.kind == "avatar":
            draw.ellipse(frame, fill=0)
        else:
            draw.rounded_rectangle(frame, 10, fill=0)
        background.paste(veil, (0, 0), Image.composite(veil.split()[3], Image.new("L", veil.size, 0), mask))
        outline = ImageDraw.Draw(background)
        ink = _hex_to_rgb(self.palette["text"]) + (200,)
        if self.kind == "avatar":
            outline.ellipse(frame, outline=ink, width=2)
        else:
            outline.rounded_rectangle(frame, 10, outline=ink, width=2)
        return background

    def _cropped_preview(self, width, height):
        left, top, right, bottom = self.crop_box()
        r = self.display_ratio
        return self.display.convert("RGBA").crop(
            tuple(int(round(v * r)) for v in (left, top, right, bottom))).resize((width, height), Image.LANCZOS)

    def redraw(self):
        try:
            self._photo = ImageTk.PhotoImage(self._view_image(), master=self.window)
            self.crop_canvas.itemconfigure(self.crop_item, image=self._photo)
            self._draw_preview()
        except tk.TclError:
            pass

    def _draw_preview(self):
        canvas = self.preview_canvas
        palette = self.palette
        canvas.delete("all")
        self._previews = []
        if self.kind == "avatar":
            large = circle_image(self._cropped_preview(128, 128), 128)
            small = circle_image(self._cropped_preview(40, 40), 40)
            for image, x, y in ((large, 20, 0), (small, 64, 150)):
                photo = ImageTk.PhotoImage(image, master=self.window)
                self._previews.append(photo)
                canvas.create_image(x, y, anchor="nw", image=photo)
            return
        # Portada: miniatura del encabezado del perfil (portada + avatar + nombre)
        width = self.canvas_w
        banner_h = 84
        banner = rounded_image(self._cropped_preview(width, banner_h), 8)
        photo = ImageTk.PhotoImage(banner, master=self.window)
        self._previews.append(photo)
        canvas.create_image(0, 0, anchor="nw", image=photo)
        # La foto actual del perfil (o las iniciales), como en el encabezado real
        avatar = avatar_from_file(self.avatar_path, 54, ring=palette["base"], ring_width=3) \
            if self.avatar_path else None
        initials_text = None
        if avatar is None:
            avatar = _avatar_image(54, CORPORATE_BLUE, ring=palette["base"], ring_width=3)
            initials_text = initials(self.app_name())
        photo = ImageTk.PhotoImage(avatar, master=self.window)
        self._previews.append(photo)
        canvas.create_image(14, banner_h - 27, anchor="nw", image=photo)
        if initials_text:
            canvas.create_text(41, banner_h, text=initials_text, fill=CORPORATE_BEIGE, font=(self.font, 13, "bold"))
        canvas.create_text(80, banner_h + 18, anchor="w", text=self.app_name(), fill=palette["text"],
                           font=(self.font, 11, "bold"))

    def app_name(self):
        cloud = getattr(self.app, "cloud", None)
        return cloud.display_name if cloud is not None and cloud.logged_in else "AVILON"

    # -- interacción -------------------------------------------------------------
    def _press(self, event):
        self._drag = (event.x, event.y, self.center[0], self.center[1])

    def _motion(self, event):
        if self._drag is None or self.busy:
            return
        x0, y0, cx, cy = self._drag
        self.center = [cx - (event.x - x0) / self.scale, cy - (event.y - y0) / self.scale]
        self.redraw()

    def _wheel(self, event):
        if self.busy:
            return
        up = getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0
        self.set_zoom(self.zoom * (1.1 if up else 1 / 1.1))

    def _zoom_changed(self, value):
        if not self.busy:
            self.set_zoom(float(value))

    def set_zoom(self, zoom):
        self.zoom = min(self.MAX_ZOOM, max(1.0, zoom))
        self.zoom_scale.set(self.zoom)
        self.redraw()

    def set_busy(self, busy, message="", error=False):
        self.busy = busy
        color = self.app.colors.get("danger", "#f06b78") if error else self.palette["muted"]
        try:
            self.status.configure(text=message, fg=color)
            state = "disabled" if busy else "normal"
            for button in (self.save_button, self.other_button):
                if button is not None:
                    button.configure(state=state)
            self.zoom_scale.set_enabled(not busy)
            self.window.configure(cursor="watch" if busy else "")
        except tk.TclError:
            pass

    def save(self):
        if self.busy or self.closed:
            return
        data, extension = render_profile_image(self.image, self.kind, self.crop_box())
        self.set_busy(True, self.app.ct("profile_saving"))

        def finished(error_text=None):
            if self.closed:
                return
            if error_text:
                self.set_busy(False, error_text, error=True)
            else:
                self.close()

        self.on_save(data, extension, finished)

    def pick_other(self):
        if self.busy:
            return
        callback = self.on_pick_other
        self.close()
        if callback:
            callback()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.window.grab_release()
        except tk.TclError:
            pass
        try:
            self.window.destroy()
        except tk.TclError:
            pass

    def show(self):
        window = self.window
        window.update_idletasks()
        parent = window.master
        try:
            x = parent.winfo_rootx() + (parent.winfo_width() - window.winfo_reqwidth()) // 2
            y = parent.winfo_rooty() + (parent.winfo_height() - window.winfo_reqheight()) // 3
            window.geometry(f"+{max(0, x)}+{max(0, y)}")
        except tk.TclError:
            pass
        window.deiconify()
        try:
            window.grab_set()
        except tk.TclError:
            pass
        return self


class ProfileView:
    """Contenido de «Mi perfil».  ``app`` es la AvalonGameManager."""

    CARD_RADIUS = 14
    AVATAR = 116

    def __init__(self, parent, app):
        self.app = app
        self.colors = dict(app.colors)
        self.palette = _palette_of(app)
        self.font = app.ui_font_family
        self.language = getattr(app, "current_language", "es")
        bg = self.palette["base"]
        self.frame = tk.Frame(parent, bg=bg, bd=0, highlightthickness=0)
        self.canvas = tk.Canvas(self.frame, bg=bg, highlightthickness=0, bd=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.column = tk.Frame(self.canvas, bg=bg)
        self.window_item = self.canvas.create_window(0, 0, anchor="nw", window=self.column)
        self.canvas.bind("<Configure>", self._on_resize)
        self.column.bind("<Configure>", lambda _e: self._update_scrollregion())
        self._images = []          # PhotoImage vivas de esta vista
        self._button_objects = []
        self._hero_actions = []
        self.buttons = {}          # nombre → botón (para pruebas y accesibilidad)
        self.values = {}           # clave → texto mostrado (para pruebas)
        self._signature = None
        self._wide = None
        self._width = 0
        self._hero = None
        self._hero_width = 0
        self.busy = None           # "avatar" / "banner" mientras se guarda un cambio
        self.media_error = ""      # último error al guardar (se muestra en el encabezado)
        self.render()

    # -- utilidades ---------------------------------------------------------
    def t(self, key):
        return self.app.ct(key)

    def _photo(self, image):
        photo = ImageTk.PhotoImage(image, master=self.frame)
        self._images.append(photo)
        return photo

    def _release_hero_actions(self):
        for action in self._hero_actions:
            action.release()
        self._hero_actions = []

    def _release_images(self):
        for photo in self._images:
            release_tk_resource(photo)
        self._images = []
        for button in self._button_objects:
            button.release()
        self._button_objects = []
        self._release_hero_actions()

    def destroy(self):
        self._release_images()
        try:
            self.frame.destroy()
        except tk.TclError:
            pass

    def scroll(self, units):
        region = self.canvas.bbox("all")
        if region and region[3] - region[1] > self.canvas.winfo_height():
            self.canvas.yview_scroll(units, "units")

    def _update_scrollregion(self):
        try:
            self.canvas.configure(scrollregion=(0, 0, max(1, self.canvas.winfo_width()),
                                                self.column.winfo_reqheight() + 24))
        except tk.TclError:
            pass

    def _on_resize(self, event):
        width = min(MAX_WIDTH, max(320, event.width - 2 * OUTER_PAD))
        x = max(0, (event.width - width) // 2)
        self.canvas.coords(self.window_item, x, 0)
        self.canvas.itemconfigure(self.window_item, width=width)
        self._width = width
        wide = width >= TWO_COLUMNS_FROM
        if wide != self._wide:
            self._wide = wide
            self._layout()
        self._draw_hero(width)
        self._update_scrollregion()

    # -- datos ----------------------------------------------------------------
    def snapshot(self):
        """Todo lo que se muestra, leído en este momento de la sesión real."""
        app = self.app
        cloud = app.cloud
        games = list(getattr(app, "games", []) or [])
        data = {
            "games": len(games),
            "favorites": sum(1 for game in games if game.get("favorite")),
            "logged_in": bool(cloud is not None and cloud.logged_in),
        }
        if data["logged_in"]:
            profile = cloud.profile() or {}
            media = self._media()
            data.update({
                "user_id": profile.get("id"),
                "display_name": profile.get("display_name") or "",
                "username": profile.get("username"),
                "email": profile.get("email") or "",
                "email_verified": profile.get("email_verified"),
                "created_at": profile.get("created_at"),
                "checking": bool(getattr(app, "_profile_fetching", False)),
                "deleting": bool(getattr(app, "_account_deletion", None)),
                "deletion_incomplete": bool(getattr(cloud, "deletion_incomplete", lambda: False)()),
                "avatar": media.get("avatar"),
                "banner": media.get("banner"),
                "media_supported": media.get("supported"),
                "busy": self.busy,
                "media_error": self.media_error,
            })
        return data

    def _media(self):
        getter = getattr(self.app, "_current_profile_media", None)
        if callable(getter):
            return getter() or {}
        cloud = self.app.cloud
        return cloud.profile_media() if cloud is not None and cloud.logged_in else {}

    def refresh(self, force=False):
        """Volver a dibujar si ha cambiado algún dato (o siempre con ``force``)."""
        if force or self.snapshot() != self._signature:
            self.render()

    def render(self):
        data = self.snapshot()
        self._signature = data
        for child in self.column.winfo_children():
            child.destroy()
        self._release_images()
        self.buttons = {}
        self.values = {}
        self._hero = None
        bg = self.palette["base"]

        title = tk.Label(self.column, text=self.t("profile_title"), bg=bg, fg=self.palette["text"],
                         font=(self.font, 18, "bold"), anchor="w")
        title.pack(fill=tk.X, pady=(0, 14))

        self._build_hero(data)
        self.cards = tk.Frame(self.column, bg=bg)
        self.cards.pack(fill=tk.X)
        self.info_card = self._build_info_card(self.cards, data)
        self.library_card = self._build_library_card(self.cards, data)
        self.actions_card = self._build_actions_card(self.column, data)
        self.danger_card = self._build_danger_card(self.column, data) if data["logged_in"] else None
        self._wide = None
        if self._width:
            self._wide = self._width >= TWO_COLUMNS_FROM
        self._layout()
        if self._width:
            self._draw_hero(self._width)

    # -- componentes ----------------------------------------------------------
    def _panel(self, parent, border=None):
        """Tarjeta redondeada con borde fino (la de la guía y la configuración)."""
        palette = self.palette
        maker = getattr(self.app, "_guide_panel", None)
        if callable(maker):
            outer, inner, _paint = maker(parent, palette["surface"], border or palette["border"], palette["base"],
                                         radius=self.CARD_RADIUS)
            return outer, inner
        outer = tk.Frame(parent, bg=palette["surface"], highlightthickness=1,
                         highlightbackground=border or palette["border"], bd=0)
        return outer, outer

    def _card(self, parent, title, accent=None, border=None):
        palette = self.palette
        card, body = self._panel(parent, border)
        surface = palette["surface"]
        inner = tk.Frame(body, bg=surface)
        inner.pack(fill=tk.BOTH, expand=True, padx=10, pady=(6, 8))
        header = tk.Frame(inner, bg=surface)
        header.pack(fill=tk.X, pady=(0, 12))
        bar = tk.Canvas(header, width=4, height=16, bg=surface, highlightthickness=0, bd=0)
        bar.create_rectangle(0, 0, 4, 16, fill=accent or palette["accent"], outline="")
        bar.pack(side=tk.LEFT, padx=(0, 10))
        tk.Label(header, text=title.upper(), bg=surface, fg=palette["muted"],
                 font=(self.font, 9, "bold"), anchor="w").pack(side=tk.LEFT)
        return card, inner

    def _row(self, parent, key, label, value, value_color=None, first=False):
        palette = self.palette
        surface = palette["surface"]
        if not first:
            tk.Frame(parent, bg=palette["separator"], height=1).pack(fill=tk.X, pady=0)
        row = tk.Frame(parent, bg=surface)
        row.pack(fill=tk.X, pady=9)
        tk.Label(row, text=label, bg=surface, fg=palette["muted"], font=(self.font, 10),
                 anchor="w").pack(side=tk.LEFT)
        value_label = tk.Label(row, text=value, bg=surface, fg=value_color or palette["text"],
                               font=(self.font, 10, "bold"), anchor="e", justify="right")
        value_label.pack(side=tk.RIGHT, padx=(16, 0))
        self.values[key] = value
        return value_label

    # -- encabezado: portada, foto, nombre y botones de edición ------------------
    def _build_hero(self, data):
        palette = self.palette
        outer, body = self._panel(self.column)
        outer.pack(fill=tk.X, pady=(0, 16))
        hero = tk.Canvas(body, height=300, bg=palette["surface"], highlightthickness=0, bd=0)
        hero.pack(fill=tk.X)
        self._hero = hero
        self._hero_panel = outer
        self._hero_data = data
        self._hero_width = 0
        if data["logged_in"]:
            self.values["display_name"] = data["display_name"]
            self.values["email_header"] = data["email"]
            self.values["badge"] = self.t("profile_badge_account")
            self.values["avatar"] = data["avatar"] or ""
            self.values["banner"] = data["banner"] or ""
        else:
            self.values["display_name"] = self.t("profile_guest_title")
            self.values["badge"] = self.t("profile_badge_guest")

    def _banner_height(self, width):
        return int(min(210, max(128, width / 3.6)))

    def _draw_hero(self, width):
        hero = self._hero
        if hero is None or not hero.winfo_exists() or width == self._hero_width:
            return
        self._hero_width = width
        data = self._hero_data
        palette = self.palette
        hero.delete("all")
        self._release_hero_actions()
        self.buttons = {k: v for k, v in self.buttons.items() if not isinstance(v, CanvasAction)}
        inner_w = max(200, width - 2 * self.CARD_RADIUS)   # ancho del lienzo dentro de la tarjeta
        banner_h = self._banner_height(inner_w)
        avatar = self.AVATAR
        logged_in = data["logged_in"]

        # Portada: imagen del usuario (recortada como «cover») o degradado del tema
        banner = None
        if logged_in and data.get("banner"):
            try:
                with Image.open(data["banner"]) as source:
                    source = source.convert("RGB")
                    box = cover_box(source.width, source.height, inner_w, banner_h)
                    banner = source.crop(tuple(int(round(v)) for v in box)).resize((inner_w, banner_h),
                                                                                    Image.LANCZOS)
            except (OSError, ValueError):
                banner = None
        if banner is None:
            if logged_in:
                start = _mix(palette["surface"], palette["accent"], 0.42)
                end = _mix(palette["surface"], palette["accent"], 0.12)
            else:
                start = _mix(palette["surface"], palette["text"], 0.10)
                end = _mix(palette["surface"], palette["text"], 0.04)
            banner = _gradient(inner_w, banner_h, start, end)
        hero.create_image(0, 0, anchor="nw", image=self._photo(rounded_image(banner, 10)))

        # Foto de perfil, sobre la portada
        ax, ay = 22, banner_h - avatar // 2
        ring = palette["surface"]
        image = None
        if logged_in and data.get("avatar"):
            image = avatar_from_file(data["avatar"], avatar, ring=ring, ring_width=5)
        if image is not None:
            hero.create_image(ax, ay, anchor="nw", image=self._photo(image))
        elif logged_in:
            image = _avatar_image(avatar, CORPORATE_BLUE, ring=ring, ring_width=5)
            hero.create_image(ax, ay, anchor="nw", image=self._photo(image))
            hero.create_text(ax + avatar // 2, ay + avatar // 2, text=initials(data["display_name"]),
                             fill=CORPORATE_BEIGE, font=(self.font, 30, "bold"))
        else:
            hero.create_image(ax, ay, anchor="nw", image=self._photo(_avatar_image(avatar, ring)))
            figure = _guest_avatar_image(avatar - 10, _mix(palette["surface"], palette["text"], 0.10),
                                         palette["muted"])
            hero.create_image(ax + 5, ay + 5, anchor="nw", image=self._photo(figure))

        # Nombre, correo y distintivo
        text_x = ax + avatar + 18
        badge_font = tkfont.Font(family=self.font, size=9, weight="bold")
        badge_text = self.values["badge"]
        bw = badge_font.measure(badge_text) + 26
        available = max(80, inner_w - text_x - bw - 16)
        name_font = tkfont.Font(family=self.font, size=19, weight="bold")
        detail_font = tkfont.Font(family=self.font, size=11)
        name = self.values["display_name"]
        detail = data["email"] if logged_in else self.t("profile_guest_subtitle")
        hero.create_text(text_x, banner_h + 14, anchor="nw", text=self._fit(name, name_font, available),
                         fill=palette["text"], font=name_font)
        hero.create_text(text_x, banner_h + 48, anchor="nw", text=self._fit(detail, detail_font, available),
                         fill=palette["muted"], font=detail_font)
        if logged_in:
            fill, outline, ink = palette["badge"], _mix(palette["badge"], palette["accent"], 0.45), palette["text"]
        else:
            fill, outline, ink = palette["surface"], palette["border_hover"], palette["muted"]
        pill = _rounded_rect_image(bw, 26, 13, _hex_to_rgb(fill) + (255,), _hex_to_rgb(outline) + (255,), 1)
        hero.create_image(inner_w - bw, banner_h + 16, anchor="nw", image=self._photo(pill))
        hero.create_text(inner_w - bw / 2, banner_h + 29, text=badge_text, fill=ink, font=badge_font)

        height = ay + avatar + 6
        if logged_in:
            height = self._draw_media_actions(hero, data, inner_w, banner_h, text_x, ay + avatar)
        hero.configure(height=height, width=inner_w)

    def _draw_media_actions(self, hero, data, width, banner_h, text_x, avatar_bottom):
        """Botones de edición integrados: portada (sobre ella) y foto (bajo el nombre)."""
        palette = self.palette
        font = (self.font, 9, "bold")
        busy = data.get("busy")
        enabled = busy is None and data.get("media_supported") is not False

        def action(name, x, y, text, command, anchor="nw", overlay=False, icon=None):
            button = CanvasAction(hero, x, y, text, command, palette, font, anchor=anchor, overlay=overlay,
                                  icon=icon)
            button.set_enabled(enabled)
            self._hero_actions.append(button)
            self.buttons[name] = button
            return button

        # Portada: arriba a la derecha, sobre la imagen
        x = width - 12
        has_banner = bool(data.get("banner"))
        if has_banner:
            remove = action("remove_banner", x, 12, self.t("profile_remove_banner"),
                            lambda: self.remove_image("banner"), anchor="ne", overlay=True)
            x = remove.x - 8
        action("change_banner", x, 12, self.t("profile_change_banner" if has_banner else "profile_add_banner"),
               lambda: self.choose_image("banner"), anchor="ne", overlay=True, icon="🖼")

        # Foto: bajo el nombre (o bajo la foto si no caben)
        has_avatar = bool(data.get("avatar"))
        labels = [("change_photo", self.t("profile_change_photo" if has_avatar else "profile_add_photo"),
                   lambda: self.choose_image("avatar"), "primary")]
        if has_avatar:
            labels.append(("remove_photo", self.t("profile_remove_photo"), lambda: self.remove_image("avatar"),
                           "secondary"))
        measure = tkfont.Font(font=font).measure
        total = sum(measure(text) + 30 for _, text, _, _ in labels) + 8 * (len(labels) - 1)
        if text_x + total <= width:
            x, y = text_x, banner_h + 80
        else:
            x, y = 22, avatar_bottom + 12
        for name, text, command, kind in labels:
            button = CanvasAction(hero, x, y, text, command, palette, font, kind=kind)
            button.set_enabled(enabled)
            self._hero_actions.append(button)
            self.buttons[name] = button
            x += button.width + 8
        bottom = max(avatar_bottom + 6, y + CanvasAction.HEIGHT + 6)

        # Estado: guardando, error o servidor sin soporte
        status, color = "", palette["muted"]
        if busy:
            status = self.t("profile_saving")
        elif data.get("media_error"):
            status, color = data["media_error"], self.colors.get("danger", "#f06b78")
        elif data.get("media_supported") is False:
            status = self.t("profile_err_unsupported")
        self.values["media_status"] = status
        if status:
            status_font = tkfont.Font(family=self.font, size=9)
            hero.create_text(22, bottom + 6, anchor="nw", text=self._fit(status, status_font, width - 44),
                             fill=color, font=status_font)
            bottom += 28
        return bottom + 4

    @staticmethod
    def _fit(text, font, width):
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1]
        return text + "…"

    # -- edición de la foto y la portada ---------------------------------------
    def _set_busy(self, kind, error=""):
        self.busy = kind
        self.media_error = error
        self.refresh(force=True)

    def choose_image(self, kind):
        """Elegir un archivo, validarlo y abrir el editor con vista previa."""
        if self.busy is not None or not (self.app.cloud and self.app.cloud.logged_in):
            return
        patterns = " ".join(f"*{ext}" for ext in PROFILE_IMAGE_EXTENSIONS)
        patterns += " " + patterns.upper()
        path = filedialog.askopenfilename(
            parent=self.frame.winfo_toplevel(), title=self.t("profile_choose_image"),
            filetypes=[(self.t("profile_image_files"), patterns), (self.t("profile_all_files"), "*.*")])
        if not path:
            return
        self.open_editor(kind, path)

    def open_editor(self, kind, path):
        try:
            image = load_profile_image(path, kind)
        except ProfileImageError as error:
            messagebox.showerror(self.t("profile_title"), error.text(self.t), parent=self.frame.winfo_toplevel())
            return None
        self.media_error = ""
        editor = ProfileImageEditor(self.frame.winfo_toplevel(), self.app, kind, image,
                                    on_save=lambda data, ext, done: self.save_image(kind, data, ext, done),
                                    on_pick_other=lambda: self.choose_image(kind),
                                    avatar_path=self._media().get("avatar"))
        self.editor = editor
        return editor.show()

    def save_image(self, kind, data, extension, done=None):
        """Subir la imagen ya procesada (la nube decide; el perfil anterior se conserva si falla)."""
        cloud = self.app.cloud
        user_id = cloud.user_id if cloud is not None else None
        self._set_busy(kind)

        def finished(media, error):
            self._finish_change(user_id, media, error, done)

        try:
            started = cloud.set_profile_image(kind, data, extension, finished)
        except ValueError:
            started = False
        if not started:
            self._finish_change(user_id, None, ValueError("profile_err_save"), done)

    def remove_image(self, kind):
        if self.busy is not None or not (self.app.cloud and self.app.cloud.logged_in):
            return
        question = self.t("profile_remove_photo_confirm" if kind == "avatar" else "profile_remove_banner_confirm")
        if not messagebox.askyesno(self.t("profile_title"), question, parent=self.frame.winfo_toplevel()):
            return
        cloud = self.app.cloud
        user_id = cloud.user_id
        self._set_busy(kind)
        if not cloud.remove_profile_image(kind, lambda media, error: self._finish_change(user_id, media, error)):
            self._finish_change(user_id, None, ValueError("profile_err_save"))

    def _error_text(self, error):
        from avilon_cloud import CloudError, error_text
        if isinstance(error, CloudError) and error.code == "profile_media_unsupported":
            return self.t("profile_err_unsupported")
        text = self.t("profile_err_save")
        if isinstance(error, CloudError) and error.code == "network":
            text += " " + error_text(self.language, error)
        return text

    def _finish_change(self, user_id, media, error, done=None):
        from avilon_cloud import AccountChangedError
        app = self.app
        self.busy = None
        if isinstance(error, AccountChangedError):
            self.media_error = ""
            message = None
        elif error is not None:
            message = self._error_text(error)
            self.media_error = message
        else:
            self.media_error = ""
            message = None
            notify = getattr(app, "_set_profile_media", None)
            if callable(notify):
                notify(media, user_id)
        if done is not None:
            done(message)
        try:
            if self.frame.winfo_exists():
                self.refresh(force=True)
        except tk.TclError:
            pass

    def _build_info_card(self, parent, data):
        card, inner = self._card(parent, self.t("profile_account_section"))
        colors = self.colors
        muted = self.palette["muted"]
        if data["logged_in"]:
            unavailable = self.t("profile_unavailable")
            checking = data["checking"]
            self._row(inner, "username", self.t("profile_username"), data["username"] or unavailable,
                      None if data["username"] else muted, first=True)
            self._row(inner, "email", self.t("profile_email"), data["email"] or unavailable)
            verified = data["email_verified"]
            if verified is True:
                text, color = "✓ " + self.t("profile_verified"), colors.get("success", "#42d6a4")
            elif verified is False:
                text, color = self.t("profile_unverified"), colors.get("warning", "#f1a85b")
            else:
                text = self.t("profile_checking") if checking else unavailable
                color = muted
            self._row(inner, "verification", self.t("profile_verification"), text, color)
            created = format_date(data["created_at"], self.language)
            self._row(inner, "created", self.t("profile_created"),
                      created or (self.t("profile_checking") if checking else unavailable),
                      None if created else muted)
            self._row(inner, "session", self.t("profile_session_type"), self.t("profile_session_account"))
        else:
            self._row(inner, "session", self.t("profile_session_type"), self.t("profile_session_guest"), first=True)
            self._row(inner, "account", self.t("profile_account_label"), self.t("profile_no_account"), muted)
        return card

    def _build_library_card(self, parent, data):
        card, inner = self._card(parent, self.t("profile_library_section"))
        palette = self.palette
        stats = tk.Frame(inner, bg=palette["surface"])
        stats.pack(fill=tk.X, pady=(0, 6))
        tile_bg = palette["tile"]
        for column, (key, label) in enumerate((("games", self.t("profile_games")),
                                               ("favorites", self.t("profile_favorites")))):
            tile = tk.Frame(stats, bg=tile_bg)
            tile.grid(row=0, column=column, sticky="nsew", padx=(0, 10) if column == 0 else (0, 0))
            stats.columnconfigure(column, weight=1, uniform="stats")
            tk.Label(tile, text=str(data[key]), bg=tile_bg, fg=palette["text"],
                     font=(self.font, 22, "bold"), anchor="w").pack(fill=tk.X, padx=16, pady=(12, 0))
            tk.Label(tile, text=label, bg=tile_bg, fg=palette["muted"],
                     font=(self.font, 9), anchor="w").pack(fill=tk.X, padx=16, pady=(0, 12))
            self.values[key] = str(data[key])
        storage = self.t("profile_storage_cloud" if data["logged_in"] else "profile_storage_local")
        self._row(inner, "storage", self.t("profile_storage"), storage)
        return card

    def _button(self, parent, name, text, command, kind):
        colors = dict(self.colors)
        colors.update({"bg_medium": _mix(self.palette["surface"], self.palette["text"], 0.07),
                       "text_primary": self.palette["text"]})
        button = PillButton(parent, text, command, kind, colors, (self.font, 10, "bold"), self.palette["surface"])
        self._button_objects.append(button)
        self.buttons[name] = button
        return button

    def _build_actions_card(self, parent, data):
        card, inner = self._card(parent, self.t("profile_actions_section"))
        palette = self.palette
        self.actions_row = tk.Frame(inner, bg=palette["surface"])
        self.actions_row.pack(fill=tk.X)
        self.action_buttons = []
        app = self.app
        if data["logged_in"]:
            self.logout_button = self._button(self.actions_row, "logout", self.t("profile_logout"),
                                              app.logout_cloud, "danger")
            hint = self.t("profile_logout_hint")
        else:
            self.action_buttons.append(self._button(self.actions_row, "login", self.t("profile_login"),
                                                    app.show_login_window, "primary"))
            self.logout_button = None
            hint = self.t("profile_login_hint")
        self._hint_label = tk.Label(inner, text=hint, bg=palette["surface"], fg=palette["muted"],
                                    font=(self.font, 9), anchor="w", justify="left", wraplength=640)
        self._hint_label.pack(fill=tk.X, pady=(14, 0))
        return card

    def _build_danger_card(self, parent, data):
        """«Eliminar cuenta»: separada del resto y en rojo (acción irreversible)."""
        palette = self.palette
        danger = self.colors.get("danger", "#f06b78")
        card, inner = self._card(parent, self.t("profile_danger_section"), accent=danger,
                                 border=_mix(palette["border"], danger, 0.45))
        if data.get("deletion_incomplete"):
            text, color = self.t("delete_account_incomplete"), danger
        else:
            text, color = self.t("delete_account_hint"), palette["muted"]
        self._danger_label = tk.Label(inner, text=text, bg=palette["surface"], fg=color, font=(self.font, 9),
                                      anchor="w", justify="left", wraplength=640)
        self._danger_label.pack(fill=tk.X, pady=(0, 14))
        deleting = data.get("deleting")
        label = self.t("delete_account_deleting" if deleting else "delete_account")
        self.delete_button = self._button(inner, "delete_account", label, self.app.delete_account, "destructive")
        if deleting:
            self.delete_button.disable()
        self.delete_button.canvas.pack(anchor="w")
        return card

    # -- distribución ---------------------------------------------------------
    def _layout(self):
        if not hasattr(self, "info_card"):
            return
        wide = bool(self._wide)
        for card in (self.info_card, self.library_card):
            card.grid_forget()
        self.cards.columnconfigure(0, weight=1, uniform="cards")
        self.cards.columnconfigure(1, weight=1 if wide else 0, uniform="cards" if wide else "")
        if wide:
            self.info_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=(0, 16))
            self.library_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0), pady=(0, 16))
        else:
            self.info_card.grid(row=0, column=0, columnspan=2, sticky="nsew", pady=(0, 16))
            self.library_card.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(0, 16))
        self.actions_card.pack_forget()
        self.actions_card.pack(fill=tk.X, pady=(0, 8 if self.danger_card is None else 16))
        if self.danger_card is not None:
            self.danger_card.pack_forget()
            self.danger_card.pack(fill=tk.X, pady=(0, 8))
        # Botones: en fila (cerrar sesión a la derecha) o apilados si no caben.
        buttons = list(self.action_buttons) + ([self.logout_button] if self.logout_button else [])
        for button in buttons:
            button.canvas.pack_forget()
        if wide:
            for button in self.action_buttons:
                button.canvas.pack(side=tk.LEFT, padx=(0, 10))
            if self.logout_button:
                # Solo, se alinea a la izquierda como el resto de acciones.
                self.logout_button.canvas.pack(side=tk.RIGHT if self.action_buttons else tk.LEFT)
        else:
            for button in buttons:
                button.canvas.pack(anchor="w", pady=(0, 8))
        if self._width:
            self._hint_label.configure(wraplength=max(240, self._width - 80))
            if self.danger_card is not None:
                self._danger_label.configure(wraplength=max(240, self._width - 80))


class TypedConfirmDialog:
    """Confirmación final de una acción irreversible: hay que escribir ``expected``
    (sin distinguir mayúsculas).  ``show()`` devuelve True solo si se confirma."""

    def __init__(self, parent, colors, font, title, message, expected, confirm_text, cancel_text):
        self.result = False
        self.expected = (expected or "").strip().lower()
        danger = colors.get("danger", "#f06b78")
        bg = colors["bg_light"]
        self.window = window = tk.Toplevel(parent)
        window.withdraw()
        window.title(title)
        window.configure(bg=bg)
        window.resizable(False, False)
        window.transient(parent)
        body = tk.Frame(window, bg=bg)
        body.pack(fill=tk.BOTH, expand=True, padx=26, pady=22)
        tk.Label(body, text=title, bg=bg, fg=danger, font=(font, 13, "bold"), anchor="w").pack(fill=tk.X)
        tk.Label(body, text=message, bg=bg, fg=colors["text_primary"], font=(font, 10), anchor="w",
                 justify="left", wraplength=420).pack(fill=tk.X, pady=(10, 4))
        tk.Label(body, text=expected, bg=bg, fg=colors["text_secondary"], font=(font, 10, "bold"),
                 anchor="w").pack(fill=tk.X, pady=(0, 10))
        self.value = tk.StringVar()
        self.entry = tk.Entry(body, textvariable=self.value, font=(font, 11), relief="flat",
                              bg=colors["bg_medium"], fg=colors["text_primary"],
                              insertbackground=colors["text_primary"], highlightthickness=1,
                              highlightbackground=_mix(colors["bg_medium"], danger, 0.3), highlightcolor=danger)
        self.entry.pack(fill=tk.X, ipady=6)
        row = tk.Frame(body, bg=bg)
        row.pack(fill=tk.X, pady=(18, 0))
        self.cancel_button = PillButton(row, cancel_text, self.cancel, "secondary", colors, (font, 10, "bold"),
                                        bg, min_width=110)
        self.confirm_button = PillButton(row, confirm_text, self.confirm, "destructive", colors,
                                         (font, 10, "bold"), bg, min_width=170)
        self.confirm_button.canvas.pack(side=tk.RIGHT)
        self.cancel_button.canvas.pack(side=tk.RIGHT, padx=(0, 10))
        self.value.trace_add("write", lambda *_: self._update())
        self._update()
        window.protocol("WM_DELETE_WINDOW", self.cancel)
        window.bind("<Escape>", lambda _e: self.cancel())
        window.bind("<Return>", lambda _e: self.confirm())

    def matches(self):
        return bool(self.expected) and self.value.get().strip().lower() == self.expected

    def _update(self):
        try:
            self.confirm_button.canvas.configure(cursor="hand2" if self.matches() else "arrow")
            self.confirm_button.canvas.itemconfigure(
                self.confirm_button.text_item, fill="#ffffff" if self.matches() else "#9a9aa2")
        except tk.TclError:
            pass

    def confirm(self):
        if not self.matches():
            self.entry.focus_set()
            return
        self.result = True
        self.close()

    def cancel(self):
        self.result = False
        self.close()

    def close(self):
        for button in (self.cancel_button, self.confirm_button):
            button.release()
        try:
            self.window.grab_release()
            self.window.destroy()
        except tk.TclError:
            pass

    def show(self):
        window = self.window
        window.update_idletasks()
        parent = window.master
        try:
            x = parent.winfo_rootx() + (parent.winfo_width() - window.winfo_reqwidth()) // 2
            y = parent.winfo_rooty() + (parent.winfo_height() - window.winfo_reqheight()) // 3
            window.geometry(f"+{max(0, x)}+{max(0, y)}")
        except tk.TclError:
            pass
        window.deiconify()
        try:
            window.grab_set()
        except tk.TclError:
            pass
        self.entry.focus_set()
        window.wait_window()
        return self.result
