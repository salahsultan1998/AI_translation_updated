-- Prepare permission drafts while the live app is still on the previous release.
-- Run the bootstrap admin statement at the end separately, with your own email.
begin;

do $$
begin
    if to_regprocedure('public.workspace_replace_permissions(uuid,text[],jsonb)') is not null then
        raise exception 'Workspace permissions are already active. Prepare drafts only before activation.';
    end if;
    if to_regclass('public.knowledge_project_members') is null
        or to_regclass('public.knowledge_entries') is null
        or to_regclass('public.prompt_configs') is null then
        raise exception 'The existing knowledge and prompt tables are required.';
    end if;
end
$$;

create table if not exists public.workspace_admins (
    user_id uuid primary key references auth.users(id) on delete cascade
);
alter table public.workspace_admins enable row level security;
revoke all on public.workspace_admins from public, anon, authenticated, service_role;
grant select on public.workspace_admins to authenticated, service_role;
drop policy if exists workspace_admins_self on public.workspace_admins;
create policy workspace_admins_self on public.workspace_admins for select to authenticated
    using (user_id = (select auth.uid()));

create table if not exists public.workspace_permission_drafts (
    user_id uuid primary key references auth.users(id) on delete cascade,
    grants jsonb not null check (jsonb_typeof(grants) = 'object')
);
alter table public.workspace_permission_drafts enable row level security;
revoke all on public.workspace_permission_drafts from public, anon, authenticated, service_role;
grant select on public.workspace_permission_drafts to authenticated;
grant select, insert, update on public.workspace_permission_drafts to service_role;
drop policy if exists workspace_permission_drafts_self on public.workspace_permission_drafts;
create policy workspace_permission_drafts_self
    on public.workspace_permission_drafts for select to authenticated
    using (user_id = (select auth.uid()));

-- Snapshot of the enabled project IDs from config/projects. Keep existing
-- drafts on retries, including accounts whose grants have been cleared.
with projects(game_id) as (
    values ('baloot_challenges'), ('direct'), ('s06'), ('sawa'), ('tarbi3a_baloot')
), defaults as (
    select u.id as user_id, p.game_id,
        case
            when p.game_id = 'direct' or m.user_id is null then 'none'
            when m.can_edit then 'manage'
            else 'read'
        end as knowledge_access,
        p.game_id <> 'direct' and coalesce(m.can_edit, false) as can_edit_prompts
    from auth.users u
    cross join projects p
    left join public.knowledge_project_members m on m.user_id = u.id and m.game_id = p.game_id
    where nullif(btrim(u.email), '') is not null
)
insert into public.workspace_permission_drafts (user_id, grants)
select user_id, jsonb_object_agg(game_id, jsonb_build_object(
    'terms_access', knowledge_access,
    'memory_access', knowledge_access,
    'can_edit_prompts', can_edit_prompts
))
from defaults
group by user_id
on conflict (user_id) do nothing;

commit;

-- Run separately after replacing admin@example.com with your existing login:
-- insert into public.workspace_admins (user_id)
-- select id from auth.users where lower(email) = lower('admin@example.com')
-- on conflict (user_id) do nothing;
