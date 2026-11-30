"""Game-control validation before and after model requests."""
import unittest

from translation_app.services.protected_text import Protection, ProtectionError, validate_protected, visible_text


class ProtectedTextTests(unittest.TestCase):
    def test_documented_tokens_round_trip_and_keep_link_label_visible(self):
        source = ('<color=#FF0000>领取{1} {PlayerName} {{rank|integer}} ${name} %1$s %s %d XXX xxxxx</color>'
                  '#c15933c#n#r#C[image]#C[underline]open_shop::去商城*fff95d*a#n\\n\r\n')
        protection = Protection(source, row_id=7)
        self.assertEqual(len(protection.markers), 20)
        self.assertTrue(all(marker.startswith('⟦P7_') for marker in protection.markers))
        self.assertIn('去商城', protection.masked)
        for control in ('#C[underline]', 'open_shop', '*fff95d*a', 'PlayerName', '%1$s', 'XXX'):
            self.assertNotIn(control, protection.masked)
        self.assertEqual(protection.restore(protection.masked.replace('去商城', 'Go to shop')),
                         source.replace('去商城', 'Go to shop'))

    def test_named_and_indexed_arguments_can_follow_target_grammar(self):
        protection = Protection('{sender} 给 {recipient} 发了 %1$s 个礼物和 %2$s 个金币')
        sender, recipient, gift, coin = protection.markers
        translated = f'{coin} قطعة نقدية و{gift} هدية أرسلها {sender} إلى {recipient}'
        self.assertEqual(protection.restore(translated),
                         '%2$s قطعة نقدية و%1$s هدية أرسلها {sender} إلى {recipient}')

    def test_equal_positional_placeholders_have_distinct_identities(self):
        protection = Protection('%s 给 %s 发了 %d 个礼物')
        first, second, count = protection.markers
        with self.assertRaisesRegex(ProtectionError, '顺序'):
            protection.restore(f'{second} sent {first} {count} gifts')
        self.assertEqual(protection.restore(f'{first} sent {second} {count} gifts'),
                         '%s sent %s %d gifts')
        implicit = Protection('{} 与 {:03d}')
        first, second = implicit.markers
        with self.assertRaisesRegex(ProtectionError, '顺序'):
            implicit.restore(f'{second} and {first}')

    def test_printf_width_precision_and_escaped_percent_are_protected(self):
        source = '%.2f %2$04d %*s %%'
        protection = Protection(source)
        decimal, indexed, width, literal = protection.markers
        self.assertEqual(protection.restore(f'{indexed} {decimal} {width} {literal}'), '%2$04d %.2f %*s %%')
        with self.assertRaisesRegex(ProtectionError, '顺序'):
            protection.restore(f'{width} {indexed} {decimal} {literal}')

    def test_legitimate_tag_scope_can_move_as_a_unit(self):
        protection = Protection('<b>{a}</b> ثم <i>{b}</i>')
        bold, a, bold_end, italics, b, italic_end = protection.markers
        self.assertEqual(protection.restore(f'{italics}{b}{italic_end} ثم {bold}{a}{bold_end}'),
                         '<i>{b}</i> ثم <b>{a}</b>')
        with self.assertRaisesRegex(ProtectionError, '嵌套范围'):
            protection.restore(f'{bold}{b}{bold_end} then {italics}{a}{italic_end}')

    def test_nested_markup_validates_pairing_and_preserves_attributes(self):
        source = '<a title="A > B" href="shop"><b>{name}</b></a><br><sprite index=1>'
        protection = Protection(source)
        self.assertEqual(protection.restore(protection.masked), source)
        with self.assertRaisesRegex(ProtectionError, '配对'):
            validate_protected('<b><i>源文</i></b>', '<b><i>Text</b></i>')
        with self.assertRaises(ProtectionError):
            validate_protected(source, source.replace('href="shop"', 'href="other"'))
        self.assertEqual(Protection('<link="shop">去商城</link>').restore('⟦P0_0⟧Shop⟦P0_1⟧'),
                         '<link="shop">Shop</link>')

    def test_source_with_unclosed_markup_is_rejected(self):
        for source in ('<b>源文', '</b>源文', '<a href="broken>', '#C[underline]shop::去商城', '{count'):
            with self.subTest(source=source), self.assertRaises(ProtectionError):
                Protection(source)

    def test_plain_punctuation_and_regular_arabic_pass(self):
        source = '1 < 2, 50% off and #news'
        protection = Protection(source)
        self.assertEqual(protection.markers, ())
        target = '١ < ٢، خصم ٥٠٪ على الأخبار'
        self.assertEqual(protection.restore(target), target)

    def test_hash_controls_work_before_uppercase_latin_text(self):
        source = 'Line#nNext#rContinue'
        protection = Protection(source)
        self.assertEqual(len(protection.markers), 2)
        self.assertEqual(protection.restore(protection.masked), source)
        with self.assertRaisesRegex(ProtectionError, '新增'):
            Protection('Claim now').restore('Claim#nNow')

    def test_missing_duplicate_and_foreign_markers_are_rejected(self):
        protection = Protection('领奖{count}', row_id=4)
        marker, = protection.markers
        for target, issue in (
            ('Claim reward', '缺少保护标记'),
            (f'Claim {marker}{marker}', '重复'),
            ('Claim ⟦P5_0⟧', '未知'),
            (f'Claim {marker}⟦P4_9', '格式'),
        ):
            with self.subTest(target=target), self.assertRaisesRegex(ProtectionError, issue):
                protection.restore(target)

    def test_model_invented_simple_styles_are_stripped_without_rewriting_words(self):
        protection = Protection('领取{count}枚金币')
        marker, = protection.markers
        rendered = protection.restore(f'<b>Claim <i>{marker}</i></b> coins.')
        self.assertEqual(rendered, 'Claim {count} coins.')
        self.assertEqual(Protection('排行榜').restore('<b>Leaderboard</b>'), 'Leaderboard')

    def test_invented_markup_other_than_balanced_plain_styles_is_rejected(self):
        protection = Protection('排行榜')
        for target in (
            '<b style="color:red">Leaderboard</b>', '<i>Leaderboard', '<b><i>Title</b></i>',
            '<sprite index=0>Leaderboard', '<unknown>Leaderboard</unknown>', '<custom Leaderboard',
            '<!--Hidden content-->Leaderboard', '<?xml version="1.0"?>Leaderboard', '<!DOCTYPE html>Leaderboard',
            '<![CDATA[Leaderboard]]>', '<!--Unterminated Leaderboard',
            'Leaderboard {rank}', 'Leaderboard %1$s', 'Leaderboard #n', 'Leaderboard #C[image]',
            'Leaderboard #cFFAACC', 'Leaderboard\\n', 'Leaderboard\n', 'Leader\u2067board',
            'Leaderboard %1$', 'Leaderboard {}', 'Leaderboard }',
        ):
            with self.subTest(target=target), self.assertRaises(ProtectionError):
                protection.restore(target)

    def test_only_unambiguous_incorrect_closing_tag_is_corrected(self):
        protection = Protection('<color=#FF0000>{count}</color>')
        opening, count, closing = protection.markers
        self.assertEqual(protection.restore(f'{opening}Claim {count}</b>'),
                         '<color=#FF0000>Claim {count}</color>')
        with self.assertRaisesRegex(ProtectionError, '配对'):
            protection.restore(f'</b>{opening}Claim {count}')
        with self.assertRaisesRegex(ProtectionError, '新增'):
            protection.restore(f'{opening}Claim {count}{closing}</color>')

    def test_actual_literal_and_crlf_line_breaks_are_distinct_and_ordered(self):
        source = '一\\n二\r\n三\n四'
        protection = Protection(source)
        literal, windows, unix = protection.markers
        self.assertEqual(protection.restore(f'One{literal}Two{windows}Three{unix}Four'), 'One\\nTwo\r\nThree\nFour')
        with self.assertRaisesRegex(ProtectionError, '顺序'):
            protection.restore(f'One{windows}Two{literal}Three{unix}Four')
        with self.assertRaises(ProtectionError):
            validate_protected(source, 'One\nTwo\nThree\nFour')

    def test_raw_output_validation_preserves_payload_but_rejects_extra_code(self):
        cases = (
            ('{1}', '{1}{1}'),
            ('{count}', '{value}'),
            ('{count}', 'count {'),
            ('%s %d', '%d %s'),
            ('#C[underline]open_shop::去商城*fff95d*a#n', '#C[underline]close_shop::Shop*fff95d*a#n'),
            ('去商城', 'Go to shop ⟦P1_0⟧'),
        )
        for source, target in cases:
            with self.subTest(source=source, target=target), self.assertRaises(ProtectionError):
                validate_protected(source, target)
        validate_protected('{1} 给 {2}', '{2} received from {1}')
        validate_protected('{count}', '{count}')

    def test_controls_alone_do_not_count_as_translated_prose(self):
        protection = Protection('领取 {count} 枚金币')
        marker, = protection.markers
        with self.assertRaisesRegex(ProtectionError, '可见文字'):
            protection.restore(marker)
        self.assertEqual(visible_text(f'<b>Claim {marker}</b> coins#n').split(), ['Claim', 'coins'])
        self.assertEqual(visible_text('Claim ⟦P4_x⟧ coins').split(), ['Claim', 'coins'])
        self.assertIn('keep these words', visible_text('Claim ⟦P4_keep these words⟧'))
