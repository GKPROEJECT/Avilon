"""Pruebas del esquema de Supabase de AVILON (trigger de registro y RLS).

Dos niveles:

* Estáticas (siempre): analizan supabase/schema.sql, la migración y el
  esquema desplegado (tests/fixtures/schema_deployed_v1.sql) sin conectarse a
  ninguna base de datos.
* Integración (opcional): si la variable AVILON_TEST_PG_DSN apunta a un
  PostgreSQL local de PRUEBAS (con permisos para crear bases de datos y roles)
  y existe `psql`, se crea una base de datos temporal que imita lo mínimo de
  Supabase (auth.users, auth.uid(), storage, roles anon/authenticated) y se
  comprueban el trigger y el aislamiento entre usuarios.  NUNCA apuntes esta
  variable a Supabase.

    AVILON_TEST_PG_DSN=postgresql://postgres@localhost/postgres \\
        python -m unittest discover -s tests -v
"""

import os
import re
import shutil
import subprocess
import unittest
import urllib.parse
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "supabase", "schema.sql")
MIGRATION = os.path.join(ROOT, "supabase", "migrations", "002_trigger_and_rls.sql")
DEPLOYED_V1 = os.path.join(ROOT, "tests", "fixtures", "schema_deployed_v1.sql")
PUBLIC_TABLES = ("profiles", "games", "user_settings")


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def statements(sql):
    """Separar sentencias respetando los cuerpos $$ ... $$."""
    parts, current, in_body = [], [], False
    for token in re.split(r"(\$\$|;)", sql):
        if token == "$$":
            in_body = not in_body
            current.append(token)
        elif token == ";" and not in_body:
            text = " ".join("".join(current).split())
            if text:
                parts.append(text)
            current = []
        else:
            current.append(token)
    return parts


POLICY_RE = re.compile(
    r'^create policy "(?P<name>[^"]+)" on (?P<table>\S+) for (?P<cmd>\w+) to (?P<role>\w+) (?P<rest>.*)$')


def policies(sql):
    """{nombre: (tabla, comando, rol, expresiones)} tras aplicar drops y creates en orden."""
    result = {}
    for stmt in statements(sql):
        drop = re.match(r'^drop policy if exists "([^"]+)"', stmt)
        if drop:
            result.pop(drop.group(1), None)
            continue
        match = POLICY_RE.match(stmt)
        if match:
            result[match["name"]] = (match["table"], match["cmd"], match["role"], match["rest"])
    return result


class StaticSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = read(SCHEMA)
        cls.migration = read(MIGRATION)
        cls.deployed = read(DEPLOYED_V1)
        cls.final_policies = policies(cls.schema)

    def test_rls_enabled_on_every_public_table_and_never_disabled(self):
        for table in PUBLIC_TABLES:
            self.assertRegex(self.schema, rf"alter table public\.{table}\s+enable row level security")
        for sql in (self.schema, self.migration):
            self.assertNotIn("disable row level security", sql)
            self.assertNotIn("bypassrls", sql.lower())

    def test_every_policy_is_scoped_to_its_owner(self):
        for name, (table, cmd, role, rest) in self.final_policies.items():
            with self.subTest(policy=name):
                self.assertEqual(role, "authenticated", "nunca anon ni public")
                self.assertIn("(select auth.uid())", rest)
                self.assertNotRegex(rest, r"\(\s*true\s*\)", "nada de políticas abiertas")
                if table == "storage.objects":
                    self.assertIn("bucket_id = 'avilon-media'", rest)
                    self.assertIn("(storage.foldername(name))[1] = (select auth.uid())::text", rest)
                if cmd in ("insert", "update"):
                    self.assertIn("with check", rest)

    def test_expected_operations_per_table(self):
        coverage = {}
        for table, cmd, _, _ in self.final_policies.values():
            coverage.setdefault(table, set()).add(cmd)
        self.assertEqual(coverage["public.games"], {"select", "insert", "update", "delete"})
        self.assertEqual(coverage["public.user_settings"], {"select", "insert", "update", "delete"})
        self.assertEqual(coverage["public.profiles"], {"select", "update"},
                         "el perfil lo crea el trigger y se borra con la cuenta")
        self.assertEqual(coverage["storage.objects"], {"select", "insert", "update", "delete"})

    def test_games_and_storage_policies_are_not_weakened(self):
        deployed = policies(self.deployed)
        for name, definition in deployed.items():
            if definition[0] in ("public.games", "storage.objects"):
                with self.subTest(policy=name):
                    self.assertEqual(self.final_policies.get(name), definition)
        self.assertNotRegex(self.migration, r"policy \"(games|avilon_media)_")

    def test_migration_over_deployed_schema_matches_final_schema(self):
        upgraded = policies(self.deployed + "\n" + self.migration)
        self.assertEqual(upgraded, self.final_policies)
        function = re.compile(r"create or replace function public\.handle_new_user\(\).*?\$\$;", re.S)
        self.assertEqual(function.search(self.schema).group(0), function.search(self.migration).group(0))
        for stmt in statements(self.migration):
            if stmt.startswith(("revoke", "grant")):
                self.assertIn(stmt, statements(self.schema), "schema.sql debe incluir los mismos permisos")

    def test_privilege_hardening(self):
        stmts = statements(self.migration)
        for table in PUBLIC_TABLES:
            self.assertIn(f"revoke all on table public.{table} from anon", stmts)
        self.assertIn("revoke all on table public.profiles from authenticated", stmts)
        self.assertIn("grant select on table public.profiles to authenticated", stmts)
        self.assertIn("grant update (username) on table public.profiles to authenticated", stmts)
        for sql in (self.migration, self.schema):
            grants = [st for st in statements(sql) if st.startswith("grant")]
            for table in ("games", "user_settings"):
                self.assertIn(f"grant select, insert, update, delete on table public.{table} to authenticated", grants)
            for grant in grants:
                self.assertNotRegex(grant, r"\b(all|truncate|references|trigger)\b", grant)
                self.assertNotRegex(grant, r"\bto (anon|public)\b", grant)
                self.assertTrue(grant.endswith("to authenticated"), grant)
        self.assertIn("revoke execute on function public.handle_new_user() from public, anon, authenticated", stmts)

    def test_trigger_function_is_safe(self):
        body = re.search(r"create or replace function public\.handle_new_user\(\).*?\$\$;",
                         self.migration, re.S).group(0)
        self.assertIn("security definer", body)
        self.assertIn("set search_path = ''", body, "evita secuestro de search_path")
        self.assertIn("char_length(candidate) < 3", body)
        self.assertIn("left(requested, 24)", body)
        self.assertIn("on conflict (id) do nothing", body)

    def test_files_survive_copy_paste(self):
        for path in (SCHEMA, MIGRATION):
            with self.subTest(file=os.path.basename(path)):
                text = read(path)
                self.assertTrue(text.isascii())
                self.assertNotIn("--", text, "sin comentarios")
                self.assertNotIn("\r", text)
                self.assertNotIn("\t", text)
                self.assertLessEqual(max(len(line) for line in text.splitlines()), 55)
                self.assertEqual(text.count("$$") % 2, 0)
                self.assertEqual(text.count("("), text.count(")"))


SUPABASE_STUB = r"""
do $$ begin create role anon nologin; exception when duplicate_object then null; end $$;
do $$ begin create role authenticated nologin; exception when duplicate_object then null; end $$;
create schema auth;
create table auth.users (
  id uuid primary key default gen_random_uuid(),
  email text,
  raw_user_meta_data jsonb not null default '{}'::jsonb
);
create function auth.uid() returns uuid language sql stable as
  $$ select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
grant usage on schema auth to anon, authenticated;
grant execute on function auth.uid() to anon, authenticated;
create schema storage;
create table storage.buckets (
  id text primary key, name text, public boolean, file_size_limit bigint
);
create table storage.objects (
  id uuid primary key default gen_random_uuid(),
  bucket_id text references storage.buckets (id),
  name text not null
);
alter table storage.objects enable row level security;
create function storage.foldername(name text) returns text[] language sql immutable as
  $$ select (string_to_array(name, '/'))[1:array_length(string_to_array(name, '/'), 1) - 1] $$;
grant usage on schema storage to anon, authenticated;
grant all on storage.objects to anon, authenticated;
grant select on storage.buckets to anon, authenticated;
grant usage on schema public to anon, authenticated;
"""

# Supabase concede por defecto todos los permisos de las tablas nuevas de
# public a anon y authenticated.  Las variantes "NoDefaults" lo omiten para
# demostrar que el esquema no depende de ello (concesiones explícitas).
SUPABASE_DEFAULT_PRIVILEGES = """
alter default privileges in schema public grant all on tables to anon, authenticated;
"""


@unittest.skipUnless(os.environ.get("AVILON_TEST_PG_DSN") and shutil.which("psql"),
                     "define AVILON_TEST_PG_DSN (PostgreSQL local de pruebas) para ejecutar estas pruebas")
class DatabaseIntegrationTests(unittest.TestCase):
    """Se ejecutan dos veces: instalación nueva y actualización desde el esquema desplegado."""

    MODE = None
    DEFAULT_PRIVILEGES = True
    LEGACY = "cccccccc-0000-0000-0000-000000000003"
    LEGACY_GAME = "dddddddd-0000-0000-0000-000000000004"
    A = "aaaaaaaa-0000-0000-0000-000000000001"
    B = "bbbbbbbb-0000-0000-0000-000000000002"

    @classmethod
    def setUpClass(cls):
        cls.admin_dsn = os.environ["AVILON_TEST_PG_DSN"]
        cls.database = f"avilon_test_{uuid.uuid4().hex[:10]}"
        cls.psql(cls.admin_dsn, f"create database {cls.database}")
        cls.dsn = cls.with_database(cls.admin_dsn, cls.database)
        cls.psql(cls.dsn, SUPABASE_STUB + (SUPABASE_DEFAULT_PRIVILEGES if cls.DEFAULT_PRIVILEGES else ""))
        if cls.MODE == "upgrade":
            cls.psql(cls.dsn, read(DEPLOYED_V1))
            # Datos que ya existen antes de migrar (como en el proyecto real).
            cls.psql(cls.dsn, f"""
                insert into auth.users (id, email, raw_user_meta_data) values
                  ('{cls.LEGACY}', 'legacy@example.com', '{{"username": "Legacy"}}');
                insert into public.games (user_id, id, name, objectives) values
                  ('{cls.LEGACY}', '{cls.LEGACY_GAME}', 'Juego antiguo', '[{{"text": "t", "done": true}}]');
                insert into public.user_settings (user_id, language, theme) values
                  ('{cls.LEGACY}', 'en', 'dark');
            """)
            cls.psql(cls.dsn, read(MIGRATION))
            cls.psql(cls.dsn, read(MIGRATION))  # idempotente
        else:
            cls.psql(cls.dsn, read(SCHEMA))
        cls.psql(cls.dsn, f"""
            insert into auth.users (id, email, raw_user_meta_data) values
              ('{cls.A}', 'alice@example.com', '{{"username": "Alice"}}'),
              ('{cls.B}', 'bob@example.com', '{{"username": "Bob"}}');
            insert into public.games (user_id, id, name) values
              ('{cls.B}', gen_random_uuid(), 'juego de B');
            insert into public.user_settings (user_id) values ('{cls.B}');
            insert into storage.objects (bucket_id, name) values
              ('avilon-media', '{cls.B}/g/cover.png');
        """)

    @classmethod
    def tearDownClass(cls):
        cls.psql(cls.admin_dsn, f"drop database if exists {cls.database} with (force)")

    @staticmethod
    def with_database(dsn, database):
        """Misma conexión (host, socket, puerto, usuario) apuntando a otra base de datos."""
        if dsn.startswith(("postgres://", "postgresql://")):
            parts = urllib.parse.urlsplit(dsn)
            return urllib.parse.urlunsplit(parts._replace(path=f"/{database}"))
        pairs = [item for item in dsn.split() if not item.startswith("dbname=")]
        return " ".join(pairs + [f"dbname={database}"])

    @staticmethod
    def psql(dsn, sql, check=True):
        result = subprocess.run(
            ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", dsn],
            input=sql, capture_output=True, text=True, timeout=60)
        if check and result.returncode != 0:
            raise AssertionError(result.stderr)
        return result

    def as_user(self, uid, sql, role="authenticated"):
        claim = f"select set_config('request.jwt.claim.sub', '{uid or ''}', false);\n" if uid else ""
        return self.psql(self.dsn, f"set role {role};\n{claim}{sql}", check=False)

    def value(self, uid, sql):
        result = self.as_user(uid, sql)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().splitlines()[-1]

    def denied(self, uid, sql, role="authenticated"):
        result = self.as_user(uid, sql, role)
        self.assertNotEqual(result.returncode, 0, f"debería fallar: {sql}")
        return result.stderr

    def test_upgrade_preserves_existing_data(self):
        if self.MODE != "upgrade":
            self.skipTest("solo aplica a la actualización")
        row = self.psql(self.dsn, f"""
            select p.username, g.name, g.objectives::text, s.language, s.theme
            from public.profiles p
            join public.games g on g.user_id = p.id
            join public.user_settings s on s.user_id = p.id
            where p.id = '{self.LEGACY}';""").stdout.strip()
        self.assertEqual(row, 'Legacy|Juego antiguo|[{"done": true, "text": "t"}]|en|dark')
        self.assertEqual(self.value(self.LEGACY, "select count(*) from public.games;"), "1",
                         "el usuario existente sigue viendo sus datos")

    # -- Trigger -----------------------------------------------------------
    def new_user(self, email, username=None):
        meta = "'{}'::jsonb" if username is None else f"jsonb_build_object('username', $u${username}$u$)"
        email_sql = "null" if email is None else f"'{email}'"
        # El perfil se consulta en una sentencia aparte: una sentencia no ve
        # lo que insertan sus propios triggers.
        uid = self.psql(self.dsn, f"""
            insert into auth.users (email, raw_user_meta_data)
            values ({email_sql}, {meta}) returning id;
        """).stdout.strip()
        return self.psql(self.dsn, f"select username from public.profiles where id = '{uid}';").stdout.strip()

    def test_trigger_keeps_valid_username(self):
        self.assertEqual(self.new_user("x1@example.com", "GamerPro"), "GamerPro")

    def test_trigger_short_email_without_username(self):
        name = self.new_user("ab@example.com")
        self.assertRegex(name, r"^ab_[0-9a-f]{6}$")

    def test_trigger_one_letter_email_and_short_username(self):
        name = self.new_user("z@example.com", "x")
        self.assertRegex(name, r"^z_[0-9a-f]{6}$")

    def test_trigger_long_username_is_truncated(self):
        self.assertEqual(self.new_user("x2@example.com", "N" * 40), "N" * 24)

    def test_trigger_whitespace_and_control_characters(self):
        self.assertEqual(self.new_user("x3@example.com", "  Neo\t\n  "), "Neo")
        self.assertRegex(self.new_user("cd@example.com", "    "), r"^cd_[0-9a-f]{6}$")

    def test_trigger_without_email(self):
        self.assertRegex(self.new_user(None), r"^player_[0-9a-f]{6}$")

    def test_trigger_long_email_and_unicode(self):
        self.assertEqual(self.new_user("muy.largo.nombre.de.usuario.extra@example.com"),
                         "muy.largo.nombre.de.usua")
        self.assertEqual(self.new_user("x4@example.com", "Ñandú🎮"), "Ñandú🎮")

    def test_all_profiles_satisfy_constraint(self):
        self.assertEqual(self.psql(self.dsn, "select count(*) from public.profiles "
                                   "where char_length(username) not between 3 and 24").stdout.strip(), "0")

    # -- Aislamiento: games / user_settings --------------------------------
    def test_user_only_sees_own_rows(self):
        self.as_user(self.A, f"insert into public.games (user_id, id, name) values ('{self.A}', gen_random_uuid(), 'de A');")
        self.assertEqual(self.value(self.A, "select count(*) from public.games where user_id <> auth.uid();"), "0")
        self.assertEqual(self.value(self.A, "select count(*) from public.user_settings;"), "0")

    def test_cannot_write_rows_for_other_user(self):
        self.assertIn("row-level security", self.denied(
            self.A, f"insert into public.games (user_id, id, name) values ('{self.B}', gen_random_uuid(), 'x');"))
        self.assertIn("row-level security", self.denied(
            self.A, f"insert into public.user_settings (user_id) values ('{self.B}');"))

    def test_cannot_update_or_delete_other_users_rows(self):
        b = f"where user_id = '{self.B}'"
        for sql in (
            f"with c as (update public.games set name = 'hack' {b} returning 1) select count(*) from c;",
            f"with c as (delete from public.games {b} returning 1) select count(*) from c;",
            f"with c as (update public.user_settings set language = 'xx' {b} returning 1) select count(*) from c;",
            f"with c as (delete from public.user_settings {b} returning 1) select count(*) from c;",
        ):
            self.assertEqual(self.value(self.A, sql), "0", sql)
        self.assertEqual(self.psql(self.dsn, f"select count(*) from public.user_settings {b} and language = 'es'").stdout.strip(), "1")
        self.assertEqual(self.psql(self.dsn, "select count(*) from public.games where name = 'juego de B'").stdout.strip(), "1")

    def test_cannot_move_own_rows_to_other_user(self):
        self.as_user(self.A, f"insert into public.games (user_id, id, name) values ('{self.A}', gen_random_uuid(), 'mio');")
        self.assertIn("row-level security", self.denied(
            self.A, f"update public.games set user_id = '{self.B}' where name = 'mio';"))

    def test_user_can_delete_own_settings(self):
        self.as_user(self.A, f"insert into public.user_settings (user_id) values ('{self.A}');")
        self.assertEqual(self.value(
            self.A, "with c as (delete from public.user_settings returning 1) select count(*) from c;"), "1")
        self.assertEqual(self.psql(self.dsn, f"select count(*) from public.user_settings where user_id = '{self.B}'").stdout.strip(), "1")

    def test_truncate_is_not_allowed(self):
        for table in PUBLIC_TABLES:
            self.assertIn("permission denied", self.denied(self.A, f"truncate public.{table};"))

    def test_anon_has_no_access(self):
        for table in PUBLIC_TABLES:
            self.assertIn("permission denied", self.denied(None, f"select * from public.{table};", role="anon"))

    # -- Aislamiento: profiles ---------------------------------------------
    def test_profiles_read_and_rename_only_own(self):
        self.assertEqual(self.value(self.A, "select count(*) from public.profiles;"), "1")
        self.assertEqual(self.value(
            self.A, "with c as (update public.profiles set username = 'AliceNew' returning 1) select count(*) from c;"), "1")
        self.assertEqual(self.psql(self.dsn, f"select username from public.profiles where id = '{self.B}'").stdout.strip(), "Bob")

    def test_profiles_constraint_still_enforced_on_rename(self):
        self.assertIn("check constraint", self.denied(self.A, "update public.profiles set username = 'ab';"))

    def test_profiles_cannot_insert_delete_or_change_id(self):
        self.assertIn("permission denied", self.denied(
            self.A, f"insert into public.profiles (id, username) values ('{self.A}', 'otro');"))
        self.assertIn("permission denied", self.denied(self.A, "delete from public.profiles;"))
        self.assertIn("permission denied", self.denied(
            self.A, f"update public.profiles set id = '{self.B}';"))

    def test_account_deletion_cascades(self):
        uid = self.psql(self.dsn, """
            insert into auth.users (email) values ('temp@example.com') returning id;""").stdout.strip()
        self.psql(self.dsn, f"""
            insert into public.games (user_id, id, name) values ('{uid}', gen_random_uuid(), 't');
            insert into public.user_settings (user_id) values ('{uid}');
            delete from auth.users where id = '{uid}';""")
        for table, column in (("profiles", "id"), ("games", "user_id"), ("user_settings", "user_id")):
            self.assertEqual(self.psql(self.dsn, f"select count(*) from public.{table} where {column} = '{uid}'").stdout.strip(), "0")

    # -- Storage -----------------------------------------------------------
    def test_storage_isolation(self):
        self.assertEqual(self.value(self.A, f"""
            with c as (insert into storage.objects (bucket_id, name)
                       values ('avilon-media', '{self.A}/g/cover.png') returning 1)
            select count(*) from c;"""), "1")
        self.assertIn("row-level security", self.denied(self.A, f"""
            insert into storage.objects (bucket_id, name) values ('avilon-media', '{self.B}/g/x.png');"""))
        self.assertIn("row-level security", self.denied(self.A, """
            insert into storage.objects (bucket_id, name) values ('avilon-media', 'suelto.png');"""))
        self.assertEqual(self.value(
            self.A, f"select count(*) from storage.objects where name like '{self.B}/%';"), "0")
        self.assertEqual(self.value(
            self.A, "with c as (delete from storage.objects where name like 'bbbb%' returning 1) select count(*) from c;"), "0")


class FreshInstallTests(DatabaseIntegrationTests):
    MODE = "fresh"


class UpgradeFromDeployedTests(DatabaseIntegrationTests):
    MODE = "upgrade"


class FreshInstallNoDefaultsTests(DatabaseIntegrationTests):
    MODE = "fresh"
    DEFAULT_PRIVILEGES = False


class UpgradeNoDefaultsTests(DatabaseIntegrationTests):
    MODE = "upgrade"
    DEFAULT_PRIVILEGES = False


del DatabaseIntegrationTests  # solo se ejecutan las dos variantes


if __name__ == "__main__":
    unittest.main()
