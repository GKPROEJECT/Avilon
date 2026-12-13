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

revoke execute on function public.handle_new_user()
  from public, anon, authenticated;
revoke execute on function public.touch_updated_at()
  from public, anon, authenticated;

drop policy if exists "settings_delete_own"
  on public.user_settings;
create policy "settings_delete_own"
  on public.user_settings
  for delete to authenticated
  using ((select auth.uid()) = user_id);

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
