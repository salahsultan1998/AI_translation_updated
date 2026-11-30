import csv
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

    def test_unrequested_markup_is_removed_without_rewording_or_another_call(self):
        def draft(data):
            [row] = self.source_rows(data)
            marker = row['source_text'].removeprefix('领取 ').removesuffix(' 枚金币')
            self.assertNotEqual(marker, '{count}')
            return self.reply((row['row_id'], f'<b>Claim {marker} coins now!</b>'))

        post = self.mock_model(draft)
        result = translation.translate_rows([(14, '领取 {count} 枚金币', '')], 'direct', 'english', {})
        self.assertEqual(result, {14: 'Claim {count} coins now!'})
        self.assertEqual(post.call_count, 1)

    def test_arabic_can_reorder_indexed_arguments_without_repair(self):
        def draft(data):
            [row] = self.source_rows(data)
            sender, recipient = row['source_text'].removeprefix('赠送: ').split(' 给 ')
            self.assertNotEqual((sender, recipient), ('{0}', '{1}'))
            self.assertNotEqual(sender, recipient)
            return self.reply((row['row_id'], f'إلى {recipient} من {sender}'))

        post = self.mock_model(draft)
        result = translation.translate_rows([(0, '赠送: {0} 给 {1}', '')], 'direct', 'arabic', {})
        self.assertEqual(result, {0: 'إلى {1} من {0}'})
        self.assertEqual(post.call_count, 1)

    def test_only_failed_rows_are_repaired_using_original_draft_and_terms(self):
        marker = None

        def draft(data):
            nonlocal marker
            failed, good = self.source_rows(data)
            self.assertEqual(data['model'], 'test-primary')
            self.assertEqual([failed['row_id'], good['row_id']], [4, 8])
            marker = failed['source_text'].removeprefix('领取 ').removesuffix(' 枚金币')
            self.assertNotEqual(marker, '{count}')
            self.assertIn('领取 : Claim', data['messages'][1]['content'])
            return self.reply((8, 'Back to lobby.'), (4, 'Claim coins'))

        def repair(data):
            [row] = self.source_rows(data)
            self.assertEqual(data['model'], 'test-repair')
            self.assertEqual((row['row_id'], row['context'], row['draft_text']), (4, 'Award button', 'Claim coins'))
            self.assertTrue(row['issue'])
            prompt = data['messages'][1]['content']
            self.assertIn('[rows 4] 领取 : Claim', prompt)
            self.assertNotIn('返回 : Back', prompt)
            return self.reply((4, f'Claim {marker} coins'))

        post = self.mock_model(draft, repair)
        with patch.object(translation, '_resources', return_value=({'领取': 'Claim', '返回': 'Back'}, {}, {})):
            result = translation.translate_rows(
                [(4, '领取 {count} 枚金币', 'Award button'), (8, '返回大厅', 'Menu')],
                'direct', 'english', {},
            )
        self.assertEqual(result, {4: 'Claim {count} coins', 8: 'Back to lobby.'})
        self.assertEqual(post.call_count, 2)

    def test_two_identical_positional_arguments_cannot_silently_swap(self):
        markers = []

        def draft(data):
            [row] = self.source_rows(data)
            markers.extend(row['source_text'].removeprefix('从 ').split(' 向 '))
            self.assertEqual(len(markers), 2)
            self.assertNotEqual(markers[0], markers[1])
            return self.reply((row['row_id'], f'From {markers[1]} to {markers[0]}'))

        def repair(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['draft_text'], f'From {markers[1]} to {markers[0]}')
            self.assertTrue(row['issue'])
            return self.reply((row['row_id'], f'From {markers[0]} to {markers[1]}'))

        post = self.mock_model(draft, repair)
        result = translation.translate_rows([(0, '从 %s 向 %s', '')], 'direct', 'english', {})
        self.assertEqual(result, {0: 'From %s to %s'})
        self.assertEqual(post.call_count, 2)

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

    def test_malformed_game_syntax_in_source_is_rejected_before_translation(self):
        post = self.mock_model()
        with self.assertRaisesRegex(ValueError, '第 1 行原文校验失败'):
            translation.translate_rows([(0, '<b>领取奖励', '')], 'direct', 'english', {})
        post.assert_not_called()

    def test_a_failed_repair_blocks_export_and_saves_the_valid_row_for_retry(self):
        source = self.root / 'input.csv'
        output = self.root / 'output.csv'
        with source.open('w', encoding='utf-8', newline='') as handle:
            csv.writer(handle).writerows([
                ['source', 'target'], ['返回大厅', ''], ['领取 {count} 枚金币', ''],
            ])
        mappings = {'CSV_Sheet': {'source': 'source', 'target': 'target'}}

        def resumed(data):
            [row] = self.source_rows(data)
            self.assertEqual(row['row_id'], 1)
            marker = row['source_text'].removeprefix('领取 ').removesuffix(' 枚金币')
            return self.reply((row['row_id'], f'Claim {marker} coins'))

        post = self.mock_model(
            lambda data: self.reply((0, 'Back to lobby'), (1, 'Claim coins')),
            lambda data: self.reply((1, 'Claim coins #n')),
            resumed,
        )
        with self.assertRaises(ValueError):
            translation.translate_file(source, output, 'direct', 'english', mappings, {})
        self.assertFalse(output.exists())
        self.assertEqual(post.call_count, 2)
        summary = translation.translate_file(source, output, 'direct', 'english', mappings, {})
        self.assertEqual(summary['restored_rows'], 1)
        self.assertEqual(post.call_count, 3)
        with output.open(encoding='utf-8-sig', newline='') as handle:
            self.assertEqual([row['target'] for row in csv.DictReader(handle)],
                             ['Back to lobby', 'Claim {count} coins'])

    def test_a_repair_cannot_rewrite_the_draft_or_return_it_to_the_api(self):
        marker = None

        def draft(data):
            nonlocal marker
            [row] = self.source_rows(data)
            marker = row['source_text'].removeprefix('领取 ').removesuffix(' 枚金币')
            return self.reply((row['row_id'], 'Claim coins'))

        def repair(data):
            [row] = self.source_rows(data)
            return self.reply((row['row_id'], f'Collect {marker} tokens'))

        post = self.mock_model(draft, repair)
        with TestClient(http_api.app) as api:
            result = api.post('/v1/translate', headers={'X-API-Key': 'test-api-key'}, json={
                'game_id': 'direct', 'target_language': 'english',
                'texts': [{'id': 'entry', 'source_text': '领取 {count} 枚金币'}],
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
        expected = '\r\n\tPlayer {name}\n\t'

        def draft(data):
            [row] = self.source_rows(data)
            before, after = row['source_text'].split('玩家 ')
            self.assertRegex(before, r'^(?:⟦P0_[0-9]+⟧){2}$')
            self.assertRegex(after, r'^(?:⟦P0_[0-9]+⟧){3}$')
            return self.reply((row['row_id'], f'<i>{before}Player {after}</i>'))

        post = self.mock_model(draft, draft)
        source = {'id': 'entry', 'source_text': ' \r\n\t玩家 {name}\n\t '}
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
            before, after = row['source_text'].split('领取')
            self.assertRegex(before, r'^⟦P1_[0-9]+⟧$')
            self.assertRegex(after, r'^⟦P1_[0-9]+⟧$')
            return self.reply((1, f'{before}Claim{after}'))

        post = self.mock_model(draft)
        translation.translate_file(source, output, 'direct', 'english', mappings, {})
        result = load_workbook(output, read_only=True)
        try:
            self.assertEqual(result.active['B2'].value, 'existing')
            self.assertEqual(result.active['B3'].value, '\tClaim\n')
        finally:
            result.close()
        self.assertEqual(post.call_count, 1)
