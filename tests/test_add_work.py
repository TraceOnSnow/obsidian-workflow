from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from markdown_library import Library, LibraryError
from markdown_library.add_work import REQUEST_SCHEMA, add_works, idempotency_key
from markdown_library.catalog_sync import daily_origin
from markdown_library.cli import main
from markdown_library.transport import _Store, sync_once
from markdown_library.work_catalog import DEFAULT_PATH, build_catalog, catalog_entry, review_markdown, row_from_note
from markdown_library.work_profile import profile
from test_transport import FakePayload


def candidate(provider, external_id, title, **facts):
    return {'provider': provider, 'type': facts.pop('type', 'book'), 'externalId': external_id, 'title': title,
            'aliases': facts.pop('aliases', []), 'creators': facts.pop('creators', []), 'platforms': [],
            'source': {'provider': provider, 'externalId': external_id,
                       'url': f'https://{provider}.example/{external_id}'}, **facts}


class FakeSite(FakePayload):
    """Isolated Payload double with the website's read-only metadata endpoints."""

    def __init__(self):
        super().__init__()
        self.catalog = []
        self.lookups = []

    def metadata_search(self, work_type, query):
        self.lookups.append(('search', work_type, query))
        return {'candidates': [c for c in deepcopy(self.catalog) if c['type'] == work_type],
                'providers': [{'provider': 'weread', 'state': 'ok'}]}

    def metadata_details(self, work_type, query, provider, external_id):
        self.lookups.append(('details', work_type, query, provider, external_id))
        hit = next(c for c in self.catalog if c['provider'] == provider and c['externalId'] == external_id)
        return {'candidate': deepcopy(hit), 'state': 'ok'}


def covers_ok(url):
    return {'ok': True}


class AddWorkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.library = Library.initialize(str(Path(temporary.name).resolve() / 'vault'))
        self.client = FakeSite()
        self.old = self.library.create('', title='Existing Novel', kind='work',
                                       properties={'type': 'book', 'status': 'completed', 'aliases': ['Old Alias'],
                                                   'experiences': [{'endedOn': '2020'}]})
        with self.library._lock():
            state = self.library._load()
            notes = self.library._scan(state)
            works = [note for note in notes.values() if note['properties']['kind'] == 'work']
            state['work_catalog'] = {'schema_version': 1, 'path': DEFAULT_PATH,
                                     'rows': {note['id']: catalog_entry(note, None) for note in works},
                                     'daily_origins': {note['id']: daily_origin(note) for note in works},
                                     'default_status': 'completed', 'default_end_today': True}
            self.library._atomic(DEFAULT_PATH, build_catalog([row_from_note(note, None) for note in works]))
            for note in works:
                self.library._path(note['path']).unlink()
            self.library._save(state)
        self.library.list_notes()

    def files(self):
        return {str(p.relative_to(self.library.vault)): p.read_bytes()
                for p in self.library.vault.rglob('*') if p.is_file() and 'add-work.lock' not in p.name}

    def works(self):
        return [n for n in self.library.list_notes() if n['properties']['kind'] == 'work']

    def run_add(self, works, **options):
        options.setdefault('cover_checker', covers_ok)
        return add_works(self.library, {'works': works}, **options)

    def test_preview_is_offline_and_shows_defaults(self):
        before = self.files()
        result = self.run_add([{'title': 'New Book', 'type': 'book'},
                               {'title': 'A Film', 'type': 'movie', 'ended_on': '2026-12'}])
        self.assertEqual(before, self.files())
        self.assertEqual(result['status'], 'preview')
        book, film = result['works']
        self.assertEqual(book['outcome'], 'would-create')
        planned = book['steps']['create']['properties']
        self.assertEqual(planned['status'], 'completed')
        self.assertNotIn('rating', planned)
        self.assertRegex(planned['experiences'][0]['endedOn'], r'^\d{4}-\d{2}-\d{2}$')
        self.assertIsNone(film['steps']['create']['properties']['status'])
        self.assertEqual(film['steps']['create']['properties']['experiences'], [{'endedOn': '2026-12'}])
        self.assertEqual(self.client.mutations, [])
        offline = self.run_add([{'title': 'New Book', 'type': 'book'}], publish=True, sync=True)
        self.assertEqual(offline['works'][0]['steps']['sync'], {'status': 'planned'})
        with self.assertRaises(LibraryError):
            self.run_add([{'title': 'New Book', 'type': 'book'}], apply=True, publish=True, sync=True)
        self.assertEqual(before, self.files())

    def test_apply_adds_rows_without_rating_and_rerun_reuses_them(self):
        works = [{'title': 'First Book', 'type': 'book', 'ended_on': '2026-01-09'},
                 {'title': 'Seen Film', 'type': 'movie', 'cloud': True},
                 {'title': 'Second Book', 'type': 'book', 'ended_on': '2026-01-09', 'rating': None, 'note': 'short'}]
        result = self.run_add(works, apply=True)
        self.assertEqual(result['status'], 'done')
        ids = [row['id'] for row in result['works']]
        for row in result['works']:
            self.assertEqual(row['outcome'], 'created')
            self.assertEqual(row['steps']['readback']['status'], 'verified')
            self.assertEqual(row['steps']['publish']['status'], 'skipped')
        first = self.library.get(ids[0])
        self.assertIsNone(first['properties'].get('rating'))
        self.assertEqual(first['properties']['status'], 'completed')
        self.assertEqual(first['properties']['experiences'][0]['endedOn'], '2026-01-09')
        self.assertIn('First Book', self.library._path(DEFAULT_PATH).read_text())
        self.assertIsNone(self.library.publication(ids[0]))
        count = len(self.works())
        again = self.run_add(works, apply=True)
        self.assertEqual([row['outcome'] for row in again['works']], ['existing'] * 3)
        film = self.library.get(ids[1])['properties']
        self.assertEqual((film.get('status'), film.get('cloud')), (None, True))
        self.assertEqual([row['id'] for row in again['works']], ids)
        self.assertEqual(len(self.works()), count)

    def test_existing_work_keeps_later_edits(self):
        work = {'title': 'Edited Later', 'type': 'game', 'ended_on': '2026-01-01'}
        created = self.run_add([work], apply=True)['works'][0]['id']
        current = self.library.get(created)
        markdown = current['markdown'].replace('status: completed', 'status: dropped')
        self.library.replace(created, markdown, expected_hash=current['sha256'])
        again = self.run_add([work], apply=True)['works'][0]
        self.assertEqual(again['steps']['readback'], {'status': 'existing-kept', 'differs_from_request': ['status']})
        self.assertEqual(self.library.get(created)['properties']['status'], 'dropped')

    def test_duplicates_by_title_alias_and_similar_title_stop_the_batch(self):
        before = self.files()
        for title, aliases, level in (('existing  novel！', [], 'same-title'), ('Other', ['OLD-ALIAS'], 'same-title'),
                                      ('Existing Novels', [], 'similar')):
            result = self.run_add([{'title': 'Fine', 'type': 'game'},
                                   {'title': title, 'type': 'tv', 'aliases': aliases}], apply=True)
            self.assertEqual(result['status'], 'blocked')
            match = result['works'][1]['steps']['check']['matches'][0]
            self.assertEqual((match['id'], match['level']), (self.old['id'], level))
            self.assertIn('resume', result)
        self.assertEqual(before, self.files())
        allowed = self.run_add([{'title': 'Existing Novel', 'type': 'tv', 'distinct_from': [self.old['id']]}], apply=True)
        self.assertEqual(allowed['works'][0]['outcome'], 'created')
        with self.assertRaises(LibraryError):
            self.run_add([{'title': 'Same', 'type': 'game'}, {'title': 'same', 'type': 'game'}])

    def test_deleted_work_blocks_a_readd(self):
        current = self.library.get(self.old['id'])
        self.library.delete(self.old['id'], expected_hash=current['sha256'])
        result = self.run_add([{'title': 'Existing Novel', 'type': 'book'}], apply=True)
        self.assertEqual(result['status'], 'blocked')
        self.assertTrue(result['works'][0]['steps']['check']['matches'][0]['deleted'])

    def test_manual_metadata_is_retained_and_sent_with_the_public_card(self):
        metadata = {'from': 'manual', 'facts': {'creators': ['Author A'], 'coverUrl': 'https://img.example/c.jpg'},
                    'sources': [{'provider': 'web', 'externalId': 'https://pub.example/1', 'url': 'https://pub.example/1',
                                 'fetchedAt': '2026-12-14T00:00:00.000Z'}]}
        work = {'title': 'Public Book', 'type': 'book', 'ended_on': '2026-01-09', 'metadata': metadata}
        preview = self.run_add([work], publish=True, sync=True, client=self.client)
        self.assertEqual(preview['status'], 'preview')
        self.assertEqual(preview['works'][0]['steps']['metadata']['cover_check'], 'planned')
        self.assertEqual(self.client.mutations, [])
        result = self.run_add([work], apply=True, publish=True, sync=True, client=self.client)
        self.assertEqual(result['status'], 'done', result)
        row = result['works'][0]
        self.assertEqual(row['steps']['metadata']['status'], 'filled')
        self.assertEqual(row['steps']['metadata']['fields'], ['coverUrl', 'creators'])
        self.assertEqual(row['steps']['publish']['status'], 'selected')
        self.assertEqual(row['steps']['sync']['status'], 'observed')
        self.assertEqual(row['steps']['verify']['status'], 'verified')
        self.assertTrue(result['remote_writes'])
        remote = self.client.base['works'][str(row['steps']['verify']['remote_id'])]
        self.assertEqual((remote['visibility'], remote['_status']), ('public', 'published'))
        self.assertEqual(remote['creators'], ['Author A'])
        self.assertEqual(remote['coverUrl'], 'https://img.example/c.jpg')
        self.assertIsNone(remote.get('rating'))
        self.assertEqual(profile(self.library, row['id'])['sources'][0]['provider'], 'web')
        mutations = len(self.client.mutations)
        again = self.run_add([work], apply=True, publish=True, sync=True, client=self.client)
        self.assertEqual(again['status'], 'done', again)
        self.assertEqual(again['works'][0]['steps']['metadata']['status'], 'unchanged')
        self.assertEqual(again['works'][0]['steps']['publish']['status'], 'unchanged')
        self.assertEqual(again['works'][0]['steps']['verify']['status'], 'verified')
        self.assertEqual(len(self.client.mutations), mutations)

    def test_catalog_metadata_needs_a_unique_exact_title(self):
        self.client.catalog = [candidate('weread', 'w1', 'Exact Book', creators=['Writer'],
                                         coverUrl='https://cdn.example/w1.jpg'),
                               candidate('google-books', 'g1', 'Exact Book', creators=['Writer']),
                               candidate('weread', 'w2', 'Exact Book: Annotated')]
        preview = self.run_add([{'title': 'Exact Book', 'type': 'book', 'metadata': {'from': 'catalog'}}],
                               lookup=True, client=self.client)
        found = preview['works'][0]['steps']['metadata']
        self.assertEqual((found['status'], found['chosen']['externalId'], found['cover_check']), ('found', 'w1', 'ok'))
        self.assertEqual(self.client.mutations, [])
        self.client.catalog.append(candidate('weread', 'w3', 'exact book'))
        result = self.run_add([{'title': 'Exact Book', 'type': 'book', 'metadata': {'from': 'catalog'}}],
                              apply=True, client=self.client)
        row = result['works'][0]
        self.assertEqual(result['status'], 'done')
        self.assertEqual(row['outcome'], 'created')
        self.assertEqual((row['steps']['metadata']['status'], row['steps']['metadata']['reason']),
                         ('no-reliable-match', 'ambiguous'))
        self.assertNotIn('creators', profile(self.library, row['id']))
        pinned = self.run_add([{'title': 'Exact Book', 'type': 'book',
                                'metadata': {'from': 'catalog', 'provider': 'weread', 'external_id': 'w1',
                                             'fields': ['creators', 'coverUrl']}}], apply=True, client=self.client)
        self.assertEqual(pinned['works'][0]['outcome'], 'existing')
        self.assertEqual(pinned['works'][0]['steps']['metadata']['status'], 'filled')
        retained = profile(self.library, row['id'])
        self.assertEqual((retained['creators'], retained['coverUrl']), (['Writer'], 'https://cdn.example/w1.jpg'))
        self.assertEqual(retained['sources'][0]['externalId'], 'w1')
        self.assertEqual(self.client.mutations, [])

    def test_rejected_cover_is_left_empty_and_reported(self):
        self.client.catalog = [candidate('weread', 'w1', 'Cover Book', creators=['Writer'],
                                         coverUrl='https://cdn.example/broken.jpg')]
        result = self.run_add([{'title': 'Cover Book', 'type': 'book', 'metadata': {'from': 'catalog'}}], apply=True,
                              client=self.client, cover_checker=lambda url: {'ok': False, 'reason': 'HTTP 404'})
        found = result['works'][0]['steps']['metadata']
        self.assertEqual((found['status'], found['fields'], found['cover_check']), ('filled', ['creators'], 'rejected: HTTP 404'))
        self.assertNotIn('coverUrl', profile(self.library, result['works'][0]['id']))

    def test_metadata_fill_never_overwrites_existing_values(self):
        work = {'title': 'Filled Game', 'type': 'game',
                'metadata': {'from': 'manual', 'facts': {'creators': ['Studio One']},
                             'sources': [{'provider': 'web', 'externalId': 'a', 'url': 'https://a.example/',
                                          'fetchedAt': '2026-12-14T00:00:00Z'}]}}
        work_id = self.run_add([work], apply=True)['works'][0]['id']
        work['metadata'] = {'from': 'manual', 'facts': {'creators': ['Other'], 'platforms': ['PC']},
                            'sources': [{'provider': 'web', 'externalId': 'b', 'url': 'https://b.example/',
                                         'fetchedAt': '2026-12-14T00:00:00Z'}]}
        again = self.run_add([work], apply=True)['works'][0]
        self.assertEqual(again['steps']['metadata']['fields'], ['platforms'])
        retained = profile(self.library, work_id)
        self.assertEqual((retained['creators'], retained['platforms']), (['Studio One'], ['PC']))
        self.assertEqual([s['externalId'] for s in retained['sources']], ['a', 'b'])

    def test_sync_leaves_private_works_alone_and_website_duplicates_block(self):
        result = self.run_add([{'title': 'Private Game', 'type': 'game'}], apply=True, sync=True, client=self.client)
        self.assertEqual(result['works'][0]['steps']['sync']['status'], 'skipped')
        self.assertEqual(self.client.mutations, [])
        self.client.seed('works', {'title': 'Only On Site', 'slug': 'only-on-site', 'type': 'game', 'visibility': 'private'})
        blocked = self.run_add([{'title': 'Only on site', 'type': 'game'}], apply=True, sync=True, client=self.client)
        self.assertEqual(blocked['status'], 'blocked')
        self.assertEqual(blocked['works'][0]['steps']['check']['matches'][0]['where'], 'website')
        offline = self.run_add([{'title': 'Only on site', 'type': 'game'}])
        self.assertFalse(offline['works'][0]['steps']['check']['website_checked'])

    def test_uncertain_write_stops_with_resume_and_rerun_reconciles(self):
        work = {'title': 'Timeout Book', 'type': 'book', 'ended_on': '2026-12-01'}
        self.client.create_timeout = True
        first = self.run_add([work], apply=True, publish=True, sync=True, client=self.client)
        self.assertEqual(first['status'], 'needs_review')
        self.assertEqual(first['stopped_at'], 'sync')
        self.assertEqual(first['works'][0]['steps']['sync']['status'], 'needs_review')
        self.assertIn('resume', first)
        creates = sum(1 for m in self.client.mutations if m[0] == 'create')
        self.assertIn('--resume-pending', first['resume'])
        second = self.run_add([work], apply=True, publish=True, sync=True, client=self.client)
        self.assertEqual(second['works'][0]['outcome'], 'existing')
        self.assertEqual(second['works'][0]['steps']['check']['status'], 'ok')
        self.assertEqual(second['works'][0]['steps']['sync']['status'], 'needs_review')
        third = self.run_add([work], apply=True, publish=True, sync=True, resume_pending=True, client=self.client)
        self.assertEqual(third['works'][0]['steps']['verify']['status'], 'verified', third)
        self.assertEqual(sum(1 for m in self.client.mutations if m[0] == 'create'), creates)
        self.assertEqual(len(self.client.latest['works']), 1)

    def test_catalog_metadata_requires_a_client_before_any_write(self):
        before = self.files()
        with self.assertRaises(LibraryError):
            self.run_add([{'title': 'Needs Client', 'type': 'book', 'metadata': {'from': 'catalog'}}], apply=True)
        self.assertEqual(before, self.files())

    def test_request_validation(self):
        bad = [{'title': 'X', 'type': 'novel'}, {'title': 'X', 'type': 'book', 'rating': 101},
               {'title': 'X', 'type': 'book', 'ended_on': '2026-13-01'},
               {'title': 'X', 'type': 'book', 'metadata': {'from': 'manual', 'facts': {}, 'sources': []}},
               {'title': 'X', 'type': 'book', 'metadata': {'from': 'catalog', 'provider': 'weread'}},
               {'title': 'X', 'type': 'book', 'metadata': {'from': 'manual', 'facts': {'coverUrl': 'http://x.example/a.jpg'},
                'sources': [{'provider': 'p', 'externalId': '1', 'url': 'https://x.example/', 'fetchedAt': '2026-01-01'}]}},
               {'title': 'X', 'type': 'book', 'extra': 1}]
        for work in bad:
            with self.assertRaises(LibraryError, msg=work):
                self.run_add([work])
        self.assertTrue(idempotency_key({'title': 'Ａ  b', 'type': 'book'}) == idempotency_key({'title': 'a B', 'type': 'book'}))

    def test_symbol_only_titles_keep_separate_identities(self):
        self.assertNotEqual(idempotency_key({'title': '★', 'type': 'game'}), idempotency_key({'title': '!?', 'type': 'game'}))
        first = self.run_add([{'title': '★', 'type': 'game'}], apply=True)['works'][0]
        second = self.run_add([{'title': '!?', 'type': 'game'}], apply=True)['works'][0]
        self.assertEqual((first['outcome'], second['outcome']), ('created', 'created'))
        self.assertNotEqual(first['id'], second['id'])
        again = self.run_add([{'title': '★', 'type': 'game'}], apply=True)['works'][0]
        self.assertEqual((again['outcome'], again['id']), ('existing', first['id']))
        blocked = self.run_add([{'title': ' ★ ', 'type': 'movie'}])
        self.assertEqual(blocked['works'][0]['steps']['check']['matches'][0]['id'], first['id'])

    def test_distinct_from_an_earlier_add_is_not_reported_as_existing(self):
        work = {'title': 'Remade Game', 'type': 'game'}
        created = self.run_add([work], apply=True)['works'][0]['id']
        count = len(self.works())
        result = self.run_add([{**work, 'distinct_from': [created]}], apply=True)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['works'][0]['outcome'], 'blocked')
        self.assertEqual(len(self.works()), count)

    def test_cover_check_only_reaches_public_https_addresses(self):
        from urllib.request import Request
        from markdown_library.add_work import _HttpsOnlyRedirect, _NotPublic, _public_address, check_cover
        for url in ('https://127.0.0.1:3000/api/works', 'https://localhost/a.jpg', 'https://[::1]/a.jpg',
                    'https://169.254.169.254/latest', 'https://10.1.2.3/a.jpg', 'https://[::ffff:127.0.0.1]/a.jpg'):
            self.assertEqual(check_cover(url), {'ok': False, 'reason': 'not a public https address'}, url)
        self.assertEqual(check_cover('http://cdn.example/a.jpg')['ok'], False)
        self.assertEqual(_public_address('93.184.216.34', 443), '93.184.216.34')
        redirect = _HttpsOnlyRedirect()
        original = Request('https://cdn.example/a.jpg')
        with self.assertRaises(_NotPublic):
            redirect.redirect_request(original, None, 302, 'Found', {}, 'http://127.0.0.1/a.jpg')
        self.assertEqual(redirect.redirect_request(original, None, 302, 'Found', {}, 'https://cdn2.example/a.jpg').full_url,
                         'https://cdn2.example/a.jpg')
        source = [{'provider': 'p', 'externalId': '1', 'url': 'https://x.example/', 'fetchedAt': '2026-01-01'}]
        for cover in ('https://127.0.0.1/a.jpg', 'https://localhost/a.jpg', 'https://[fd00::1]/a.jpg'):
            with self.assertRaises(LibraryError, msg=cover):
                self.run_add([{'title': 'X', 'type': 'book',
                               'metadata': {'from': 'manual', 'facts': {'coverUrl': cover}, 'sources': source}}])

    def test_cli_schema_preview_and_blocked_exit_code(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(['--vault', str(self.library.vault), 'add-work', '--schema']), 0)
        self.assertEqual(json.loads(out.getvalue()), REQUEST_SCHEMA)
        request = Path(self.library.vault.parent, 'request.json')
        request.write_text(json.dumps({'works': [{'title': 'Existing Novel', 'type': 'book'}]}))
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(['--vault', str(self.library.vault), 'add-work', '--request', str(request), '--apply'])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())['status'], 'blocked')


if __name__ == '__main__':
    unittest.main()
