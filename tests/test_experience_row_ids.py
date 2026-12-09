"""Experience rows added or edited without a website row ID.

Before: any local experience row without an ID, on a Work whose website rows
have IDs, stopped the plan with array-row-identity-review; giving the new row a
made-up ID instead left the write pending, because Payload replaces new row IDs
when saving the draft and again when publishing.

Now: rows without an ID take the website row ID they uniquely match by
startedOn/endedOn; with the row count unchanged, a single row left unmatched
keeps the website row at the same position (an in-place edit). Remaining rows
are sent without an ID for Payload to assign. Anything that would drop or replace an existing website row still goes
to review.
"""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from markdown_library.core import Library, _render, _split
from markdown_library.sync import _bind_experience_ids, export_publication, observed_baseline
from markdown_library.transport import _Store, sync_once
import test_sync
from test_transport import FakePayload

A, B = "a" * 24, "b" * 24


class BindExperienceIdsTests(unittest.TestCase):
    def test_new_row_without_id_is_allowed_when_existing_rows_keep_theirs(self):
        rows = _bind_experience_ids([{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}],
                                    [{"id": A, "endedOn": "2024"}])
        self.assertEqual(rows, [{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}])

    def test_row_without_id_takes_the_unique_matching_website_row(self):
        rows = _bind_experience_ids([{"startedOn": "2019", "endedOn": "2020", "note": "x"}, {"endedOn": "2026"}],
                                    [{"id": A, "startedOn": "2019", "endedOn": "2020"}])
        self.assertEqual(rows, [{"id": A, "startedOn": "2019", "endedOn": "2020", "note": "x"}, {"endedOn": "2026"}])

    def test_unmatched_or_ambiguous_website_rows_require_review(self):
        remote = [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2024"}]
        # Same dates twice on the website: no unique match.
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2024"}, {"endedOn": "2025"}], remote))
        # Same dates twice locally: no unique match either.
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2024"}, {"endedOn": "2024"}],
                                               [{"id": A, "endedOn": "2024"}]))
        # Dates changed and a row added: two rows left locally, no position match.
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2026"}, {"endedOn": "2027"}],
                                               [{"id": A, "endedOn": "2024"}]))
        # Row removed while another lacks an ID.
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2026"}], remote))

    def test_row_referenced_by_id_is_not_bound_twice(self):
        self.assertEqual(_bind_experience_ids([{"id": A, "endedOn": "2024"}, {"endedOn": "2024"}],
                                              [{"id": A, "endedOn": "2024"}]),
                         [{"id": A, "endedOn": "2024"}, {"endedOn": "2024"}])

    def test_empty_repeated_or_unknown_local_ids_keep_the_review_path(self):
        remote = [{"id": A, "endedOn": "2024"}]
        for local in ([{"id": None, "endedOn": "2024"}, {"endedOn": "2026"}],
                      [{"id": "", "endedOn": "2024"}, {"endedOn": "2026"}],
                      [{"id": A, "endedOn": "2024"}, {"id": A, "endedOn": "2024"}, {"endedOn": "2026"}],
                      [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2025"}, {"endedOn": "2026"}]):
            with self.subTest(local=local):
                self.assertIsNone(_bind_experience_ids(local, remote))

    def test_single_row_left_at_the_same_position_keeps_its_website_id(self):
        # Option B: row count unchanged, one row left on each side, same index.
        self.assertEqual(_bind_experience_ids([{"id": A, "endedOn": "2024"}, {"endedOn": "2026-03"}],
                                              [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2026"}]),
                         [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2026-03"}])
        self.assertEqual(_bind_experience_ids([{"endedOn": "2026", "note": "x"}], [{"id": A, "endedOn": "2024"}]),
                         [{"id": A, "endedOn": "2026", "note": "x"}])
        # Rows matched by date first, then the remaining one by position.
        self.assertEqual(_bind_experience_ids([{"endedOn": "2024"}, {"startedOn": "2025", "endedOn": "2026"}],
                                              [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2026"}]),
                         [{"id": A, "endedOn": "2024"}, {"id": B, "startedOn": "2025", "endedOn": "2026"}])

    def test_position_binding_needs_one_row_left_at_the_same_index(self):
        remote = [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2026"}]
        # Reordered and edited: the remaining local row is not where B was.
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2026-03"}, {"id": A, "endedOn": "2024"}], remote))
        # Two rows left on each side: no inference.
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2020"}, {"endedOn": "2021"}], remote))
        # Row count changed (edit plus a new row, or edit plus a deletion).
        self.assertIsNone(_bind_experience_ids([{"id": A, "endedOn": "2024"}, {"endedOn": "2026-03"},
                                                {"endedOn": "2027"}], remote))
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2026-03"}], remote))

    def test_position_binding_cannot_tell_a_replaced_row_from_an_edited_one(self):
        # Known limit of option B, kept visible: deleting a website row and
        # adding a different one at the same position in one edit reuses the
        # old row ID for the new row. Every field is still sent, so the site
        # shows the new row; only the Payload row identity is carried over.
        self.assertEqual(_bind_experience_ids([{"id": A, "endedOn": "2024"}, {"endedOn": "2027", "platform": "PS5"}],
                                              [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2026"}]),
                         [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2027", "platform": "PS5"}])

    def test_website_rows_without_valid_ids_are_not_trusted(self):
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2024"}], [{"endedOn": "2024"}]))
        self.assertIsNone(_bind_experience_ids([{"endedOn": "2024"}], [{"id": A}, {"id": A}]))


class PlanTests(unittest.TestCase):
    def plan(self, local_rows, remote_rows):
        publication = test_sync.work(experiences=deepcopy(remote_rows))
        remote = test_sync.remote_for(publication)
        baseline = {publication["id"]: observed_baseline(publication, remote)}
        publication["snapshot"]["properties"]["experiences"] = local_rows
        return test_sync.action(publication, baseline, {"works": [remote]},
                                capabilities={"works_drafts_and_versions": True})

    def test_new_row_plans_an_update_with_bound_ids(self):
        planned = self.plan([{"endedOn": "2024"}, {"endedOn": "2026"}], [{"id": A, "endedOn": "2024"}])
        self.assertEqual(planned["action"], "update")
        self.assertEqual(planned["payload"]["experiences"], [{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}])

    def test_date_edit_of_a_row_without_id_plans_an_update_keeping_its_id(self):
        planned = self.plan([{"endedOn": "2024"}, {"endedOn": "2026-03"}],
                            [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2026"}])
        self.assertEqual(planned["action"], "update")
        self.assertEqual(planned["payload"]["experiences"],
                         [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2026-03"}])

    def test_dropped_website_row_still_requires_review(self):
        planned = self.plan([{"endedOn": "2026"}], [{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2025"}])
        self.assertEqual(planned["reason"], "array-row-identity-review")

    def test_selected_snapshot_is_not_mutated(self):
        publication = test_sync.work(experiences=[{"id": A, "endedOn": "2024"}])
        remote = test_sync.remote_for(publication)
        baseline = {publication["id"]: observed_baseline(publication, remote)}
        publication["snapshot"]["properties"]["experiences"] = [{"endedOn": "2024"}, {"endedOn": "2026"}]
        before = deepcopy(publication)
        test_sync.action(publication, baseline, {"works": [remote]}, capabilities={"works_drafts_and_versions": True})
        self.assertEqual(publication, before)


class ExecutorTests(unittest.TestCase):
    """Fake Payload replaces new row IDs on draft save and again on publish."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.library = Library.initialize(Path(temporary.name) / "vault")
        self.client = FakePayload()
        old = {"id": A, "startedOn": None, "endedOn": "2024", "status": "completed",
               "platform": None, "progress": None, "note": None}
        note = self.library.create("PRIVATE BODY\n", title="Work", kind="work", properties={
            "slug": "experience-ids", "type": "game", "rating": 85, "experiences": [old]})
        publication = self.library.publish(note["id"], expected_hash=note["sha256"])
        row = self.client.seed("works", export_publication(publication)["fields"])
        store = _Store(self.library, self.client.target)
        state = store.load()
        state["baselines"][note["id"]] = observed_baseline(publication, row)
        store.save(state)
        self.note = note
        self.client.regenerate_experience_ids = True
        self.client.regenerate_published_experience_ids = True

    def select(self, rows):
        current = self.library.get(self.note["id"])
        properties, body = _split(current["markdown"])
        properties["experiences"] = rows
        current = self.library.replace(current["id"], _render(properties, body), expected_hash=current["sha256"])
        self.library.publish(current["id"], expected_hash=current["sha256"])
        return current

    def sync(self):
        return sync_once(self.library, self.client, apply=True, works_drafts_and_versions=True)

    def state(self):
        return _Store(self.library, self.client.target).load()

    def assert_observed_without_pending(self, current):
        result = self.sync()
        self.assertEqual(result["results"][0]["status"], "observed")
        self.assertEqual(result["pending_ids"], [])
        self.assertEqual(len(self.client.mutations), 2)  # draft save, then publish
        rows = self.client.base["works"]["70"]["experiences"]
        self.assertEqual([row["id"] for row in rows], [A, "d" * 24])
        self.assertEqual(rows[1]["endedOn"], "2026")
        self.assertEqual(self.client.latest["works"]["70"]["experiences"], rows)
        # Nothing is written back to the library; the next run is quiet.
        self.assertEqual(self.library.get(current["id"])["sha256"], current["sha256"])
        again = self.sync()
        self.assertEqual(again["results"][0]["status"], "unchanged")
        self.assertEqual(len(self.client.mutations), 2)

    def test_appended_row_without_id_is_published_without_pending(self):
        current = self.select([{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}])
        self.assert_observed_without_pending(current)

    def test_existing_row_without_id_keeps_its_website_row(self):
        current = self.select([{"endedOn": "2024"}, {"endedOn": "2026"}])
        self.assert_observed_without_pending(current)

    def test_made_up_id_for_a_new_row_still_waits_for_explicit_resume(self):
        # Unchanged behavior, kept for contrast: a client-made ID is replaced
        # by Payload, so the outcome stays pending until --resume-pending.
        self.select([{"id": A, "endedOn": "2024"}, {"id": B, "endedOn": "2026"}])
        result = self.sync()
        self.assertEqual(result["pending_ids"], [self.note["id"]])

    def test_in_place_date_edit_of_row_first_created_locally(self):
        # A row added without an ID is published and gets a server ID, but the
        # library row keeps no ID. Changing that row's dates later has no date
        # match; with the row count unchanged it keeps the website row at the
        # same position (option B), so the edit publishes without review.
        self.assertEqual(self.sync()["results"][0]["status"], "unchanged")
        current = self.select([{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}])
        self.assertEqual(self.sync()["results"][0]["status"], "observed")
        current = self.select([{"id": A, "endedOn": "2024"}, {"endedOn": "2026-03"}])
        result = self.sync()
        self.assertEqual(result["results"][0]["status"], "observed")
        self.assertEqual(result["pending_ids"], [])
        rows = self.client.base["works"]["70"]["experiences"]
        self.assertEqual([(row["id"], row["endedOn"]) for row in rows], [(A, "2024"), ("d" * 24, "2026-03")])
        self.assertEqual(self.library.get(current["id"])["sha256"], current["sha256"])
        self.assertEqual(self.sync()["results"][0]["status"], "unchanged")

    def test_in_place_date_edit_with_a_website_change_is_still_a_conflict(self):
        # Position binding only applies to the plain update path: when the
        # website changed the Work since the baseline, the conflict guard wins.
        self.sync()
        self.select([{"id": A, "endedOn": "2024"}, {"endedOn": "2026"}])
        self.assertEqual(self.sync()["results"][0]["status"], "observed")
        remote = self.client.latest["works"]["70"]
        remote["experiences"][1]["note"] = "edited on the website"
        remote["updatedAt"] = self.client.stamp()
        mutations = len(self.client.mutations)
        current = self.select([{"id": A, "endedOn": "2024"}, {"endedOn": "2026-03"}])
        result = self.sync()
        self.assertEqual(result["results"][0]["status"], "conflict")
        self.assertEqual(len(self.client.mutations), mutations)
        self.assertEqual(self.client.latest["works"]["70"]["experiences"][1]["endedOn"], "2026")
        self.assertEqual(self.library.get(current["id"])["sha256"], current["sha256"])


if __name__ == "__main__":
    unittest.main()
