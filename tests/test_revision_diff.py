"""Sentence-level comparison of two revisions, for learning from the owner's edits."""
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest

from markdown_library import Library
from markdown_library.cli import main
from markdown_library.core import LibraryError
from markdown_library.revision_diff import compare, revision_diff, sentences


class RevisionDiffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault = Path(self.tmp.name) / 'vault'
        self.library = Library.initialize(self.vault)

    def test_sentences_keep_endings_headings_and_list_items(self):
        text = '---\nid: x\n---\n# 标题\n\n抱着它到处乱跑~然后回家。真的吗？？是的。。。\n- 列表项。不拆开。\n\n“引号里。”后面'
        self.assertEqual(sentences(text), ['# 标题', '抱着它到处乱跑~', '然后回家。', '真的吗？？', '是的。。。',
                                           '- 列表项。不拆开。', '“引号里。”', '后面'])
        self.assertEqual(sentences('She left. He came. 等 3~5 天。他说：“她说『走。』”然后出门。'),
                         ['She left.', 'He came.', '等 3~5 天。', '他说：“她说『走。』”', '然后出门。'])

    def test_compare_separates_punctuation_from_wording(self):
        before = '店不大，菜做得挺好。吃完就回家啦~\n\n第一次玩。旧的一句。'
        after = '店不错，菜做得挺好。吃完就回家啦。\n\n第一次玩。新加的一句。'
        result = compare(before, after)
        self.assertEqual(result['counts'], {'unchanged': 1, 'replaced': 3, 'deleted': 0, 'inserted': 0,
                                            'punctuation_only': 1})
        wording, tilde, last = result['changes']
        self.assertEqual((wording['before'], wording['after'], wording['punctuation_only']),
                         (['店不大，菜做得挺好。'], ['店不错，菜做得挺好。'], False))
        self.assertEqual((tilde['before'], tilde['after'], tilde['punctuation_only']),
                         (['吃完就回家啦~'], ['吃完就回家啦。'], True))
        self.assertEqual((last['before'], last['after']), (['旧的一句。'], ['新加的一句。']))
        uneven = compare('一句。两句。', '合成一句话。')
        self.assertEqual([(c['kind'], len(c['before']), len(c['after'])) for c in uneven['changes']],
                         [('replaced', 2, 1)])
        punctuation = compare('就回家啦~', '就回家啦。')
        self.assertTrue(punctuation['changes'][0]['punctuation_only'])
        self.assertEqual(compare('一样。', '一样。')['changes'], [])
        self.assertLess(compare('甲乙丙。', '完全不同的一段话。')['similarity'], 0.5)
        for before, after in (('温度是-5度。', '温度是5度。'), ('x < y', 'x > y')):
            self.assertFalse(compare(before, after)['changes'][0]['punctuation_only'])

    def test_inserted_and_deleted_groups_and_limit(self):
        result = compare('一。二。三。', '一。三。四。五。', limit=1)
        self.assertEqual(result['counts']['deleted'] + result['counts']['inserted'], 2)
        self.assertEqual((len(result['changes']), result['truncated']), (1, True))

    def test_revisions_are_read_from_history_by_prefix_and_current(self):
        note = self.library.create('助手写的开头：这是一篇游记。', title='稿')
        first = note['sha256']
        edited = note['markdown'].replace('助手写的开头：这是一篇游记。', '那天其实是被朋友拖去的。')
        second = self.library.replace(note['id'], edited, expected_hash=first)['sha256']
        result = revision_diff(self.library, note['id'], from_revision=first[:10])
        self.assertEqual((result['from'], result['to']), (first, second))
        self.assertEqual(result['changes'][0]['after'], ['那天其实是被朋友拖去的。'])
        self.assertEqual(self.library.get(note['id'])['sha256'], second)
        for bad in ('xyz', 'abc', '0' * 64):
            with self.assertRaises(LibraryError):
                revision_diff(self.library, note['id'], from_revision=bad)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(['--vault', str(self.vault), 'revision-diff', note['id'], '--from', first,
                                   '--to', 'current']), 0)
        self.assertEqual(json.loads(out.getvalue())['counts']['replaced'], 1)


if __name__ == '__main__':
    unittest.main()
