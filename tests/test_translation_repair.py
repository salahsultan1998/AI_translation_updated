import csv
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from translation_app import create_app, http_api
from translation_app.jobs import process_one
from translation_app.services import translation


class TranslationRepairTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            'LOCATOOL_AUTH_ENABLED': 'false',
            'LOCATOOL_API_KEY': 'test-api-key',
            'LOCATOOL_STORAGE': str(self.root),
            'JOB_STORAGE_ROOT': str(self.root / 'jobs'),
            'OPENROUTER_API_KEY': 'test-model-key',
            'OPENROUTER_MODEL': 'test-primary',
            'OPENROUTER_BASE_URL': 'https://example.invalid/v1',
            'OPENROUTER_REPAIR_MODEL': 'test-repair',
            'LOCATOOL_SECURE_COOKIES': 'false',
            'TRANSLATION_CONCURRENCY': '1',
            'TRANSLATION_INPUT_TOKEN_BUDGET': '6000',
            'TRANSLATION_OUTPUT_TOKEN_BUDGET': '4000',
            'TRANSLATION_LOG_PROMPTS': 'false',
        }))

    def mock_model(self, *responders):
        remaining = iter(responders)

        def post(url, *, json, **kwargs):
            self.assertEqual(url, 'https://example.invalid/v1/chat/completions')
            return next(remaining)(json)

        return self.enterContext(patch.object(translation.provider_runtime, 'post', side_effect=post))

    @staticmethod
    def reply(*rows):
        content = json.dumps({'translations': [
            {'row_id': row_id, 'translated_text': text} for row_id, text in rows
        ]}, ensure_ascii=False)
        response = Mock(status_code=200)
        response.json.return_value = {'choices': [{'message': {'content': content}}]}
        return response

    @staticmethod
    def source_rows(data):
        text = next(message['content'] for message in data['messages'] if message['role'] == 'user')
        _, heading, body = text.partition('### SOURCE TEXT:\n')
        if not heading:
            raise AssertionError('Source rows missing from model request')
        return json.JSONDecoder().raw_decode(body)[0]

    def test_invented_or_altered_markup_triggers_a_model_retry(self):
        cases = [
            ('领取 {count} 枚金币', '<b>Claim {count} coins!</b>', 'Claim {count} coins!'),
            ('<b>领取 {count} 枚金币</b>', '<b>Claim {count} coins!</i>', '<b>Claim {count} coins!</b>'),
        ]
        for source, invalid, expected in cases:
            with self.subTest(source=source):
                def draft(data):
                    [row] = self.source_rows(data)
                    self.assertEqual(row['source_text'], source)
                    return self.reply((row['row_id'], invalid))

                def repair(data):
                    [row] = self.source_rows(data)
                    self.assertEqual(row['source_text'], source)
                    self.assertEqual(row['draft_text'], invalid)
                    self.assertTrue(row['issue'])
                    return self.reply((row['row_id'], expected))

                post = self.mock_model(draft, repair)
                result = translation.translate_rows([(14, source, '')], 'direct', 'english', {})
                self.assertEqual(result, {14: expected})
                self.assertEqual(post.call_count, 2)

    def test_arabic_receives_raw_tags_and_can_reorder_indexed_arguments(self):
        source = '<b>从{0}前往S{1}服</b>'
        expected = '<b>انتقل إلى الخادم S{1} من {0}</b>'

        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], source)
            return self.reply((row['row_id'], expected))

        post = self.mock_model(draft)
        result = translation.translate_rows([(0, source, '')], 'direct', 'arabic', {})
        self.assertEqual(result, {0: expected})
        self.assertEqual(post.call_count, 1)

    def test_reflowing_line_breaks_does_not_trigger_repair(self):
        source = '规则说明:\n1.挑战进\n度将重置。\n2.领取{count}枚金币。'
        expected = 'Rules:\n1. Challenge progress resets.\n2. Claim {count} coins.'

        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], source)
            return self.reply((row['row_id'], expected))

        post = self.mock_model(draft)
        result = translation.translate_rows([(0, source, '')], 'direct', 'english', {})
        self.assertEqual(result, {0: expected})
        self.assertEqual(post.call_count, 1)

    def test_only_failed_rows_are_retranslated_using_original_draft_and_terms(self):
        source = '领取 <b>{count}</b> 枚金币'
        invalid = 'Claim coins'
        expected = ' Claim your <b>{count}</b> coins. '

        def draft(data):
            failed, good = self.source_rows(data)
            self.assertEqual(data['model'], 'test-primary')
            self.assertEqual([failed['row_id'], good['row_id']], [4, 8])
            self.assertEqual((failed['source_text'], failed['context']), (source, 'Award button'))
            self.assertIn('[rows 4] 领取 : Claim', data['messages'][1]['content'])
            self.assertIn('[rows 8] 返回 : Back', data['messages'][1]['content'])
            return self.reply((8, 'Back to lobby.'), (4, invalid))

        def repair(data):
            [row] = self.source_rows(data)
            self.assertEqual(data['model'], 'test-repair')
            self.assertEqual((row['row_id'], row['source_text'], row['context'], row['draft_text']),
                             (4, source, 'Award button', invalid))
            self.assertTrue(row['issue'])
            prompt = data['messages'][1]['content']
            self.assertIn('[rows 4] 领取 : Claim', prompt)
            self.assertNotIn('返回 : Back', prompt)
            return self.reply((4, expected))

        post = self.mock_model(draft, repair)
        with patch.object(translation, '_resources', return_value=({'领取': 'Claim', '返回': 'Back'}, {}, {})):
            result = translation.translate_rows(
                [(4, source, 'Award button'), (8, '返回大厅', 'Menu')],
                'direct', 'english', {},
            )
        self.assertEqual(result, {4: expected, 8: 'Back to lobby.'})
        self.assertEqual(post.call_count, 2)

    def test_distinct_positional_arguments_can_follow_target_grammar(self):
        source = '为 %s 赠送 %d 枚金币'
        expected = 'Send %d coins to %s'

        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], source)
            return self.reply((row['row_id'], expected))

        post = self.mock_model(draft)
        result = translation.translate_rows([(0, source, '')], 'direct', 'english', {})
        self.assertEqual(result, {0: expected})
        self.assertEqual(post.call_count, 1)

    def test_identical_positional_arguments_are_both_sent_as_literal_text(self):
        source = '从 %s 向 %s'

        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], source)
            return self.reply((row['row_id'], 'From %s to %s'))

        post = self.mock_model(draft)
        self.assertEqual(translation.translate_rows([(0, source, '')], 'direct', 'english', {}),
                         {0: 'From %s to %s'})
        self.assertEqual(post.call_count, 1)

    def test_missing_or_duplicate_model_rows_are_repaired_on_their_own(self):
        rows = [(2, '返回大厅', ''), (7, '领取奖励', '')]

        def repair(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['row_id'], 7)
            self.assertEqual(row['draft_text'], '')
            self.assertIn('缺失、重复或为空', row['issue'])
            return self.reply((7, 'Claim rewards'))

        for invalid in ((), ((7, 'Collect rewards'), (7, 'Take rewards'))):
            with self.subTest(invalid=invalid):
                post = self.mock_model(lambda data: self.reply((2, 'Back to lobby'), *invalid), repair)
                result = translation.translate_rows(rows, 'direct', 'english', {})
                self.assertEqual(result, {2: 'Back to lobby', 7: 'Claim rewards'})
                self.assertEqual(post.call_count, 2)

    def test_invented_game_control_is_repaired_even_when_source_has_no_controls(self):
        def repair(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['draft_text'], 'Claim #n reward')
            self.assertTrue(row['issue'])
            return self.reply((row['row_id'], 'Claim reward'))

        post = self.mock_model(lambda data: self.reply((0, 'Claim #n reward')), repair)
        result = translation.translate_rows([(0, '领取奖励', '')], 'direct', 'english', {})
        self.assertEqual(result, {0: 'Claim reward'})
        self.assertEqual(post.call_count, 2)

    def test_a_transient_provider_error_does_not_repeat_the_repair_request(self):
        post = self.mock_model(
            lambda data: self.reply((0, 'Claim coins')),
            lambda data: Mock(status_code=503, headers={}),
        )
        with self.assertRaises((RuntimeError, ValueError)):
            translation.translate_rows([(0, '领取 {count} 枚金币', '')], 'direct', 'english', {})
        self.assertEqual(post.call_count, 2)

    def test_an_over_budget_repair_never_reaches_the_model(self):
        post = self.mock_model(lambda data: self.reply((0, 'Claim coins ' * 600)))
        with patch.dict(os.environ, {'TRANSLATION_INPUT_TOKEN_BUDGET': '512'}):
            with self.assertRaisesRegex(ValueError, '第 1 行.*修复请求超过 Token 预算'):
                translation.translate_rows(
                    [(0, '领取 {count} 枚金币', '')], 'direct', 'english',
                    {'system_prompt': 'Translate.', 'instructions': ''},
                )
        self.assertEqual(post.call_count, 1)

    def test_unclosed_source_tag_is_translated_when_preserved(self):
        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], '<b>领取奖励')
            return self.reply((row['row_id'], '<b>Claim reward'))

        post = self.mock_model(draft)
        self.assertEqual(translation.translate_rows([(0, '<b>领取奖励', '')], 'direct', 'english', {}),
                         {0: '<b>Claim reward'})
        self.assertEqual(post.call_count, 1)

    def test_failed_repair_preserves_partial_export_and_reuses_valid_rows(self):
        source = self.root / 'input.csv'
        output = self.root / 'output.csv'
        with source.open('w', encoding='utf-8', newline='') as handle:
            csv.writer(handle).writerows([
                ['source', 'target'], ['返回大厅', ''], ['领取 {count} 枚金币', 'Existing'], ['开始游戏', ''],
            ])
        mappings = {'CSV_Sheet': {'source': 'source', 'target': 'target'}}
        settings = {'batch_size': 2, 'use_smart_budget': False}

        def resumed(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['row_id'], 1)
            self.assertEqual(row['source_text'], '领取 {count} 枚金币')
            return self.reply((row['row_id'], 'Claim {count} coins'))

        post = self.mock_model(
            lambda data: self.reply((0, 'Back to lobby'), (1, 'Claim coins')),
            lambda data: self.reply((1, 'Claim coins #n')),
            lambda data: self.reply((2, 'Start game')),
            resumed,
        )
        summary = translation.translate_file(source, output, 'direct', 'english', mappings, settings)
        self.assertEqual((summary['translated_rows'], summary['failed_rows']), (2, 1))
        self.assertEqual(post.call_count, 3)
        with output.open(encoding='utf-8-sig', newline='') as handle:
            self.assertEqual([row['target'] for row in csv.DictReader(handle)],
                             ['Back to lobby', 'Existing', 'Start game'])
        report = output.with_suffix('.errors.csv')
        with report.open(encoding='utf-8-sig', newline='') as handle:
            [issue] = list(csv.DictReader(handle))
        self.assertEqual(issue['Excel 行号'], '3')
        self.assertIn('重翻失败', issue['未翻译原因'])
        summary = translation.translate_file(source, output, 'direct', 'english', mappings, settings)
        self.assertEqual((summary['restored_rows'], summary['failed_rows']), (2, 0))
        self.assertFalse(report.exists())
        self.assertEqual(post.call_count, 4)
        with output.open(encoding='utf-8-sig', newline='') as handle:
            self.assertEqual([row['target'] for row in csv.DictReader(handle)],
                             ['Back to lobby', 'Claim {count} coins', 'Start game'])

    def test_xlsx_job_translates_unbalanced_source_tags(self):
        source = io.BytesIO()
        book = Workbook()
        book.active.title = 'ui_text'
        for sheet in (book.active, book.create_sheet('robot_name')):
            sheet.append(['source', 'target'])
            sheet.append(['领取<color=#709724>{1}</color></color>', None])
        book.active.append(['返回大厅', None])
        book.save(source)
        book.close()
        source.seek(0)

        def draft(data):
            rows = self.source_rows(data)
            return self.reply(*((row['row_id'], 'Back to lobby' if row['source_text'] == '返回大厅'
                                 else 'Reduce <color=#709724>{1}</color></color>') for row in rows))

        post = self.mock_model(draft, draft)
        app = create_app({'TESTING': True, 'SECRET_KEY': 'test', 'STORAGE_ROOT': self.root})
        browser = app.test_client()
        browser.get('/direct')
        with browser.session_transaction() as session:
            headers = {'X-CSRF-Token': session['csrf']}
        upload = browser.post('/api/uploads/preview', headers=headers, data={'file': (source, 'source.xlsx')})
        self.assertEqual(upload.status_code, 200, upload.text)
        submitted = browser.post('/api/jobs', headers=headers, json={
            'project_id': 'direct', 'language': 'english', 'upload_id': upload.json['upload_id'],
            'sheets': [{'name': name, 'source': 'source', 'target': 'target'} for name in ('ui_text', 'robot_name')],
        })
        self.assertEqual(submitted.status_code, 202, submitted.text)
        self.assertTrue(process_one(app.extensions['jobs']))
        status = browser.get(f"/api/jobs/{submitted.json['id']}").json
        self.assertEqual(status['status'], 'completed')
        self.assertEqual(status['message'], '翻译完成')
        with browser.get(status['download_url']) as response:
            self.assertEqual(response.status_code, 200)
            result = load_workbook(io.BytesIO(response.data), read_only=True)
            try:
                self.assertEqual(result['ui_text']['B3'].value, 'Back to lobby')
                self.assertEqual(result['ui_text']['B2'].value,
                                 'Reduce <color=#709724>{1}</color></color>')
                self.assertEqual(result['robot_name']['B2'].value,
                                 'Reduce <color=#709724>{1}</color></color>')
            finally:
                result.close()
        self.assertEqual(post.call_count, 1)

    def test_a_repair_with_a_changed_placeholder_blocks_api_results(self):
        source = '领取 {count} 枚金币'

        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], source)
            return self.reply((row['row_id'], 'Claim coins'))

        def repair(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], source)
            return self.reply((row['row_id'], 'Collect {coins} tokens'))

        post = self.mock_model(draft, repair)
        with TestClient(http_api.app) as api:
            result = api.post('/v1/translate', headers={'X-API-Key': 'test-api-key'}, json={
                'game_id': 'direct', 'target_language': 'english',
                'texts': [{'id': 'entry', 'source_text': source}],
            })
        self.assertEqual(result.status_code, 502)
        self.assertRegex(result.json()['detail'], r'第\s*1\s*行')
        self.assertNotIn('Collect', result.text)
        self.assertNotIn('translations', result.json())
        self.assertEqual(post.call_count, 2)

    def test_a_verified_memory_with_new_game_controls_is_translated_instead(self):
        source = '领取奖励'

        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], source)
            return self.reply((row['row_id'], 'Claim rewards'))

        post = self.mock_model(draft)
        with patch.object(translation, '_resources', return_value=({}, {source: 'Claim #n rewards'}, {})):
            result = translation.translate_rows([(0, source, '')], 'direct', 'english', {'use_exact_memory': True})
        self.assertEqual(result, {0: 'Claim rewards'})
        self.assertEqual(post.call_count, 1)

    def test_flask_and_fastapi_return_the_same_checked_text(self):
        source = {'id': 'entry', 'source_text': ' \r\n\t<i>玩家 {name}</i>\n\t '}
        expected = ' \r\n\t<i>Player {name}</i>\n\t '

        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['source_text'], source['source_text'])
            return self.reply((row['row_id'], expected))

        post = self.mock_model(draft, draft)
        blank = {'id': 'blank', 'source_text': '\t \r\n'}
        with TestClient(http_api.app) as api:
            result = api.post('/v1/translate', headers={'X-API-Key': 'test-api-key'}, json={
                'game_id': 'direct', 'target_language': 'english', 'texts': [source, blank],
            })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual([row['translated_text'] for row in result.json()['translations']], [expected])

        web = create_app({'TESTING': True, 'SECRET_KEY': 'test', 'STORAGE_ROOT': self.root})
        browser = web.test_client()
        browser.get('/direct')
        with browser.session_transaction() as session:
            headers = {'X-CSRF-Token': session['csrf']}
        submitted = browser.post('/api/jobs', headers=headers, json={
            'project_id': 'direct', 'language': 'english', 'manual_rows': [source, blank],
        })
        self.assertEqual(submitted.status_code, 202, submitted.text)
        process_one(web.extensions['jobs'])
        finished = browser.get(f"/api/jobs/{submitted.json['id']}/manual-result")
        self.assertEqual(finished.status_code, 200, finished.text)
        self.assertEqual([row['translated_text'] for row in finished.json['rows']], [expected, ''])
        self.assertEqual(post.call_count, 2)

    def test_xlsx_round_trips_game_whitespace_and_skips_whitespace_only_sources(self):
        source, output = self.root / 'input.xlsx', self.root / 'output.xlsx'
        book = Workbook()
        sheet = book.active
        sheet.append(['source', 'target'])
        sheet.append([' \r\n\t ', 'existing'])
        sheet.append([' \t领取\n ', None])
        mappings = {sheet.title: {'source': 'source', 'target': 'target'}}
        book.save(source)
        book.close()

        def draft(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['row_id'], 1)
            self.assertEqual(row['source_text'], ' \t领取\n ')
            return self.reply((1, ' \tClaim\n '))

        post = self.mock_model(draft)
        translation.translate_file(source, output, 'direct', 'english', mappings, {})
        result = load_workbook(output, read_only=True)
        try:
            self.assertEqual(result.active['B2'].value, 'existing')
            self.assertEqual(result.active['B3'].value, ' \tClaim\n ')
        finally:
            result.close()
        self.assertEqual(post.call_count, 1)
