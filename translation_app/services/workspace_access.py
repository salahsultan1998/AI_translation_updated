"""Live workspace grants and server-side user administration."""
import json
from dataclasses import dataclass

from supabase_auth.errors import AuthApiError

from .database import ProjectDatabase

ACCESS_LEVELS = {'none', 'read', 'manage'}
PERMISSION_FIELDS = 'game_id,can_edit,terms_access,memory_access,can_edit_prompts'
DRAFT_TABLE = 'workspace_permission_drafts'
EMPTY_PERMISSION = {'terms_access': 'none', 'memory_access': 'none', 'can_edit_prompts': False}
ADMIN_PERMISSION = {'terms_access': 'manage', 'memory_access': 'manage', 'can_edit_prompts': True}


class WorkspaceDenied(Exception):
    pass


def permission_key(project):
    return project['id'] if project['direct'] else project['database_id'].strip().lower()


def permission_rows(rows):
    result = {}
    for row in rows:
        legacy = 'manage' if row['can_edit'] else 'read'
        result[row['game_id']] = {
            'terms_access': row['terms_access'] or legacy,
            'memory_access': row['memory_access'] or legacy,
            'can_edit_prompts': row['can_edit_prompts'],
        }
    return result


def _draft_grants(client, user_id=None):
    query = client.table(DRAFT_TABLE).select('grants')
    if user_id is not None:
        query = query.eq('user_id', user_id)
    rows = query.limit(1).execute().data
    return rows[0]['grants'] if rows else None


@dataclass(frozen=True)
class WorkspaceAccess:
    is_admin: bool
    grants: dict

    @classmethod
    def load(cls, client, *, preview=False):
        # RLS limits both queries to the authenticated caller's rows.
        is_admin = bool(client.table('workspace_admins').select('user_id').limit(1).execute().data)
        if is_admin:
            return cls(True, {})
        if preview:
            return cls(False, _draft_grants(client) or {})
        rows = client.table('knowledge_project_members').select(PERMISSION_FIELDS).execute().data
        return cls(False, permission_rows(rows))

    def can_enter(self, project):
        return self.is_admin or permission_key(project) in self.grants

    def require(self, project):
        if not self.can_enter(project):
            raise WorkspaceDenied('你没有此项目的访问权限。')
        return ADMIN_PERMISSION if self.is_admin else self.grants[permission_key(project)]

    def knowledge(self, project, kind):
        if kind not in {'terms', 'memory'}:
            raise ValueError('知识库类型无效。')
        level = self.require(project)[f'{kind}_access']
        if level == 'none':
            raise WorkspaceDenied('你没有此知识库的访问权限。')
        return level == 'manage'


class AccountAccessStore:
    def __init__(self, *, preview=False):
        self.client = ProjectDatabase.for_server().client
        self.rest = self.client.postgrest
        self.preview = preview

    def accounts(self):
        result, page_size = [], 100
        admin_ids = self.admin_ids()
        page = 1
        while True:
            users = self.client.auth.admin.list_users(page=page, per_page=page_size)
            new = [{'id': str(user.id), 'email': user.email, 'is_admin': str(user.id) in admin_ids}
                   for user in users if user.email and not getattr(user, 'is_anonymous', False)]
            result.extend(new)
            if len(users) < page_size:
                return sorted(result, key=lambda user: user['email'].casefold())
            page += 1

    def grants(self, user_id):
        if self.preview:
            return _draft_grants(self.rest, user_id) or {}
        rows = (self.rest.table('knowledge_project_members').select(PERMISSION_FIELDS)
                .eq('user_id', user_id).execute().data)
        return permission_rows(rows)

    def _pages(self, select):
        offset = 0
        while True:
            response = select().range(offset, offset + 999).execute()
            yield from response.data
            offset += len(response.data)
            if not response.data or offset >= response.count:
                return

    def grants_by_user(self, projects):
        if self.preview:
            def select():
                return self.rest.table(DRAFT_TABLE).select('user_id,grants', count='exact').order('user_id')

            return {row['user_id']: row['grants'] for row in self._pages(select)}
        scope = [permission_key(project) for project in projects]

        def select():
            return (self.rest.table('knowledge_project_members').select(f'user_id,{PERMISSION_FIELDS}', count='exact')
                    .in_('game_id', scope).order('user_id').order('game_id'))

        by_user = {}
        for row in self._pages(select):
            by_user.setdefault(row['user_id'], []).append(row)
        return {user_id: permission_rows(rows) for user_id, rows in by_user.items()}

    def admin_ids(self):
        def select():
            return self.rest.table('workspace_admins').select('user_id', count='exact').order('user_id')

        return {str(row['user_id']) for row in self._pages(select)}

    def is_admin(self, user_id):
        return bool(self.rest.table('workspace_admins').select('user_id')
                    .eq('user_id', user_id).limit(1).execute().data)

    def account_exists(self, user_id):
        try:
            user = self.client.auth.admin.get_user_by_id(user_id).user
        except AuthApiError as error:
            if error.status == 404:
                return False
            raise
        return bool(user and user.email and not getattr(user, 'is_anonymous', False))

    def replace(self, user_id, projects, grants):
        if self.preview:
            self.rest.table(DRAFT_TABLE).upsert({'user_id': user_id, 'grants': grants}, on_conflict='user_id').execute()
            return
        self.rest.rpc('workspace_replace_permissions', {
            'p_user': user_id,
            'p_projects': [permission_key(project) for project in projects],
            'p_permissions': [{'game_id': game, **permission} for game, permission in grants.items()],
        }).execute()

    def replace_if_current(self, user_id, projects, before, grants):
        """Return the current grants and whether the requested change was saved."""
        scope = [permission_key(project) for project in projects]
        if self.preview:
            draft = self.rest.table(DRAFT_TABLE)
            desired = {key: value for key, value in (before or {}).items() if key not in scope}
            desired.update(grants)
            if before is None:
                query = draft.upsert({'user_id': user_id, 'grants': desired}, on_conflict='user_id',
                                     ignore_duplicates=True)
            else:
                query = (draft.update({'grants': desired}).eq('user_id', user_id)
                         .eq('grants', json.dumps(before, separators=(',', ':'))))
            if query.select('user_id').execute().data:
                return True, desired
            current = _draft_grants(self.rest, user_id)
            return current == desired, current
        result = self.rest.rpc('workspace_replace_permissions_if_current', {
            'p_user': user_id,
            'p_projects': scope,
            'p_expected': before,
            'p_permissions': [{'game_id': game, **permission} for game, permission in grants.items()],
        }).execute().data
        if result['saved']:
            return True, grants
        current = result['current']
        return current == grants, current

    def create(self, email, password):
        response = self.client.auth.admin.create_user({
            'email': email, 'password': password, 'email_confirm': True,
        })
        return str(response.user.id)
