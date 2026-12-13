"""Ventana de inicio de sesión y registro de AVILON."""

import time
import tkinter as tk
import tkinter.font as tkFont

from PIL import Image, ImageDraw, ImageFilter, ImageTk

from avilon_cloud import CloudError, cloud_text, error_text, parse_recovery_input, valid_email


# Negro y grises con los colores corporativos de AVILON: azul #1D416F (principal)
# y beige #D7CAAD (secundario).
PALETTE = {
    "bg": "#08090d",
    "panel": "#111219",
    "card_border": "#23252f",
    "field": "#171922",
    "field_hover": "#1b1e28",
    "field_focus": "#1d1f2b",
    "border": "#2a2d39",
    "border_hover": "#3a3d4c",
    "border_filled": "#343746",
    "border_focus": "#3A6BA8",   # azul claro: el borde de foco se distingue del fondo
    "text": "#f2f3f7",
    "muted": "#9497a8",
    "faint": "#5f6273",
    # Azul corporativo y sus variantes (mismo tono, distinta luminosidad).
    "accent": "#1D416F",           # color principal
    "accent_hover": "#244E83",     # hover: más claro (texto blanco legible)
    "accent_active": "#15304F",    # pulsado: más oscuro
    "accent_disabled": "#1E2A3A",  # desactivado: apagado y casi gris
    "accent_soft": "#8FB4E3",      # textos destacados sobre fondo oscuro
    # Beige corporativo (secundario) y sus variantes.
    "accent_2": "#D7CAAD",           # color secundario
    "accent_2_hover": "#E8DFCB",     # hover: más claro
    "accent_2_active": "#B9AB8C",    # pulsado: más oscuro
    "accent_2_disabled": "#3F3B33",  # desactivado: apagado, casi gris
    "error": "#ff6b81",
    "error_bg": "#24141b",
    "error_field": "#1d151b",
    "success": "#34d399",
    "success_bg": "#0f211b",
}

# Margen transparente alrededor de campos y botones: deja sitio al anillo de
# foco y mantiene todos los controles alineados entre sí.
INSET = 2


def _hex_to_rgb(value):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    ra, ga, ba = _hex_to_rgb(a)
    rb, gb, bb = _hex_to_rgb(b)
    return "#%02x%02x%02x" % (int(ra + (rb - ra) * t), int(ga + (gb - ga) * t), int(ba + (bb - ba) * t))


def _rounded_rect_image(width, height, radius, fill, outline=None, outline_width=0, scale=3):
    """Rectángulo redondeado antialiasado como imagen RGBA."""
    big = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    draw.rounded_rectangle(
        (0, 0, width * scale - 1, height * scale - 1), radius=radius * scale,
        fill=fill, outline=outline, width=outline_width * scale,
    )
    return big.resize((width, height), Image.LANCZOS)


def _gradient_rounded_image(width, height, radius, start, end, glow=0.0, ease=1.0):
    """Degradado horizontal.  Con ``ease`` > 1 el color inicial ocupa más ancho y el
    final solo aparece hacia el extremo (deja legible el texto blanco centrado)."""
    base = Image.new("RGBA", (width, height))
    sr, sg, sb = _hex_to_rgb(start)
    er, eg, eb = _hex_to_rgb(end)
    pixels = base.load()
    for x in range(width):
        t = (x / max(1, width - 1)) ** ease
        color = (
            min(255, int(sr + (er - sr) * t + 255 * glow * 0.12)),
            min(255, int(sg + (eg - sg) * t + 255 * glow * 0.12)),
            min(255, int(sb + (eb - sb) * t + 255 * glow * 0.12)),
            255,
        )
        for y in range(height):
            pixels[x, y] = color
    mask = _rounded_rect_image(width, height, radius, (255, 255, 255, 255)).split()[3]
    base.putalpha(mask)
    return base


def release_tk_resource(resource):
    """Liberar YA, desde el hilo de Tk, una imagen o variable de Tk.

    Las imágenes (PIL o tkinter) y las variables de Tk borran su parte de Tcl
    en ``__del__``.  Si ese ``__del__`` lo ejecuta el recolector de basura de
    Python desde un hilo secundario (p. ej. el de sincronización), la llamada a
    Tk tiene que esperar al hilo principal: retrasos o bloqueos.  Aquí se borra
    el recurso de Tcl en el hilo principal y se neutraliza su ``__del__``.
    """
    if isinstance(resource, ImageTk.PhotoImage):
        photo = getattr(resource, "_PhotoImage__photo", None)
        if photo is None:
            return
        del resource._PhotoImage__photo     # el __del__ de PIL ya no tocará Tk
        resource = photo
    if isinstance(resource, tk.Image):
        name, resource.name = resource.name, None   # tkinter.Image.__del__ no hace nada sin nombre
        if name:
            try:
                resource.tk.call("image", "delete", name)
            except tk.TclError:
                pass
    elif isinstance(resource, tk.Variable):
        interp, resource._tk = resource._tk, None   # tkinter.Variable.__del__ no hace nada sin intérprete
        if interp is None:
            return
        try:
            if interp.getboolean(interp.call("info", "exists", resource._name)):
                interp.globalunsetvar(resource._name)
            for command in resource._tclCommands or ():
                interp.deletecommand(command)
        except tk.TclError:
            pass
        resource._tclCommands = None


def collect_tk_resources(*roots):
    """Imágenes y variables de Tk guardadas en los objetos dados (y sus componentes)."""
    found, seen = [], set()

    def visit(value, depth):
        if id(value) in seen or depth > 4:
            return
        seen.add(id(value))
        if isinstance(value, (ImageTk.PhotoImage, tk.Image, tk.Variable)):
            found.append(value)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                visit(item, depth + 1)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item, depth + 1)
        elif isinstance(value, (RoundedField, GradientButton, AuthWindow)):
            for item in vars(value).values():
                visit(item, depth + 1)

    for root in roots:
        visit(root, 0)
    return found


def _field_image(width, height, radius, fill, outline, line, ring=None, scale=3):
    """Fondo de un campo: rectángulo redondeado con margen INSET y anillo de foco opcional."""
    big = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    if ring:
        draw.rounded_rectangle((0, 0, width * scale - 1, height * scale - 1),
                               radius=(radius + INSET) * scale, fill=ring)
    inset = INSET * scale
    draw.rounded_rectangle(
        (inset, inset, width * scale - 1 - inset, height * scale - 1 - inset), radius=radius * scale,
        fill=fill, outline=outline, width=line * scale,
    )
    return big.resize((width, height), Image.LANCZOS)


# Curva del degradado azul → beige de los botones: el texto blanco queda sobre azul.
BUTTON_GRADIENT_EASE = 3.4


def _button_image(width, height, radius, start, end, glow=0.0, sheen=True):
    """Botón con degradado horizontal, brillo superior y margen INSET."""
    inner = _gradient_rounded_image(width - 2 * INSET, height - 2 * INSET, radius, start, end, glow,
                                    ease=BUTTON_GRADIENT_EASE)
    if sheen:
        light = Image.new("RGBA", inner.size, (255, 255, 255, 0))
        light_draw = ImageDraw.Draw(light)
        half = inner.height // 2
        for y in range(half):
            light_draw.line([(0, y), (inner.width, y)], fill=(255, 255, 255, int(34 * (1 - y / half))))
        light.putalpha(Image.composite(light.split()[3], Image.new("L", inner.size, 0), inner.split()[3]))
        inner = Image.alpha_composite(inner, light)
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    canvas.alpha_composite(inner, (INSET, INSET))
    return canvas


class RoundedField:
    """Campo de texto redondeado con etiqueta y estados: normal, hover, foco, relleno y error."""

    HEIGHT = 46

    def __init__(self, parent, label, width, show=None, toggle_texts=None, font_family="Sans"):
        self.parent = parent
        self.width = width
        self.height = self.HEIGHT
        self.secret = show is not None
        self.revealed = False
        self.toggle_texts = toggle_texts
        self.frame = tk.Frame(parent, bg=PALETTE["panel"])

        self.label = tk.Label(
            self.frame, text=label, bg=PALETTE["panel"], fg=PALETTE["muted"],
            font=(font_family, 9, "bold"), anchor="w",
        )
        self.label.pack(fill="x", padx=INSET, pady=(0, 5))

        self.canvas = tk.Canvas(
            self.frame, width=width, height=self.height, bg=PALETTE["panel"],
            highlightthickness=0, bd=0, cursor="xterm",
        )
        self.canvas.pack(anchor="w")
        styles = {
            "normal": (PALETTE["field"], PALETTE["border"], 1, None),
            "filled": (PALETTE["field"], PALETTE["border_filled"], 1, None),
            "hover": (PALETTE["field_hover"], PALETTE["border_hover"], 1, None),
            "focus": (PALETTE["field_focus"], PALETTE["border_focus"], 1, _hex_to_rgb(PALETTE["accent"]) + (70,)),
            "error": (PALETTE["error_field"], PALETTE["error"], 1, _hex_to_rgb(PALETTE["error"]) + (55,)),
        }
        self._fills = {state: style[0] for state, style in styles.items()}
        self._images = {
            state: ImageTk.PhotoImage(_field_image(width, self.height, 11, fill, outline, line, ring))
            for state, (fill, outline, line, ring) in styles.items()
        }
        self.bg_item = self.canvas.create_image(0, 0, anchor="nw", image=self._images["normal"])

        self.var = tk.StringVar()
        self.entry = tk.Entry(
            self.canvas, textvariable=self.var, bd=0, relief="flat", highlightthickness=0,
            bg=PALETTE["field"], fg=PALETTE["text"], insertbackground=PALETTE["accent_2"],
            insertwidth=2, font=(font_family, 11), show=show or "", selectbackground=PALETTE["accent"],
            selectforeground="#ffffff", disabledbackground=PALETTE["field"],
            disabledforeground=PALETTE["muted"],
        )
        right_padding = 82 if self.secret else 16
        self.canvas.create_window(INSET + 14, self.height // 2, anchor="w", window=self.entry,
                                  width=width - 2 * INSET - 14 - right_padding, height=26)

        self.toggle = None
        if self.secret and toggle_texts:
            self.toggle = tk.Label(
                self.canvas, text=toggle_texts[0], bg=PALETTE["field"], fg=PALETTE["muted"],
                font=(font_family, 9, "bold"), cursor="hand2", padx=4,
            )
            self.canvas.create_window(width - INSET - 12, self.height // 2, anchor="e", window=self.toggle)
            self.toggle.bind("<Button-1>", lambda _e: self.toggle_reveal())
            self.toggle.bind("<Enter>", lambda _e: self.toggle.configure(fg=PALETTE["accent_2"]))
            self.toggle.bind("<Leave>", lambda _e: self.toggle.configure(fg=PALETTE["muted"]))

        self.focused = False
        self.hovering = False
        self.has_error = False
        self.entry.bind("<FocusIn>", lambda _e: self._on_focus(True))
        self.entry.bind("<FocusOut>", lambda _e: self._on_focus(False))
        for widget in (self.canvas, self.entry):
            widget.bind("<Enter>", lambda _e: self._on_hover(True), add="+")
            widget.bind("<Leave>", lambda _e: self._on_hover(False), add="+")
        self.canvas.bind("<Button-1>", lambda _e: self.entry.focus_set())
        self.var.trace_add("write", lambda *_: self._on_write())

    def _paint(self, state):
        self.canvas.itemconfigure(self.bg_item, image=self._images[state])
        inner = self._fills[state]
        self.entry.configure(bg=inner, disabledbackground=inner)
        if self.toggle:
            self.toggle.configure(bg=inner)
        if self.has_error:
            color = PALETTE["error"]
        elif self.focused:
            color = PALETTE["accent_soft"]
        else:
            color = PALETTE["muted"]
        self.label.configure(fg=color)

    def _current_state(self):
        if self.has_error:
            return "error"
        if self.focused:
            return "focus"
        if self.hovering:
            return "hover"
        return "filled" if self.var.get() else "normal"

    def _on_focus(self, focused):
        self.focused = focused
        self._paint(self._current_state())

    def _on_hover(self, hovering):
        self.hovering = hovering
        self._paint(self._current_state())

    def _on_write(self):
        if self.has_error:
            self.set_error(False)
        else:
            self._paint(self._current_state())

    def set_error(self, value=True):
        if self.has_error == value:
            return
        self.has_error = value
        self._paint(self._current_state())

    def toggle_reveal(self):
        self.revealed = not self.revealed
        self.entry.configure(show="" if self.revealed else "•")
        if self.toggle and self.toggle_texts:
            self.toggle.configure(text=self.toggle_texts[1] if self.revealed else self.toggle_texts[0])

    def get(self):
        return self.var.get()

    def clear(self):
        self.var.set("")
        self.set_error(False)


class GradientButton:
    """Botón principal con degradado, hover, pulsación y estado de carga."""

    HEIGHT = 48

    def __init__(self, parent, text, width, command, font_family="Sans"):
        self.width = width
        self.height = self.HEIGHT
        self.command = command
        self.text = text
        self.loading = False
        self.hovering = False
        self.pressed = False
        self._dots = 0
        self._after = None
        self.canvas = tk.Canvas(parent, width=width, height=self.height, bg=PALETTE["panel"],
                                highlightthickness=0, bd=0, cursor="hand2")
        accent, accent_2 = PALETTE["accent"], PALETTE["accent_2"]
        self._images = {
            "normal": ImageTk.PhotoImage(_button_image(width, self.height, 12, accent, accent_2)),
            "hover": ImageTk.PhotoImage(_button_image(width, self.height, 12, PALETTE["accent_hover"],
                                                      PALETTE["accent_2_hover"])),
            "pressed": ImageTk.PhotoImage(_button_image(width, self.height, 12, PALETTE["accent_active"],
                                                        PALETTE["accent_2_active"], sheen=False)),
            "disabled": ImageTk.PhotoImage(_button_image(width, self.height, 12, PALETTE["accent_disabled"],
                                                         PALETTE["accent_2_disabled"], sheen=False)),
        }
        self.bg_item = self.canvas.create_image(0, 0, anchor="nw", image=self._images["normal"])
        self.text_item = self.canvas.create_text(
            width // 2, self.height // 2, text=text, fill="#ffffff", font=(font_family, 11, "bold"),
        )
        self.canvas.bind("<Enter>", lambda _e: self._hover_state(True))
        self.canvas.bind("<Leave>", lambda _e: self._hover_state(False))
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<ButtonRelease-1>", self._release)

    def _paint(self):
        if self.loading:
            state = "disabled"
        elif self.pressed:
            state = "pressed"
        else:
            state = "hover" if self.hovering else "normal"
        self.canvas.itemconfigure(self.bg_item, image=self._images[state])

    def _hover_state(self, hovering):
        self.hovering = hovering
        self._paint()

    def _press(self, _event):
        self.pressed = True
        self._paint()

    def _release(self, event):
        was_pressed, self.pressed = self.pressed, False
        self._paint()
        # Solo si se suelta encima del botón (como un botón normal).
        if was_pressed and 0 <= event.x < self.width and 0 <= event.y < self.height:
            self.invoke()

    def invoke(self):
        if not self.loading and self.command:
            self.command()

    def set_text(self, text):
        self.text = text
        if not self.loading:
            self.canvas.itemconfigure(self.text_item, text=text)

    def set_loading(self, loading, label=""):
        self.loading = loading
        if self._after:
            try:
                self.canvas.after_cancel(self._after)
            except tk.TclError:
                pass
            self._after = None
        if loading:
            self.canvas.configure(cursor="watch")
            self._paint()
            self._animate(label)
        else:
            self.canvas.configure(cursor="hand2")
            self._paint()
            self.canvas.itemconfigure(self.text_item, text=self.text)

    def _animate(self, label):
        if not self.loading:
            return
        self._dots = (self._dots + 1) % 4
        self.canvas.itemconfigure(self.text_item, text=label + "." * self._dots + " " * (3 - self._dots))
        self._after = self.canvas.after(320, lambda: self._animate(label))


class AuthWindow:
    """Ventana de cuenta de AVILON (login + registro)."""

    WIDTH = 560          # tamaño inicial (se reduce si la pantalla es más pequeña)
    HEIGHT = 860
    MIN_WIDTH = 500
    MIN_HEIGHT = 680
    FORM_WIDTH = 384
    CARD_PAD_X = 32
    CARD_PAD_Y = 30
    CARD_RADIUS = 20
    CARD_SHADOW = 22
    MARGIN = 28
    GAP = 22
    OFFLINE_HEIGHT = 44
    FULL_HEADER_MIN_HEIGHT = 780
    # Margen extra que debe sobrar para salir de la versión densa (evita oscilar).
    DENSE_HYSTERESIS = 200
    # Enter mantenido o pulsado dos veces seguidas: un solo envío.
    RETURN_DEBOUNCE = 0.45

    def __init__(self, master, cloud, language="es", logo_path=None, on_success=None,
                 on_offline=None, on_close=None, modal=False, icon_setter=None):
        self.master = master
        self.cloud = cloud
        self.language = language
        self.logo_path = logo_path
        self.on_success = on_success
        self.on_offline = on_offline
        self.on_close = on_close
        self.mode = "login"
        # Dirección a la que se envió el código y pantalla desde la que se pidió.
        # Mientras se está en una pantalla de código, verificar y reenviar usan
        # SIEMPRE esta dirección, nunca otra que se haya escrito después.
        self._code_email = ""
        self._code_origin = "login"
        self._request_email = ""
        # Enlace avilon://auth/recovery recibido del navegador (apertura automática).
        # Mientras está puesto, la pantalla de recuperación no pide el enlace: solo
        # la contraseña nueva (y el correo si este equipo no pidió la recuperación).
        self._recovery_link = ""
        self._link_needs_email = False
        self.busy = False
        self.closed = False
        self.font = self._pick_font()
        self._last_return = 0.0
        self._relayout_after = None
        self._scrollable = False
        self._bg_size = None
        self._card_size = None
        self._offline_hover = False
        # Ventana baja: sin título repetido (ya lo dicen las pestañas) y espacios menores.
        self._dense = False
        self._density_switching = False

        self.window = tk.Toplevel(master)
        self.window.withdraw()
        self.window.title("AVILON — " + self.t("tab_login"))
        self.window.configure(bg=PALETTE["bg"])
        self.window.resizable(True, True)
        self._width, self._height = self._initial_size()
        self.window.minsize(min(self.MIN_WIDTH, self._width), min(self.MIN_HEIGHT, self._height))
        if icon_setter:
            try:
                icon_setter(self.window)
            except Exception:
                pass
        self.window.protocol("WM_DELETE_WINDOW", self._close)

        self._build_stage()
        self._build_form()
        self._switch_mode("login", animate=False)

        self._center()
        self.window.deiconify()
        if modal:
            self.window.transient(master)
            self.window.grab_set()
        self.window.lift()
        self.window.focus_force()
        self.window.after(120, lambda: self.email.entry.focus_set())
        # Enter (también el del teclado numérico) = botón principal del formulario.
        self.window.bind("<Return>", self._on_return)
        self.window.bind("<KP_Enter>", self._on_return)
        self.window.bind("<Escape>", lambda _e: self._close() if modal else None)
        self.stage.bind("<Configure>", self._on_resize)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.window.bind(sequence, self._on_wheel)
        self._poll_events()

    # -- Utilidades --------------------------------------------------------
    def t(self, key):
        return cloud_text(self.language, key)

    def _pick_font(self):
        available = set(tkFont.families())
        for family in ("Inter", "Inter Display", "Segoe UI", "SF Pro Display", "Cantarell",
                       "Noto Sans", "Ubuntu", "DejaVu Sans"):
            if family in available:
                return family
        return tkFont.nametofont("TkDefaultFont").actual("family")

    def _initial_size(self):
        screen_w = self.window.winfo_screenwidth()
        screen_h = self.window.winfo_screenheight()
        width = max(min(self.WIDTH, screen_w - 40), min(self.MIN_WIDTH, screen_w))
        height = max(min(self.HEIGHT, screen_h - 90), min(self.MIN_HEIGHT, screen_h))
        return width, height

    def _center(self):
        self.window.update_idletasks()
        screen_w = self.window.winfo_screenwidth()
        screen_h = self.window.winfo_screenheight()
        x = max(0, (screen_w - self._width) // 2)
        y = max(0, (screen_h - self._height) // 2)
        self.window.geometry(f"{self._width}x{self._height}+{x}+{y}")

    def _poll_events(self):
        """Procesar resultados de los hilos de red en el hilo de Tk."""
        if self.closed:
            return
        self.cloud.process_events()
        self.window.after(60, self._poll_events)

    def _on_return(self, _event=None):
        """Enter hace exactamente lo mismo que pulsar el botón principal.

        Una tecla mantenida (repetición automática) o dos pulsaciones muy
        seguidas cuentan como una sola; y mientras hay una petición en curso
        ``_submit`` no hace nada, igual que el botón.
        """
        now = time.monotonic()
        recent = now - self._last_return < self.RETURN_DEBOUNCE
        self._last_return = now
        if not recent:
            self._submit()
        return "break"

    # -- Fondo, cabecera y tarjeta -----------------------------------------
    def _build_stage(self):
        """Lienzo que ocupa toda la ventana: fondo, cabecera AVILON, tarjeta y pie."""
        self.stage = tk.Canvas(self.window, bg=PALETTE["bg"], highlightthickness=0, bd=0)
        self.stage.pack(fill="both", expand=True)
        self._bg_image = None
        self._card_image = None
        self._bg_item = self.stage.create_image(0, 0, anchor="nw")
        self._card_item = self.stage.create_image(0, 0, anchor="nw")

        bar = _gradient_rounded_image(64, 4, 2, PALETTE["accent"], PALETTE["accent_2"])
        self._accent_bar = ImageTk.PhotoImage(bar)

        card_w = self.FORM_WIDTH + 2 * self.CARD_PAD_X
        self._offline_images = {
            "normal": ImageTk.PhotoImage(_rounded_rect_image(
                card_w, self.OFFLINE_HEIGHT, 12, (255, 255, 255, 6), _hex_to_rgb(PALETTE["border"]) + (255,), 1)),
            "hover": ImageTk.PhotoImage(_rounded_rect_image(
                card_w, self.OFFLINE_HEIGHT, 12, (255, 255, 255, 14),
                _hex_to_rgb(_mix(PALETTE["border"], PALETTE["accent_2"], 0.55)) + (255,), 1)),
        }
        # «Continuar sin cuenta»: acción secundaria, con borde y sin relleno de color.
        for tag in ("offline",):
            self.stage.tag_bind(tag, "<Enter>", lambda _e: self._set_offline_hover(True))
            self.stage.tag_bind(tag, "<Leave>", lambda _e: self._set_offline_hover(False))
            self.stage.tag_bind(tag, "<ButtonRelease-1>", lambda _e: self._continue_offline())

    def _measure(self, font, text):
        # Sin objetos tkFont.Font: su __del__ llamaría a Tk desde cualquier hilo.
        return int(self.stage.tk.call("font", "measure", font, text))

    def _tracked_text(self, cx, cy, text, font, colors, tracking, tag):
        """Texto centrado con espaciado entre letras (``colors``: inicio y fin del degradado)."""
        widths = [self._measure(font, ch) for ch in text]
        total = sum(widths) + tracking * (len(text) - 1)
        x = cx - total / 2
        for index, (ch, width) in enumerate(zip(text, widths)):
            t = index / max(1, len(text) - 1)
            self.stage.create_text(x, cy, anchor="w", text=ch, font=font,
                                   fill=_mix(colors[0], colors[1], t), tags=tag)
            x += width + tracking

    def _header_height(self, full):
        return 76 if full else 50

    def _draw_header(self, cx, top, full):
        """Nombre AVILON centrado, con espaciado amplio, barra de color y lema."""
        self.stage.delete("header")
        y = top
        size = 30 if full else 25
        self._tracked_text(cx, y + 20, "AVILON", (self.font, size, "bold"),
                           (PALETTE["text"], PALETTE["accent_soft"]), 10 if full else 8, "header")
        y += 46
        self.stage.create_image(cx, y + 2, image=self._accent_bar, tags="header")
        if full:
            self._tracked_text(cx, y + 20, "GAME COMPANION", (self.font, 8, "bold"),
                               (PALETTE["faint"], PALETTE["faint"]), 3, "header")

    def _draw_background(self, width, height):
        if self._bg_size == (width, height):
            return
        self._bg_size = (width, height)
        small_w, small_h = max(8, width // 4), max(8, height // 4)
        background = Image.new("RGB", (small_w, small_h))
        draw = ImageDraw.Draw(background)
        top, bottom = _hex_to_rgb("#0d0e15"), _hex_to_rgb("#060709")
        for y in range(small_h):
            t = y / max(1, small_h - 1)
            draw.line([(0, y), (small_w, y)], fill=tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
        glow = Image.new("RGBA", (small_w, small_h), (0, 0, 0, 0))
        glow_draw = ImageDraw.Draw(glow)
        cx = small_w / 2
        glow_draw.ellipse((cx - small_w * 0.42, -small_h * 0.10, cx + small_w * 0.42, small_h * 0.26),
                          fill=_hex_to_rgb(PALETTE["accent"]) + (110,))
        glow_draw.ellipse((small_w * 0.55, small_h * 0.78, small_w * 1.25, small_h * 1.25),
                          fill=_hex_to_rgb(PALETTE["accent_2"]) + (16,))
        glow = glow.filter(ImageFilter.GaussianBlur(max(6, small_w // 7)))
        background = Image.alpha_composite(background.convert("RGBA"), glow)
        background = background.resize((width, height), Image.BILINEAR)
        self._replace_image("_bg_image", self._bg_item, background)

    def _draw_card(self, width, height):
        if self._card_size == (width, height):
            return
        self._card_size = (width, height)
        shadow = self.CARD_SHADOW
        image = Image.new("RGBA", (width + 2 * shadow, height + 2 * shadow), (0, 0, 0, 0))
        shade = Image.new("RGBA", image.size, (0, 0, 0, 0))
        ImageDraw.Draw(shade).rounded_rectangle(
            (shadow, shadow + 8, shadow + width, shadow + height + 6), radius=self.CARD_RADIUS, fill=(0, 0, 0, 150))
        image = Image.alpha_composite(image, shade.filter(ImageFilter.GaussianBlur(shadow // 2)))
        card = _rounded_rect_image(width, height, self.CARD_RADIUS, _hex_to_rgb(PALETTE["panel"]) + (255,),
                                   _hex_to_rgb(PALETTE["card_border"]) + (255,), 1)
        # Reflejo muy tenue en el borde superior de la tarjeta.
        light = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        light_draw = ImageDraw.Draw(light)
        for x in range(self.CARD_RADIUS, width - self.CARD_RADIUS):
            t = abs(x - width / 2) / (width / 2)
            light_draw.point((x, 0), fill=(185, 166, 255, int(70 * (1 - t))))
        card = Image.alpha_composite(card, light)
        image.alpha_composite(card, (shadow, shadow))
        self._replace_image("_card_image", self._card_item, image)

    def _replace_image(self, attribute, item, image):
        old = getattr(self, attribute)
        photo = ImageTk.PhotoImage(image)
        setattr(self, attribute, photo)
        self.stage.itemconfigure(item, image=photo)
        if old is not None:
            release_tk_resource(old)

    def _offline_visible(self):
        return bool(self.on_offline) and self.mode in ("login", "register")

    def _draw_offline(self, cx, y, visible, hint=True):
        self.stage.delete("footer")
        if not visible:
            return
        state = "hover" if self._offline_hover else "normal"
        self.stage.create_image(cx, y, anchor="n", image=self._offline_images[state],
                                tags=("footer", "offline", "offline_bg"))
        self.stage.create_text(cx, y + self.OFFLINE_HEIGHT // 2, text=self.t("continue_offline") + "  →",
                               fill=PALETTE["accent_2"] if self._offline_hover else PALETTE["text"],
                               font=(self.font, 10, "bold"), tags=("footer", "offline", "offline_text"))
        if hint:
            self.stage.create_text(cx, y + self.OFFLINE_HEIGHT + 16, text=self.t("offline_hint"),
                                   fill=PALETTE["faint"], font=(self.font, 9), tags="footer",
                                   width=self.FORM_WIDTH + 2 * self.CARD_PAD_X, justify="center")

    def _set_offline_hover(self, hovering):
        self._offline_hover = hovering
        state = "hover" if hovering else "normal"
        self.stage.itemconfigure("offline_bg", image=self._offline_images[state])
        self.stage.itemconfigure("offline_text", fill=PALETTE["accent_2"] if hovering else PALETTE["text"])
        self.stage.configure(cursor="hand2" if hovering else "")

    def _stage_size(self):
        width = self.stage.winfo_width()
        height = self.stage.winfo_height()
        if width <= 1 or height <= 1:
            return self._width, self._height
        return width, height

    def _on_resize(self, _event=None):
        if self.closed:
            return
        if self._relayout_after:
            try:
                self.window.after_cancel(self._relayout_after)
            except tk.TclError:
                pass
        self._relayout_after = self.window.after(40, self._relayout)

    def _on_wheel(self, event):
        if not self._scrollable:
            return None
        if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0:
            self.stage.yview_scroll(-1, "units")
        else:
            self.stage.yview_scroll(1, "units")
        return "break"

    def _relayout(self):
        """Colocar cabecera, tarjeta y pie centrados según el tamaño de la ventana."""
        self._relayout_after = None
        if self.closed:
            return
        try:
            self.window.update_idletasks()
        except tk.TclError:
            return
        width, height = self._stage_size()
        dense = self._dense
        margin, gap = (14, 16) if dense else (self.MARGIN, self.GAP)
        card_w = self.FORM_WIDTH + 2 * self.CARD_PAD_X
        pad_y = 22 if dense else self.CARD_PAD_Y
        card_h = self.container.winfo_reqheight() + 2 * pad_y
        offline = self._offline_visible()
        hint = not dense
        footer_h = gap + self.OFFLINE_HEIGHT + (30 if hint else 0) if offline else 0

        # Cabecera completa en ventanas altas (depende solo del alto, para que no
        # cambie al pasar de una pestaña a otra); si el formulario no cabe, la
        # versión densa.
        full = not dense and height >= self.FULL_HEADER_MIN_HEIGHT
        total = self._header_height(full) + gap + card_h + footer_h
        switch = (not dense and total + 2 * margin > height) or \
            (dense and total + 2 * margin + self.DENSE_HYSTERESIS <= height)
        if switch and not self._density_switching:
            # Un solo cambio por recolocación: nunca se queda oscilando.
            self._dense = not dense
            self._density_switching = True
            try:
                self._layout()
            finally:
                self._density_switching = False
            return
        top = max(margin, (height - total) // 2)
        content_h = max(height, top + total + margin)
        cx = width // 2

        self._draw_background(width, content_h)
        self._draw_header(cx, top, full)
        card_x = cx - card_w // 2
        card_y = top + self._header_height(full) + gap
        self._draw_card(card_w, card_h)
        self.stage.coords(self._card_item, card_x - self.CARD_SHADOW, card_y - self.CARD_SHADOW)
        self.stage.coords(self._form_item, card_x + self.CARD_PAD_X, card_y + pad_y)
        self._draw_offline(cx, card_y + card_h + gap, offline, hint)

        self._scrollable = content_h > height
        self.stage.configure(scrollregion=(0, 0, width, content_h))
        if not self._scrollable:
            self.stage.yview_moveto(0)

    # -- Formulario ---------------------------------------------------------
    def _build_form(self):
        form_width = self.FORM_WIDTH
        container = tk.Frame(self.stage, bg=PALETTE["panel"])
        self._form_item = self.stage.create_window(0, 0, anchor="nw", window=container, width=form_width)
        self.container = container

        # Selector de pestañas segmentado
        tabs = tk.Canvas(container, width=form_width, height=44, bg=PALETTE["panel"], highlightthickness=0)
        self.tabs = tabs
        self._tabs_bg = ImageTk.PhotoImage(_field_image(form_width, 44, 11, PALETTE["field"], PALETTE["border"], 1))
        tabs.create_image(0, 0, anchor="nw", image=self._tabs_bg)
        half = form_width // 2
        self._tab_pill = ImageTk.PhotoImage(_rounded_rect_image(
            half - 8, 34, 9, _hex_to_rgb(_mix(PALETTE["field"], PALETTE["accent"], 0.75)) + (255,),
            _hex_to_rgb(PALETTE["accent_hover"]) + (255,), 1))
        self.pill = tabs.create_image(4, 5, anchor="nw", image=self._tab_pill)
        self.tab_login = tabs.create_text(half // 2, 22, text=self.t("tab_login"), fill=PALETTE["text"],
                                          font=(self.font, 10, "bold"))
        self.tab_register = tabs.create_text(half + half // 2, 22, text=self.t("tab_register"),
                                             fill=PALETTE["muted"], font=(self.font, 10, "bold"))
        tabs.configure(cursor="hand2")
        tabs.bind("<Button-1>", lambda e: self._switch_mode("login" if e.x < half else "register"))

        self.title_label = tk.Label(container, bg=PALETTE["panel"], fg=PALETTE["text"],
                                    font=(self.font, 18, "bold"), anchor="w")
        self.subtitle_label = tk.Label(container, bg=PALETTE["panel"], fg=PALETTE["muted"],
                                       font=(self.font, 10), anchor="w", justify="left",
                                       wraplength=form_width - 2 * INSET)

        toggle = (self.t("show"), self.t("hide"))
        self.username = RoundedField(container, self.t("username"), form_width, font_family=self.font)
        self.email = RoundedField(container, self.t("email"), form_width, font_family=self.font)
        self.code = RoundedField(container, self.t("code"), form_width, font_family=self.font)
        self.password = RoundedField(container, self.t("password"), form_width, show="•",
                                     toggle_texts=toggle, font_family=self.font)
        self.confirm = RoundedField(container, self.t("confirm_password"), form_width, show="•",
                                    toggle_texts=toggle, font_family=self.font)
        self.fields = (self.username, self.email, self.code, self.password, self.confirm)

        self.forgot = self._link(container, self.t("forgot_password"), self._forgot_password, anchor="e")

        # Enlaces de los modos de código (reenviar / volver)
        self.code_links = tk.Frame(container, bg=PALETTE["panel"])
        self.resend_link = self._link(self.code_links, self.t("resend_code"), self._resend_code)
        self.resend_link.pack(side="left")
        self.change_email_link = self._link(self.code_links, self.t("change_email"), self._change_email)
        self.change_email_link.pack(side="left", padx=(16, 0))
        self.back_link = self._link(self.code_links, self.t("back_to_login"), lambda: self._switch_mode("login"))
        self.back_link.pack(side="right")
        self.code_hint = tk.Label(container, text=self.t("link_hint"), bg=PALETTE["panel"], fg=PALETTE["faint"],
                                  font=(self.font, 9), wraplength=form_width - 2 * INSET, justify="left",
                                  anchor="w")
        self.reset_hint = tk.Label(container, text=self.t("reset_link_hint"), bg=PALETTE["panel"],
                                   fg=PALETTE["faint"], font=(self.font, 9), wraplength=form_width - 2 * INSET,
                                   justify="left", anchor="w")

        # Aviso integrado: franja de color, icono y texto (error o confirmación).
        self.message_box = tk.Frame(container, bg=PALETTE["error_bg"], highlightthickness=1,
                                    highlightbackground=PALETTE["error_bg"], highlightcolor=PALETTE["error_bg"])
        self.message_stripe = tk.Frame(self.message_box, bg=PALETTE["error"], width=3)
        self.message_stripe.pack(side="left", fill="y")
        self.message_icon = tk.Label(self.message_box, text="!", bg=PALETTE["error_bg"], fg=PALETTE["error"],
                                     font=(self.font, 11, "bold"), width=2)
        self.message_icon.pack(side="left", anchor="n", padx=(8, 0), pady=8)
        self.message = tk.Label(self.message_box, bg=PALETTE["error_bg"], fg=PALETTE["error"],
                                font=(self.font, 9), wraplength=form_width - 64, justify="left", anchor="w")
        self.message.pack(side="left", fill="x", expand=True, padx=(4, 12), pady=10)

        self.button = GradientButton(container, self.t("login_button"), form_width, self._submit,
                                     font_family=self.font)

    def _link(self, parent, text, command, anchor="w"):
        normal = (self.font, 9)
        hover = (self.font, 9, "underline")
        label = tk.Label(parent, text=text, bg=PALETTE["panel"], fg=PALETTE["muted"],
                         font=normal, cursor="hand2", anchor=anchor, padx=INSET)
        label.bind("<Button-1>", lambda _e: command())
        label.bind("<Enter>", lambda _e: label.configure(fg=PALETTE["accent_2"], font=hover))
        label.bind("<Leave>", lambda _e: label.configure(fg=PALETTE["muted"], font=normal))
        return label

    def _layout(self):
        for widget in (self.tabs, self.title_label, self.subtitle_label,
                       *(field.frame for field in self.fields), self.forgot, self.code_links,
                       self.code_hint, self.reset_hint, self.message_box, self.button.canvas):
            widget.pack_forget()
        mode = self.mode
        dense = self._dense
        gap = 10 if dense else 14
        self.tabs.pack(pady=(0, 18 if dense else 24))
        if not (dense and mode in ("login", "register")):
            self.title_label.pack(fill="x", padx=INSET)
        self.subtitle_label.pack(fill="x", padx=INSET, pady=(4, 14 if dense else 20))
        if mode == "register":
            self.username.frame.pack(fill="x", pady=(0, gap))
        if mode in ("login", "register"):
            self.email.frame.pack(fill="x", pady=(0, gap))
            self.password.frame.pack(fill="x", pady=(0, 8 if mode == "login" else gap))
        if mode == "register":
            self.confirm.frame.pack(fill="x")
        elif mode == "login":
            self.forgot.pack(fill="x")
        elif mode == "verify":
            self.code.frame.pack(fill="x", pady=(0, 10))
            self.code_links.pack(fill="x")
            self.code_hint.pack(fill="x", padx=INSET, pady=(12, 0))
        elif mode == "reset" and self._recovery_link:
            if self._link_needs_email:
                self.email.frame.pack(fill="x", pady=(0, 14))
            self.password.frame.pack(fill="x", pady=(0, 14))
            self.confirm.frame.pack(fill="x", pady=(0, 10))
            self.code_links.pack(fill="x")
        elif mode == "reset":
            self.code.frame.pack(fill="x", pady=(0, 14))
            self.password.frame.pack(fill="x", pady=(0, 14))
            self.confirm.frame.pack(fill="x", pady=(0, 10))
            self.code_links.pack(fill="x")
            self.reset_hint.pack(fill="x", padx=INSET, pady=(12, 0))
        if self.message.cget("text"):
            self.message_box.pack(fill="x", padx=INSET, pady=(12 if dense else 16, 0))
        self.button.canvas.pack(pady=(16 if dense else 20, 0))
        self._relayout()
    def _switch_mode(self, mode, animate=True):
        if self.busy:
            return
        if mode != "reset":
            self._clear_recovery_link()
        self.mode = mode
        self._hide_message()
        email = self._code_email if mode in ("verify", "reset") else self.email.get().strip()
        titles = {
            "login": ("login_title", "login_subtitle", "login_button", "tab_login"),
            "register": ("register_title", "register_subtitle", "register_button", "tab_register"),
            "verify": ("verify_title", "verify_subtitle", "verify_button", "verify_title"),
            "reset": ("reset_title", "reset_subtitle", "reset_button", "reset_title"),
        }[mode]
        self.title_label.configure(text=self.t(titles[0]))
        subtitle = titles[1]
        if mode == "reset" and self._recovery_link:
            subtitle = "recovery_link_need_email" if self._link_needs_email else "recovery_link_subtitle"
        self.subtitle_label.configure(text=self.t(subtitle).replace("{email}", email))
        self.button.set_text(self.t(titles[2]))
        self.window.title("AVILON — " + self.t(titles[3]))
        self.password.label.configure(text=self.t("new_password" if mode == "reset" else "password"))
        # En la recuperación el correo de Supabase trae un enlace (o un código, según la plantilla).
        self.code.label.configure(text=self.t("code_or_link" if mode == "reset" else "code"))
        self.resend_link.configure(text=self.t("resend_email" if mode == "reset" else "resend_code"))

        on_tab = mode in ("login", "register")
        login = mode == "login"
        self.tabs.itemconfigure(self.pill, state="normal" if on_tab else "hidden")
        self.tabs.itemconfigure(self.tab_login, fill=PALETTE["text"] if login else PALETTE["muted"])
        self.tabs.itemconfigure(self.tab_register, fill=PALETTE["text"] if mode == "register" else PALETTE["muted"])
        if on_tab:
            target = 4 if login else self.tabs.winfo_reqwidth() // 2 + 4
            if animate:
                self._slide_pill(target)
            else:
                self.tabs.coords(self.pill, target, 5)
        for field in self.fields:
            field.set_error(False)
        if mode in ("verify", "reset"):
            self.code.clear()
        self._layout()
        if mode == "reset" and self._recovery_link:
            focus = self.email if self._link_needs_email else self.password
        elif mode in ("verify", "reset"):
            focus = self.code
        elif mode == "register" and not self.username.get():
            focus = self.username
        else:
            focus = self.email
        self.window.after(10, focus.entry.focus_set)

    def _enter_code_mode(self, mode, email, origin):
        """Pasar a una pantalla de código ligada a la dirección a la que se envió."""
        self._clear_recovery_link()
        self._code_email = email
        self._code_origin = origin
        self._switch_mode(mode)

    # -- Enlace de recuperación recibido del navegador ----------------------
    def open_recovery_link(self, url):
        """Mostrar la pantalla de nueva contraseña para un enlace avilon://auth/recovery.

        No se envía nada todavía: el enlace se valida con Supabase al pulsar el
        botón, con la misma lógica que un enlace pegado a mano.  Si este equipo
        no pidió la recuperación en la última hora, se pide el correo de la
        cuenta y se comprueba que el enlace es de esa cuenta.
        """
        if self.closed:
            return False
        if self.busy:   # hay una petición en curso: se aplica al terminar
            self.window.after(300, lambda: self.open_recovery_link(url))
            return True
        email = self.cloud.pending_recovery_email()
        self._code_email = email
        self._code_origin = "login"
        self._recovery_link = url
        self._link_needs_email = not email
        self.password.clear()
        self.confirm.clear()
        self.code.clear()
        self._switch_mode("reset", animate=False)
        try:
            self.window.deiconify()
            self.window.lift()
            self.window.focus_force()
        except tk.TclError:
            pass
        return True

    def _clear_recovery_link(self):
        self._recovery_link = ""
        self._link_needs_email = False

    def _leave_link_mode(self):
        """El enlace no ha servido: volver a la recuperación normal (pegar o reenviar)."""
        email = self._current_email()
        self._clear_recovery_link()
        self._code_email = email if valid_email(email) else self._code_email
        self.password.clear()
        self.confirm.clear()
        self._switch_mode("reset", animate=False)

    def _current_email(self):
        if self.mode == "reset" and self._recovery_link and self._link_needs_email:
            return self.email.get().strip()
        if self.mode in ("verify", "reset"):
            return self._code_email
        return self.email.get().strip()

    def _change_email(self):
        """Volver a la pantalla de origen para corregir el correo (sin perder lo escrito)."""
        if self.busy:
            return
        origin = self._code_origin
        was_reset = self.mode == "reset"
        self.code.clear()   # el código pertenece a la dirección anterior
        self._switch_mode(origin)
        if was_reset:
            self._show_message(self.t("change_email_reset_hint"), kind="success")

        def focus_email():
            try:
                self.email.entry.focus_set()
                self.email.entry.select_range(0, "end")
            except tk.TclError:
                pass
        self.window.after(20, focus_email)

    def _slide_pill(self, target, step=0):
        x, _ = self.tabs.coords(self.pill)
        distance = target - x
        if abs(distance) < 1.5 or step > 30:
            self.tabs.coords(self.pill, target, 5)
            return
        self.tabs.coords(self.pill, x + distance * 0.35, 5)
        self.window.after(12, lambda: self._slide_pill(target, step + 1))

    # -- Mensajes ----------------------------------------------------------
    def _show_message(self, text, kind="error"):
        if kind == "error":
            bg, fg, icon = PALETTE["error_bg"], PALETTE["error"], "!"
        else:
            bg, fg, icon = PALETTE["success_bg"], PALETTE["success"], "✓"
        border = _mix(bg, fg, 0.28)
        self.message_box.configure(bg=bg, highlightbackground=border, highlightcolor=border)
        self.message_stripe.configure(bg=fg)
        self.message_icon.configure(text=icon, bg=bg, fg=fg)
        self.message.configure(text=text, bg=bg, fg=fg)
        self._layout()

    def _hide_message(self):
        shown = bool(self.message_box.winfo_manager())
        self.message.configure(text="")
        self.message_box.pack_forget()
        if shown:
            self._relayout()   # la tarjeta recupera su altura

    # -- Acciones ----------------------------------------------------------
    def _clean_code(self):
        return "".join(ch for ch in self.code.get() if ch.isdigit())

    def _validate(self):
        mode = self.mode
        email = self._current_email()
        password = self.password.get()
        if mode == "reset" and self._recovery_link:
            try:   # enlace recibido del navegador: solo se analiza en local
                parse_recovery_input(self._recovery_link, self.cloud.client.url)
            except CloudError as error:
                self._leave_link_mode()
                return error_text(self.language, error)
        elif mode == "verify":
            if not 6 <= len(self._clean_code()) <= 10:
                self.code.set_error()
                return self.t("err_code")
        elif mode == "reset":
            if not self.code.get().strip():
                self.code.set_error()
                return self.t("err_code_or_link")
            try:   # solo se analiza en local: no se envía nada todavía
                parse_recovery_input(self.code.get(), self.cloud.client.url)
            except CloudError as error:
                self.code.set_error()
                return error_text(self.language, error)
        if mode == "register":
            username = self.username.get().strip()
            if not 3 <= len(username) <= 24:
                self.username.set_error()
                return self.t("err_username")
        if not valid_email(email):
            self.email.set_error()
            return self.t("err_email")
        if mode in ("register", "reset"):
            if len(password) < 8:
                self.password.set_error()
                return self.t("err_password_short")
            if password != self.confirm.get():
                self.confirm.set_error()
                return self.t("err_password_match")
        elif mode == "login" and not password:
            self.password.set_error()
            return self.t("err_invalid_credentials")
        return None

    def _set_busy(self, busy):
        self.busy = busy
        self.button.set_loading(busy, self.t("connecting"))
        state = "disabled" if busy else "normal"
        for field in self.fields:
            field.entry.configure(state=state)

    def _submit(self):
        if self.busy or self.closed:
            return
        if not self.cloud.configured:
            self._show_message(self.t("err_not_configured"))
            return
        problem = self._validate()
        if problem:
            self._show_message(problem)
            return
        self._hide_message()
        self._set_busy(True)
        email = self._current_email()
        self._request_email = email
        password = self.password.get()
        code = self._clean_code()
        # Enlace recibido del navegador, o lo que se ha pegado (enlace completo o código).
        recovery_input = self._recovery_link or self.code.get().strip()
        if self.mode == "login":
            self.cloud.run_async(lambda: self.cloud.sign_in(email, password), self._login_done)
        elif self.mode == "register":
            username = self.username.get().strip()
            self.cloud.run_async(lambda: self.cloud.sign_up(email, password, username), self._register_done)
        elif self.mode == "verify":
            self.cloud.run_async(lambda: self.cloud.verify_signup(email, code), self._verify_done)
        elif self.mode == "reset":
            self.cloud.run_async(lambda: self.cloud.reset_password(email, recovery_input, password),
                                 self._reset_done)

    def _login_done(self, _result, error):
        if self.closed:
            return
        self._set_busy(False)
        if error:
            if getattr(error, "code", "") == "email_not_confirmed" or \
                    "not confirmed" in str(getattr(error, "message", "")).lower():
                # La cuenta existe pero falta confirmarla: pedir el código.  No se
                # envía ningún correo automáticamente; el usuario puede pedir otro.
                self.password.clear()
                self._enter_code_mode("verify", self._request_email, "login")
                self._show_message(self.t("err_email_not_confirmed_code"))
                return
            self.password.set_error()
            self._show_message(error_text(self.language, error))
            return
        self._finish(success=True)

    def _register_done(self, logged_in, error):
        if self.closed:
            return
        self._set_busy(False)
        if error:
            self._show_message(error_text(self.language, error))
            return
        if logged_in:
            self._finish(success=True)
            return
        self.password.clear()
        self.confirm.clear()
        self._enter_code_mode("verify", self._request_email, "register")
        self._show_message(self.t("confirm_email_sent"), kind="success")

    def _verify_done(self, _result, error):
        if self.closed:
            return
        self._set_busy(False)
        if error:
            self.code.set_error()
            self._show_message(error_text(self.language, error))
            return
        self._finish(success=True)

    def _reset_done(self, _result, error):
        if self.closed:
            return
        self._set_busy(False)
        if error:
            link_problem = getattr(error, "code", "") in ("otp_expired", "invalid_otp") or \
                str(getattr(error, "code", "")).startswith("recovery_link_") or \
                "token" in str(getattr(error, "message", "")).lower()
            if link_problem and self._recovery_link:
                # El enlace recibido no sirve: se vuelve a la recuperación normal,
                # donde se puede pedir otro correo o pegar un enlace o código.
                self._leave_link_mode()
                self.code.set_error()
            elif link_problem:
                self.code.set_error()
            else:
                self.password.set_error()
            self._show_message(error_text(self.language, error))
            return
        self._finish(success=True)

    def _forgot_password(self):
        if self.busy:
            return
        email = self.email.get().strip()
        if not valid_email(email):
            self.email.set_error()
            self._show_message(self.t("reset_need_email"))
            return
        self._set_busy(True)

        def done(_result, error):
            if self.closed:
                return
            self._set_busy(False)
            if error:
                self._show_message(error_text(self.language, error))
                return
            self.password.clear()
            self.confirm.clear()
            self._enter_code_mode("reset", email, "login")
            self._show_message(self.t("reset_sent"), kind="success")

        self.cloud.run_async(lambda: self.cloud.recover(email), done)

    def _resend_code(self):
        if self.busy:
            return
        email = self._current_email() or self.email.get().strip()
        mode = self.mode
        if mode == "reset" and not valid_email(email):
            self.email.set_error()
            self._show_message(self.t("err_email"))
            return
        from_link = bool(self._recovery_link)
        self._set_busy(True)

        def done(_result, error):
            if self.closed:
                return
            self._set_busy(False)
            if error:
                self._show_message(error_text(self.language, error))
                return
            if from_link and self.mode == "reset":
                # Correo nuevo pedido: el enlace recibido queda anulado.
                self._enter_code_mode("reset", email, "login")
            self._show_message(self.t("code_resent"), kind="success")

        if mode == "reset":
            self.cloud.run_async(lambda: self.cloud.recover(email), done)
        else:
            self.cloud.run_async(lambda: self.cloud.resend_signup(email), done)

    def _continue_offline(self):
        if self.busy:
            return
        self.cloud.set_offline_mode(True)
        callback = self.on_offline
        self._destroy()
        if callback:
            callback()

    def _finish(self, success):
        callback = self.on_success if success else self.on_close
        self._destroy()
        if callback:
            callback()

    def _close(self):
        if self.busy:
            return
        self._finish(success=False)

    def _destroy(self):
        self.closed = True
        if self._relayout_after:
            try:
                self.window.after_cancel(self._relayout_after)
            except tk.TclError:
                pass
            self._relayout_after = None
        try:
            self.window.grab_release()
        except tk.TclError:
            pass
        icons = getattr(self.window, "_avilon_icons", ())   # puestos por icon_setter
        self.window.destroy()
        # Liberar aquí, en el hilo de Tk, todas las imágenes y variables de la
        # ventana: nunca deben quedar para el recolector de basura, que podría
        # ejecutarse en el hilo de sincronización.
        for resource in collect_tk_resources(self, icons):
            release_tk_resource(resource)
