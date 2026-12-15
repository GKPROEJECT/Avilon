"""Ventana de Configuración: traducciones de los atajos y selector de temas.

Usa la aplicación real (AvalonGameManager con Tk) contra un Supabase simulado,
con los datos en una carpeta temporal (XDG_DATA_HOME / XDG_CONFIG_HOME).

Ejecutar desde la raíz del proyecto:
    python -m unittest tests.test_config_dialog -v
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import tkinter as tk
import unittest
from tkinter import ttk
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(TESTS_DIR)
sys.path.insert(0, PROJECT_DIR)
sys.path.insert(0, TESTS_DIR)

import avilon_cloud as ac  # noqa: E402
from test_periodic_sync import Client, Server  # noqa: E402

try:
    import Avilon_clean  # noqa: E402
except Exception as error:  # pragma: no cover - entorno sin dependencias de la app
    Avilon_clean = None
    IMPORT_ERROR = error

LANGUAGES = ['es', 'en', 'fr', 'de', 'it', 'pt', 'nl', 'ru', 'ja', 'zh']


def bare_app():
    app = Avilon_clean.AvalonGameManager.__new__(Avilon_clean.AvalonGameManager)
    app.translations = app.load_translations()
    app.current_language = 'es'
    return app


def config_text_keys():
    """Claves de texto que usa la ventana de Configuración (y su guardado)."""
    with open(os.path.join(PROJECT_DIR, 'Avilon_clean.py'), encoding='utf-8') as handle:
        source = handle.read()
    start = source.index('    def _config_theme_choices(self):')
    end = source.index('    def refresh_interface(self):')
    return sorted(set(re.findall(r"get_text\('([a-z_]+)'\)", source[start:end])))


def walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from walk(child)


@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class ConfigTranslationTests(unittest.TestCase):
    def test_help_label_is_translated_in_every_language(self):
        app = bare_app()
        self.assertEqual(sorted(app.translations), sorted(LANGUAGES))
        values = set()
        for language in LANGUAGES:
            text = app.translations[language].get('help_label')
            self.assertTrue(text, f"falta help_label en {language}")
            self.assertNotIn('_', text)
            values.add(text)
        self.assertEqual(len(values), len(LANGUAGES), "cada idioma con su propia traducción")
        self.assertEqual(app.translations['es']['help_label'], 'Guía de usuario')

    def test_every_config_text_exists_in_every_language(self):
        app = bare_app()
        keys = config_text_keys()
        self.assertIn('help_label', keys)
        for language in LANGUAGES:
            missing = [key for key in keys if key not in app.translations[language]]
            self.assertEqual(missing, [], f"claves sin traducir en {language}")

    def test_theme_choices_list_all_ten_themes_in_every_language(self):
        app = bare_app()
        codes = list(app.load_themes())
        self.assertEqual(len(codes), 10)
        for language in LANGUAGES:
            app.current_language = language
            choices = app._config_theme_choices()
            self.assertEqual([code for code, _ in choices], codes)
            names = [name for _, name in choices]
            self.assertEqual(names, [app.translations[language][f'theme_{code}'] for code in codes])
            self.assertEqual(len(set(names)), 10, f"nombres repetidos en {language}")


@unittest.skipIf(Avilon_clean is None, "no se pudo importar Avilon_clean")
class ConfigDialogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='avilon_config_')
        env = mock.patch.dict(os.environ, {'XDG_DATA_HOME': self.tmp, 'XDG_CONFIG_HOME': self.tmp})
        env.start()
        self.addCleanup(env.stop)
        patcher = mock.patch.object(Avilon_clean, 'messagebox')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.data_dir = Avilon_clean.prepare_app_data_dir()
        self.assertTrue(self.data_dir.startswith(self.tmp))
        self.config_path = os.path.join(self.data_dir, 'avilon_config.json')
        self.cloud = ac.CloudService(self.data_dir)
        self.cloud.client = Client(Server())
        self.cloud.prefs['libraries_version'] = ac.LIBRARIES_VERSION
        self.root = None

    def tearDown(self):
        self.cloud.wait_idle(5)
        self.cloud.shutdown(timeout=1)
        if self.root is not None:
            try:
                for timer in self.root.tk.splitlist(self.root.tk.call('after', 'info')):
                    self.root.after_cancel(timer)
                self.root.destroy()
            except tk.TclError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def open_app(self, language, theme):
        with open(self.config_path, 'w', encoding='utf-8') as handle:
            json.dump({'language': language, 'theme': theme, 'startup': False, 'tutorial_completed': True}, handle)
        self.cloud._save_prefs()
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"sin pantalla para Tk: {error}")
        self.root.geometry('1000x700')
        self.app = Avilon_clean.AvalonGameManager(self.root, cloud=self.cloud)
        self.pump(0.5)
        return self.app

    def pump(self, seconds=0.3):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.cloud.wait_idle(0.02)
            try:
                self.root.update()
            except tk.TclError:
                return
            time.sleep(0.01)

    def open_config(self):
        before = set(self.root.winfo_children())
        self.app.show_config_dialog()
        self.pump(0.4)
        windows = [w for w in self.root.winfo_children() if w not in before and isinstance(w, tk.Toplevel)]
        self.assertEqual(len(windows), 1)
        return windows[0]

    def visible_texts(self, window):
        texts = []
        for widget in walk(window):
            if isinstance(widget, (tk.Label, tk.Button, tk.Checkbutton)):
                texts.append(str(widget.cget('text')))
            elif isinstance(widget, ttk.Combobox):
                texts.append(widget.get())
                texts.extend(widget.cget('values'))
        return texts

    def test_help_shortcut_row_never_shows_the_internal_key(self):
        self.open_app('es', 'slate')
        for language in LANGUAGES:
            self.app.current_language = language
            window = self.open_config()
            texts = self.visible_texts(window)
            self.assertNotIn('help_label', texts, language)
            self.assertFalse([t for t in texts if re.fullmatch(r'[a-z]+(_[a-z]+)+', t)],
                             f"clave interna visible en {language}")
            self.assertIn(self.app.translations[language]['help_label'], texts)
            window.destroy()
            self.pump(0.1)

    def test_theme_selector_lists_ten_themes_in_every_language(self):
        self.open_app('es', 'slate')
        codes = list(self.app.load_themes())
        for language in LANGUAGES:
            self.app.current_language = language
            window = self.open_config()
            theme_combo = [w for w in walk(window) if isinstance(w, ttk.Combobox)][1]
            names = [self.app.translations[language][f'theme_{code}'] for code in codes]
            self.assertEqual(list(theme_combo.cget('values')), names)
            window.destroy()
            self.pump(0.1)

    def test_changing_language_repeatedly_keeps_the_selected_theme(self):
        self.open_app('es', 'cyberpunk')
        for language in ['en', 'ja', 'de', 'ru', 'es']:
            window = self.open_config()
            combos = [w for w in walk(window) if isinstance(w, ttk.Combobox)]
            language_combo, theme_combo = combos
            seen = {}

            def capture(*_args, combo=theme_combo):
                # Estado del selector justo antes de cerrar la ventana (tras el cambio de idioma)
                seen['values'] = list(combo.cget('values'))
                seen['shown'] = combo.get()

            target = self.app.translations[self.app.current_language][{
                'es': 'spanish', 'en': 'english', 'fr': 'french', 'de': 'german', 'it': 'italian',
                'pt': 'portuguese', 'nl': 'dutch', 'ru': 'russian', 'ja': 'japanese', 'zh': 'chinese'}[language]]
            language_combo.set(target)
            language_combo.event_generate('<<ComboboxSelected>>')
            with mock.patch('tkinter.messagebox.showinfo', side_effect=capture):
                save = [w for w in walk(window) if isinstance(w, tk.Button)
                        and w.cget('text') == self.app.get_text('save_changes')][0]
                save.invoke()
                self.pump(0.6)
            self.assertFalse(window.winfo_exists())
            self.assertEqual(self.app.current_language, language)
            self.assertEqual(self.app.current_theme, 'cyberpunk', f"tema perdido al pasar a {language}")
            with open(self.config_path, encoding='utf-8') as handle:
                saved = json.load(handle)
            self.assertEqual((saved['language'], saved['theme']), (language, 'cyberpunk'))
            translations = self.app.translations[language]
            self.assertEqual(len(seen['values']), 10, f"temas tras pasar a {language}")
            self.assertEqual(seen['values'], [translations[f'theme_{code}'] for code in self.app.load_themes()])
            self.assertEqual(seen['shown'], translations['theme_cyberpunk'])


if __name__ == '__main__':
    unittest.main()
