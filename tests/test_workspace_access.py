import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from fastapi.testclient import TestClient
from httpx import Client, MockTransport, Response

from translation_app import create_app
from translation_app.http_api import app as http_app
from translation_app.services.database import ProjectDatabase
from translation_app.services.workspace_access import AccountAccessStore, WorkspaceAccess


ADMIN = '11200000-0000-0000-0000-000000000001'
MEMBER = '11200000-0000-0000-0000-000000000002'
NEW = '11200000-0000-0000-0000-000000000003'
S06 = {'terms_access': 'read', 'memory_access': 'none', 'can_edit_prompts': False}
NO_KNOWLEDGE = dict(S06, terms_access='none')
PROMPTS_URL = '/api/projects/s06/prompts?language=english'
KNOWLEDGE_URL = '/api/projects/s06/knowledge/'


class FakeAuth:
    def login(self, email, password):
        return {'user_id': ADMIN if email == 'admin@example.com' else MEMBER, 'email': email,
                'access_token': email, 'refresh_token': 'refresh', 'expires_at': time.time() + 3600}

    def data_client(self, token):
        client = MagicMock()
        admins, members, drafts = (MagicMock() for _ in range(3))
        admins.select.return_value.limit.return_value.execute.return_value.data = (
            [{'user_id': ADMIN}] if token == 'admin@example.com' else [])
        members.select.return_value.execute.return_value.data = [{'game_id': 's06', 'can_edit': False, **S06}]
        drafts.select.return_value.limit.return_value.execute.return_value.data = [{'grants': {'s06': S06}}]
        client.table.side_effect = {
            'workspace_admins': admins, 'knowledge_project_members': members,
            'workspace_permission_drafts': drafts,
        }.__getitem__
        return client

    def refresh(self, _token):
        raise AssertionError('unexpected refresh')


class WorkspaceAccessTests(unittest.TestCase):
    def setUp(self):
        store = self.store = MagicMock()
        store.accounts.return_value = [
            {'id': ADMIN, 'email': 'admin@example.com', 'is_admin': True},
            {'id': MEMBER, 'email': 'member@example.com', 'is_admin': False},
        ]
        store.grants.return_value = {'s06': S06}
        store.grants_by_user.return_value = {MEMBER: {'s06': S06}}
        store.admin_ids.return_value = {ADMIN}
        store.is_admin.side_effect = lambda user_id: user_id == ADMIN
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.app = create_app({'TESTING': True, 'SECRET_KEY': 'test', 'STORAGE_ROOT': root,
                               'AUTH_ENABLED': True, 'WORKSPACE_ACCESS_ENABLED': True,
                               'AUTH_PROVIDER': FakeAuth(), 'ACCOUNT_ACCESS_STORE': lambda: store})
        self.client = self.app.test_client()
        self.client.get('/login')

    def csrf(self):
        with self.client.session_transaction() as session:
            return session['csrf']

    def login(self, *, admin=False):
        response = self.client.post('/login', data={'password': 'placeholder',
                                    'email': 'admin@example.com' if admin else 'member@example.com',
                                    'csrf_token': self.csrf()})
        if response.status_code == 302:
            self.client.get(response.location)
        return response

    def test_admin_routes_reject_signed_out_users_and_members(self):
        form = self.client.get('/login').text
        self.assertIn('<button type="submit">登录</button>', form)
        self.assertNotIn('name="login_mode"', form)
        self.assertEqual(self.client.get('/admin/access').status_code, 302)
        self.assertEqual(self.login().status_code, 302)
        self.assertEqual(self.client.get('/admin/access').status_code, 403)
        self.assertEqual(self.client.post('/admin/access/create',
                         data={'csrf_token': self.csrf()}).status_code, 403)
        self.store.create.assert_not_called()

    def test_project_and_knowledge_access_are_independent(self):
        self.login()
        homepage = self.client.get('/projects').text
        self.assertIn('S06', homepage)
        for hidden in ('Tarbi3ah Baloot', '权限管理', '直接翻译'):
            self.assertNotIn(hidden, homepage)
        self.assertEqual(self.client.get('/projects/sawa').status_code, 403)
        self.assertEqual(self.client.get('/direct').status_code, 403)
        self.assertEqual(self.client.get(PROMPTS_URL).status_code, 403)

        ws = self.client.get('/projects/s06').text
        self.assertIn('术语库', ws)
        self.assertNotIn('id="kb-memory"', ws)
        self.assertNotIn('id="workspace-config-tab"', ws)
        with patch('translation_app.web.api.engine') as engine:
            engine.return_value.client.rpc.return_value.execute.return_value.data = {
                'rows': [], 'total': 0, 'scenes': []}
            terms = self.client.get(KNOWLEDGE_URL + 'terms/entries?language=english')
            self.assertFalse(terms.json['editable'])
            self.assertEqual(self.client.get(KNOWLEDGE_URL + 'memory/entries?language=english').status_code, 403)
            self.assertEqual(self.client.post(KNOWLEDGE_URL + 'terms/entries', json={'language': 'english'},
                             headers={'X-CSRF-Token': self.csrf()}).status_code, 403)

    def test_admin_creates_translate_only_and_saves_each_scope(self):
        result = self.login(admin=True)
        self.assertEqual(result.status_code, 302)
        self.assertIn('权限管理', self.client.get('/projects').text)
        self.assertIn('权限管理', self.client.get('/projects').text)
        page = self.client.get('/admin/access', query_string={'user': MEMBER})
        self.assertIn('编辑项目权限', page.text)
        self.assertIn('name="terms_s06"', page.text)
        self.store.create.return_value = NEW
        result = self.client.post('/admin/access/create', data={'csrf_token': self.csrf(),
                                  'email': 'new@example.com', 'password': 'placeholder', 'project_ids': 's06'})
        self.assertEqual(result.status_code, 303)
        self.store.create.assert_called_once_with('new@example.com', 'placeholder')
        self.assertEqual(self.store.replace.call_args.args[2], {'s06': NO_KNOWLEDGE})
        result = self.client.post('/admin/access', data={'csrf_token': self.csrf(), 'user_id': MEMBER,
                                  'use_s06': 'on', 'terms_s06': 'manage', 'memory_s06': 'read',
                                  'prompt_s06': 'on'})
        self.assertEqual(result.status_code, 303)
        self.assertEqual(self.store.replace.call_args.args[2], {'s06': {
            'terms_access': 'manage', 'memory_access': 'read', 'can_edit_prompts': True}})

    def test_translate_only_keeps_server_prompts_and_revoked_job_is_hidden(self):
        self.login()
        headers = {'X-CSRF-Token': self.csrf()}
        with patch('translation_app.web.access.WorkspaceAccess.load',
                   return_value=WorkspaceAccess(False, {'s06': NO_KNOWLEDGE})), patch(
                       'translation_app.web.api.read_prompts', return_value={
                           'system': {'content': 'Translate', 'version': 1},
                           'instructions': {'content': '', 'version': 1},
                       }) as read, patch('translation_app.services.database.ProjectDatabase.for_server') as server:
            self.assertEqual(self.client.post('/api/projects/s06/knowledge/preload',
                             json={'language': 'english', 'include_lists': True}, headers=headers).status_code, 403)
            created = self.client.post('/api/jobs', json={'project_id': 's06', 'language': 'english',
                                       'manual_rows': [{'source_text': '领取'}]}, headers=headers)
            self.assertEqual(created.status_code, 202, created.text)
            read.assert_called_once_with('s06', 'english', server.return_value)
        with patch('translation_app.web.access.WorkspaceAccess.load', return_value=WorkspaceAccess(False, {})):
            url = '/api/jobs/' + created.json['id']
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.get('/api/jobs').json['jobs'], [])

    def test_fastapi_denies_bearer_calls_outside_workspace_grants(self):
        client = TestClient(http_app)
        with patch('translation_app.http_api.auth_enabled', return_value=True), patch(
                'translation_app.http_api.workspace_access_enabled', return_value=True), patch(
                'translation_app.http_api._access_token', return_value='bearer'), patch(
                'translation_app.http_api.ProjectDatabase', return_value=SimpleNamespace(client=object())), patch(
                'translation_app.http_api.WorkspaceAccess.load',
                return_value=WorkspaceAccess(False, {'s06': NO_KNOWLEDGE})):
            self.assertEqual(client.post('/v1/translate', json={'game_id': 'sawa', 'target_language': 'Arabic',
                             'texts': [{'source_text': '领取'}]}).status_code, 403)
            self.assertEqual(client.post('/v1/glossary',
                             json={'game_id': 'S06', 'target_language': 'English'}).status_code, 403)

    def test_browser_preload_does_not_return_private_history_rows_or_counts(self):
        self.login()
        with patch('translation_app.services.resources._load_rows', return_value=[
                {'kind': 'terms', 'status': 'active', 'source': '报名'},
                {'kind': 'memory', 'status': 'active', 'source': '未开放的翻译记忆'},
        ]):
            result = self.client.post('/api/projects/s06/knowledge/preload',
                                      json={'language': 'english', 'include_lists': True},
                                      headers={'X-CSRF-Token': self.csrf()})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json['editable_by_kind'], {'terms': False})
        self.assertEqual(result.json['libraries']['memory'], [])
        self.assertEqual(result.json['memory'], 0)

    def test_preview_admin_saves_existing_account_without_enabling_auth_creation_or_api(self):
        self.app.config['WORKSPACE_ACCESS_PREVIEW'] = True
        self.assertEqual(self.login(admin=True).status_code, 302)
        page = self.client.get('/admin/access', query_string={'user': MEMBER})
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('id="admin-create-open"', page.text)
        result = self.client.post('/admin/access', data={'csrf_token': self.csrf(), 'user_id': MEMBER,
                                  'use_s06': 'on', 'terms_s06': 'read'}, follow_redirects=True)
        self.assertIn('已保存待上线权限。', result.text)
        self.store.replace.assert_called_once()
        self.assertEqual(self.store.replace.call_args.args[2], {'s06': S06})
        self.assertEqual(self.client.post('/admin/access/create', data={'csrf_token': self.csrf()}).status_code, 403)
        self.store.create.assert_not_called()
        with patch('translation_app.web.api.engine') as engine:
            self.assertIn('仅预览', self.client.get(PROMPTS_URL).json['error'])
            self.assertEqual(self.client.post('/api/jobs', headers={'X-CSRF-Token': self.csrf()}).status_code, 403)
            engine.assert_not_called()

    def test_preview_ordinary_user_can_view_permitted_workspace_but_cannot_save_drafts(self):
        self.app.config['WORKSPACE_ACCESS_PREVIEW'] = True
        self.assertEqual(self.login().status_code, 302)
        self.assertEqual(self.client.get('/projects/s06').status_code, 200)
        self.assertEqual(self.client.get('/projects/sawa').status_code, 403)
        self.assertEqual(self.client.get(KNOWLEDGE_URL + 'terms/entries?language=english').status_code, 403)
        self.assertEqual(self.client.post('/admin/access', data={'csrf_token': self.csrf(),
                                  'user_id': MEMBER, 'use_s06': 'on'}).status_code, 403)
        self.store.replace.assert_not_called()

    def test_preview_requires_managed_authenticated_access(self):
        for auth, managed in ((True, False), (False, True)):
            with self.subTest(auth=auth, managed=managed), self.assertRaisesRegex(RuntimeError, '启用登录和工作台权限'):
                create_app({'WORKSPACE_ACCESS_PREVIEW': True, 'AUTH_ENABLED': auth,
                            'WORKSPACE_ACCESS_ENABLED': managed})

    def test_editor_snapshot_contains_all_accounts_without_per_account_fetches(self):
        self.app.config['WORKSPACE_ACCESS_PREVIEW'] = True
        self.login(admin=True)
        self.store.accounts.return_value.append({'id': NEW, 'email': 'new@example.com', 'is_admin': False})
        self.store.grants_by_user.return_value[MEMBER] = {}
        with patch('translation_app.web.admin_access.render_template', return_value='preview') as render:
            response = self.client.get('/admin/access', query_string={'user': MEMBER, 'q': 'member'})
        self.assertEqual(response.status_code, 200)
        data = render.call_args.kwargs['editor_data']
        self.assertEqual(data['selected_id'], MEMBER)
        self.assertEqual({account['id']: account['permissions'] for account in data['accounts']},
                         {ADMIN: None, MEMBER: {}, NEW: None})
        self.assertIn('s06', {project['key'] for project in data['projects']})
        self.store.grants_by_user.assert_called_once()
        self.store.grants.assert_not_called()

    def test_batch_saves_only_changed_users_and_reports_partial_conflicts(self):
        self.app.config['WORKSPACE_ACCESS_PREVIEW'] = True
        self.login(admin=True)
        self.store.replace_if_current.side_effect = lambda user, *_: (
            (True, {}) if user == MEMBER else (False, {'s06': S06}))
        response = self.client.post('/admin/access/batch', headers={'X-CSRF-Token': self.csrf()}, json={'changes': [
            {'user_id': MEMBER, 'before': {'s06': S06}, 'grants': {}},
            {'user_id': NEW, 'before': None, 'grants': {'s06': NO_KNOWLEDGE}},
            {'user_id': ADMIN, 'before': None, 'grants': {}},
        ]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['results'][:2], [
            {'user_id': MEMBER, 'status': 'saved', 'current': {}},
            {'user_id': NEW, 'status': 'conflict', 'current': {'s06': S06}},
        ])
        self.assertEqual(response.json['results'][2]['status'], 'error')
        self.assertCountEqual([args.args[0] for args in self.store.replace_if_current.call_args_list], [MEMBER, NEW])
        self.store.admin_ids.assert_called_once()
        self.store.accounts.assert_not_called()

    def test_batch_requires_csrf_and_validates_all_changes_before_saving(self):
        data = {'changes': [
            {'user_id': MEMBER, 'before': {}, 'grants': {}},
            {'user_id': NEW, 'before': {}, 'grants': {'direct': S06}},
        ]}
        self.login()
        response = self.client.post('/admin/access/batch', json=data, headers={'X-CSRF-Token': self.csrf()})
        self.assertEqual(response.status_code, 403)
        self.login(admin=True)
        self.assertEqual(self.client.post('/admin/access/batch', json=data).status_code, 403)
        response = self.client.post('/admin/access/batch', json=data, headers={'X-CSRF-Token': self.csrf()})
        self.assertEqual(response.status_code, 400)
        self.store.replace_if_current.assert_not_called()

    def test_single_page_form_does_not_overwrite_newer_permissions(self):
        self.login(admin=True)
        self.store.replace_if_current.return_value = False, {'s06': S06}
        response = self.client.post('/admin/access', data={
            'csrf_token': self.csrf(), 'user_id': MEMBER, 'baseline': '{}',
        })
        self.assertEqual(response.status_code, 409)
        self.assertIn('此账号的权限已更新', response.text)
        self.store.replace.assert_not_called()


class ServerClientTests(unittest.TestCase):
    def test_preview_store_persists_explicit_empty_permissions_as_a_draft(self):
        with patch('translation_app.services.database.ProjectDatabase.for_server') as server:
            store = AccountAccessStore(preview=True)
        rest = server.return_value.client.postgrest
        drafts = rest.table.return_value
        drafts.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [{'grants': {'s06': S06}}]
        self.assertEqual(store.grants(MEMBER), {'s06': S06})
        drafts.select.return_value.eq.assert_called_once_with('user_id', MEMBER)
        store.replace(MEMBER, [], {})
        self.assertEqual(rest.table.call_args_list, [call('workspace_permission_drafts')] * 2)
        drafts.upsert.assert_called_once_with({'user_id': MEMBER, 'grants': {}}, on_conflict='user_id')
        drafts.upsert.return_value.execute.assert_called_once_with()
        rest.rpc.assert_not_called()

    def test_modern_supabase_secret_uses_apikey_for_rest_and_auth_admin(self):
        key = 'sb_secret_example'
        visited = []

        def reply(request):
            visited.append(request.url.path)
            self.assertEqual(request.headers.get('apikey'), key)
            self.assertNotIn('authorization', request.headers)
            return Response(200, json={'users': []} if request.url.path.startswith('/auth/') else [])

        def mock_client(**options):
            return Client(transport=MockTransport(reply), **options)

        with patch.dict('os.environ', {'SUPABASE_URL': 'https://example.invalid',
                                      'LOCATOOL_SUPABASE_ADMIN_KEY': key}), patch('httpx.Client', side_effect=mock_client):
            client = ProjectDatabase.for_server().client
            client.table('workspace_admins').select('user_id').execute()
            client.auth.admin.list_users()
        self.assertEqual(visited, ['/rest/v1/workspace_admins', '/auth/v1/admin/users'])

    def test_existing_draft_bulk_compare_and_set_preserves_out_of_scope_permissions(self):
        with patch('translation_app.services.database.ProjectDatabase.for_server') as server:
            store = AccountAccessStore(preview=True)
        drafts = server.return_value.client.postgrest.table.return_value
        update = drafts.update.return_value.eq.return_value.eq.return_value.select.return_value
        update.execute.return_value.data = [{'user_id': MEMBER}]
        projects = [{'id': 's06', 'direct': False, 'database_id': 'S06'}]
        before = {'s06': S06, 'archived_project': NO_KNOWLEDGE}
        saved, current = store.replace_if_current(MEMBER, projects, before, {})
        self.assertTrue(saved)
        self.assertEqual(current, {'archived_project': NO_KNOWLEDGE})
        drafts.update.assert_called_once_with({'grants': current})
        drafts.update.return_value.eq.assert_called_once_with('user_id', MEMBER)
        key, wire_value = drafts.update.return_value.eq.return_value.eq.call_args.args
        self.assertEqual(key, 'grants')
        self.assertEqual(json.loads(wire_value), before)

    def test_new_draft_insert_handles_first_save_race_and_retry(self):
        with patch('translation_app.services.database.ProjectDatabase.for_server') as server:
            store = AccountAccessStore(preview=True)
        drafts = server.return_value.client.postgrest.table.return_value
        drafts.upsert.return_value.select.return_value.execute.return_value.data = []
        lookup = drafts.select.return_value.eq.return_value.limit.return_value.execute.return_value
        lookup.data = [{'grants': {}}]
        projects = [{'id': 's06', 'direct': False, 'database_id': 'S06'}]
        self.assertEqual(store.replace_if_current(MEMBER, projects, None, {'s06': S06}), (False, {}))
        self.assertEqual(store.replace_if_current(MEMBER, projects, None, {}), (True, {}))
        drafts.upsert.assert_called_with({'user_id': MEMBER, 'grants': {}}, on_conflict='user_id',
                                         ignore_duplicates=True)

    def test_draft_snapshot_pages_even_when_server_caps_result_size(self):
        offsets = []

        def reply(request):
            self.assertEqual(request.url.path, '/rest/v1/workspace_permission_drafts')
            offset, = request.url.params.get_list('offset')
            offsets.append(offset)
            row = {'user_id': MEMBER, 'grants': {}} if offset == '0' else {'user_id': NEW, 'grants': {'s06': S06}}
            return Response(206, json=[row], headers={'Content-Range': f'{offset}-{offset}/2'})

        def mock_client(**options):
            return Client(transport=MockTransport(reply), **options)

        with patch.dict('os.environ', {'SUPABASE_URL': 'https://example.invalid',
                                      'LOCATOOL_SUPABASE_ADMIN_KEY': 'sb_secret_example'}), patch(
                                          'httpx.Client', side_effect=mock_client):
            access = AccountAccessStore(preview=True)
            self.assertEqual(access.grants_by_user([]), {MEMBER: {}, NEW: {'s06': S06}})
        self.assertEqual(offsets, ['0', '1'])

    def test_active_bulk_compare_and_set_uses_locked_rpc(self):
        with patch('translation_app.services.database.ProjectDatabase.for_server') as server:
            store = AccountAccessStore()
        rest = server.return_value.client.postgrest
        rest.rpc.return_value.execute.return_value.data = {'saved': False, 'current': {'s06': S06}}
        projects = [{'id': 's06', 'direct': False, 'database_id': 'S06'}]
        self.assertEqual(store.replace_if_current(MEMBER, projects, {}, {}), (False, {'s06': S06}))
        rest.rpc.assert_called_once_with('workspace_replace_permissions_if_current', {
            'p_user': MEMBER, 'p_projects': ['s06'], 'p_expected': {}, 'p_permissions': [],
        })


if __name__ == '__main__':
    unittest.main()
