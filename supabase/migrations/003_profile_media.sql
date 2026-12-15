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

revoke execute
  on function public.touch_profile_media()
  from public, anon, authenticated;

revoke update on table public.profiles
  from authenticated;
grant update (username, avatar_path, banner_path)
  on table public.profiles to authenticated;
