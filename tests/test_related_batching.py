import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from translation_app import http_api
from translation_app.services import translation


class RelatedBatchingTests(unittest.TestCase):
    def setUp(self):
        self.batches = []
        self.input_sizes = []
        self.related_ids = []
        self.enterContext(patch.dict(os.environ, {
            'LOCATOOL_AUTH_ENABLED': 'false',
            'LOCATOOL_API_KEY': 'test-api-key',
            'TRANSLATION_CONCURRENCY': '1',
            'TRANSLATION_INPUT_TOKEN_BUDGET': '6000',
            'TRANSLATION_OUTPUT_TOKEN_BUDGET': '4000',
        }))
        self.enterContext(patch.object(translation, '_call_model', side_effect=self.translate_batch))

    def translate_batch(self, rows, prompt, language, context, settings):
        self.batches.append(rows)
        data = translation._request_data(rows, prompt, language, context, settings)
        self.input_sizes.append(sum(translation._estimate_tokens(message['content']) + 8
                                    for message in data['messages']))
        _, marker, remainder = data['messages'][1]['content'].partition('Related row IDs: ')
        if marker:
            self.related_ids.extend(json.loads(remainder.splitlines()[0]))
        return [{'row_id': row_id, 'translated_text': f'译：{source}'}
                for row_id, source, _ in reversed(rows)]

    def translate(self, rows, batch_size, smart=True):
        return translation.translate_rows(rows, 'direct', 'english', {
            'batch_size': batch_size, 'use_smart_budget': smart,
        })

    def batch_ids(self):
        return [[row_id for row_id, _, _ in batch] for batch in self.batches]

    def test_distant_related_rows_travel_together_only_in_automatic_mode(self):
        rows = [(i, f'独立的文案 {i}', f'scene-{i}') for i in range(100)]
        rows[5] = (5, '更新主城将获得奖励', '')
        rows[7] = (7, '请选择你的方案', '')
        rows[37] = (37, '在你选择方案后，无法再次修改', '')
        rows[67] = (67, '更新主城将获得奖励，请尽快去更新', '')

        manual = self.translate(rows, 20, smart=False)
        self.assertEqual(self.batch_ids(), [list(range(i, i + 20)) for i in range(0, 100, 20)])
        self.assertEqual(self.related_ids, [])
        self.batches.clear()

        automatic = self.translate(rows, 20)
        calls = [set(batch) for batch in self.batch_ids()]
        self.assertEqual(len(calls), 5)
        for pair in ({7, 37}, {5, 67}):
            self.assertTrue(any(pair <= batch for batch in calls), calls)
            self.assertIn(pair, [set(group) for group in self.related_ids])
        self.assertCountEqual([row for batch in self.batches for row in batch], rows)
        self.assertEqual(list(automatic.items()), list(manual.items()))

    def test_public_api_allows_a_group_over_the_target_and_preserves_rows_and_tags(self):
        titles = [
            f'<b>VIP{i}专属礼包</b>' if i % 2 else f'VIP{i}专属礼包'
            for i in range(1, 16)
        ]
        entries = [entry for i, title in enumerate(titles)
                   for entry in ((title, '礼包商城'), (f'独立文案 {i}', f'scene-{i}'))]
        texts = [{'id': f'row-{i}', 'source_text': source, 'context': scene}
                 for i, (source, scene) in enumerate(entries)]

        with TestClient(http_api.app) as client:
            response = client.post('/v1/translate', headers={'X-API-Key': 'test-api-key'}, json={
                'game_id': 'direct', 'target_language': 'english', 'texts': texts,
                'batch_size': 10, 'use_smart_budget': True,
            })

        self.assertEqual(response.status_code, 200, response.text)
        title_ids = set(range(0, 30, 2))
        self.assertIn(title_ids, [set(batch) for batch in self.batch_ids()])
        actual = [(row['id'], row['translated_text']) for row in response.json()['translations']]
        self.assertEqual(actual, [(row['id'], f"译：{row['source_text']}") for row in texts])

    def test_same_wording_in_distinct_scenes_does_not_form_one_group(self):
        rows = [(0, '请选择你的方案', '商城支付'), (1, '请选择你的方案', '战斗编队')]
        self.translate(rows, 1)
        self.assertCountEqual(self.batch_ids(), [[0], [1]])

    def test_same_action_and_generic_object_do_not_override_specific_objects(self):
        rows = [(0, '请选择支付方案', ''), (1, '请选择阵容方案', '')]
        self.translate(rows, 1)
        self.assertCountEqual(self.batch_ids(), [[0], [1]])

    def test_a_related_family_still_obeys_the_hard_row_limit(self):
        rows = [(i, f'VIP{i + 1}专属礼包', '') for i in range(53)]
        result = self.translate(rows, 10)
        self.assertTrue(all(len(batch) <= 50 for batch in self.batches))
        self.assertEqual(list(result), list(range(53)))
        self.assertCountEqual([row for batch in self.batches for row in batch], rows)

    def test_a_related_family_splits_when_the_output_or_input_budget_requires_it(self):
        rows = [(i, f'VIP{i + 1}专属礼包', '') for i in range(15)]
        self.translate(rows, 10)
        [full_input_size] = self.input_sizes
        for limit, budget in (('TRANSLATION_OUTPUT_TOKEN_BUDGET', 512),
                              ('TRANSLATION_INPUT_TOKEN_BUDGET', full_input_size - 1)):
            with self.subTest(limit=limit), patch.dict(os.environ, {limit: str(budget)}):
                self.batches.clear()
                self.input_sizes.clear()
                result = self.translate(rows, 10)
                self.assertGreater(len(self.batches), 1)
                estimates = ([translation._output_estimate(batch) for batch in self.batches]
                             if limit == 'TRANSLATION_OUTPUT_TOKEN_BUDGET' else self.input_sizes)
                self.assertTrue(all(size <= budget for size in estimates), estimates)
                self.assertEqual(list(result), list(range(15)))
                self.assertCountEqual([row for batch in self.batches for row in batch], rows)

    def test_input_budget_splits_between_groups_before_splitting_a_family(self):
        rows = [(0, '返回大厅', '独立场景' * 50),
                *[(i, f'VIP{i}专属礼包', '') for i in range(1, 4)]]
        self.translate(rows, 10)
        [full_input_size] = self.input_sizes
        self.batches.clear()

        with patch.dict(os.environ, {'TRANSLATION_INPUT_TOKEN_BUDGET': str(full_input_size - 1)}):
            result = self.translate(rows, 10)

        self.assertEqual(self.batch_ids(), [[0], [1, 2, 3]])
        self.assertEqual(list(result), list(range(4)))
