"""A write refused before it starts must not leave a journal that blocks the whole library."""
from pathlib import Path
import tempfile
import unittest

from markdown_library import Library, LibraryError
from markdown_library.core import _hash
from markdown_library.navigation import refresh_navigation


class TransactionPreflightTests(unittest.TestCase):
    def test_navigation_refresh_handles_a_crlf_index(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Path(temporary) / 'vault'
            library = Library.initialize(vault)
            note = library.create('a\n', title='Alpha', path='00_收件箱/alpha.md')
            refresh_navigation(library)
            index = vault / '05_想法池/索引.md'
            # A Windows editor or sync client saved the generated page with CRLF line endings.
            index.write_bytes(index.read_bytes().replace(b'\n', b'\r\n'))
            library.create('b\n', title='Beta', path='05_想法池/beta.md', properties={'tags': ['主题导航']})
            result = refresh_navigation(library)
            self.assertEqual(result['state'], 'refreshed')
            self.assertFalse((vault / '.markdown-library/transaction.json').exists())
            self.assertEqual(library.get(note['id'])['id'], note['id'])

    def test_stale_expected_hash_is_refused_without_a_leftover_journal(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Path(temporary) / 'vault'
            library = Library.initialize(vault)
            note = library.create('first\n', title='Alpha')
            with library._lock():
                state = library._load()
                with self.assertRaises(LibraryError):
                    library._commit(state, [(note['path'], 'second\n', _hash('not the current text'))])
            self.assertFalse((vault / '.markdown-library/transaction.json').exists())
            self.assertEqual(library.get(note['id'])['id'], note['id'])


if __name__ == '__main__':
    unittest.main()
