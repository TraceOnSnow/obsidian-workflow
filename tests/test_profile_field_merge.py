"""Website metadata filled in after publication (e.g. `works enrich`).

Creators, sources, aliases, platforms, coverUrl, description and releaseDate
are received from the website when the library has not changed them since a
proven common base. Everything else keeps the existing review rules.
"""
import unittest

from markdown_library.core import _split
from markdown_library.merge import WEBSITE_PROFILE, merge_fields
from markdown_library.review import review_sync
from markdown_library.work_profile import compact_works, website_properties
import test_merge_review

CREATORS = [{'name': 'Example Studio', 'role': 'developer'}]
SOURCES = [{'id': 'row-1', 'provider': 'igdb', 'externalId': '1', 'url': 'https://example.com/1',
            'fetchedAt': '2026-11-20T00:00:00.000Z'}]
ENRICHED = {'creators': CREATORS, 'sources': SOURCES, 'aliases': ['Alias'], 'platforms': ['PC'],
            'coverUrl': 'https://example.com/cover.jpg', 'description': 'Website summary',
            'releaseDate': '2016-01-01T00:00:00.000Z'}


class MergeFieldsUnitTests(unittest.TestCase):
    base = {'title': 'T', 'note': 'n'}

    def test_unchanged_local_receives_website_metadata(self):
        result = merge_fields(self.base, self.base, dict(self.base), {**self.base, **ENRICHED}, collection='works')
        self.assertEqual(result['status'], 'mergeable')
        self.assertEqual(sorted(result['received_fields']), sorted(ENRICHED))
        self.assertEqual(result['fields']['creators'], CREATORS)

    def test_existing_value_replaced_and_cleared_when_local_unchanged(self):
        base = {**self.base, 'aliases': ['Old'], 'platforms': ['PS4']}
        remote = {**self.base, 'aliases': ['Old', 'New']}
        result = merge_fields(base, base, dict(base), remote, collection='works')
        self.assertEqual(result['status'], 'mergeable')
        self.assertEqual(result['fields']['aliases'], ['Old', 'New'])
        self.assertNotIn('platforms', result['fields'])

    def test_field_never_carried_by_the_library_follows_the_website(self):
        # Published without aliases while the website already had them: absent
        # is not a clear, so the website owns the value and later edits arrive.
        base_remote = {**self.base, 'aliases': ['a']}
        result = merge_fields(self.base, base_remote, dict(self.base), {**self.base, 'aliases': ['b']},
                              collection='works')
        self.assertEqual(result['status'], 'mergeable')
        self.assertEqual(result['fields']['aliases'], ['b'])

    def test_library_removal_since_base_still_conflicts(self):
        base = {**self.base, 'aliases': ['a']}
        result = merge_fields(base, base, dict(self.base), {**self.base, 'aliases': ['b']}, collection='works')
        self.assertEqual([c['field'] for c in result['conflicts']], ['aliases'])

    def test_local_change_since_base_still_conflicts(self):
        local = {**self.base, 'aliases': ['Library alias']}
        result = merge_fields(self.base, self.base, local, {**self.base, 'aliases': ['Website alias']},
                              collection='works')
        self.assertEqual([c['field'] for c in result['conflicts']], ['aliases'])
        self.assertEqual(result['conflicts'][0]['reason'], 'structured-or-protected-field-review')
        result = merge_fields(self.base, self.base, {**self.base, 'description': 'Library'},
                              {**self.base, 'description': 'Website'}, collection='works')
        self.assertEqual(result['conflicts'][0]['reason'], 'same-field-changed')

    def test_retained_local_choice_still_conflicts(self):
        # An earlier resolution kept the library value against the website.
        base_local = {**self.base, 'creators': [{'name': 'Library'}]}
        base_remote = {**self.base, 'creators': [{'name': 'Website'}]}
        result = merge_fields(base_local, base_remote, dict(base_local),
                              {**self.base, 'creators': [{'name': 'Website again'}]}, collection='works')
        self.assertEqual([c['field'] for c in result['conflicts']], ['creators'])

    def test_no_base_still_conflicts(self):
        result = merge_fields(None, None, dict(self.base), {**self.base, **ENRICHED}, collection='works')
        self.assertEqual({c['reason'] for c in result['conflicts']}, {'base-unavailable'})
        self.assertEqual({c['field'] for c in result['conflicts']}, set(ENRICHED))

    def test_other_compound_and_relationship_fields_unaffected(self):
        remote = {**self.base, 'tags': ['t'], 'experiences': [{'id': 'x'}], 'cover': 9, 'article': 3}
        result = merge_fields(self.base, self.base, dict(self.base), remote, collection='works')
        self.assertEqual({c['field'] for c in result['conflicts']}, {'tags', 'experiences', 'cover', 'article'})
        self.assertEqual(result['received_fields'], [])

    def test_only_works_use_the_profile_rule(self):
        for collection in (None, 'posts'):
            result = merge_fields(self.base, self.base, dict(self.base), {**self.base, 'aliases': ['A']},
                                  collection=collection)
            self.assertEqual([c['field'] for c in result['conflicts']], ['aliases'])

    def test_field_set_matches_documented_list(self):
        self.assertEqual(WEBSITE_PROFILE, set(ENRICHED))


class ProfileFieldSyncTests(unittest.TestCase):
    """End to end through the timed `--apply --accept-remote` path."""
    setUp = test_merge_review.MergeReviewTests.setUp
    setup_note = test_merge_review.MergeReviewTests.setup_note
    store = test_merge_review.MergeReviewTests.store
    edit = test_merge_review.MergeReviewTests.edit
    remote = test_merge_review.MergeReviewTests.remote
    accept = test_merge_review.MergeReviewTests.accept
    item = test_merge_review.MergeReviewTests.item

    def test_enriched_published_work_is_received_without_writes_or_publication(self):
        note, publication = self.setup_note()
        self.remote(**ENRICHED)
        result = self.accept()
        self.assertEqual(result['results'][0]['status'], 'remote-draft-imported')
        current = self.library.get(note['id'])
        fields = website_properties(self.library, current)
        self.assertEqual(fields['creators'], CREATORS)
        self.assertEqual(fields['aliases'], ['Alias'])
        self.assertEqual(_split(current['markdown'])[1], 'PRIVATE WORK BODY')
        self.assertEqual(self.library.publications(), [publication])
        self.assertEqual(self.client.mutations, [])
        # The accepted observation is retained: the next poll is quiet.
        again = self.accept()
        self.assertEqual(again['results'][0]['status'], 'unchanged')

    def test_compact_work_keeps_received_metadata_in_hidden_profile(self):
        note, _ = self.setup_note()
        preview = compact_works(self.library)
        compact_works(self.library, apply=True, expected_token=preview['expected_token'])
        self.remote(**ENRICHED)
        self.assertEqual(self.accept()['results'][0]['status'], 'remote-draft-imported')
        current = self.library.get(note['id'])
        for key in ENRICHED:
            self.assertNotIn(key, current['properties'])
        self.assertEqual(website_properties(self.library, current)['sources'][0]['provider'], 'igdb')

    def test_library_edit_of_same_field_still_conflicts(self):
        note, _ = self.setup_note(aliases=['Shared'])
        self.edit(note, aliases=['Library alias'])
        self.remote(aliases=['Website alias'], creators=CREATORS)
        result = self.accept()
        self.assertEqual(result['results'][0]['status'], 'conflict')
        item = self.item(note)
        self.assertEqual([c['field'] for c in item['merge']['conflicts']], ['aliases'])
        self.assertEqual(item['merge']['received_fields'], ['creators'])
        self.assertEqual(self.library.get(note['id'])['properties']['aliases'], ['Library alias'])

    def test_other_list_fields_still_conflict_alongside_metadata(self):
        note, _ = self.setup_note()
        self.remote(creators=CREATORS, experiences=[{'id': 'new', 'note': 'row'}])
        result = self.accept()
        self.assertEqual(result['results'][0]['status'], 'conflict')
        item = review_sync(self.library, self.client, [note['id']])['items'][0]
        self.assertEqual([c['field'] for c in item['merge']['conflicts']], ['experiences'])


if __name__ == '__main__':
    unittest.main()
