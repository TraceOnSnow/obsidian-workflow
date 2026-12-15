"""Bounded search: every term must match, best matches first, short excerpts only."""
from pathlib import Path
import tempfile
import unittest

from markdown_library import Library
from markdown_library import LibraryError
from markdown_library.note_queries import FALLBACK_BELOW, MAX_FALLBACK_TERMS, get_notes, query_terms, search_notes


class NoteSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.library = Library.initialize(Path(self.tmp.name) / 'vault')
        self.window = self.library.create('先讲了项目。\n\n最后一题用滑动窗口，窗口右移时更新答案。', title='某次面试')
        self.titled = self.library.create('只提到一次窗口。', title='滑动窗口模板')
        self.other = self.library.create('HAVING filters groups; WHERE filters rows.', title='SQL notes')

    def titles(self, query, **options):
        return [item['title'] for item in search_notes(self.library, query, **options)['items']]

    def test_all_terms_must_match_in_any_order_and_case(self):
        self.assertEqual(self.titles('where having'), ['SQL notes'])
        self.assertEqual(self.titles('滑动窗口 项目'), ['某次面试'])
        self.assertEqual(self.titles('滑动窗口 不存在的词'), [])

    def test_title_match_ranks_above_body_only_match(self):
        self.assertEqual(self.titles('滑动窗口'), ['滑动窗口模板', '某次面试'])

    def test_snippet_is_a_short_body_excerpt_around_the_match(self):
        long_body = '铺垫。' * 200 + '关键句在这里出现。' + '收尾。' * 200
        self.library.create(long_body, title='长文')
        item = search_notes(self.library, '关键句')['items'][0]
        self.assertIn('关键句在这里出现', item['snippet'])
        self.assertLess(len(item['snippet']), 200)
        self.assertTrue(item['snippet'].startswith('…') and item['snippet'].endswith('…'))
        self.assertNotIn('markdown', item)
        self.assertNotIn('\n', item['snippet'])

    def test_empty_query_keeps_path_order_without_snippets(self):
        result = search_notes(self.library, '', limit=2)
        self.assertEqual(result['total'], 3)
        self.assertEqual([item['path'] for item in result['items']],
                         sorted(item['path'] for item in result['items']))
        self.assertNotIn('snippet', result['items'][0])
        self.assertEqual(result['next_offset'], 2)

    def test_filters_and_pagination_still_apply_to_ranked_results(self):
        self.assertEqual(self.titles('窗口', kind='post'), [])
        first = search_notes(self.library, '窗口', limit=1)
        second = search_notes(self.library, '窗口', limit=1, offset=first['next_offset'])
        self.assertEqual(first['total'], 2)
        self.assertNotEqual(first['items'][0]['id'], second['items'][0]['id'])
        self.assertIsNone(second['next_offset'])

    def test_multiple_queries_return_one_block_each(self):
        result = search_notes(self.library, queries=['滑动窗口', 'having', '不存在'])
        self.assertEqual([r['query'] for r in result['results']], ['滑动窗口', 'having', '不存在'])
        self.assertEqual([i['title'] for i in result['results'][0]['items']], ['滑动窗口模板', '某次面试'])
        self.assertEqual([i['title'] for i in result['results'][1]['items']], ['SQL notes'])
        self.assertEqual(result['results'][2]['total'], 0)
        for bad in ({'queries': []}, {'queries': ['a'] * 11}, {'query': 'x', 'queries': ['y']}):
            with self.assertRaises(LibraryError):
                search_notes(self.library, **bad)

    def test_query_terms_split_words_and_character_pairs(self):
        self.assertEqual(query_terms('用 Python 写滑动窗口'), ['python', '用', '写滑', '滑动', '动窗', '窗口'])
        self.assertEqual(query_terms('a C++ 题'), ['c++', '题'])
        self.assertEqual(query_terms('  '), [])
        long_question = ''.join(chr(0x4e00 + i * 7) for i in range(500))
        self.assertEqual(query_terms(long_question), [long_question[i:i + 2] for i in range(MAX_FALLBACK_TERMS)])

    def test_spoken_question_without_spaces_gets_marked_fallback(self):
        result = search_notes(self.library, '上次面试那道滑动窗口题怎么做的')
        self.assertEqual((result['total'], result['items']), (0, []))
        self.assertIsNone(result['next_offset'])
        fallback = result['fallback']
        self.assertEqual({item['title'] for item in fallback[:2]}, {'某次面试', '滑动窗口模板'})
        self.assertNotIn('SQL notes', [item['title'] for item in fallback])
        for item in fallback:
            self.assertEqual(item['match'], 'terms')
            self.assertEqual(set(item) - {'snippet', 'match'}, {'id', 'path', 'sha256', 'kind', 'title'})

    def test_fallback_fills_the_page_after_unchanged_exact_hits(self):
        exact = search_notes(self.library, '滑动窗口', fallback=False)
        result = search_notes(self.library, '滑动窗口', limit=5)
        self.assertEqual({k: result[k] for k in exact}, exact)
        self.assertNotIn('match', result['items'][0])
        self.assertLessEqual(len(result['items']) + len(result.get('fallback', [])), 5)
        exact_ids = {item['id'] for item in result['items']}
        self.assertFalse(exact_ids & {item['id'] for item in result.get('fallback', [])})

    def test_no_fallback_with_enough_exact_hits_later_pages_or_filters(self):
        for n in range(FALLBACK_BELOW):
            self.library.create(f'第{n}篇窗口笔记。', title=f'窗口{n}')
        self.assertNotIn('fallback', search_notes(self.library, '窗口'))
        self.assertNotIn('fallback', search_notes(self.library, '滑动窗口题', offset=1))
        self.assertNotIn('fallback', search_notes(self.library, ''))
        self.assertNotIn('fallback', search_notes(self.library, '完全无关的词语'))
        scoped = search_notes(self.library, '滑动窗口题', kind='post')
        self.assertNotIn('fallback', scoped)
        batch = search_notes(self.library, queries=['滑动窗口题', 'having'])
        self.assertEqual(batch['results'][0]['fallback'][0]['match'], 'terms')
        self.assertEqual([i['title'] for i in batch['results'][1]['items']], ['SQL notes'])

    def test_get_notes_matches_get_and_reports_missing(self):
        result = get_notes(self.library, [self.window['id'], 'absent', self.other['id'], self.window['id']])
        self.assertEqual([n['id'] for n in result['notes']], [self.window['id'], self.other['id']])
        self.assertEqual(result['notes'][0], self.library.get(self.window['id']))
        self.assertEqual(result['missing'], ['absent'])
        self.assertEqual(result['deferred'], [])
        with self.assertRaises(LibraryError):
            get_notes(self.library, ['x'] * 21)


if __name__ == '__main__':
    unittest.main()
