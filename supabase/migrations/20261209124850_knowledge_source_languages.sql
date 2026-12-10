begin;

-- A constant default preserves existing rows, timestamps, and export versions.
alter table public.knowledge_entries
    add column source_language text not null default 'chinese',
    add constraint knowledge_entries_source_language_check check (
        source_language = 'chinese'
        or (source_language = 'english' and game_id = 's06' and target_language in ('german', 'french'))
    ),
    drop constraint knowledge_entries_game_id_target_language_kind_source_hash__key,
    add constraint knowledge_entries_language_scope_key
        unique (game_id, source_language, target_language, kind, source_hash, scope_hash);

grant insert (source_language) on public.knowledge_entries to authenticated;

drop index public.knowledge_entries_recent;
drop index public.knowledge_entries_active;
create index knowledge_entries_recent
    on public.knowledge_entries (game_id, source_language, target_language, kind, updated_at desc, id);
create index knowledge_entries_active
    on public.knowledge_entries (game_id, source_language, target_language, id) where status = 'active';

alter table public.knowledge_export_versions
    add column source_language text not null default 'chinese',
    add constraint knowledge_export_versions_source_language_check check (
        source_language = 'chinese'
        or (source_language = 'english' and game_id = 's06' and target_language in ('german', 'french'))
    ),
    drop constraint knowledge_export_versions_pkey,
    add primary key (game_id, source_language, target_language, kind);

create or replace function knowledge_internal.bump_export_versions() returns trigger
language plpgsql security definer set search_path = ''
as $$
declare
    changed_scopes jsonb;
begin
    if tg_op = 'INSERT' then
        select jsonb_agg(scope) into changed_scopes
        from (select distinct game_id, source_language, target_language, kind from new_rows where status = 'active') scope;
    elsif tg_op = 'DELETE' then
        select jsonb_agg(scope) into changed_scopes
        from (select distinct game_id, source_language, target_language, kind from old_rows where status = 'active') scope;
    else
        with old_active as (
            select id, game_id, source_language, target_language, kind, source, target, scene, note, string_key
            from old_rows where status = 'active'
        ), new_active as (
            select id, game_id, source_language, target_language, kind, source, target, scene, note, string_key
            from new_rows where status = 'active'
        ), differences as (
            (select * from old_active except select * from new_active)
            union all
            (select * from new_active except select * from old_active)
        )
        select jsonb_agg(scope) into changed_scopes
        from (select distinct game_id, source_language, target_language, kind from differences) scope;
    end if;

    insert into public.knowledge_export_versions as versions (game_id, source_language, target_language, kind, version, updated_at)
    select game_id, source_language, target_language, kind, 2, clock_timestamp()
    from jsonb_to_recordset(changed_scopes) as scope(game_id text, source_language text, target_language text, kind text)
    order by game_id, source_language, target_language, kind
    on conflict (game_id, source_language, target_language, kind) do update
    set version = versions.version + 1, updated_at = clock_timestamp();
    return null;
end;
$$;

create function public.knowledge_list(
    p_game text, p_language text, p_kind text, p_query text, p_scene text, p_status text,
    p_offset integer, p_limit integer, p_source_language text
) returns jsonb
language sql stable security invoker set search_path = ''
as $$
    with collection as not materialized (
        select id, source, target, scene, string_key, note, status, origin, verified, version, updated_at
        from public.knowledge_entries
        where game_id = p_game and source_language = p_source_language and target_language = p_language and kind = p_kind
    ), matches as not materialized (
        select * from collection
        where (case when p_status = 'current' then status <> 'archived' else status = p_status end)
          and (p_scene = '' or scene = p_scene)
          and (p_query = '' or strpos(lower(source), lower(p_query)) > 0
               or strpos(lower(target), lower(p_query)) > 0 or strpos(lower(string_key), lower(p_query)) > 0)
    )
    select jsonb_build_object(
        'total', (select count(*) from matches),
        'rows', coalesce((select jsonb_agg(to_jsonb(r) order by r.updated_at desc, r.id)
                          from (select * from matches order by updated_at desc, id
                                limit least(greatest(p_limit, 1), 100) offset greatest(p_offset, 0)) r), '[]'::jsonb),
        'scenes', coalesce((select jsonb_agg(distinct scene order by scene) from collection where scene <> ''), '[]'::jsonb)
    )
$$;

create function public.knowledge_import_matches(p_game text, p_language text, p_kind text, p_rows jsonb, p_source_language text)
returns table (line integer, target text, note text, scene text)
language sql stable security invoker set search_path = ''
as $$
    select incoming.line, e.target, e.note, e.scene
    from jsonb_to_recordset(p_rows) as incoming(line integer, source text, scene text, string_key text)
    join public.knowledge_entries e
        on e.game_id = p_game and e.source_language = p_source_language and e.target_language = p_language and e.kind = p_kind
       and e.source_hash = md5(incoming.source)
       and e.scope_hash = md5(public.knowledge_scope(incoming.scene, incoming.string_key))
$$;

create function public.knowledge_mutate(
    p_game text, p_language text, p_kind text, p_action text, p_rows jsonb, p_refs jsonb, p_status text, p_origin text,
    p_source_language text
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
            (game_id, source_language, target_language, kind, source, target, scene, string_key, note, status, origin, verified)
        select p_game, p_source_language, p_language, p_kind, r.source, r.target, r.scene, r.string_key, r.note,
               p_status, p_origin, p_status = 'active'
        from jsonb_to_recordset(p_rows) as r(source text, target text, scene text, string_key text, note text)
        on conflict on constraint knowledge_entries_language_scope_key do nothing;
        get diagnostics affected = row_count;
        if p_action = 'create' and affected <> 1 then
            raise sqlstate 'PT409' using message = 'Duplicate knowledge entry';
        end if;
        return affected;
    end if;

    if p_action not in ('edit', 'status', 'delete') or jsonb_array_length(p_refs) not between 1 and 1000 then
        raise sqlstate 'PT400' using message = 'Invalid knowledge change';
    end if;

    -- Reject a stale or foreign row before applying any of the requested changes.
    perform e.id from public.knowledge_entries e
    join jsonb_to_recordset(p_refs) as r(id uuid, version bigint) on r.id = e.id and r.version = e.version
    where e.game_id = p_game and e.source_language = p_source_language and e.target_language = p_language and e.kind = p_kind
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

create function public.knowledge_export_snapshot(p_game text, p_language text, p_kind text, p_source_language text) returns jsonb
language plpgsql stable security invoker set search_path = ''
as $$
begin
    if not coalesce(public.workspace_can_access_knowledge(p_game, p_kind, false), false) then
        raise sqlstate 'PT403' using message = 'No knowledge read permission';
    end if;

    -- Read entries and version from the same database snapshot.
    return (
        select jsonb_build_object(
            'version', 'v' || coalesce(versions.version, 1),
            'updated_at', versions.updated_at,
            'entries', coalesce((
                select jsonb_agg(jsonb_build_object('source', e.source, 'target', e.target,
                    'scene', e.scene, 'note', e.note) ||
                    case when p_kind = 'memory' then jsonb_build_object('string_key', e.string_key)
                         else '{}'::jsonb end order by e.id)
                from public.knowledge_entries e
                where e.game_id = p_game and e.source_language = p_source_language
                  and e.target_language = p_language and e.kind = p_kind and e.status = 'active'
            ), '[]'::jsonb)
        )
        from (select 1) baseline
        left join public.knowledge_export_versions versions
            on versions.game_id = p_game and versions.source_language = p_source_language
           and versions.target_language = p_language and versions.kind = p_kind
    );
end;
$$;

revoke all on function public.knowledge_list(text, text, text, text, text, text, integer, integer, text),
    public.knowledge_import_matches(text, text, text, jsonb, text),
    public.knowledge_mutate(text, text, text, text, jsonb, jsonb, text, text, text)
    from public, anon, authenticated;
revoke all on function public.knowledge_export_snapshot(text, text, text, text)
    from public, anon, authenticated, service_role;
grant execute on function public.knowledge_list(text, text, text, text, text, text, integer, integer, text),
    public.knowledge_import_matches(text, text, text, jsonb, text),
    public.knowledge_mutate(text, text, text, text, jsonb, jsonb, text, text, text),
    public.knowledge_export_snapshot(text, text, text, text) to authenticated;

-- Keep the old signatures and their grants. The source argument on the new
-- signatures is required, so named PostgREST requests resolve unambiguously.
create or replace function public.knowledge_list(
    p_game text, p_language text, p_kind text, p_query text, p_scene text, p_status text,
    p_offset integer, p_limit integer
) returns jsonb
language sql stable security invoker set search_path = ''
as $$
    select public.knowledge_list(p_game, p_language, p_kind, p_query, p_scene, p_status, p_offset, p_limit, 'chinese')
$$;

create or replace function public.knowledge_import_matches(p_game text, p_language text, p_kind text, p_rows jsonb)
returns table (line integer, target text, note text, scene text)
language sql stable security invoker set search_path = ''
as $$
    select * from public.knowledge_import_matches(p_game, p_language, p_kind, p_rows, 'chinese')
$$;

create or replace function public.knowledge_mutate(
    p_game text, p_language text, p_kind text, p_action text, p_rows jsonb, p_refs jsonb, p_status text, p_origin text
) returns integer
language sql security invoker set search_path = ''
as $$
    select public.knowledge_mutate(p_game, p_language, p_kind, p_action, p_rows, p_refs, p_status, p_origin, 'chinese')
$$;

create or replace function public.knowledge_export_snapshot(p_game text, p_language text, p_kind text) returns jsonb
language sql stable security invoker set search_path = ''
as $$
    select public.knowledge_export_snapshot(p_game, p_language, p_kind, 'chinese')
$$;

notify pgrst, 'reload schema';

commit;
