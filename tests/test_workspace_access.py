import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from httpx import Client, MockTransport, Response

from translation_app import create_app
from translation_app.http_api import app as http_app
from translation_app.services.database import ProjectDatabase
from translation_app.services.workspace_access import WorkspaceAccess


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
        result = client.table.return_value.select.return_value
        result.limit.return_value.execute.return_value.data = [{'user_id': ADMIN}] if token == 'admin@example.com' else []
        result.execute.return_value.data = [{'game_id': 's06', 'can_edit': False, **S06}]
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

    def login(self, *, admin=False, mode='user'):
        response = self.client.post('/login', data={'login_mode': mode, 'password': 'placeholder',
                                    'email': 'admin@example.com' if admin else 'member@example.com',
                                    'csrf_token': self.csrf()})
        if response.status_code == 302:
            self.client.get(response.location)
        return response

    def test_admin_login_verifies_role_and_admin_page_checks_it_again(self):
        self.assertEqual(self.login(mode='admin').status_code, 403)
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
        result = self.login(admin=True, mode='admin')
        self.assertEqual(result.status_code, 302)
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


class ServerClientTests(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()
