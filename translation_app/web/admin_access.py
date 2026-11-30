"""Server-rendered account and project authorization management."""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for
from supabase_auth.errors import AuthApiError

from translation_app.services.projects import list_projects
from translation_app.services.workspace_access import (
    ACCESS_LEVELS, EMPTY_PERMISSION, AccountAccessStore, WorkspaceDenied, permission_key,
)
from translation_app.web.access import require_admin

admin_access = Blueprint('admin_access', __name__, url_prefix='/admin/access')


def account_store():
    factory = current_app.config.get('ACCOUNT_ACCESS_STORE')
    return factory() if factory else AccountAccessStore(preview=current_app.config['WORKSPACE_ACCESS_PREVIEW'])


def enabled_projects():
    return [project for project in list_projects() if project['enabled']]


def show_page(store, projects, *, user_id='', q='', notice=None, error=None,
              open_create=False, entered_email='', checked_projects=(), status=200):
    with ThreadPoolExecutor(max_workers=2) as pool:
        accounts_future = pool.submit(store.accounts)
        grants = store.grants_by_user(projects)
        all_accounts = accounts_future.result()
    accounts = [user for user in all_accounts if q.casefold() in user['email'].casefold()]
    selected = next((user for user in all_accounts if user['id'] == user_id), accounts[0] if accounts else None)
    saved = (grants.get(selected['id']) or {}) if selected and not selected['is_admin'] else {}
    permissions = {project['id']: saved[permission_key(project)] for project in projects
                   if permission_key(project) in saved}
    default = None if current_app.config['WORKSPACE_ACCESS_PREVIEW'] else {}
    editor_data = {
        'accounts': [dict(user, permissions=grants.get(user['id'], default))
                     for user in all_accounts],
        'projects': [
            {'id': project['id'], 'key': permission_key(project), 'name': project['name'],
             'direct': project['direct'], 'icon': url_for('static', filename=project['icon']) if project['icon'] else None}
            for project in projects
        ],
        'selected_id': selected['id'] if selected else None,
    }
    baseline = grants.get(selected['id'], default) if selected else default
    return render_template('admin_access.html', accounts=accounts, selected=selected, projects=projects,
                           permissions=permissions, q=q, notice=notice, error=error, open_create=open_create,
                           entered_email=entered_email, checked_projects=checked_projects, editor_data=editor_data,
                           baseline=baseline), status


@admin_access.before_request
def check_admin():
    require_admin()


@admin_access.get('')
def index():
    saved = '已保存待上线权限。' if current_app.config['WORKSPACE_ACCESS_PREVIEW'] else '已保存项目权限。'
    notices = {'saved': saved, 'created': '账号已创建。'}
    errors = {'assign': '账号已创建。项目权限保存失败，请在这里重新设置。'}
    return show_page(account_store(), enabled_projects(), user_id=request.args.get('user', ''),
                     q=request.args.get('q', '').strip()[:254], notice=notices.get(request.args.get('result')),
                     error=errors.get(request.args.get('result')))


def validated_grants(grants, scope=None):
    if not isinstance(grants, dict) or (scope is not None and grants.keys() - scope):
        raise ValueError('项目权限格式无效。')
    for project, permission in grants.items():
        if (not isinstance(project, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', project)
                or not isinstance(permission, dict) or permission.keys() != EMPTY_PERMISSION.keys()):
            raise ValueError('项目权限格式无效。')
        terms, memory = permission['terms_access'], permission['memory_access']
        if (not isinstance(terms, str) or terms not in ACCESS_LEVELS
                or not isinstance(memory, str) or memory not in ACCESS_LEVELS
                or type(permission['can_edit_prompts']) is not bool
                or (project == 'direct' and (terms != 'none' or memory != 'none'))):
            raise ValueError('项目权限选项无效。')
    return grants


def validated_changes(data, projects, preview):
    changes = data.get('changes') if isinstance(data, dict) else None
    if not isinstance(changes, list) or not changes:
        raise ValueError('没有待保存的权限变更。')
    scope = {permission_key(project) for project in projects}
    parsed = {}
    for change in changes:
        if not isinstance(change, dict) or change.keys() != {'user_id', 'before', 'grants'}:
            raise ValueError('权限变更格式无效。')
        try:
            user_id = str(UUID(change['user_id']))
        except (ValueError, TypeError, AttributeError):
            raise ValueError('请选择有效的团队账号。') from None
        if user_id in parsed:
            raise ValueError('同一个账号只能提交一次。')
        before = change['before']
        if before is not None or not preview:
            validated_grants(before, None if preview else scope)
        parsed[user_id] = before, validated_grants(change['grants'], scope)
    return parsed


@admin_access.post('/batch')
def save_batch():
    projects = enabled_projects()
    try:
        changes = validated_changes(request.get_json(silent=True), projects,
                                    current_app.config['WORKSPACE_ACCESS_PREVIEW'])
    except ValueError as error:
        return jsonify(error=str(error)), 400

    logger = current_app.logger
    try:
        store = account_store()
        admins = store.admin_ids()
    except Exception as error:
        logger.warning('Workspace admin verification failed: %s', type(error).__name__)
        return jsonify(error='暂时无法验证管理员权限，请重试。'), 503

    def save_user(change):
        user_id, (before, grants) = change
        result = {'user_id': user_id}
        if user_id in admins:
            return dict(result, status='error', error='管理员拥有所有项目权限。')
        try:
            if not store.account_exists(user_id):
                return dict(result, status='error', error='找不到此团队账号。')
            saved, current = store.replace_if_current(user_id, projects, before, grants)
        except Exception as error:
            logger.warning('Workspace batch permission save failed: %s', type(error).__name__)
            return dict(result, status='error', error='权限保存失败，请重试。')
        return dict(result, status='saved' if saved else 'conflict', current=current)

    with ThreadPoolExecutor(max_workers=min(4, len(changes))) as pool:
        results = list(pool.map(save_user, changes.items()))
    return jsonify(results=results)


@admin_access.post('')
def save():
    store, projects = account_store(), enabled_projects()
    user_id = request.form.get('user_id', '')
    q = request.form.get('q', '').strip()[:254]
    try:
        user_id = str(UUID(user_id))
    except ValueError:
        return show_page(store, projects, q=q, error='请选择有效的用户。', status=400)
    baseline = request.form.get('baseline')
    if baseline is not None:
        try:
            before = json.loads(baseline)
            preview = current_app.config['WORKSPACE_ACCESS_PREVIEW']
            if before is not None or not preview:
                validated_grants(before, None if preview else {permission_key(project) for project in projects})
        except ValueError:
            return show_page(store, projects, user_id=user_id, q=q, error='请重新打开账号权限后再试。', status=400)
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
        if baseline is None:
            store.replace(user_id, projects, grants)
        elif not store.replace_if_current(user_id, projects, before, grants)[0]:
            return show_page(store, projects, user_id=user_id, q=q,
                             error='此账号的权限已更新，请核对当前权限后重新编辑。', status=409)
    except Exception as error:
        current_app.logger.warning('Workspace permission save failed: %s', type(error).__name__)
        return show_page(store, projects, user_id=user_id, q=q, error='权限保存失败，请重试。', status=503)
    return redirect(url_for('admin_access.index', user=user_id, q=q, result='saved'), code=303)


@admin_access.post('/create')
def create():
    if current_app.config['WORKSPACE_ACCESS_PREVIEW']:
        raise WorkspaceDenied('权限预览仅支持配置已有账号。')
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
