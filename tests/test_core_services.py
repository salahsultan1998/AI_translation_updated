import csv
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from translation_app.services import projects
from translation_app.services.projects import (
    get_project, list_languages, list_projects, load_prompt_pair, validate_direction, validate_selection,
)
from translation_app.services.spreadsheets import CSV_SHEET, inspect_file, read_mapped_rows
from translation_app.services.translation import _ContextIndex, _prepare_batches, translate_file


def prompt_text(project, language):
    return '\n\n'.join(load_prompt_pair(project, language).values())


class ProjectConfigurationTests(unittest.TestCase):
    def test_project_languages_and_database_ids(self):
        self.assertEqual({p['id'] for p in list_projects()}, {'direct', 'tarbi3a_baloot', 'baloot_challenges', 'sawa', 's06'})
        self.assertEqual(get_project('tarbi3a_baloot')['database_id'], 'Tarbi3a_Baloot')
        for project, language in [('direct', 'turkish'), ('s06', 'english'), ('sawa', 'arabic'), ('sawa', 'turkish')]:
            validate_selection(project, language)
        for project, language in [('s06', 'arabic'), ('sawa', 'english'), ('tarbi3a_baloot', 'english')]:
            with self.assertRaises(ValueError):
                validate_selection(project, language)

    def test_english_source_is_limited_to_s06_german_and_french(self):
        self.assertEqual(validate_direction('s06', 'english')[2], 'chinese')
        self.assertEqual(validate_direction('s06', 'german', ' English ')[2], 'english')
        self.assertEqual(validate_direction('s06', 'french', 'english')[2], 'english')
        self.assertEqual(validate_direction('direct', 'german')[2], 'chinese')
        for project, target, source in [('s06', 'english', 'english'), ('direct', 'german', 'english'),
                                        ('s06', 'german', 'german'), ('s06', 'german', None)]:
            with self.subTest(project=project, target=target, source=source), self.assertRaises(ValueError):
                validate_direction(project, target, source)

    def test_project_specific_prompt_does_not_leak(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / 'config'
            shutil.copytree(projects.CONFIG_ROOT, config)
            (config / 'projects/s06/languages/english/instructions.md').write_text('S06_ONLY_RULE')
            with patch.object(projects, 'CONFIG_ROOT', config):
                self.assertIn('S06_ONLY_RULE', prompt_text('s06', 'english'))
                self.assertNotIn('S06_ONLY_RULE', prompt_text('direct', 'english'))
                self.assertNotIn('S06_ONLY_RULE', prompt_text('baloot_challenges', 'arabic'))

    def test_language_changes_are_private_to_the_project(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / 'config'
            shutil.copytree(projects.CONFIG_ROOT, config)
            with patch.object(projects, 'CONFIG_ROOT', config):
                original = prompt_text('tarbi3a_baloot', 'arabic')
                direct = prompt_text('direct', 'arabic')
                rules = config / 'projects/sawa/languages/arabic/instructions.md'
                rules.write_text(rules.read_text(encoding='utf-8') + '\nSAWA_ONLY_RULE', encoding='utf-8')
                metadata_path = rules.parent / 'language.json'
                metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
                metadata['name'] = '项目专属阿拉伯语'
                metadata_path.write_text(json.dumps(metadata, ensure_ascii=False), encoding='utf-8')
                self.assertIn('SAWA_ONLY_RULE', prompt_text('sawa', 'arabic'))
                self.assertEqual(original, prompt_text('tarbi3a_baloot', 'arabic'))
                self.assertEqual(direct, prompt_text('direct', 'arabic'))
                self.assertEqual(list_languages('sawa')[0]['name'], '项目专属阿拉伯语')
                self.assertNotEqual(list_languages('direct')[0]['name'], '项目专属阿拉伯语')
                from translation_app.web.pages import project_view
                self.assertEqual(project_view(get_project('sawa'))['languages'][0]['name'], '项目专属阿拉伯语')

    def test_add_language_to_one_project_without_global_registration(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / 'config'
            shutil.copytree(projects.CONFIG_ROOT, config)
            project_dir = config / 'projects/s06'
            language_id = 'test-language'
            language_dir = project_dir / 'languages' / language_id
            language_dir.mkdir()
            (language_dir / 'language.json').write_text(json.dumps({
                'id': language_id, 'name': '测试语言', 'database_name': 'Test Language',
                'system_prompt': 'system.md', 'instructions': 'instructions.md'
            }, ensure_ascii=False), encoding='utf-8')
            (language_dir / 'system.md').write_text('Translate into Test Language', encoding='utf-8')
            (language_dir / 'instructions.md').write_text('S06 测试语言规则', encoding='utf-8')
            config_path = project_dir / 'project.json'
            project = json.loads(config_path.read_text(encoding='utf-8'))
            project['languages'].append(language_id)
            config_path.write_text(json.dumps(project), encoding='utf-8')
            with patch.object(projects, 'CONFIG_ROOT', config):
                self.assertIn('S06 测试语言规则', prompt_text('s06', language_id))
                self.assertEqual(validate_selection('s06', language_id)[1]['database_name'], 'Test Language')
                with self.assertRaises(ValueError):
                    validate_selection('direct', language_id)
                with self.assertRaises(ValueError):
                    validate_selection('sawa', language_id)

    def test_language_instruction_paths_cannot_escape_the_language_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / 'config'
            shutil.copytree(projects.CONFIG_ROOT, config)
            path = config / 'projects/sawa/languages/arabic/language.json'
            metadata = json.loads(path.read_text(encoding='utf-8'))
            metadata['instructions'] = '../turkish/instructions.md'
            path.write_text(json.dumps(metadata), encoding='utf-8')
            with patch.object(projects, 'CONFIG_ROOT', config), self.assertRaises(ValueError):
                validate_selection('sawa', 'arabic')


class SpreadsheetTranslationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_context_deduplication_and_batch_limit(self):
        rows = [(0, 'Open', 'verb'), (1, 'Open', 'adjective'), (2, 'Open', 'verb')]
        batches, aliases = _prepare_batches(rows, 1, False)
        self.assertEqual([len(batch) for batch in batches], [1, 1])
        self.assertEqual(aliases, {2: 0})

    def test_csv_export_preserves_untranslated_existing_targets(self):
        source, output = self.folder/'source.csv', self.folder/'output.csv'
        with source.open('w', newline='', encoding='utf-8') as stream:
            csv.writer(stream).writerows([['source','context','target'], ['你好','','old'], ['', '', 'keep']])
        mapping = {CSV_SHEET: {'source': 'source', 'context': 'context', 'target': 'target'}}
        self.assertEqual(inspect_file(source)['sheets'][0]['name'], CSV_SHEET)
        result = translate_file(source, output, 'direct', 'english', mapping, {}, provider=lambda rows, *args: [
            {'row_id': row[0], 'translated_text': 'Hello'} for row in rows])
        with output.open(encoding='utf-8-sig', newline='') as stream:
            records = list(csv.reader(stream))
        self.assertEqual(records[1][2], 'Hello')
        self.assertEqual(records[2][2], 'keep')
        self.assertEqual(result['rows'], 1)

    def test_preview_keeps_blank_header_cells_aligned(self):
        path = self.folder / 'blank-header.csv'
        path.write_text('source,,target\nhello,ignored,world\n', encoding='utf-8')
        sheet = inspect_file(path)['sheets'][0]
        self.assertEqual(sheet['columns'], ['source', 'target'])
        self.assertEqual(sheet['preview'], [['hello', 'world']])

    def test_csv_row_and_column_limits_are_enforced_on_preview_and_read(self):
        path = self.folder / 'bounded.csv'
        path.write_text('source,target\na,1\nb,2\nc,3\n', encoding='utf-8')
        mapping = {CSV_SHEET: {'source': 'source', 'target': 'target'}}
        with patch('translation_app.services.spreadsheets.MAX_ROWS', 2):
            with self.assertRaisesRegex(ValueError, '不可超过 2 行'):
                inspect_file(path)
            with self.assertRaisesRegex(ValueError, '不可超过 2 行'):
                read_mapped_rows(path, mapping)
        path.write_text('source,target,extra\na,1,x\n', encoding='utf-8')
        with patch('translation_app.services.spreadsheets.MAX_COLUMNS', 2):
            with self.assertRaisesRegex(ValueError, '不可超过 2 列'):
                inspect_file(path)
            with self.assertRaisesRegex(ValueError, '不可超过 2 列'):
                read_mapped_rows(path, mapping)

    def test_xlsx_limits_apply_across_sheets(self):
        path = self.folder / 'bounded.xlsx'
        book = Workbook()
        book.active.title = 'First'; book.active.append(['source']); book.active.append(['one'])
        sheet = book.create_sheet('Second'); sheet.append(['source']); sheet.append(['two'])
        book.save(path); book.close()
        mapping = {name: {'source': 'source', 'target': 'target'} for name in ('First', 'Second')}
        with patch('translation_app.services.spreadsheets.MAX_ROWS', 1):
            with self.assertRaisesRegex(ValueError, '不可超过 1 行'):
                inspect_file(path)
            with self.assertRaisesRegex(ValueError, '不可超过 1 行'):
                read_mapped_rows(path, mapping)

    def test_xlsx_multi_sheet_mapping_and_unselected_sheet_preserved(self):
        source, output = self.folder/'source.xlsx', self.folder/'output.xlsx'
        book = Workbook(); first = book.active; first.title = 'First'
        first.append(['source', 'target']); first.append(['你好', 'old']); first.append(['', 'keep'])
        second = book.create_sheet('Second'); second.append(['text', 'out']); second.append(['世界', 'old2'])
        other = book.create_sheet('Other'); other.append(['keep']); other.append(['unchanged'])
        book.save(source); book.close()
        mapping = {'First': {'source':'source', 'target':'target'}, 'Second': {'source':'text','target':'out'}}
        translate_file(source, output, 'direct', 'english', mapping, {}, provider=lambda rows, *args: [
            {'row_id':row[0], 'translated_text':'translated'} for row in rows])
        book = load_workbook(output)
        self.assertEqual(book['First']['B2'].value, 'translated')
        self.assertEqual(book['First']['B3'].value, 'keep')
        self.assertEqual(book['Second']['B2'].value, 'translated')
        self.assertEqual(book['Other']['A2'].value, 'unchanged')
        book.close()

    def test_missing_columns_are_rejected_and_missing_model_rows_keep_old_values(self):
        source, output = self.folder/'source.csv', self.folder/'output.csv'
        source.write_text('source,target\nHello {0},old\nWorld,old2\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            read_mapped_rows(source, {CSV_SHEET: {'source':'wrong','target':'target'}})
        result = translate_file(source, output, 'direct', 'english', {CSV_SHEET:{'source':'source','target':'target'}}, {},
                                provider=lambda rows, *args: [
                                    {'row_id': row_id, 'translated_text': 'Hi {0}'} for row_id, _, _ in rows if row_id == 0
                                ])
        self.assertEqual((result['translated_rows'], result['failed_rows']), (1, 1))
        with output.open(encoding='utf-8-sig', newline='') as stream:
            self.assertEqual([row['target'] for row in csv.DictReader(stream)], ['Hi {0}', 'old2'])

    def test_project_context_and_project_language_isolation(self):
        source, output = self.folder/'source.csv', self.folder/'output.csv'
        source.write_text('source\n英雄 {0}\n', encoding='utf-8')
        received = []
        def resources(project, language, settings):
            self.assertEqual(project['database_id'], 'S06')
            self.assertEqual(language['database_name'], 'English')
            return {'英雄': {'target': 'Hero', 'note': '专用名词'}}, {}, 'Game tone'
        def provider(rows, system, language, context, settings):
            received.append((system, context, settings['instructions']))
            return [{'row_id':rows[0][0], 'translated_text':'Hero {0}'}]
        translate_file(source, output, 's06', 'english', {CSV_SHEET:{'source':'source','target':'target'}}, {'instructions': 'S06 English instructions'},
                       provider=provider, resource_loader=resources)
        self.assertNotIn('GAME TONE', received[0][1])
        self.assertNotIn('Game tone', received[0][1])
        self.assertIn('英雄 : Hero', received[0][1])
        self.assertEqual('S06 English instructions', received[0][2])

    def test_english_jobs_use_selected_glossary_direction_and_original_row_text(self):
        source, output = self.folder/'source.csv', self.folder/'output.csv'
        source.write_text('source\n"Join the GUILD  WAR, {0}."\n', encoding='utf-8')
        received = []

        def resources(project, language, settings):
            self.assertEqual(settings['source_language'], 'english')
            return {'Guild War': {'target': 'Gildenkrieg'}}, {}, ''

        def provider(rows, system, language, context, settings):
            received.append((rows[0][1], context))
            return [{'row_id': rows[0][0], 'translated_text': 'Tritt dem Gildenkrieg bei, {0}.'}]

        translate_file(source, output, 's06', 'german', {CSV_SHEET: {'source': 'source', 'target': 'target'}},
                       {'source_language': 'english'}, provider=provider, resource_loader=resources)
        self.assertEqual(received[0][0], 'Join the GUILD  WAR, {0}.')
        self.assertIn('Guild War : Gildenkrieg', received[0][1])

    def test_progress_is_visible_before_loading_project_context(self):
        source, output = self.folder/'source.csv', self.folder/'output.csv'
        source.write_text('source\n你好\n', encoding='utf-8')
        events = []
        def resources(*args):
            events.append('resources')
            return {}, {}, ''
        def progress(done, total):
            events.append((done, total))
        translate_file(source, output, 's06', 'english', {CSV_SHEET: {'source': 'source', 'target': 'target'}}, {},
                       progress, provider=lambda rows, *_: [{'row_id': rows[0][0], 'translated_text': 'Hello'}],
                       resource_loader=resources)
        self.assertEqual(events[:2], [(0, 1), 'resources'])


class EnglishGlossaryTests(unittest.TestCase):
    def test_matches_whole_words_and_phrases_with_or_without_automaton(self):
        index = _ContextIndex({'War': 'Krieg', 'Guild War': 'Gildenkrieg', "King's Guard": 'Königsgarde',
                               'first-class': 'erstklassig'}, {}, 'english')
        for use_fallback in (False, True):
            if use_fallback:
                index.automaton = None
            with self.subTest(use_fallback=use_fallback):
                text = "The GUILD\u00a0  WAR’s first‑class King’s Guard."
                self.assertEqual(
                    {term for term, _ in index._term_matches(text, '')},
                    {'War', 'Guild War', "King's Guard", 'first-class'})
                self.assertEqual(list(index._term_matches('Warfare, warlord, pre-war, {War}, <b title="War">.</b>', '')), [])
                self.assertNotIn('Guild War', {term for term, _ in index._term_matches('Guild\nWar', '')})

    def test_context_selects_the_original_term_among_casefolded_variants(self):
        index = _ContextIndex({'Hero': {'target': 'Held'}, 'HERO': {'target': 'Champion', 'string_key': 'mode'}},
                              {}, 'english')
        self.assertEqual(index.references('hero', 'mode')[0], {'HERO : Champion'})
        self.assertEqual(index.references('hero')[0], {'Hero : Held'})

    def test_explicit_source_case_preserves_the_original_target_note(self):
        index = _ContextIndex({'US': {'target': 'USA', 'note': '[case-sensitive] 专用名词'}}, {}, 'english')
        self.assertEqual(index.references('Contact US.')[0], {'US : USA (Rule: 专用名词)'})
        self.assertEqual(index.references('Contact us.')[0], set())

    def test_exact_case_reserves_only_its_eligible_occurrences(self):
        index = _ContextIndex({'US': {'target': 'USA', 'note': '[case-sensitive]', 'scene': 'country'},
                               'us': 'uns'}, {}, 'english')
        self.assertEqual(index.references('Contact US.', 'country')[0], {'US : USA'})
        self.assertEqual(index.references('Contact US.', 'dialogue')[0], {'us : uns'})
        self.assertEqual(index.references('The US called us.', 'country')[0], {'US : USA', 'us : uns'})

    def test_protected_controls_separate_words_and_inline_tags_keep_visible_phrases(self):
        index = _ContextIndex({'password': 'Passwort', 'Battle Pass': 'Kampfpass', 'Pass': 'Pass'}, {}, 'english')
        for source in ('pass{1}word', 'pass\\nword', 'pass\nword', 'pass<br/>word'):
            with self.subTest(source=source):
                self.assertNotIn('password : Passwort', index.references(source)[0])
        self.assertEqual(index.references('Battle <b>Pass</b>{1}')[0], {'Battle Pass : Kampfpass', 'Pass : Pass'})

    def test_chinese_source_still_uses_contiguous_literal_matching(self):
        index = _ContextIndex({'英雄': 'Hero', 'War': 'Krieg'}, {})
        self.assertEqual(index.references('召唤英雄 Warship')[0], {'英雄 : Hero', 'War : Krieg'})
        self.assertEqual(index.references('召唤英 雄 war')[0], set())


if __name__ == '__main__':
    unittest.main()
