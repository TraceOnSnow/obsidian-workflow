import unittest

import test_purge as fixtures
from markdown_library.overview import publication_overview, REPORT_PATH
from markdown_library.review import review_sync


class DeletedBothSidesReviewTests(unittest.TestCase):
    """A deletion already in both Trashes is accounted for; any doubt stays a review."""

    def setUp(self):
        self.fixture = fixtures.PurgeTests('test_not_soft_deleted_refuses_without_writes')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.soft_delete()

    def test_deletion_in_both_trashes_is_counted_without_review(self):
        f = self.fixture
        before = f.files()
        review = review_sync(f.library, f.client)
        item = review['items'][0]
        self.assertEqual(item['status'], 'deleted-both-sides')
        self.assertTrue(item['payload_latest']['deleted_at'])
        self.assertEqual(f.files(), before)
        overview = publication_overview(f.library, review, apply=True)
        self.assertEqual(overview['counts']['both_trash'], 1)
        self.assertEqual(overview['counts'].get('review', 0), 0)
        page = (f.library.vault / REPORT_PATH).read_text()
        self.assertIn('库和网站都在回收站（可恢复）：**1** 项', page)
        self.assertNotIn('本地当前文件缺失／已回收', page)

    def test_website_restore_brings_the_review_back(self):
        f = self.fixture
        for rows in (f.client.latest, f.client.base):
            rows['works']['501']['deletedAt'] = None
        review = review_sync(f.library, f.client)
        self.assertEqual(review['items'][0]['status'], 'local-missing-review')
        self.assertEqual(publication_overview(f.library, review)['counts']['review'], 1)

    def test_changed_retained_draft_is_not_hidden(self):
        f = self.fixture
        record = f.library._read_state()['notes'][f.note['id']]
        (f.library.vault / record['trash']).write_text('edited outside the tools\n')
        review = review_sync(f.library, f.client)
        self.assertEqual(review['items'][0]['status'], 'deleted-both-sides')
        overview = publication_overview(f.library, review)
        self.assertEqual(overview['counts']['review'], 1)
        self.assertNotIn('both_trash', overview['counts'])

    def test_missing_website_record_is_not_treated_as_trash(self):
        f = self.fixture
        f.remote_remove()
        review = review_sync(f.library, f.client)
        self.assertEqual(review['items'][0]['status'], 'local-missing-review')
        self.assertEqual(publication_overview(f.library, review)['counts']['review'], 1)


if __name__ == '__main__':
    unittest.main()
