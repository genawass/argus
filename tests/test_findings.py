"""Findings (TAM-859): the rules the core holds for every adapter."""

from tam.errors import NotFoundError, ValidationError

from .base import TamTestCase


def f(claim="Best mAP50 0.8572", quote="Best mAP50 0.8572 at epoch 154.", kind="result",
      entities=("navy",), **kw):
    return {"kind": kind, "claim": claim, "quote": quote, "entities": list(entities), **kw}


class FindingsTest(TamTestCase):
    def setUp(self):
        super().setUp()
        self.a = self.mk("Train").key
        self.b = self.mk("Retrain").key

    def add(self, key=None, **kw):
        return self.svc.add_findings(key or self.a, [f(**kw)])[0]

    # -- recording
    def test_add_and_read_back(self):
        got = self.svc.add_findings(self.a, [f(numbers_unverified=["0.086"])],
                                    observed_at="2026-08-20T00:00:00Z", generated_by="sonnet+v1")
        g = got[0]
        self.assertEqual((g["issue"], g["kind"], g["status"], g["entities"]),
                         (self.a, "result", "current", ["navy"]))
        self.assertEqual(g["observed_at"], "2026-08-20T00:00:00Z")
        self.assertEqual(g["generated_by"], "sonnet+v1")
        self.assertEqual(g["numbers_unverified"], ["0.086"])
        self.assertEqual(self.svc.get_finding(g["id"])["claim"], g["claim"])
        self.assertEqual(self.svc.get_finding(f"F{g['id']}")["id"], g["id"])

    def test_quote_kind_and_entity_are_required(self):
        for bad in (f(quote=""), f(quote="   "), f(kind="opinion"), f(entities=()), f(claim="")):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                self.svc.add_findings(self.a, [bad])
        self.assertEqual(self.svc.list_findings(), [])

    def test_a_new_finding_cannot_start_superseded(self):
        with self.assertRaises(ValidationError):
            self.svc.add_findings(self.a, [f(status="superseded")])

    def test_unknown_issue_is_refused(self):
        with self.assertRaises(NotFoundError):
            self.svc.add_findings("TAM-999", [f()])

    def test_every_write_is_audited_on_the_source_issue(self):
        x = self.add()
        y = self.add(key=self.b, claim="newer", quote="Later: 0.9001")
        self.svc.link_findings(y["id"], x["id"], "supersedes", reason="re-measured")
        fields = [e.field_name for e in self.svc.history(self.b)]
        self.assertIn("finding", fields)
        self.assertIn("finding_link", fields)

    # -- links
    def test_supersedes_marks_the_target_superseded(self):
        old = self.add()
        new = self.svc.add_findings(self.b, [f(claim="corrected", quote="corrected value",
                                               supersedes=[old["id"]])])[0]
        self.assertEqual(new["supersedes"], [old["id"]])
        old = self.svc.get_finding(old["id"])
        self.assertEqual((old["status"], old["superseded_by"]), ("superseded", new["id"]))

    def test_supersedes_needs_a_shared_entity_and_current_findings(self):
        navy, other = self.add(), self.add(entities=("yolo2e",))
        with self.assertRaises(ValidationError):
            self.svc.link_findings(other["id"], navy["id"], "supersedes")
        c = self.add(key=self.b, claim="c", quote="c")
        self.svc.link_findings(c["id"], navy["id"], "supersedes")
        d = self.add(key=self.b, claim="d", quote="d")
        with self.assertRaises(ValidationError):            # navy is no longer current
            self.svc.link_findings(d["id"], navy["id"], "supersedes")
        with self.assertRaises(ValidationError):
            self.svc.link_findings(d["id"], d["id"], "disputed")

    def test_a_superseded_finding_can_still_supersede_an_older_one(self):
        """Ingest links a batch to earlier publishes after importing it, so A -> old can
        arrive after B -> A. The chain stands; the old side is what must be current."""
        old = self.add()
        a = self.add(key=self.b, claim="a", quote="a")
        b = self.add(key=self.b, claim="b", quote="b")
        self.svc.link_findings(b["id"], a["id"], "supersedes")
        self.svc.link_findings(a["id"], old["id"], "supersedes")
        self.assertEqual(self.svc.get_finding(old["id"])["superseded_by"], a["id"])
        self.svc.review_finding(b["id"], "rejected")
        rej = self.add(key=self.b, claim="r", quote="r")
        self.svc.review_finding(rej["id"], "rejected")
        with self.assertRaises(ValidationError):
            self.svc.link_findings(rej["id"], self.add(claim="n", quote="n")["id"], "supersedes")

    def test_disputed_keeps_both_current_and_is_symmetric(self):
        x, y = self.add(), self.add(key=self.b, claim="y", quote="y")
        self.svc.link_findings(y["id"], x["id"], "disputed", reason="different checkpoints")
        x, y = self.svc.get_finding(x["id"]), self.svc.get_finding(y["id"])
        self.assertEqual((x["status"], y["status"]), ("current", "current"))
        self.assertEqual((x["disputed_with"], y["disputed_with"]), ([y["id"]], [x["id"]]))

    def test_links_are_idempotent(self):
        x, y = self.add(), self.add(key=self.b, claim="y", quote="y")
        self.svc.link_findings(y["id"], x["id"], "disputed")
        self.svc.link_findings(y["id"], x["id"], "disputed")
        self.assertEqual(self.svc.get_finding(x["id"])["disputed_with"], [y["id"]])

    # -- review
    def test_verify_records_who_and_when(self):
        g = self.svc.review_finding(self.add()["id"], "verified", note="checked", actor="genadiy")
        self.assertEqual((g["verified_by"], g["review_note"], g["status"]),
                         ("genadiy", "checked", "current"))

    def test_rejecting_restores_what_it_superseded(self):
        old = self.add()
        new = self.svc.add_findings(self.b, [f(claim="wrong", quote="wrong",
                                               supersedes=[old["id"]])])[0]
        self.svc.review_finding(new["id"], "rejected", note="misread the source")
        self.assertEqual(self.svc.get_finding(old["id"])["status"], "current")
        self.assertEqual(self.svc.get_finding(new["id"])["status"], "rejected")
        with self.assertRaises(ValidationError):
            self.svc.review_finding(new["id"], "verified")
        with self.assertRaises(ValidationError):
            self.svc.link_findings(new["id"], old["id"], "disputed")

    # -- listing
    def test_list_filters(self):
        self.add(); self.add(entities=("yolo2e",)); self.add(key=self.b, entities=("navy", "yolo2e"))
        self.assertEqual(len(self.svc.list_findings(entity="navy")), 2)
        self.assertEqual(len(self.svc.list_findings(issue=self.b)), 1)
        self.assertEqual(len(self.svc.list_findings(status="current")), 3)
        with self.assertRaises(ValidationError):
            self.svc.list_findings(status="maybe")

    # -- import
    def records(self):
        return [
            {"id": "F1", "source": self.a, "entities": ["navy"], "kind": "result", "claim": "v1",
             "quote": "q1", "settled_at": "2026-08-01T00:00:00Z", "status": "superseded",
             "checks": {"numbers_unverified": []}},
            {"id": "F2", "source": self.b, "entities": ["navy"], "kind": "supersedes", "claim": "v2",
             "quote": "q2", "settled_at": "2026-08-02T00:00:00Z", "status": "current",
             "supersedes": ["F1"], "disputed_with": ["F3"]},
            {"id": "F3", "source": self.a, "entities": ["navy"], "kind": "result", "claim": "v3",
             "quote": "q3", "settled_at": "2026-08-03T00:00:00Z", "status": "current",
             "disputed_with": ["F2"]},
            {"id": "F4", "source": self.b, "entities": ["navy"], "kind": "pitfall", "claim": "v4",
             "quote": "q4", "settled_at": "2026-08-03T00:00:00Z", "status": "rejected"},
        ]

    def test_import_preserves_statuses_and_links(self):
        res = self.svc.import_findings(self.records(), generated_by="ingest-v2")
        self.assertEqual((res["imported"], res["mismatches"]), (4, []))
        ids = res["ids"]
        f2 = self.svc.get_finding(ids["F2"])
        self.assertEqual(f2["supersedes"], [ids["F1"]])
        self.assertEqual(f2["disputed_with"], [ids["F3"]])
        self.assertEqual(self.svc.get_finding(ids["F1"])["status"], "superseded")
        self.assertEqual(self.svc.get_finding(ids["F4"])["status"], "rejected")
        self.assertEqual(self.svc.get_finding(ids["F1"])["observed_at"], "2026-08-01T00:00:00Z")

    def test_a_bad_import_writes_nothing(self):
        recs = self.records()
        recs[2]["quote"] = ""
        with self.assertRaises(ValidationError):
            self.svc.import_findings(recs)
        self.assertEqual(self.svc.list_findings(), [])


class FindingCitationsTest(TamTestCase):
    """Claims cite findings in ingest numbering; the board renumbers only those tokens."""

    def setUp(self):
        super().setUp()
        self.key = self.mk("Train").key

    def rec(self, fid, claim, **kw):
        return {"id": fid, "source": self.key, "entities": ["navy"], "kind": "result",
                "claim": claim, "quote": claim, "settled_at": "2026-08-01T00:00:00Z", **kw}

    def test_import_rewrites_listed_cites_from_batch_and_known(self):
        old = self.svc.add_findings(self.key, [f()])[0]          # published earlier, board id old
        res = self.svc.import_findings(
            [self.rec("F7", "base"),
             self.rec("F8", "F7 and F3 hold; fold F1 differs", cites=["F7", "F3"])],
            known={"F3": old["id"]})
        got = self.svc.get_finding(res["ids"]["F8"])["claim"]
        self.assertEqual(got, f"F{res['ids']['F7']} and F{old['id']} hold; fold F1 differs")

    def test_correct_claim_is_audited_and_keeps_the_quote(self):
        x = self.svc.add_findings(self.key, [f()])[0]
        self.assertTrue(self.svc.correct_claim(x["id"], "Best mAP50 0.8572 (renumbered)", "ids"))
        self.assertFalse(self.svc.correct_claim(x["id"], "Best mAP50 0.8572 (renumbered)", "ids"))
        y = self.svc.get_finding(x["id"])
        self.assertEqual((y["claim"], y["quote"]), ("Best mAP50 0.8572 (renumbered)", x["quote"]))
        self.assertIn("finding_claim", [e.field_name for e in self.svc.history(self.key)])
        with self.assertRaises(ValidationError):
            self.svc.correct_claim(x["id"], " ", "empty")

