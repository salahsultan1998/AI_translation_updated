"""Flask request guards for project access."""
from flask import current_app, g

from translation_app.services.workspace_access import WorkspaceAccess, WorkspaceDenied


def workspace_access():
    if not current_app.config['WORKSPACE_ACCESS_ENABLED'] or not current_app.config['AUTH_ENABLED']:
        return None
    if 'workspace_access' not in g:
        auth = current_app.extensions['auth_provider']
        g.workspace_access = WorkspaceAccess.load(auth.data_client(g.user['access_token']),
                                                  preview=current_app.config['WORKSPACE_ACCESS_PREVIEW'])
    return g.workspace_access


def require_project(project):
    access = workspace_access()
    return access.require(project) if access else None


def require_admin():
    access = workspace_access()
    if not access or not access.is_admin:
        raise WorkspaceDenied('此页面仅限管理员访问。')
