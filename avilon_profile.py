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

import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime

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


def profile_avatar_images(owner, size, logged_in, ring, background):
    """Avatar pequeño de la barra lateral (en caché en ``owner``: se redibuja a menudo)."""
    cache = owner.__dict__.setdefault("_profile_avatar_cache", {})
    key = (size, logged_in, ring, background)
    photo = cache.get(key)
    if photo is None:
        colors = owner.colors
        if logged_in:
            image = _avatar_image(size, CORPORATE_BLUE, ring=ring or _mix(CORPORATE_BLUE, CORPORATE_BEIGE, 0.25),
                                  ring_width=2 if ring else 1)
        else:
            figure = colors["accent"] if ring else colors["text_secondary"]
            image = _guest_avatar_image(size, _mix(background, colors["text_secondary"], 0.12), figure)
            if ring:
                frame = _avatar_image(size, background, ring=ring, ring_width=2)
                frame.alpha_composite(_guest_avatar_image(size - 6, _mix(background, colors["text_secondary"], 0.12),
                                                          figure), (3, 3))
                image = frame
        photo = ImageTk.PhotoImage(image)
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


class ProfileView:
    """Contenido de «Mi perfil».  ``app`` es la AvalonGameManager."""

    def __init__(self, parent, app):
        self.app = app
        self.colors = dict(app.colors)
        self.font = app.ui_font_family
        self.language = getattr(app, "current_language", "es")
        bg = self.colors["bg_dark"]
        self.frame = tk.Frame(parent, bg=bg, bd=0, highlightthickness=0)
        self.canvas = tk.Canvas(self.frame, bg=bg, highlightthickness=0, bd=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.column = tk.Frame(self.canvas, bg=bg)
        self.window_item = self.canvas.create_window(0, 0, anchor="nw", window=self.column)
        self.canvas.bind("<Configure>", self._on_resize)
        self.column.bind("<Configure>", lambda _e: self._update_scrollregion())
        self._images = []          # PhotoImage vivas de esta vista
        self._button_objects = []
        self.buttons = {}          # nombre → PillButton (para pruebas y accesibilidad)
        self.values = {}           # clave → texto mostrado (para pruebas)
        self._signature = None
        self._wide = None
        self._width = 0
        self._hero = None
        self._hero_width = 0
        self.render()

    # -- utilidades ---------------------------------------------------------
    def t(self, key):
        return self.app.ct(key)

    def _photo(self, image):
        photo = ImageTk.PhotoImage(image)
        self._images.append(photo)
        return photo

    def _release_images(self):
        for photo in self._images:
            release_tk_resource(photo)
        self._images = []
        for button in self._button_objects:
            button.release()
        self._button_objects = []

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
            })
        return data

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
        bg = self.colors["bg_dark"]

        title = tk.Label(self.column, text=self.t("profile_title"), bg=bg, fg=self.colors["text_primary"],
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
    def _card(self, parent, title, accent=None):
        colors = self.colors
        card = tk.Frame(parent, bg=colors["bg_light"], highlightthickness=1,
                        highlightbackground=colors["bg_medium"], bd=0)
        inner = tk.Frame(card, bg=colors["bg_light"])
        inner.pack(fill=tk.BOTH, expand=True, padx=22, pady=(18, 20))
        header = tk.Frame(inner, bg=colors["bg_light"])
        header.pack(fill=tk.X, pady=(0, 12))
        bar = tk.Canvas(header, width=4, height=16, bg=colors["bg_light"], highlightthickness=0, bd=0)
        if accent:
            bar.create_rectangle(0, 0, 4, 16, fill=accent, outline="")
        else:
            bar.create_rectangle(0, 0, 4, 8, fill=CORPORATE_BEIGE, outline="")
            bar.create_rectangle(0, 8, 4, 16, fill=CORPORATE_BLUE_HOVER, outline="")
        bar.pack(side=tk.LEFT, padx=(0, 10))
        tk.Label(header, text=title.upper(), bg=colors["bg_light"], fg=colors["text_secondary"],
                 font=(self.font, 9, "bold"), anchor="w").pack(side=tk.LEFT)
        return card, inner

    def _row(self, parent, key, label, value, value_color=None, first=False):
        colors = self.colors
        if not first:
            tk.Frame(parent, bg=colors["bg_medium"], height=1).pack(fill=tk.X, pady=0)
        row = tk.Frame(parent, bg=colors["bg_light"])
        row.pack(fill=tk.X, pady=9)
        tk.Label(row, text=label, bg=colors["bg_light"], fg=colors["text_muted"], font=(self.font, 10),
                 anchor="w").pack(side=tk.LEFT)
        value_label = tk.Label(row, text=value, bg=colors["bg_light"], fg=value_color or colors["text_primary"],
                               font=(self.font, 10, "bold"), anchor="e", justify="right")
        value_label.pack(side=tk.RIGHT, padx=(16, 0))
        self.values[key] = value
        return value_label

    def _build_hero(self, data):
        colors = self.colors
        hero = tk.Canvas(self.column, height=184, bg=colors["bg_light"], highlightthickness=1,
                         highlightbackground=colors["bg_medium"], bd=0)
        hero.pack(fill=tk.X, pady=(0, 16))
        self._hero = hero
        self._hero_data = data
        self._hero_width = 0
        if data["logged_in"]:
            self.values["display_name"] = data["display_name"]
            self.values["email_header"] = data["email"]
            self.values["badge"] = self.t("profile_badge_account")
        else:
            self.values["display_name"] = self.t("profile_guest_title")
            self.values["badge"] = self.t("profile_badge_guest")

    def _draw_hero(self, width):
        hero = self._hero
        if hero is None or not hero.winfo_exists() or width == self._hero_width:
            return
        self._hero_width = width
        data = self._hero_data
        colors = self.colors
        hero.delete("all")
        banner_h, avatar = 92, 92
        if data["logged_in"]:
            banner = _gradient(width, banner_h, CORPORATE_BLUE, _mix(CORPORATE_BLUE, CORPORATE_BLUE_HOVER, 0.9))
        else:
            banner = _gradient(width, banner_h, colors["bg_medium"], _mix(colors["bg_medium"], colors["bg_light"], 0.6))
        hero.create_image(0, 0, anchor="nw", image=self._photo(banner))
        hero.create_rectangle(0, banner_h - 2, width, banner_h, fill=CORPORATE_BEIGE if data["logged_in"]
                              else colors["bg_medium"], outline="")

        ax, ay = 28, banner_h - avatar // 2
        if data["logged_in"]:
            image = _avatar_image(avatar, CORPORATE_BLUE, ring=colors["bg_light"], ring_width=4)
            hero.create_image(ax, ay, anchor="nw", image=self._photo(image))
            hero.create_text(ax + avatar // 2, ay + avatar // 2, text=initials(data["display_name"]),
                             fill=CORPORATE_BEIGE, font=(self.font, 26, "bold"))
        else:
            ring = _avatar_image(avatar, colors["bg_light"])
            hero.create_image(ax, ay, anchor="nw", image=self._photo(ring))
            figure = _guest_avatar_image(avatar - 8, colors["bg_medium"], colors["text_muted"])
            hero.create_image(ax + 4, ay + 4, anchor="nw", image=self._photo(figure))

        text_x = ax + avatar + 20
        available = max(80, width - text_x - 24)
        name_font = tkfont.Font(family=self.font, size=18, weight="bold")
        detail_font = tkfont.Font(family=self.font, size=11)
        name = self.values["display_name"]
        detail = data["email"] if data["logged_in"] else self.t("profile_guest_subtitle")
        hero.create_text(text_x, banner_h + 26, anchor="w", text=self._fit(name, name_font, available),
                         fill=colors["text_primary"], font=name_font)
        hero.create_text(text_x, banner_h + 56, anchor="w", text=self._fit(detail, detail_font, available),
                         fill=colors["text_muted"], font=detail_font)

        # Distintivo del tipo de sesión, arriba a la derecha del encabezado.
        badge_font = tkfont.Font(family=self.font, size=9, weight="bold")
        badge_text = self.values["badge"]
        bw = badge_font.measure(badge_text) + 26
        if data["logged_in"]:
            fill = _hex_to_rgb(_mix(CORPORATE_BLUE, "#000000", 0.35)) + (255,)
            outline = _hex_to_rgb(_mix(CORPORATE_BLUE, CORPORATE_BEIGE, 0.55)) + (255,)
            text_color = CORPORATE_BEIGE
        else:
            fill = _hex_to_rgb(colors["bg_light"]) + (255,)
            outline = _hex_to_rgb(_mix(colors["bg_light"], colors["text_muted"], 0.5)) + (255,)
            text_color = colors["text_secondary"]
        pill = _rounded_rect_image(bw, 26, 13, fill, outline, 1)
        hero.create_image(width - 20 - bw, 18, anchor="nw", image=self._photo(pill))
        hero.create_text(width - 20 - bw // 2, 31, text=badge_text, fill=text_color, font=badge_font)

    @staticmethod
    def _fit(text, font, width):
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1]
        return text + "…"

    def _build_info_card(self, parent, data):
        card, inner = self._card(parent, self.t("profile_account_section"))
        colors = self.colors
        if data["logged_in"]:
            unavailable = self.t("profile_unavailable")
            checking = data["checking"]
            self._row(inner, "username", self.t("profile_username"), data["username"] or unavailable,
                      None if data["username"] else colors["text_muted"], first=True)
            self._row(inner, "email", self.t("profile_email"), data["email"] or unavailable)
            verified = data["email_verified"]
            if verified is True:
                text, color = "✓ " + self.t("profile_verified"), colors.get("success", "#42d6a4")
            elif verified is False:
                text, color = self.t("profile_unverified"), colors.get("warning", "#f1a85b")
            else:
                text = self.t("profile_checking") if checking else unavailable
                color = colors["text_muted"]
            self._row(inner, "verification", self.t("profile_verification"), text, color)
            created = format_date(data["created_at"], self.language)
            self._row(inner, "created", self.t("profile_created"),
                      created or (self.t("profile_checking") if checking else unavailable),
                      None if created else colors["text_muted"])
            self._row(inner, "session", self.t("profile_session_type"), self.t("profile_session_account"))
        else:
            self._row(inner, "session", self.t("profile_session_type"), self.t("profile_session_guest"), first=True)
            self._row(inner, "account", self.t("profile_account_label"), self.t("profile_no_account"),
                      colors["text_muted"])
        return card

    def _build_library_card(self, parent, data):
        card, inner = self._card(parent, self.t("profile_library_section"))
        colors = self.colors
        stats = tk.Frame(inner, bg=colors["bg_light"])
        stats.pack(fill=tk.X, pady=(0, 6))
        for column, (key, label) in enumerate((("games", self.t("profile_games")),
                                               ("favorites", self.t("profile_favorites")))):
            tile = tk.Frame(stats, bg=colors["bg_medium"])
            tile.grid(row=0, column=column, sticky="nsew", padx=(0, 10) if column == 0 else (0, 0))
            stats.columnconfigure(column, weight=1, uniform="stats")
            tk.Label(tile, text=str(data[key]), bg=colors["bg_medium"], fg=colors["text_primary"],
                     font=(self.font, 22, "bold"), anchor="w").pack(fill=tk.X, padx=16, pady=(12, 0))
            tk.Label(tile, text=label, bg=colors["bg_medium"], fg=colors["text_muted"],
                     font=(self.font, 9), anchor="w").pack(fill=tk.X, padx=16, pady=(0, 12))
            self.values[key] = str(data[key])
        storage = self.t("profile_storage_cloud" if data["logged_in"] else "profile_storage_local")
        self._row(inner, "storage", self.t("profile_storage"), storage)
        return card

    def _button(self, parent, name, text, command, kind):
        button = PillButton(parent, text, command, kind, self.colors, (self.font, 10, "bold"),
                            self.colors["bg_light"])
        self._button_objects.append(button)
        self.buttons[name] = button
        return button

    def _build_actions_card(self, parent, data):
        card, inner = self._card(parent, self.t("profile_actions_section"))
        colors = self.colors
        self.actions_row = tk.Frame(inner, bg=colors["bg_light"])
        self.actions_row.pack(fill=tk.X)
        self.action_buttons = []
        app = self.app
        if data["logged_in"]:
            self.logout_button = self._button(self.actions_row, "logout", self.t("menu_logout"),
                                              app.logout_cloud, "danger")
            hint = self.t("profile_logout_hint")
        else:
            self.action_buttons.append(self._button(self.actions_row, "login", self.t("profile_login"),
                                                    app.show_login_window, "primary"))
            self.logout_button = None
            hint = self.t("profile_login_hint")
        tk.Label(inner, text=hint, bg=colors["bg_light"], fg=colors["text_muted"], font=(self.font, 9),
                 anchor="w", justify="left", wraplength=640).pack(fill=tk.X, pady=(14, 0))
        self._hint_label = inner.winfo_children()[-1]
        return card

    def _build_danger_card(self, parent, data):
        """«Eliminar cuenta»: separada del resto y en rojo (acción irreversible)."""
        colors = self.colors
        danger = colors.get("danger", "#f06b78")
        card, inner = self._card(parent, self.t("profile_danger_section"), accent=danger)
        card.configure(highlightbackground=_mix(colors["bg_medium"], danger, 0.35))
        if data.get("deletion_incomplete"):
            text, color = self.t("delete_account_incomplete"), danger
        else:
            text, color = self.t("delete_account_hint"), colors["text_muted"]
        self._danger_label = tk.Label(inner, text=text, bg=colors["bg_light"], fg=color, font=(self.font, 9),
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
            self._hint_label.configure(wraplength=max(240, self._width - 60))
            if self.danger_card is not None:
                self._danger_label.configure(wraplength=max(240, self._width - 60))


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
