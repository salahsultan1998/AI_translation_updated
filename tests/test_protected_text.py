"""Game-control validation before and after model requests."""
import unittest

from translation_app.services.protected_text import ProtectionError, validate_protected, visible_text


class ProtectedTextTests(unittest.TestCase):
    def test_documented_tokens_and_translated_link_label(self):
        source = ('<color=#FF0000>领取{1} {PlayerName} {{rank|integer}} ${name} %1$s %s %d XXX xxxxx</color>'
                  '#c15933c#n#r#C[image]#C[underline]open_shop::去商城*fff95d*a#n\\n\r\n')
        target = source.replace('领取', 'Claim').replace('去商城', 'Go to shop')
        validate_protected(source, target)
        self.assertEqual(visible_text(target).split(), ['Claim', 'Go', 'to', 'shop'])

    def test_named_and_indexed_arguments_can_follow_target_grammar(self):
        validate_protected('{sender} 给 {recipient} 发了 %1$s 个礼物和 %2$s 个金币',
                           '%2$s قطعة نقدية و%1$s هدية أرسلها {sender} إلى {recipient}')
        validate_protected('段位-S{1}赛季', 'الرتبة – الموسم S{1}')

    def test_distinguishable_positional_placeholders_can_move(self):
        source = '%s 给 %s 发了 %d 个礼物'
        validate_protected(source, '%s sent %s %d gifts')
        validate_protected(source, '%d gifts from %s to %s')
        validate_protected('{} 与 {:03d}', '{:03d} and {}')

    def test_printf_width_precision_and_escaped_percent_are_protected(self):
        source = '%.2f %2$04d %*s %%'
        validate_protected(source, '%2$04d %.2f %*s %%')
        validate_protected(source, '%*s %2$04d %.2f %%')

    def test_tag_counts_are_checked_without_enforcing_scope(self):
        source = '<b>{a}</b> ثم <i>{b}</i>'
        validate_protected(source, '<i>{b}</i> then <b>{a}</b>')
        validate_protected(source, '<b>{b}</b> then <i>{a}</i>')

    def test_nested_markup_preserves_exact_tags_and_attributes(self):
        source = '<a title="A > B" href="shop"><b>{name}</b></a><br><sprite index=1>'
        validate_protected(source, source)
        validate_protected('<b><i>源文</i></b>', '<b><i>Text</b></i>')
        with self.assertRaises(ProtectionError):
            validate_protected(source, source.replace('href="shop"', 'href="other"'))
        validate_protected('<link="shop">去商城</link>', '<link="shop">Shop</link>')

    def test_source_with_unclosed_markup_is_accepted_if_preserved(self):
        for source in ('<b>源文', '</b>源文', '<a href="broken>', '#C[underline]shop::去商城', '{count'):
            with self.subTest(source=source):
                validate_protected(source, source)
        with self.assertRaises(ProtectionError):
            validate_protected('<a href="broken>领取', '<a href="other>Claim')

    def test_translated_double_angle_labels_are_not_new_tags(self):
        source = ('请确保您仔细阅读我们的<link=gameHelp:Agreement><color=#da7c51><u><<服务条款>></u>'
                  '</color></link>和<link=gameHelp:Privacy_Policy><color=#da7c51>'
                  '<u><<隐私协议>></u></color></link>,并按"同意"以便继续游戏.')
        target = ('Please carefully read our <link=gameHelp:Agreement><color=#da7c51><u><<Terms of Service>>'
                  '</u></color></link> and <link=gameHelp:Privacy_Policy><color=#da7c51>'
                  '<u><<Privacy Policy>></u></color></link>, then select "Agree" to continue playing.')
        validate_protected(source, target)
        with self.assertRaisesRegex(ProtectionError, '缺少'):
            validate_protected(source, target.replace('</link>', '', 1))

    def test_unmatched_source_closing_tag_must_still_be_preserved(self):
        source = '使前排受到伤害降低<color=#709724>{1}</color>，持续6秒</color>'
        target = 'Reduces damage taken by the front row by <color=#709724>{1}</color> for 6 seconds.</color>'
        validate_protected(source, target)
        with self.assertRaisesRegex(ProtectionError, '缺少'):
            validate_protected(source, target.removesuffix('</color>'))

    def test_plain_punctuation_and_regular_arabic_pass(self):
        source = '1 < 2, 50% off and #news'
        target = '١ < ٢، خصم ٥٠٪ على الأخبار'
        validate_protected(source, target)

    def test_hash_controls_work_before_uppercase_latin_text(self):
        source = 'Line#nNext#rContinue'
        validate_protected(source, 'First#nSecond#rThird')
        with self.assertRaisesRegex(ProtectionError, '新增'):
            validate_protected('Claim now', 'Claim#nNow')

    def test_missing_duplicate_and_foreign_placeholders_are_rejected(self):
        source = '领奖{count}'
        for target, issue in (
            ('Claim reward', '缺少'),
            ('Claim {count}{count}', '重复'),
            ('Claim {unknown}', '新增'),
        ):
            with self.subTest(target=target), self.assertRaisesRegex(ProtectionError, issue):
                validate_protected(source, target)

    def test_legacy_markers_in_source_are_preserved_but_new_ones_are_rejected(self):
        for marker in ('⟦P4_0⟧', '⟦P4_9'):
            with self.subTest(marker=marker):
                validate_protected(f'领奖{marker}', f'Claim {marker}')
                with self.assertRaisesRegex(ProtectionError, '保护标记'):
                    validate_protected('领奖{count}', f'Claim {marker}')

    def test_all_invented_markup_including_balanced_plain_styles_is_rejected(self):
        source = '排行榜'
        for target in (
            '<b>Leaderboard</b>', '<b style="color:red">Leaderboard</b>',
            '<i>Leaderboard', '<b><i>Title</b></i>',
            '<sprite index=0>Leaderboard', '<unknown>Leaderboard</unknown>', '<custom Leaderboard',
            '<!--Hidden content-->Leaderboard', '<?xml version="1.0"?>Leaderboard', '<!DOCTYPE html>Leaderboard',
            '<![CDATA[Leaderboard]]>', '<!--Unterminated Leaderboard',
            'Leaderboard {rank}', 'Leaderboard %1$s', 'Leaderboard #n', 'Leaderboard #C[image]',
            'Leaderboard #cFFAACC', 'Leaderboard\\n', 'Leader\u2067board',
            'Leaderboard %1$', 'Leaderboard {}', 'Leaderboard }',
        ):
            with self.subTest(target=target), self.assertRaises(ProtectionError):
                validate_protected(source, target)

    def test_incorrect_and_extra_closing_tags_are_rejected(self):
        source = '<color=#FF0000>{count}</color>'
        with self.assertRaisesRegex(ProtectionError, '新增'):
            validate_protected(source, '<color=#FF0000>Claim {count}</b>')
        with self.assertRaisesRegex(ProtectionError, '新增'):
            validate_protected(source, '<color=#FF0000>Claim {count}</color></color>')

    def test_actual_line_breaks_may_be_reflowed(self):
        validate_protected('一\r\n二\n三\r四', 'One two three four')
        validate_protected('一 二 三 四', 'One\nTwo\r\nThree\rFour')

    def test_literal_line_break_controls_are_still_required(self):
        source = '一\\n二\r\n三\n四'
        validate_protected(source, 'One\\nTwo three four')
        with self.assertRaisesRegex(ProtectionError, '缺少'):
            validate_protected(source, 'One\nTwo\nThree\nFour')

    def test_raw_output_validation_preserves_payload_but_rejects_extra_code(self):
        cases = (
            ('{1}', '{1}{1}'),
            ('{count}', '{value}'),
            ('{count}', 'count {'),
            ('#C[underline]open_shop::去商城*fff95d*a#n', '#C[underline]close_shop::Shop*fff95d*a#n'),
            ('去商城', 'Go to shop ⟦P1_0⟧'),
        )
        for source, target in cases:
            with self.subTest(source=source, target=target), self.assertRaises(ProtectionError):
                validate_protected(source, target)
        validate_protected('{1} 给 {2}', '{2} received from {1}')
        validate_protected('{count}', '{count}')

    def test_control_comparison_does_not_judge_translated_prose(self):
        validate_protected('领取 {count} 枚金币', '{count}')
        self.assertEqual(visible_text('<b>Claim {count}</b> coins#n').split(), ['Claim', 'coins'])
        self.assertEqual(visible_text('Claim ⟦P4_x⟧ coins').split(), ['Claim', 'coins'])
        self.assertIn('keep these words', visible_text('Claim ⟦P4_keep these words⟧'))
