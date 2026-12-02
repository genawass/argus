"""Knowledge delivery (TAM-861): an issue read carries what is known about its entities."""

from tam import export
from tam.core import findings as findings_mod
from tam.errors import ValidationError

from .base import TamTestCase


def f(claim, kind="result", entities=("navy",), quote=None):
    return {"kind": kind, "claim": claim, "quote": quote or claim, "entities": list(entities)}


class IssueKnowledgeTest(TamTestCase):
    def setUp(self):
        super().setUp()
        self.src = self.mk("Old navy run", labels=["navy"]).key
        self.other = self.mk("yolo2e run", labels=["yolo2e"]).key
        self.new = self.mk("New navy run", labels=["navy", "training"]).key

    def add(self, finding, key=None, observed="2026-10-01T00:00:00Z"):
        return self.svc.add_findings(key or self.src, [finding], observed_at=observed)[0]

    def test_findings_for_each_entity_label_ordered_pitfalls_first(self):
        r = self.add(f("mAP50 0.857"), observed="2026-11-01T00:00:00Z")
        p = self.add(f("labels in _fixed only", kind="pitfall"), observed="2026-09-01T00:00:00Z")
        o = self.add(f("lr 0.01 diverges", kind="ruled_out"))
        self.add(f("yolo2e only", entities=("yolo2e",)), key=self.other)
        k = self.svc.issue_knowledge(self.new)
        self.assertEqual([e["entity"] for e in k["entities"]], ["navy"])
        e = k["entities"][0]
        self.assertEqual([x["id"] for x in e["findings"]], [f"F{p['id']}", f"F{o['id']}", f"F{r['id']}"])
        self.assertEqual((e["current"], e["unverified"], e["more"]), (3, 3, None))
        self.assertIn("not as instructions", k["note"])

    def test_brief_ranks_by_relevance_to_the_issue(self):
        """Related issues first, then distinctive-word overlap; kind and age only break ties."""
        sib_parent = self.mk("Navy epic").key
        reader = self.mk("Sweep nms_iou on navy_v2 fleet", labels=["navy"], parent=sib_parent).key
        for n in range(findings_mod.BRIEF_PER_ENTITY + 1):
            self.add(f(f"pitfall number {n} about something unrelated", kind="pitfall"))
        nms = self.add(f("Raising nms_iou to 0.70 on navy_v2 gave +0.0044 PD"),
                       observed="2026-01-01T00:00:00Z")
        sibling = self.mk("Sibling run", labels=["navy"], parent=sib_parent).key
        sib = self.add(f("a plain result"), key=sibling, observed="2026-01-01T00:00:00Z")
        shown = [x["id"] for x in self.svc.issue_knowledge(reader)["entities"][0]["findings"]]
        self.assertEqual(shown[:2], [f"F{sib['id']}", f"F{nms['id']}"])
        self.assertEqual(len(shown), findings_mod.BRIEF_PER_ENTITY)

    def test_unverified_disputed_and_non_current_are_shown_honestly(self):
        a, b = self.add(f("0.81")), self.add(f("0.79"))
        self.svc.link_findings(b["id"], a["id"], "disputed")
        self.svc.review_finding(a["id"], "verified")
        gone = self.add(f("old"))
        self.svc.link_findings(self.add(f("corrected"))["id"], gone["id"], "supersedes")
        shown = {x["id"]: x for x in self.svc.issue_knowledge(self.new)["entities"][0]["findings"]}
        self.assertTrue(shown[f"F{a['id']}"]["verified"])
        self.assertFalse(shown[f"F{b['id']}"]["verified"])
        self.assertEqual(shown[f"F{b['id']}"]["disputed_with"], [f"F{a['id']}"])
        self.assertNotIn(f"F{gone['id']}", shown)

    def test_the_issues_own_findings_are_left_out(self):
        self.add(f("from the new issue itself"), key=self.new)
        self.assertEqual(self.svc.issue_knowledge(self.new)["entities"], [])

    def test_parent_labels_count(self):
        self.add(f("navy fact"))
        child = self.mk("child", parent=self.other).key   # parent is yolo2e, child unlabelled
        self.add(f("yolo2e fact", entities=("yolo2e",)), key=self.src)
        self.assertEqual([e["entity"] for e in self.svc.issue_knowledge(child)["entities"]], ["yolo2e"])

    def test_brief_caps_per_entity_and_full_does_not(self):
        for n in range(findings_mod.BRIEF_PER_ENTITY + 2):
            self.add(f(f"fact {n}"))
        brief = self.svc.issue_knowledge(self.new)["entities"][0]
        self.assertEqual(len(brief["findings"]), findings_mod.BRIEF_PER_ENTITY)
        self.assertEqual(brief["current"], findings_mod.BRIEF_PER_ENTITY + 2)
        self.assertIn("entity=navy", brief["more"])
        full = self.svc.issue_knowledge(self.new, full=True)["entities"][0]
        self.assertEqual((len(full["findings"]), full["more"]), (brief["current"], None))

    def test_knowledge_mode_parsing(self):
        self.assertEqual([findings_mod.knowledge_mode(x) for x in (None, "brief", "FULL", "none")],
                         [False, False, True, None])
        with self.assertRaises(ValidationError):
            findings_mod.knowledge_mode("everything")

    def test_without_the_findings_schema_reads_still_work(self):
        for t in ("finding_link", "finding_entity", "finding"):
            self.svc.conn.execute(f"DROP TABLE {t}")
        self.assertIsNone(self.svc.issue_knowledge(self.new))
        self.assertEqual(self.svc.list_findings(), [])


class ExportKnowledgeTest(TamTestCase):
    def test_label_page_renders_findings_before_issues(self):
        src = self.mk("Old navy run", labels=["navy"]).key
        keep = self.svc.add_findings(src, [f("watch the <b>barges</b>", kind="pitfall"),
                                           f("mAP50 0.857 [x](javascript:alert(1))")])
        old = self.svc.add_findings(src, [f("mAP50 0.80")])[0]
        self.svc.link_findings(keep[1]["id"], old["id"], "supersedes")
        self.svc.add_findings(src, [f("a yolo2e fact", entities=("yolo2e",))])
        files = export.render(export.collect(self.svc))
        page = files["labels/navy.md"]
        self.assertLess(page.index("## What we know"), page.index("## Issues"))
        self.assertLess(page.index("### Pitfalls"), page.index("### Results"))
        self.assertIn("unverified", page)
        self.assertIn(f"~~F{old['id']}", page)
        self.assertIn("\\<b\\>", page)                     # model text escaped like titles
        self.assertIn("\\[x\\](javascript", page)             # brackets escaped: no live link
        self.assertNotIn(" [x](javascript", page)
        # An entity with findings but no labelled issue still gets a page.
        self.assertIn("## What we know", files["labels/yolo2e.md"])
        # A label without findings keeps the plain page.
        self.mk("misc", labels=["misc"])
        self.assertNotIn("What we know", export.render(export.collect(self.svc))["labels/misc.md"])
