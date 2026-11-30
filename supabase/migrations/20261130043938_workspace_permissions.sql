begin;

alter table public.knowledge_project_members
    add column terms_access text check (terms_access in ('none', 'read', 'manage')),
    add column memory_access text check (memory_access in ('none', 'read', 'manage')),
    add column can_edit_prompts boolean not null default false;

-- NULL retains the old knowledge role. Existing project editors keep prompt
-- editing for those projects. Direct translation remains available to existing
-- email accounts, without granting them knowledge or prompt editing.
update public.knowledge_project_members
set can_edit_prompts = true
where game_id <> 'direct' and can_edit;

update public.knowledge_project_members
set terms_access = 'none', memory_access = 'none'
where game_id = 'direct';

insert into public.knowledge_project_members (game_id, user_id, terms_access, memory_access)
select 'direct', id, 'none', 'none' from auth.users where email is not null and email <> ''
on conflict (game_id, user_id) do nothing;

alter table public.knowledge_project_members
    add constraint direct_has_no_knowledge_access check (
        game_id <> 'direct' or (
            terms_access is not distinct from 'none' and memory_access is not distinct from 'none'
        )
    );

-- The predeploy preparation may already have created and populated this table.
create table if not exists public.workspace_admins (
    user_id uuid primary key references auth.users(id) on delete cascade
);
alter table public.workspace_admins enable row level security;
revoke all on public.workspace_admins from public, anon, authenticated, service_role;
grant select on public.workspace_admins to authenticated, service_role;
drop policy if exists workspace_admins_self on public.workspace_admins;
create policy workspace_admins_self on public.workspace_admins for select to authenticated
    using (user_id = (select auth.uid()));

grant select, insert, delete on public.knowledge_project_members to service_role;
grant select on public.knowledge_entries to service_role;

create function public.workspace_can_access_knowledge(p_game text, p_kind text, p_manage boolean)
returns boolean
language sql stable security invoker set search_path = ''
as $$
    select p_game <> 'direct' and p_kind in ('terms', 'memory') and (
        exists (select 1 from public.workspace_admins where user_id = (select auth.uid()))
        or exists (
            select 1 from public.knowledge_project_members m
            where m.game_id = p_game and m.user_id = (select auth.uid())
            and coalesce(
                case p_kind when 'terms' then m.terms_access else m.memory_access end,
                case when m.can_edit then 'manage' else 'read' end
            ) in ('manage', case when p_manage then 'manage' else 'read' end)
        )
    )
$$;

create function public.workspace_can_edit_prompt(p_project text) returns boolean
language sql stable security invoker set search_path = ''
as $$
    select exists (select 1 from public.workspace_admins where user_id = (select auth.uid()))
        or exists (
            select 1 from public.knowledge_project_members
            where game_id = p_project and user_id = (select auth.uid()) and can_edit_prompts
        )
$$;

revoke all on function public.workspace_can_access_knowledge(text, text, boolean),
    public.workspace_can_edit_prompt(text) from public, anon, authenticated, service_role;
grant execute on function public.workspace_can_access_knowledge(text, text, boolean),
    public.workspace_can_edit_prompt(text) to authenticated;

alter policy knowledge_read on public.knowledge_entries
    using (public.workspace_can_access_knowledge(game_id, kind, false));
alter policy knowledge_insert on public.knowledge_entries
    with check (public.workspace_can_access_knowledge(game_id, kind, true));
alter policy knowledge_update on public.knowledge_entries
    using (public.workspace_can_access_knowledge(game_id, kind, true))
    with check (public.workspace_can_access_knowledge(game_id, kind, true));
alter policy knowledge_delete on public.knowledge_entries
    using (public.workspace_can_access_knowledge(game_id, kind, true));

create or replace function public.knowledge_mutate(
    p_game text, p_language text, p_kind text, p_action text, p_rows jsonb, p_refs jsonb, p_status text, p_origin text
) returns integer
language plpgsql security invoker set search_path = ''
as $$
declare
    affected integer;
    entry jsonb;
begin
    if not coalesce(public.workspace_can_access_knowledge(p_game, p_kind, true), false) then
        raise sqlstate 'PT403' using message = 'No knowledge write permission';
    end if;

    if p_action = 'create' or p_action = 'import' then
        insert into public.knowledge_entries
            (game_id, target_language, kind, source, target, scene, string_key, note, status, origin, verified)
        select p_game, p_language, p_kind, r.source, r.target, r.scene, r.string_key, r.note, p_status, p_origin,
               p_status = 'active'
        from jsonb_to_recordset(p_rows) as r(source text, target text, scene text, string_key text, note text)
        on conflict (game_id, target_language, kind, source_hash, scope_hash) do nothing;
        get diagnostics affected = row_count;
        if p_action = 'create' and affected <> 1 then
            raise sqlstate 'PT409' using message = 'Duplicate knowledge entry';
        end if;
        return affected;
    end if;

    if p_action not in ('edit', 'status', 'delete') or jsonb_array_length(p_refs) not between 1 and 1000 then
        raise sqlstate 'PT400' using message = 'Invalid knowledge change';
    end if;

    -- Lock all requested versions in a consistent order. A stale or foreign
    -- row rejects the batch before any of its changes can be written.
    perform e.id from public.knowledge_entries e
    join jsonb_to_recordset(p_refs) as r(id uuid, version bigint) on r.id = e.id and r.version = e.version
    where e.game_id = p_game and e.target_language = p_language and e.kind = p_kind
    order by e.id for update of e;
    get diagnostics affected = row_count;
    if affected <> jsonb_array_length(p_refs) then
        raise sqlstate 'PT409' using message = 'Knowledge entry changed';
    end if;

    if p_action = 'edit' then
        entry := p_rows -> 0;
        update public.knowledge_entries
        set source = entry ->> 'source', target = entry ->> 'target', scene = entry ->> 'scene',
            string_key = entry ->> 'string_key', note = entry ->> 'note', status = p_status,
            verified = (p_status = 'active')
        where id = (p_refs -> 0 ->> 'id')::uuid;
    elsif p_action = 'status' then
        update public.knowledge_entries
        set status = p_status, verified = (p_status = 'active')
        where id in (select r.id from jsonb_to_recordset(p_refs) as r(id uuid))
          and (status, verified) is distinct from (p_status, p_status = 'active');
    else
        delete from public.knowledge_entries
        where id in (select r.id from jsonb_to_recordset(p_refs) as r(id uuid));
    end if;
    get diagnostics affected = row_count;
    return affected;
end;
$$;

-- Older installations may already have broad permissive prompt policies.
-- Restrictive policies narrow those grants as well as the explicit policies here.
alter table public.prompt_configs enable row level security;
revoke all on public.prompt_configs from public, anon, authenticated;
do $$
declare
    prompt_columns text;
begin
    select string_agg(quote_ident(attname), ', ') into prompt_columns
    from pg_attribute
    where attrelid = 'public.prompt_configs'::regclass and attnum > 0 and not attisdropped;
    execute format('revoke all privileges (%s) on public.prompt_configs from public, anon, authenticated',
                   prompt_columns);
end;
$$;
grant select on public.prompt_configs to authenticated, service_role;
grant update (content) on public.prompt_configs to authenticated;
create policy workspace_prompt_no_anonymous on public.prompt_configs as restrictive for all to anon
    using (false) with check (false);
create policy workspace_prompt_read on public.prompt_configs for select to authenticated
    using (public.workspace_can_edit_prompt(project_id));
create policy workspace_prompt_update on public.prompt_configs for update to authenticated
    using (public.workspace_can_edit_prompt(project_id))
    with check (public.workspace_can_edit_prompt(project_id));
create policy workspace_prompt_read_gate on public.prompt_configs as restrictive for select to authenticated
    using (public.workspace_can_edit_prompt(project_id));
create policy workspace_prompt_update_gate on public.prompt_configs as restrictive for update to authenticated
    using (public.workspace_can_edit_prompt(project_id))
    with check (public.workspace_can_edit_prompt(project_id));
create policy workspace_prompt_no_insert on public.prompt_configs as restrictive for insert to authenticated
    with check (false);
create policy workspace_prompt_no_delete on public.prompt_configs as restrictive for delete to authenticated
    using (false);

create function public.workspace_replace_permissions(p_user uuid, p_projects text[], p_permissions jsonb)
returns void
language plpgsql security invoker set search_path = ''
as $$
begin
    if p_user is null or p_projects is null or jsonb_typeof(p_permissions) is distinct from 'array' then
        raise sqlstate 'PT400' using message = 'Invalid workspace permissions';
    end if;
    if exists (select 1 from unnest(p_projects) as p(game_id)
               where game_id is null or game_id !~ '^[a-z0-9][a-z0-9_-]*$')
       or exists (
            select 1 from jsonb_to_recordset(p_permissions) as p(
                game_id text, terms_access text, memory_access text, can_edit_prompts boolean
            )
            where game_id is null or not (game_id = any(p_projects))
                or terms_access is null or terms_access not in ('none', 'read', 'manage')
                or memory_access is null or memory_access not in ('none', 'read', 'manage')
                or can_edit_prompts is null
                or (game_id = 'direct' and (terms_access <> 'none' or memory_access <> 'none'))
       )
       or exists (
            select 1 from jsonb_array_elements(p_permissions) as entries(entry)
            group by entry ->> 'game_id' having count(*) > 1
       ) then
        raise sqlstate 'PT400' using message = 'Invalid workspace permissions';
    end if;

    -- Serialize replacements for the same account, including accounts with no grants yet.
    perform pg_advisory_xact_lock(hashtextextended(p_user::text, 0));
    delete from public.knowledge_project_members
    where user_id = p_user and game_id = any(p_projects);
    insert into public.knowledge_project_members
        (game_id, user_id, can_edit, terms_access, memory_access, can_edit_prompts)
    select game_id, p_user, terms_access = 'manage' or memory_access = 'manage',
           terms_access, memory_access, can_edit_prompts
    from jsonb_to_recordset(p_permissions) as p(
        game_id text, terms_access text, memory_access text, can_edit_prompts boolean
    );
end;
$$;

revoke all on function public.workspace_replace_permissions(uuid, text[], jsonb)
    from public, anon, authenticated, service_role;
grant execute on function public.workspace_replace_permissions(uuid, text[], jsonb) to service_role;

create function public.workspace_replace_permissions_if_current(
    p_user uuid, p_projects text[], p_expected jsonb, p_permissions jsonb
)
returns jsonb
language plpgsql security invoker set search_path = ''
as $$
declare
    current_permissions jsonb;
begin
    if p_user is null or p_projects is null
        or jsonb_typeof(p_expected) is distinct from 'object'
        or jsonb_typeof(p_permissions) is distinct from 'array' then
        raise sqlstate 'PT400' using message = 'Invalid workspace permissions';
    end if;

    -- Use the same lock as single-account replacements so the comparison
    -- and write stay together even while an older client is saving.
    perform pg_advisory_xact_lock(hashtextextended(p_user::text, 0));
    if exists (select 1 from public.workspace_admins where user_id = p_user) then
        raise sqlstate 'PT403' using message = 'Administrator permissions cannot be changed';
    end if;

    select coalesce(jsonb_object_agg(m.game_id, jsonb_build_object(
        'terms_access', coalesce(m.terms_access, case when m.can_edit then 'manage' else 'read' end),
        'memory_access', coalesce(m.memory_access, case when m.can_edit then 'manage' else 'read' end),
        'can_edit_prompts', m.can_edit_prompts
    )), '{}'::jsonb)
    into current_permissions
    from public.knowledge_project_members m
    where m.user_id = p_user and m.game_id = any(p_projects);

    if current_permissions is distinct from p_expected then
        return jsonb_build_object('saved', false, 'current', current_permissions);
    end if;

    perform public.workspace_replace_permissions(p_user, p_projects, p_permissions);
    return jsonb_build_object('saved', true);
end;
$$;

revoke all on function public.workspace_replace_permissions_if_current(uuid, text[], jsonb, jsonb)
    from public, anon, authenticated, service_role;
grant execute on function public.workspace_replace_permissions_if_current(uuid, text[], jsonb, jsonb) to service_role;

-- Publish the staged permissions in the same transaction as the new rules.
-- Omitted projects in this scope are revocations, including an empty draft.
do $$
declare
    project_ids constant text[] := array['baloot_challenges', 'direct', 's06', 'sawa', 'tarbi3a_baloot'];
    draft record;
    prepared_permissions jsonb;
begin
    if to_regclass('public.workspace_permission_drafts') is null then
        return;
    end if;

    lock table public.workspace_permission_drafts in share mode;
    for draft in
        select d.user_id, d.grants
        from public.workspace_permission_drafts d
        where not exists (select 1 from public.workspace_admins a where a.user_id = d.user_id)
        order by d.user_id
    loop
        select coalesce(jsonb_agg(jsonb_build_object(
            'game_id', entry.game_id,
            'terms_access', entry.permission -> 'terms_access',
            'memory_access', entry.permission -> 'memory_access',
            'can_edit_prompts', entry.permission -> 'can_edit_prompts'
        ) order by entry.game_id), '[]'::jsonb)
        into prepared_permissions
        from jsonb_each(draft.grants) as entry(game_id, permission)
        where entry.game_id = any(project_ids);

        perform public.workspace_replace_permissions(draft.user_id, project_ids, prepared_permissions);
    end loop;

    -- Keep the drafts for review and stop the preview from saving stale changes.
    revoke insert, update on public.workspace_permission_drafts from service_role;
end;
$$;

commit;
