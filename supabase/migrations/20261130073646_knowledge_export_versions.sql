begin;

-- Keep the baseline and trigger installation consistent with concurrent edits.
lock table public.knowledge_entries in share row exclusive mode;

create table public.knowledge_export_versions (
    game_id text not null,
    target_language text not null,
    kind text not null check (kind in ('terms', 'memory')),
    version bigint not null check (version >= 1),
    updated_at timestamptz not null,
    primary key (game_id, target_language, kind)
);

insert into public.knowledge_export_versions (game_id, target_language, kind, version, updated_at)
select distinct game_id, target_language, kind, 1, statement_timestamp()
from public.knowledge_entries;

alter table public.knowledge_export_versions enable row level security;
revoke all on public.knowledge_export_versions from public, anon, authenticated, service_role;
grant select on public.knowledge_export_versions to authenticated;
create policy knowledge_export_versions_read on public.knowledge_export_versions for select to authenticated
    using (public.workspace_can_access_knowledge(game_id, kind, false));

create schema knowledge_internal;
revoke all on schema knowledge_internal from public, anon, authenticated, service_role;

-- Only the trigger writes version records. Statement transition tables let a
-- bulk change bump each affected library once, regardless of the row count.
create function knowledge_internal.bump_export_versions() returns trigger
language plpgsql security definer set search_path = ''
as $$
declare
    changed_scopes jsonb;
begin
    if tg_op = 'INSERT' then
        select jsonb_agg(scope) into changed_scopes
        from (select distinct game_id, target_language, kind from new_rows where status = 'active') scope;
    elsif tg_op = 'DELETE' then
        select jsonb_agg(scope) into changed_scopes
        from (select distinct game_id, target_language, kind from old_rows where status = 'active') scope;
    else
        with old_active as (
            select id, game_id, target_language, kind, source, target, scene, note, string_key
            from old_rows where status = 'active'
        ), new_active as (
            select id, game_id, target_language, kind, source, target, scene, note, string_key
            from new_rows where status = 'active'
        ), differences as (
            (select * from old_active except select * from new_active)
            union all
            (select * from new_active except select * from old_active)
        )
        select jsonb_agg(scope) into changed_scopes
        from (select distinct game_id, target_language, kind from differences) scope;
    end if;

    insert into public.knowledge_export_versions as versions (game_id, target_language, kind, version, updated_at)
    select game_id, target_language, kind, 2, clock_timestamp()
    from jsonb_to_recordset(changed_scopes) as scope(game_id text, target_language text, kind text)
    order by game_id, target_language, kind
    on conflict (game_id, target_language, kind) do update
    set version = versions.version + 1, updated_at = clock_timestamp();
    return null;
end;
$$;

revoke all on function knowledge_internal.bump_export_versions() from public, anon, authenticated, service_role;

create trigger knowledge_export_after_insert after insert on public.knowledge_entries
    referencing new table as new_rows for each statement execute function knowledge_internal.bump_export_versions();
create trigger knowledge_export_after_update after update on public.knowledge_entries
    referencing old table as old_rows new table as new_rows for each statement
    execute function knowledge_internal.bump_export_versions();
create trigger knowledge_export_after_delete after delete on public.knowledge_entries
    referencing old table as old_rows for each statement execute function knowledge_internal.bump_export_versions();

create function public.knowledge_export_snapshot(p_game text, p_language text, p_kind text) returns jsonb
language plpgsql stable security invoker set search_path = ''
as $$
begin
    if not coalesce(public.workspace_can_access_knowledge(p_game, p_kind, false), false) then
        raise sqlstate 'PT403' using message = 'No knowledge read permission';
    end if;

    -- Read both the export and the version from the same database snapshot.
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
                where e.game_id = p_game and e.target_language = p_language and e.kind = p_kind and e.status = 'active'
            ), '[]'::jsonb)
        )
        from (select 1) baseline
        left join public.knowledge_export_versions versions
            on versions.game_id = p_game and versions.target_language = p_language and versions.kind = p_kind
    );
end;
$$;

revoke all on function public.knowledge_export_snapshot(text, text, text) from public, anon, authenticated, service_role;
grant execute on function public.knowledge_export_snapshot(text, text, text) to authenticated;

commit;
