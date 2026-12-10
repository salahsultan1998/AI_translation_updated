import base64
import json
import os
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient

from translation_app import create_app, http_api
from translation_app.jobs import process_one
from translation_app.services import translation


class TranslationApiTests(unittest.TestCase):
    def setUp(self):
        storage = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            'LOCATOOL_STORAGE': storage, 'JOB_STORAGE_ROOT': os.path.join(storage, 'jobs'),
            'LOCATOOL_AUTH_ENABLED': 'true', 'LOCATOOL_API_KEY': 'test-key',
            'LOCATOOL_API_SUPABASE_EMAIL': 'api@example.invalid', 'LOCATOOL_API_SUPABASE_PASSWORD': 'test-password',
            'SUPABASE_URL': 'https://example.invalid', 'SUPABASE_KEY': 'test-public-key',
            'TRANSLATION_RESOURCE_CACHE_SECONDS': '300',
        }))
        self.enterContext(patch.object(http_api, '_service_session', None))
        expiry = time.time() + 3600
        claims = base64.urlsafe_b64encode(json.dumps({'exp': expiry}).encode()).decode().rstrip('=')
        api_token = f'api.{claims}.signature'
        self.enterContext(patch.object(http_api.SupabaseAuth, 'login', return_value={
            'access_token': api_token, 'expires_at': expiry,
        }))
        self.backend = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.database_request)))

        def database_client(*args):
            postgrest = SyncPostgrestClient('https://example.invalid', http_client=self.backend,
                                           retry_enabled=False)
            return SimpleNamespace(postgrest=postgrest, table=postgrest.from_, rpc=postgrest.rpc)

        self.enterContext(patch('supabase.create_client', side_effect=database_client))
        self.prompts = {'system': {'content': 'Old prompt', 'version': 1},
                        'instructions': {'content': 'Project instructions', 'version': 1}}
        self.term = {'id': '20000000-0000-0000-0000-000000000001', 'kind': 'terms',
                     'source': '领取', 'target': 'Claim', 'note': '', 'scene': '', 'string_key': '', 'verified': False,
                     'status': 'active'}
        self.knowledge_rows = {('chinese', 'english'): [self.term]}
        self.reference_reads = 0
        self.glossary_member = [{'can_edit': True}]
        self.export_snapshots = {
            'terms': {'version': 'v42', 'updated_at': '2026-11-30T04:00:00+00:00', 'entries': [
                {'source': '领取', 'target': 'Claim', 'scene': '', 'note': ''},
                {'source': '领取', 'target': 'Collect', 'scene': '奖励', 'note': ''},
            ]},
            'memory': {'version': 'v12', 'updated_at': '2026-11-30T05:00:00+00:00', 'entries': [
                {'source': '奖励已领取', 'target': 'Reward claimed', 'scene': '奖励', 'note': '', 'string_key': 'reward.claimed'},
            ]},
        }
        self.direction_exports = {}
        self.api = self.enterContext(TestClient(http_api.app))
        self.web = create_app({'TESTING': True, 'SECRET_KEY': 'test', 'STORAGE_ROOT': storage})
        self.browser = self.web.test_client()
        self.browser.get('/login')
        with self.browser.session_transaction() as session:
            session['sid'] = self.web.extensions['sessions'].create(
                'team-member', 'team@example.invalid', f'web.{claims}.signature', 'refresh', expiry)
            self.csrf = {'X-CSRF-Token': session['csrf']}
        self.calls = []

        def model(rows, prompt, language, references, settings):
            self.calls.append((prompt, language, references))
            self.assertEqual({source for _, source, _ in rows}, {' 领取{1} '})
            return [{'row_id': row_id, 'translated_text': ' Claim {1} '}
                    for row_id, _, _ in rows]

        self.enterContext(patch.object(translation, '_call_model', side_effect=model))

    def database_request(self, request):
        method, path = request.method, request.url.path
        if path == '/prompt_configs':
            self.assertEqual(request.url.params['project_id'], 'eq.s06')
            self.assertIn(request.url.params['target_language'], {'eq.english', 'eq.german', 'eq.french'})
            if method == 'PATCH':
                self.prompts['system'] = {'content': json.loads(request.content)['content'], 'version': 2}
                return httpx.Response(200, json=[self.prompts['system']])
            return httpx.Response(200, json=[{'kind': kind, **row} for kind, row in self.prompts.items()])
        if path == '/knowledge_project_members':
            return httpx.Response(200, json=self.glossary_member)
        if path == '/rpc/knowledge_mutate':
            data = json.loads(request.content)
            self.assertEqual((data['p_game'], data['p_language'], data['p_kind'], data['p_action']),
                             ('s06', 'english', 'terms', 'edit'))
            self.term.update(data['p_rows'][0])
            return httpx.Response(200, json=1)
        if path == '/rpc/knowledge_export_snapshot':
            data = json.loads(request.content)
            self.assertEqual(data['p_game'], 's06')
            scope = (data['p_source_language'], data['p_language'], data['p_kind'])
            snapshot = (self.export_snapshots[data['p_kind']] if scope[:2] == ('chinese', 'english')
                        else self.direction_exports.get(scope, {'version': 'v1', 'updated_at': None, 'entries': []}))
            return httpx.Response(200, json=snapshot)
        self.assertEqual(path, '/knowledge_entries')
        if request.url.params.get('offset') in (None, '0'):
            self.reference_reads += 1
            scope = tuple(request.url.params[key].removeprefix('eq.') for key in ('source_language', 'target_language'))
            return httpx.Response(200, json=self.knowledge_rows.get(scope, []))
        return httpx.Response(200, json=[])

    def test_glossary_exports_all_active_terms_with_read_only_api_account(self):
        self.glossary_member = [{'can_edit': False}]
        body = {'game_id': 'S06', 'target_language': 'English'}
        url = '/v1/glossary'
        response = self.api.post(url, headers={'X-API-Key': 'test-key'}, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            'game_id': 's06', 'target_language': 'english', 'count': 2,
            'version': 'v42', 'updated_at': '2026-11-30T04:00:00+00:00', 'terms': [
                {'source': '领取', 'target': 'Claim', 'scene': '', 'note': ''},
                {'source': '领取', 'target': 'Collect', 'scene': '奖励', 'note': ''},
            ],
        })
        self.assertEqual(self.calls, [])
        self.assertEqual(self.api.post(url, json=body).status_code, 401)
        self.glossary_member = []
        self.assertEqual(self.api.post(url, headers={'X-API-Key': 'test-key'}, json=body).status_code, 403)

    def test_history_exports_only_active_memory_with_string_key(self):
        url = '/v1/history'
        body = {'game_id': 'S06', 'target_language': 'English'}
        headers = {'X-API-Key': 'test-key'}
        self.glossary_member = [{'can_edit': False}]
        response = self.api.post(url, headers=headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            'game_id': 's06', 'target_language': 'english', 'count': 1,
            'version': 'v12', 'updated_at': '2026-11-30T05:00:00+00:00', 'history': [
                {'source': '奖励已领取', 'target': 'Reward claimed', 'scene': '奖励', 'note': '', 'string_key': 'reward.claimed'},
            ],
        })
        self.assertEqual(self.calls, [])
        self.assertEqual(self.api.post(url, json=body).status_code, 401)
        self.glossary_member = []
        self.assertEqual(self.api.post(url, headers=headers, json=body).status_code, 403)

    def translate(self, *rows, key='test-key'):
        return self.api.post('/v1/translate', headers={'X-API-Key': key}, json={
            'game_id': 'S06', 'target_language': 'English', 'texts': list(rows),
            'batch_size': 10, 'use_smart_budget': True, 'validate': True,
        })

    def test_s06_source_scopes_exports_translation_and_web_retry(self):
        headers = {'X-API-Key': 'test-key'}
        body = {'game_id': 'S06', 'target_language': 'German'}
        row = {'source_text': 'Battle PASS{1}', 'context': 'Rewards'}
        for source_language, term, memory in (('chinese', 'Alter Begriff', 'Alte Erinnerung'),
                                              ('english', 'Kampfpass', 'Kampfpass freigeschaltet{1}')):
            term_source = 'Battle' if source_language == 'chinese' else 'Battle Pass'
            entry = {'source': term_source, 'target': term, 'note': '', 'scene': ''}
            history = {**entry, 'source': row['source_text'], 'target': memory, 'string_key': '', 'scene': 'Rewards'}
            self.knowledge_rows[source_language, 'german'] = [
                {**self.term, **entry}, {**self.term, **history, 'kind': 'memory'},
            ]
            for kind, data in (('terms', entry), ('memory', history)):
                self.direction_exports[source_language, 'german', kind] = {
                    'version': 'v3', 'updated_at': '2026-12-01T10:00:00+00:00', 'entries': [data],
                }

        expected = {'chinese': ('Alter Begriff', 'Alte Erinnerung'),
                    'english': ('Kampfpass', 'Kampfpass freigeschaltet{1}')}
        for source_language in ('chinese', 'english'):
            direction = {**body, **({'source_language': ' English '} if source_language == 'english' else {})}
            for endpoint, field, target in zip(('glossary', 'history'), ('terms', 'history'), expected[source_language]):
                response = self.api.post(f'/v1/{endpoint}', headers=headers, json=direction)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([item['target'] for item in response.json()[field]], [target])
                expected_source = 'english' if source_language == 'english' else None
                self.assertEqual(response.json().get('source_language'), expected_source)

        def model(rows, _prompt, _language, references, settings):
            source_language = settings['source_language']
            for target in expected[source_language]:
                self.assertIn(target, references)
            other_language = 'chinese' if source_language == 'english' else 'english'
            for target in expected[other_language]:
                self.assertNotIn(target, references)
            return [{'row_id': row_id, 'translated_text': 'Übersetzt{1}'} for row_id, _, _ in rows]

        with patch.object(translation, '_call_model', side_effect=model) as provider:
            for options in ({}, {'source_language': 'english'}, {}):
                response = self.api.post('/v1/translate', headers=headers, json={**body, **options, 'texts': [row]})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json().get('source_language'), options.get('source_language'))
            self.assertEqual(self.reference_reads, 2)
            created = self.browser.post('/api/jobs', headers=self.csrf, json={
                'project_id': 's06', 'language': 'german', 'source_language': 'english', 'manual_rows': [row],
            })
            self.assertEqual(created.status_code, 202, created.text)
            self.assertEqual(created.json['source_language'], 'english')
            job_path = '/api/jobs/' + created.json['id']
            store = self.web.extensions['jobs']
            claimed = store.claim('worker')
            self.assertEqual(claimed['id'], created.json['id'])
            self.assertTrue(store.fail(claimed['id'], 'worker', 'retry test'))
            self.assertEqual(self.browser.post(job_path + '/retry', headers=self.csrf).status_code, 202)
            self.assertTrue(process_one(store))
            finished = self.browser.get(job_path).json
            self.assertEqual((finished['status'], finished['source_language']), ('completed', 'english'))
            self.assertEqual(provider.call_args.args[-1]['source_language'], 'english')

        for source_language, targets in expected.items():
            preloaded = self.browser.post('/api/projects/s06/knowledge/preload', headers=self.csrf, json={
                'language': 'german', 'source_language': source_language, 'include_lists': True,
            })
            self.assertEqual(preloaded.status_code, 200, preloaded.text)
            libraries = preloaded.json['libraries']
            self.assertEqual((libraries['terms'][0]['target'], libraries['memory'][0]['target']), targets)

        for endpoint, field in (('glossary', 'terms'), ('history', 'history')):
            empty = self.api.post(f'/v1/{endpoint}', headers=headers, json={**body, 'target_language': 'french',
                                                                            'source_language': 'english'})
            self.assertEqual((empty.status_code, empty.json()[field]), (200, []))
        for endpoint in ('translate', 'glossary', 'history'):
            for game, target in (('s06', 'english'), ('sawa', 'arabic')):
                response = self.api.post(f'/v1/{endpoint}', headers=headers, json={'game_id': game,
                    'target_language': target, 'source_language': 'english', 'texts': [row]})
                self.assertEqual(response.status_code, 400, response.text)

    def test_api_preserves_old_contract_and_uses_latest_web_configuration(self):
        row = {'id': 'svn_12', 'source_text': ' 领取{1} ', 'context': 'Button'}
        response = self.translate(row)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['translations'][0], {
            **row, 'translated_text': ' Claim {1} ', 'issues': [],
        })
        self.assertEqual(self.calls[-1][:2], ('Old prompt', 'English'))
        self.assertIn('领取 : Claim', self.calls[-1][2])
        self.assertEqual(self.translate(row).status_code, 200)
        self.assertEqual(self.reference_reads, 1)

        saved = self.browser.post('/api/projects/s06/prompts', headers=self.csrf, json={
            'language': 'english', 'kind': 'system', 'content': 'Updated prompt', 'version': 1})
        self.assertEqual(saved.status_code, 200, saved.text)
        saved = self.browser.patch('/api/projects/s06/knowledge/terms/entries/' + self.term['id'],
                                   headers=self.csrf, json={'language': 'english', 'version': 1, 'status': 'active',
                                                           'entry': {'source': '领取', 'target': 'Collect'}})
        self.assertEqual(saved.status_code, 200, saved.text)

        batch = self.translate(*[{**row, 'id': f'svn_{i}', 'context': f'Button {i}'} for i in range(10)])
        self.assertEqual(batch.status_code, 200, batch.text)
        self.assertEqual([item['id'] for item in batch.json()['translations']], [f'svn_{i}' for i in range(10)])
        self.assertEqual(self.reference_reads, 2)
        api_configuration = self.calls[-1]
        self.assertEqual(api_configuration[:2], ('Updated prompt', 'English'))
        self.assertIn('领取 : Collect', api_configuration[2])

        job = self.browser.post('/api/jobs', headers=self.csrf, json={
            'project_id': 's06', 'language': 'english', 'manual_rows': [row],
        })
        self.assertEqual(job.status_code, 202, job.text)
        process_one(self.web.extensions['jobs'])
        self.assertEqual(self.browser.get('/api/jobs/' + job.json['id']).json['status'], 'completed')
        self.assertEqual(self.calls[-1][:2], api_configuration[:2])
        self.assertIn('[rows 0] 领取 : Collect', self.calls[-1][2])

    def test_deadline_signals_cancellation_and_returns_504(self):
        observed = threading.Event()

        def wait_for_cancellation(request, key, auth, cancelled):
            if cancelled.wait(1):
                observed.set()

        with patch.object(http_api, '_translate', side_effect=wait_for_cancellation) as work:
            with patch.object(http_api, 'TIMEOUT_SECONDS', .05):
                response = self.translate({'source_text': '领取{1}'})
            work.assert_called_once()
            self.assertEqual(response.status_code, 504)
        self.assertTrue(observed.wait(1))

    def test_missing_auth_and_invalid_model_output_are_errors(self):
        self.assertEqual(self.translate({'source_text': '领取{1}'}, key='wrong').status_code, 401)
        with patch.object(translation, '_call_model', return_value=[{'row_id': 0, 'translated_text': 'Claim'}]):
            self.assertEqual(self.translate({'source_text': '领取{1}'}).status_code, 502)
