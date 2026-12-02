"""Label rename (TAM-862): a vocabulary change applied board-wide in one step."""

from tam.errors import NotFoundError, ValidationError

from .base import TamTestCase


class RenameLabelTest(TamTestCase):
    def setUp(self):
        super().setUp()
        self.a = self.mk("a", labels=["navy", "training"]).key
        self.b = self.mk("b", labels=["navy"]).key
        self.c = self.mk("c", labels=["other"]).key

    def labels(self, key):
        return list(self.svc.get_issue(key).labels)

    def test_rename_moves_every_issue_and_leaves_others(self):
        before = self.svc.get_issue(self.a).updated_at
        r = self.svc.rename_label("navy", "data/navy")
        self.assertEqual(r, {"old": "navy", "new": "data/navy", "issues": 2, "findings": 0,
                             "merged": False})
        self.assertEqual(self.labels(self.a), ["data/navy", "training"])
        self.assertEqual(self.labels(self.b), ["data/navy"])
        self.assertEqual(self.labels(self.c), ["other"])
        self.assertNotIn("navy", [l["name"] for l in self.svc.list_labels()])
        self.assertEqual(self.svc.get_issue(self.a).updated_at, before)   # not activity

    def test_rename_into_an_existing_label_merges(self):
        self.svc.add_labels(self.b, ["data/navy"])
        d = self.mk("d", labels=["data/navy"]).key
        r = self.svc.rename_label("navy", "data/navy")
        self.assertTrue(r["merged"])
        self.assertEqual(self.labels(self.b), ["data/navy"])              # no duplicate
        self.assertEqual(self.labels(d), ["data/navy"])
        counts = {l["name"]: l["count"] for l in self.svc.list_labels()}
        self.assertEqual(counts["data/navy"], 3)
        self.assertNotIn("navy", counts)

    def test_findings_follow_the_label(self):
        f = self.svc.add_findings(self.a, [{"kind": "result", "claim": "c", "quote": "q",
                                            "entities": ["navy", "yolo2e"]}])[0]
        r = self.svc.rename_label("navy", "data/navy")
        self.assertEqual(r["findings"], 1)
        self.assertEqual(self.svc.get_finding(f["id"])["entities"], ["data/navy", "yolo2e"])
        self.assertEqual(len(self.svc.list_findings(entity="data/navy")), 1)
        self.assertEqual(self.svc.list_findings(entity="navy"), [])

    def test_one_board_level_audit_event(self):
        self.svc.rename_label("navy", "data/navy")
        ev = [e for e in self.svc.recent_events("", limit=50) if e.kind == "label_renamed"]
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0].issue_key, ev[0].old_value, ev[0].new_value),
                         (None, "navy", "data/navy"))
        self.assertIn("2 issues", ev[0].note)

    def test_refusals(self):
        with self.assertRaises(NotFoundError):
            self.svc.rename_label("missing", "data/missing")
        for old, new in (("navy", "navy"), ("navy", "Bad Name!"), ("navy", "")):
            with self.subTest(new=new), self.assertRaises(ValidationError):
                self.svc.rename_label(old, new)
        self.assertEqual(self.labels(self.b), ["navy"])

    def test_without_findings_schema_rename_still_works(self):
        for t in ("finding_link", "finding_entity", "finding"):
            self.svc.conn.execute(f"DROP TABLE {t}")
        self.assertEqual(self.svc.rename_label("navy", "data/navy")["findings"], 0)
