"""Server-rendered account and project authorization management."""
from uuid import UUID

from flask import Blueprint, current_app, redirect, render_template, request, url_for
from supabase_auth.errors import AuthApiError

from translation_app.services.projects import list_projects
from translation_app.services.workspace_access import (
    ACCESS_LEVELS, EMPTY_PERMISSION, AccountAccessStore, permission_key,
)
from translation_app.web.access import require_admin

admin_access = Blueprint('admin_access', __name__, url_prefix='/admin/access')


def account_store():
    factory = current_app.config.get('ACCOUNT_ACCESS_STORE', AccountAccessStore)
    return factory()


def enabled_projects():
    return [project for project in list_projects() if project['enabled']]


def show_page(store, projects, *, user_id='', q='', notice=None, error=None,
              open_create=False, entered_email='', checked_projects=(), status=200):
    all_accounts = store.accounts()
    accounts = [user for user in all_accounts if q.casefold() in user['email'].casefold()]
    selected = next((user for user in all_accounts if user['id'] == user_id), accounts[0] if accounts else None)
    saved = store.grants(selected['id']) if selected and not selected['is_admin'] else {}
    permissions = {project['id']: saved[permission_key(project)] for project in projects
                   if permission_key(project) in saved}
    return render_template('admin_access.html', accounts=accounts, selected=selected, projects=projects,
                           permissions=permissions, q=q, notice=notice, error=error, open_create=open_create,
                           entered_email=entered_email, checked_projects=checked_projects), status


@admin_access.before_request
def check_admin():
    require_admin()


@admin_access.get('')
def index():
    notices = {'saved': '已保存项目权限。', 'created': '账号已创建。'}
    errors = {'assign': '账号已创建。项目权限保存失败，请在这里重新设置。'}
    return show_page(account_store(), enabled_projects(), user_id=request.args.get('user', ''),
                     q=request.args.get('q', '').strip()[:254], notice=notices.get(request.args.get('result')),
                     error=errors.get(request.args.get('result')))


@admin_access.post('')
def save():
    store, projects = account_store(), enabled_projects()
    user_id = request.form.get('user_id', '')
    q = request.form.get('q', '').strip()[:254]
    try:
        user_id = str(UUID(user_id))
    except ValueError:
        return show_page(store, projects, q=q, error='请选择有效的用户。', status=400)
    grants = {}
    for project in projects:
        key = project['id']
        if request.form.get(f'use_{key}') != 'on':
            continue
        terms = 'none' if project['direct'] else request.form.get(f'terms_{key}', 'none')
        memory = 'none' if project['direct'] else request.form.get(f'memory_{key}', 'none')
        if terms not in ACCESS_LEVELS or memory not in ACCESS_LEVELS:
            return show_page(store, projects, user_id=user_id, q=q, error='权限选项无效。', status=400)
        grants[permission_key(project)] = {
            'terms_access': terms, 'memory_access': memory,
            'can_edit_prompts': request.form.get(f'prompt_{key}') == 'on',
        }
    try:
        if not store.account_exists(user_id):
            return show_page(store, projects, q=q, error='找不到此团队账号。', status=404)
        if store.is_admin(user_id):
            return show_page(store, projects, user_id=user_id, q=q, error='管理员拥有所有项目权限。', status=403)
        store.replace(user_id, projects, grants)
    except Exception as error:
        current_app.logger.warning('Workspace permission save failed: %s', type(error).__name__)
        return show_page(store, projects, user_id=user_id, q=q, error='权限保存失败，请重试。', status=503)
    return redirect(url_for('admin_access.index', user=user_id, q=q, result='saved'), code=303)


@admin_access.post('/create')
def create():
    store, projects = account_store(), enabled_projects()
    email = request.form.get('email', '').strip().lower()
    password = request.form.get('password', '')
    chosen = set(request.form.getlist('project_ids'))
    if not email or '@' not in email or len(email) > 254 or not password:
        message = '请填写有效的邮箱和初始密码。'
    elif not chosen <= {project['id'] for project in projects}:
        message = '请选择有效的项目。'
    else:
        try:
            user_id = store.create(email, password)
        except AuthApiError as error:
            message = {
                'email_exists': '这个邮箱已经有账号，请在用户列表中修改权限。',
                'user_already_exists': '这个邮箱已经有账号，请在用户列表中修改权限。',
                'weak_password': '初始密码不符合 Supabase 的密码要求。',
                'email_address_invalid': '请填写有效的邮箱。',
            }.get(error.code, '创建账号失败，请检查邮箱、密码或稍后重试。')
        except Exception as error:
            current_app.logger.warning('Workspace account creation failed: %s', type(error).__name__)
            message = '创建账号失败，请稍后重试。'
        else:
            if chosen:
                grants = {permission_key(project): EMPTY_PERMISSION for project in projects if project['id'] in chosen}
                try:
                    store.replace(user_id, projects, grants)
                except Exception as error:
                    current_app.logger.warning('New account permission save failed: %s', type(error).__name__)
                    return redirect(url_for('admin_access.index', user=user_id, result='assign'), code=303)
            return redirect(url_for('admin_access.index', user=user_id, result='created'), code=303)
    return show_page(store, projects, user_id=request.form.get('user_id', ''),
                     q=request.form.get('q', '').strip()[:254], error=message, open_create=True,
                     entered_email=email[:254], checked_projects=chosen, status=400)
