"""Live workspace grants and server-side user administration."""
from dataclasses import dataclass

from supabase_auth.errors import AuthApiError

from .database import ProjectDatabase

ACCESS_LEVELS = {'none', 'read', 'manage'}
PERMISSION_FIELDS = 'game_id,can_edit,terms_access,memory_access,can_edit_prompts'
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


@dataclass(frozen=True)
class WorkspaceAccess:
    is_admin: bool
    grants: dict

    @classmethod
    def load(cls, client):
        # RLS limits both queries to the authenticated caller's rows.
        is_admin = bool(client.table('workspace_admins').select('user_id').limit(1).execute().data)
        if is_admin:
            return cls(True, {})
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
    def __init__(self):
        self.client = ProjectDatabase.for_server().client

    def accounts(self):
        result, page_size = [], 100
        admin_ids = {str(row['user_id']) for row in
                     self.client.table('workspace_admins').select('user_id').execute().data}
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
        rows = (self.client.table('knowledge_project_members').select(PERMISSION_FIELDS)
                .eq('user_id', user_id).execute().data)
        return permission_rows(rows)

    def is_admin(self, user_id):
        return bool(self.client.table('workspace_admins').select('user_id')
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
        self.client.rpc('workspace_replace_permissions', {
            'p_user': user_id,
            'p_projects': [permission_key(project) for project in projects],
            'p_permissions': [{'game_id': game, **permission} for game, permission in grants.items()],
        }).execute()

    def create(self, email, password):
        response = self.client.auth.admin.create_user({
            'email': email, 'password': password, 'email_confirm': True,
        })
        return str(response.user.id)
