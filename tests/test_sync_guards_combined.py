"""Sync guards with #4 (website profile fields) and #5 + option B (experience row IDs) together.

Checks that the two relaxations do not weaken the existing contract:
- conflict guard: when both sides changed the same thing, nothing is written
  to the website or the library;
- the publication baseline only moves after a website write is read back and
  matches; a failed read-back or a rejected library write leaves it as it was;
- a website change is never overwritten by a local push in the same run.
"""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from markdown_library.core import Library, _render, _split
from markdown_library.sync import _remote_hash, export_publication, observed_baseline
from markdown_library.transport import _Store, sync_once
from markdown_library.work_profile import website_properties
from test_transport import FakePayload

A = "a" * 24
CREATORS = [{"name": "Example Studio", "role": "developer"}]


class EditDuringSync(FakePayload):
    """Simulates the owner saving the note while a sync run is in progress."""

    def __init__(self):
        super().__init__()
        self.on_get = None

    def get(self, collection, remote_id, *, draft=True, trash=False):
        if self.on_get:
            hook, self.on_get = self.on_get, None
            hook()
        return super().get(collection, remote_id, draft=draft, trash=trash)


class CombinedGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.library = Library.initialize(Path(temporary.name) / "vault")
        self.client = EditDuringSync()
        self.client.regenerate_experience_ids = True
        self.client.regenerate_published_experience_ids = True
        old = {"id": A, "startedOn": None, "endedOn": "2024", "status": "completed",
               "platform": None, "progress": None, "note": None}
        note = self.library.create("PRIVATE BODY\n", title="Work", kind="work", properties={
            "slug": "combined", "type": "game", "rating": 85, "aliases": ["Shared"], "experiences": [old]})
        publication = self.library.publish(note["id"], expected_hash=note["sha256"])
        row = self.client.seed("works", export_publication(publication)["fields"])
        store = _Store(self.library, self.client.target)
        state = store.load()
        state["baselines"][note["id"]] = observed_baseline(publication, row)
        store.save(state)
        self.note_id = note["id"]

    # helpers
    def state(self):
        return _Store(self.library, self.client.target).load()

    def current(self):
        return self.library.get(self.note_id)

    def edit(self, *, select=True, **properties):
        current = self.current()
        props, body = _split(current["markdown"])
        props.update(properties)
        current = self.library.replace(current["id"], _render(props, body), expected_hash=current["sha256"])
        if select:
            self.library.publish(current["id"], expected_hash=current["sha256"])
        return current

    def website(self, **fields):
        self.client.latest["works"]["70"].update({**deepcopy(fields), "updatedAt": self.client.stamp()})

    def sync(self):
        return sync_once(self.library, self.client, apply=True, accept_remote=True, works_drafts_and_versions=True)

    def publish_new_row(self):
        """A row added in the library without an ID, published once (website gives it an ID)."""
        self.edit(experiences=[{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}])
        self.assertEqual(self.sync()["results"][0]["status"], "observed")
        return self.state()["baselines"][self.note_id]

    # conflict guard
    def test_same_profile_field_on_both_sides_conflicts_without_any_write(self):
        before = self.state()["baselines"]
        current = self.edit(aliases=["Library alias"],
                            experiences=[{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}])
        self.website(aliases=["Website alias"], creators=CREATORS)
        result = self.sync()
        self.assertEqual(result["results"][0]["status"], "conflict")
        self.assertEqual(self.client.mutations, [])
        self.assertEqual(self.current()["sha256"], current["sha256"])
        self.assertEqual(self.state()["baselines"], before)
        self.assertEqual(self.client.latest["works"]["70"]["aliases"], ["Website alias"])

    def test_website_row_edit_and_library_date_edit_of_the_same_row_conflict(self):
        self.publish_new_row()
        mutations = len(self.client.mutations)
        before = self.state()["baselines"]
        row = self.client.latest["works"]["70"]["experiences"][1]
        self.website(experiences=[self.client.latest["works"]["70"]["experiences"][0], {**row, "note": "website"}])
        current = self.edit(experiences=[{"id": A, "endedOn": "2024"}, {"endedOn": "2026-03"}])
        result = self.sync()
        self.assertEqual(result["results"][0]["status"], "conflict")
        self.assertEqual(len(self.client.mutations), mutations)
        self.assertEqual(self.current()["sha256"], current["sha256"])
        self.assertEqual(self.state()["baselines"], before)

    def test_enrich_with_a_pending_local_row_is_received_first_and_never_overwritten(self):
        # The website enriched the Work while the library had a new row selected.
        before = self.state()["baselines"]
        self.edit(experiences=[{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}])
        self.website(creators=CREATORS)
        result = self.sync()
        self.assertEqual(result["results"][0]["status"], "remote-draft-imported")
        self.assertEqual(self.client.mutations, [])
        # Receiving is not a publication: the publication baseline is unchanged.
        self.assertEqual(self.state()["baselines"], before)
        current = self.current()
        self.assertEqual(website_properties(self.library, current)["creators"], CREATORS)
        self.assertEqual(_split(current["markdown"])[1], "PRIVATE BODY\n")
        self.assertEqual(self.sync()["results"][0]["status"], "unchanged")
        # The next explicit selection publishes the row and keeps the website metadata.
        self.library.publish(current["id"], expected_hash=current["sha256"])
        result = self.sync()
        self.assertEqual(result["results"][0]["status"], "observed")
        site = self.client.base["works"]["70"]
        self.assertEqual(site["creators"], CREATORS)
        self.assertEqual([(row["id"], row["endedOn"]) for row in site["experiences"]], [(A, "2024"), ("d" * 24, "2026")])
        baseline = self.state()["baselines"][self.note_id]
        self.assertEqual(baseline["remote_hash"], _remote_hash(self.client.latest["works"]["70"], "works"))
        self.assertEqual(self.sync()["results"][0]["status"], "unchanged")

    # baseline only after a verified read-back
    def test_failed_read_back_of_a_position_bound_edit_keeps_the_baseline(self):
        before = self.publish_new_row()
        self.client.publish_mismatch = True
        current = self.edit(experiences=[{"id": A, "endedOn": "2024"}, {"endedOn": "2026-03"}])
        result = self.sync()
        self.assertEqual(result["results"][0]["status"], "reconciliation-required")
        self.assertEqual(self.state()["baselines"][self.note_id], before)
        self.assertIn(self.note_id, self.state()["pending"])
        self.assertEqual(self.current()["sha256"], current["sha256"])

    def test_successful_position_bound_edit_moves_the_baseline_to_the_read_back(self):
        before = self.publish_new_row()
        self.edit(experiences=[{"id": A, "endedOn": "2024"}, {"endedOn": "2026-03"}])
        self.assertEqual(self.sync()["results"][0]["status"], "observed")
        after = self.state()["baselines"][self.note_id]
        self.assertNotEqual(after["remote_hash"], before["remote_hash"])
        self.assertEqual(after["remote_hash"], _remote_hash(self.client.latest["works"]["70"], "works"))
        self.assertEqual(after["remote_hash"], _remote_hash(self.client.base["works"]["70"], "works"))

    def test_owner_edit_during_sync_blocks_receiving_website_metadata(self):
        before = self.state()["baselines"]
        reverse_before = self.state()["reverse_imports"]
        self.website(creators=CREATORS)
        edited = {}

        def owner_saves():
            edited["note"] = self.edit(select=False, rating=70)

        self.client.on_get = owner_saves
        result = self.sync()
        self.assertNotEqual(result["results"][0]["status"], "remote-draft-imported")
        self.assertEqual(self.client.mutations, [])
        current = self.current()
        # The owner's edit is kept, nothing from the website was written over it.
        self.assertEqual(current["sha256"], edited["note"]["sha256"])
        self.assertNotIn("creators", website_properties(self.library, current) or {})
        self.assertEqual(self.state()["baselines"], before)
        self.assertEqual(self.state()["reverse_imports"], reverse_before)


if __name__ == "__main__":
    unittest.main()
