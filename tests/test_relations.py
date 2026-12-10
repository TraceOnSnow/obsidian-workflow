from pathlib import Path
import tempfile
import unittest

from markdown_library.core import Library, LibraryError, _split
from markdown_library.relations import (canonical_article, display_article, patch_properties, refresh_relations,
                                        roundup_sections, section_headings, section_key)


class RelationshipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.library = Library.initialize(Path(self.temp.name) / "vault")
        self.post = self.library.create("My article\n", title="Article", kind="post", path="posts/Article.md",
                                        properties={"link": "article", "locale": "zh"})
        self.work = self.library.create("Private body\n[[posts/Article]]\n", title="Work", kind="work", path="works/Work.md",
                                        properties={"slug": "work", "type": "book", "article": self.post["id"]})

    def test_id_and_wikilink_resolve_to_same_identity(self):
        for value in [self.post["id"], "[[posts/Article]]", "[[Article|My title]]", "[[posts/Article.md#Section]]"]:
            self.assertEqual(canonical_article(self.library, value), self.post["id"])
        self.assertEqual(display_article(self.library, self.post["id"]), "[[posts/Article|Article]]")

    def test_wrong_kind_missing_ambiguous_and_private_targets_are_rejected(self):
        self.library.create("Other", title="Duplicate", kind="post", path="other/Article.md", properties={"link": "other"})
        for value in ["[[Article]]", "[[missing]]", "[[../outside]]", "[[.markdown-library/objects/x]]", self.work["id"], True]:
            with self.subTest(value=value), self.assertRaises(LibraryError):
                canonical_article(self.library, value)

    def test_preview_is_readonly_then_apply_preserves_bodies_and_selection(self):
        self.library.publish(self.work["id"], expected_hash=self.work["sha256"])
        before_selection = self.library.publications()
        before = {path.relative_to(self.library.vault): path.read_bytes()
                  for path in self.library.vault.rglob("*") if path.is_file()}
        preview = refresh_relations(self.library)
        self.assertEqual(len(preview["changed"]), 2)
        after = {path.relative_to(self.library.vault): path.read_bytes()
                 for path in self.library.vault.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        result = refresh_relations(self.library, apply=True)
        self.assertTrue(result["applied"])
        work = self.library.get(self.work["id"])
        post = self.library.get(self.post["id"])
        self.assertEqual(_split(work["markdown"])[1], _split(self.work["markdown"])[1])
        self.assertEqual(_split(post["markdown"])[1], "My article\n")
        self.assertEqual(work["properties"]["article"], "[[posts/Article|Article]]")
        self.assertEqual(post["properties"]["related_works"], ["[[works/Work|Work]]"])
        self.assertEqual(before_selection, self.library.publications())
        self.assertEqual(refresh_relations(self.library, apply=True)["changed"], [])

    def test_changed_article_updates_reverse_navigation_without_rewriting_body(self):
        refresh_relations(self.library, apply=True)
        another = self.library.create("Another body", title="Another", kind="post", path="posts/Another.md", properties={"link": "another"})
        current = self.library.get(self.work["id"])
        self.library.replace(current["id"], patch_properties(current["markdown"], {"article": "[[posts/Another]]"}), expected_hash=current["sha256"])
        refresh_relations(self.library, apply=True)
        self.assertEqual(self.library.get(self.post["id"])["properties"]["related_works"], [])
        self.assertEqual(self.library.get(another["id"])["properties"]["related_works"], ["[[works/Work|Work]]"])

    def test_native_property_link_publishes_stable_identity_without_private_navigation(self):
        refresh_relations(self.library, apply=True)
        current = self.library.get(self.work["id"])
        selected = self.library.publish(current["id"], expected_hash=current["sha256"])
        self.assertEqual(selected["snapshot"]["properties"]["article"], self.post["id"])
        self.assertNotIn("markdown", selected["snapshot"])
        current_post = self.library.get(self.post["id"])
        selected_post = self.library.publish(current_post["id"], expected_hash=current_post["sha256"])
        self.assertNotIn("related_works", selected_post["snapshot"]["properties"])

    def test_trashed_linked_post_retains_identity_without_blocking_other_navigation(self):
        refresh_relations(self.library, apply=True)
        current = self.library.get(self.post["id"])
        self.library.delete(current["id"], expected_hash=current["sha256"])
        value = self.library.get(self.work["id"])["properties"]["article"]
        self.assertEqual(canonical_article(self.library, value), self.post["id"])
        self.assertEqual(canonical_article(self.library, self.post["id"]), self.post["id"])
        self.assertEqual(display_article(self.library, self.post["id"]), value)
        self.assertEqual(refresh_relations(self.library, apply=True)["issues"], [])
        self.library.recover(current["id"], expected_hash=current["sha256"])
        self.assertEqual(refresh_relations(self.library, apply=True)["issues"], [])
        self.assertEqual(self.library.get(current["id"])["properties"]["related_works"], ["[[works/Work|Work]]"])

    def test_frontmatter_patch_preserves_comments_dates_bom_crlf_and_body(self):
        source = '\ufeff---\r\n# Header\r\narticle: old # keep comment\r\nuntouched: "2020-01-01"\r\n---\r\nBody\r\n[[mine]]\r\n'
        result = patch_properties(source, {"article": "[[posts/Article]]", "related_works": []})
        self.assertIn('# Header\r\n', result)
        self.assertIn('# keep comment\r\n', result)
        self.assertIn('untouched: "2020-01-01"\r\n', result)
        self.assertTrue(result.startswith('\ufeff---\r\n'))
        self.assertEqual(_split(source)[1], _split(result)[1])
        self.assertEqual(_split(result)[0]["article"], "[[posts/Article]]")

    def test_broken_link_keeps_all_existing_reverse_navigation(self):
        refresh_relations(self.library, apply=True)
        current = self.library.get(self.work["id"])
        self.library.replace(current["id"], patch_properties(current["markdown"], {"article": "[[missing]]"}), expected_hash=current["sha256"])
        original = self.library.get(self.post["id"])["markdown"]
        result = refresh_relations(self.library, apply=True)
        self.assertFalse(result["applied"])
        self.assertTrue(result["issues"])
        self.assertEqual(self.library.get(self.post["id"])["markdown"], original)


class RoundupSectionTests(unittest.TestCase):
    """The library preview of the website rule in src/lib/library/article-anchor.ts."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.library = Library.initialize(Path(self.temp.name) / "vault")
        body = ("# 那些年我们一起玩过的SOC\n\n## 方舟：生存进化\n\n```\n## Rust\n```\n\n"
                "## [英灵神殿](https://example.test)\n\n### 幻兽帕鲁 ###\n")
        self.roundup = self.publish(self.library.create(body, title="SOC", kind="post", path="posts/SOC.md",
                                                        properties={"link": "soc"}))
        self.single = self.publish(self.library.create("## 幻兽帕鲁\n", title="Palworld", kind="post",
                                                       path="posts/Palworld.md", properties={"link": "palworld"}))
        self.works = {}
        for title, post, extra in [("方舟: 生存 进化", self.roundup, {}), ("Valheim", self.roundup, {"aliases": ["英灵神殿"]}),
                                   ("Rust", self.roundup, {}), ("幻兽帕鲁", self.single, {}),
                                   ("Unpublished", self.roundup, {})]:
            properties = {"slug": title, "type": "game", "article": post["id"], **extra}
            created = self.library.create("", title=title, kind="work", path=f"works/{title}.md", properties=properties)
            # A Work without a selected publication is not a public card.
            self.works[title] = created if title == "Unpublished" else self.publish(created)

    def publish(self, note):
        self.library.publish(note["id"], expected_hash=note["sha256"])
        return note

    def report(self):
        from markdown_library.bootstrap import _index
        state, notes = _index(self.library)
        return roundup_sections(self.library, notes, state)

    def test_headings_follow_rendered_text_and_skip_code(self):
        self.assertEqual(section_headings(self.library.get(self.roundup["id"])["markdown"]),
                         ["方舟：生存进化", "英灵神殿", "幻兽帕鲁"])
        markdown = ("## ![logo](x.png) Hades\n\n## Fish &amp; Chips <small>2020</small>\n\n> ## Quoted\n\n"
                    "> [!note] Callout\n> ### In callout\n\nDon't\nStarve\n---\n\n1. Item\n---\n\n<div>\n---\n\n"
                    "    indented\n---\n\n---\n")
        self.assertEqual([section_key(text) for text in section_headings(markdown)],
                         ["hades", "fishchips2020", "quoted", "incallout", "dontstarve"])
        self.assertEqual(section_key("ＡＲＫ：Survival Evolved"), section_key("ark survival-evolved"))
        self.assertEqual(section_key("—— · ——"), "")

    def test_shared_published_article_reports_each_public_work_only(self):
        report = self.report()
        self.assertEqual([post["id"] for post in report], [self.roundup["id"]])
        sections = {row["id"]: row["heading"] for row in report[0]["works"]}
        self.assertEqual(sections, {self.works["方舟: 生存 进化"]["id"]: "方舟：生存进化",
                                    self.works["Valheim"]["id"]: "英灵神殿", self.works["Rust"]["id"]: None})
        result = refresh_relations(self.library)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["missing_sections"], [{"post": "[[posts/SOC|SOC]]", "work": "[[works/Rust|Rust]]"}])

    def test_unpublished_edits_do_not_change_what_the_website_will_do(self):
        current = self.library.get(self.roundup["id"])
        current = self.library.replace(current["id"], current["markdown"] + "\n## Rust\n", expected_hash=current["sha256"])
        self.assertIn(None, [row["heading"] for row in self.report()[0]["works"]])
        self.library.publish(current["id"], expected_hash=current["sha256"])
        self.assertNotIn(None, [row["heading"] for row in self.report()[0]["works"]])


if __name__ == "__main__":
    unittest.main()
