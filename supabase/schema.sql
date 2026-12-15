create table if not exists public.profiles (
  id uuid primary key
    references auth.users (id)
    on delete cascade,
  username text not null
    check (char_length(username) between 3 and 24),
  created_at timestamptz not null default now()
);

alter table public.profiles
  add column if not exists avatar_path text,
  add column if not exists banner_path text,
  add column if not exists media_updated_at
    timestamptz;

alter table public.profiles
  drop constraint if exists profiles_avatar_path_own;
alter table public.profiles
  add constraint profiles_avatar_path_own
  check (
    avatar_path is null
    or avatar_path ~ (
      '^' || id::text
      || '/profile/avatar-[A-Za-z0-9_-]{1,64}'
      || '[.](webp|png|jpe?g)$'
    )
  );

alter table public.profiles
  drop constraint if exists profiles_banner_path_own;
alter table public.profiles
  add constraint profiles_banner_path_own
  check (
    banner_path is null
    or banner_path ~ (
      '^' || id::text
      || '/profile/banner-[A-Za-z0-9_-]{1,64}'
      || '[.](webp|png|jpe?g)$'
    )
  );

alter table public.profiles
  enable row level security;

drop policy if exists "profiles_select_own"
  on public.profiles;
create policy "profiles_select_own"
  on public.profiles
  for select to authenticated
  using ((select auth.uid()) = id);

drop policy if exists "profiles_update_own"
  on public.profiles;
create policy "profiles_update_own"
  on public.profiles
  for update to authenticated
  using ((select auth.uid()) = id)
  with check ((select auth.uid()) = id);

create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  requested text;
  local_part text;
  candidate text;
begin
  requested := btrim(regexp_replace(
    coalesce(
      new.raw_user_meta_data ->> 'username',
      ''
    ),
    '[[:cntrl:]]', '', 'g'
  ));
  candidate := btrim(left(requested, 24));

  if char_length(candidate) < 3 then
    local_part := btrim(regexp_replace(
      split_part(coalesce(new.email, ''), '@', 1),
      '[[:cntrl:]]', '', 'g'
    ));
    candidate := btrim(left(local_part, 24));
  end if;

  if char_length(candidate) < 3 then
    candidate :=
      coalesce(nullif(candidate, ''), 'player')
      || '_'
      || left(replace(new.id::text, '-', ''), 6);
  end if;

  insert into public.profiles (id, username)
  values (new.id, candidate)
  on conflict (id) do nothing;
  return new;
end;
$$;

drop trigger if exists on_auth_user_created
  on auth.users;
create trigger on_auth_user_created
  after insert on auth.users
  for each row
  execute function public.handle_new_user();

create table if not exists public.games (
  user_id uuid not null
    default auth.uid()
    references auth.users (id)
    on delete cascade,
  id uuid not null,
  name text not null,
  description text not null default '',
  map_type text not null default 'image',
  map_url text not null default '',
  favorite boolean not null default false,
  objectives jsonb not null
    default '[]'::jsonb,
  date_added text,
  last_opened_at text,
  total_play_time bigint not null default 0,
  cover_sha text,
  cover_path text,
  map_sha text,
  map_path text,
  created_at timestamptz not null
    default now(),
  updated_at timestamptz not null
    default now(),
  primary key (user_id, id)
);

create index if not exists games_user_id_idx
  on public.games (user_id);

alter table public.games
  enable row level security;

drop policy if exists "games_select_own"
  on public.games;
create policy "games_select_own"
  on public.games
  for select to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists "games_insert_own"
  on public.games;
create policy "games_insert_own"
  on public.games
  for insert to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "games_update_own"
  on public.games;
create policy "games_update_own"
  on public.games
  for update to authenticated
  using ((select auth.uid()) = user_id)
  with check ((select auth.uid()) = user_id);

drop policy if exists "games_delete_own"
  on public.games;
create policy "games_delete_own"
  on public.games
  for delete to authenticated
  using ((select auth.uid()) = user_id);

create table if not exists public.user_settings (
  user_id uuid primary key
    default auth.uid()
    references auth.users (id)
    on delete cascade,
  language text not null default 'es',
  theme text not null default 'slate',
  keybinds jsonb not null
    default '{}'::jsonb,
  updated_at timestamptz not null
    default now()
);

alter table public.user_settings
  enable row level security;

drop policy if exists "settings_select_own"
  on public.user_settings;
create policy "settings_select_own"
  on public.user_settings
  for select to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists "settings_insert_own"
  on public.user_settings;
create policy "settings_insert_own"
  on public.user_settings
  for insert to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "settings_update_own"
  on public.user_settings;
create policy "settings_update_own"
  on public.user_settings
  for update to authenticated
  using ((select auth.uid()) = user_id)
  with check ((select auth.uid()) = user_id);

drop policy if exists "settings_delete_own"
  on public.user_settings;
create policy "settings_delete_own"
  on public.user_settings
  for delete to authenticated
  using ((select auth.uid()) = user_id);

create or replace function public.touch_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

create or replace function public.touch_profile_media()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if new.avatar_path is distinct from old.avatar_path
    or new.banner_path is distinct from old.banner_path
  then
    new.media_updated_at = now();
  else
    new.media_updated_at = old.media_updated_at;
  end if;
  return new;
end;
$$;

drop trigger if exists profiles_touch_media
  on public.profiles;
create trigger profiles_touch_media
  before update on public.profiles
  for each row
  execute function public.touch_profile_media();

drop trigger if exists games_touch_updated_at
  on public.games;
create trigger games_touch_updated_at
  before update on public.games
  for each row
  execute function public.touch_updated_at();

drop trigger if exists settings_touch_updated_at
  on public.user_settings;
create trigger settings_touch_updated_at
  before update on public.user_settings
  for each row
  execute function public.touch_updated_at();

insert into storage.buckets
  (id, name, public, file_size_limit)
values
  ('avilon-media', 'avilon-media', false, 52428800)
on conflict (id) do nothing;

drop policy if exists "avilon_media_select_own"
  on storage.objects;
create policy "avilon_media_select_own"
  on storage.objects
  for select to authenticated
  using (
    bucket_id = 'avilon-media'
    and (storage.foldername(name))[1]
      = (select auth.uid())::text
  );

drop policy if exists "avilon_media_insert_own"
  on storage.objects;
create policy "avilon_media_insert_own"
  on storage.objects
  for insert to authenticated
  with check (
    bucket_id = 'avilon-media'
    and (storage.foldername(name))[1]
      = (select auth.uid())::text
  );

drop policy if exists "avilon_media_update_own"
  on storage.objects;
create policy "avilon_media_update_own"
  on storage.objects
  for update to authenticated
  using (
    bucket_id = 'avilon-media'
    and (storage.foldername(name))[1]
      = (select auth.uid())::text
  )
  with check (
    bucket_id = 'avilon-media'
    and (storage.foldername(name))[1]
      = (select auth.uid())::text
  );

drop policy if exists "avilon_media_delete_own"
  on storage.objects;
create policy "avilon_media_delete_own"
  on storage.objects
  for delete to authenticated
  using (
    bucket_id = 'avilon-media'
    and (storage.foldername(name))[1]
      = (select auth.uid())::text
  );

revoke execute on function public.handle_new_user()
  from public, anon, authenticated;
revoke execute on function public.touch_updated_at()
  from public, anon, authenticated;
revoke execute
  on function public.touch_profile_media()
  from public, anon, authenticated;

revoke all on table public.profiles from anon;
revoke all on table public.games from anon;
revoke all on table public.user_settings from anon;

revoke truncate, references, trigger
  on table public.games from authenticated;
revoke truncate, references, trigger
  on table public.user_settings from authenticated;
grant select, insert, update, delete
  on table public.games to authenticated;
grant select, insert, update, delete
  on table public.user_settings to authenticated;

revoke all on table public.profiles
  from authenticated;
grant select on table public.profiles
  to authenticated;
grant update (username) on table public.profiles
  to authenticated;
revoke update on table public.profiles
  from authenticated;
grant update (username, avatar_path, banner_path)
  on table public.profiles to authenticated;
