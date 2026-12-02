"""tools/knowledge_ingest: the deterministic parts that decide what a model may claim."""

import argparse
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools" / "knowledge_ingest"))

import ingest  # noqa: E402
from common import norm, numbers_in  # noqa: E402

ISSUE = {
    "key": "TAM-9", "title": "Train", "type": "task", "labels": ["navy"], "parent": None,
    "body": "Baseline run.", "entities": ["navy"], "params": {"lr": 0.001}, "targets": [],
    "history": [
        {"kind": "transitioned", "at": "2026-08-01T00:00:00Z", "actor": "a", "old": "todo", "new": "done"},
        {"kind": "transitioned", "at": "2026-09-01T00:00:00Z", "actor": "a", "old": "done", "new": "in_progress",
         "note": "reopened"},
    ],
    "metrics_all": [{"name": "map50", "value": 0.8572, "at": "2026-07-30T00:00:00Z"},
                    {"name": "map50", "value": 0.9001, "at": "2026-08-20T00:00:00Z"}],
    "comments": [
        {"author": "agent", "created_at": "2026-07-31T00:00:00Z", "body": "Best mAP50 0.8572 at epoch 154."},
        {"author": "scanner", "created_at": "2026-07-31T01:00:00Z", "body": "[scan] changed running -> stopped"},
        {"author": "agent", "created_at": "2026-08-20T00:00:00Z", "body": "Later: 0.9001, LATER COMMENT."},
    ],
}
CUT = "2026-08-01T00:00:00Z"


def raw(**kw):
    base = {"entities": ["navy"], "kind": "result", "claim": "Best mAP50 0.8572",
            "quote": "Best mAP50 0.8572 at epoch 154."}
    base.update(kw)
    return base


class DigestTest(unittest.TestCase):
    def test_cutoff_hides_later_content_and_scanner(self):
        text = ingest.digest(ISSUE, CUT)
        self.assertIn("Best mAP50 0.8572", text)
        self.assertNotIn("LATER COMMENT", text)
        self.assertNotIn("[scan]", text)
        self.assertNotIn("reopened", text)            # status move after the cutoff
        self.assertIn('"map50": 0.8572', text)        # latest metric as of the cutoff
        self.assertNotIn("0.9001", text)

    def test_numeric_context_respects_cutoff(self):
        self.assertIn("0.8572", ingest.numeric_context(ISSUE, CUT))
        self.assertNotIn("0.9001", ingest.numeric_context(ISSUE, CUT))


PARAM_ISSUE = dict(ISSUE, params={"lr": 0.001, "merged_to_develop": "405fa61", "legacy": 7},
                   history=ISSUE["history"] + [
                       {"kind": "updated", "field": "params", "new": "lr", "at": "2026-07-01T00:00:00Z"},
                       {"kind": "updated", "field": "params", "new": "merged_to_develop,lr",
                        "at": "2026-08-28T05:34:57Z"},
                   ])


class ParamsAsOfTest(unittest.TestCase):
    """TAM-855: a param set after the step must not reach the model or verify a number."""

    def test_param_set_after_cutoff_is_hidden(self):
        # lr was re-set after the cutoff too, so its value at the cutoff is unknown.
        self.assertEqual(ingest.params_as_of(PARAM_ISSUE, CUT), {})
        text = ingest.digest(PARAM_ISSUE, CUT)
        self.assertNotIn("405fa61", text)
        self.assertNotIn("merged_to_develop", text)

    def test_param_last_set_before_cutoff_is_shown(self):
        later = "2026-09-01T00:00:00Z"
        self.assertEqual(ingest.params_as_of(PARAM_ISSUE, later),
                         {"lr": 0.001, "merged_to_develop": "405fa61"})

    def test_param_with_no_setting_event_is_omitted_under_a_cutoff(self):
        self.assertNotIn("legacy", ingest.params_as_of(PARAM_ISSUE, "2026-12-01T00:00:00Z"))

    def test_no_cutoff_shows_everything(self):
        self.assertEqual(ingest.params_as_of(PARAM_ISSUE), PARAM_ISSUE["params"])

    def test_later_param_does_not_verify_a_number(self):
        issue = dict(PARAM_ISSUE, params={"job": 38754}, history=ISSUE["history"] + [
            {"kind": "updated", "field": "params", "new": "job", "at": "2026-09-01T00:00:00Z"}])
        self.assertNotIn("38754", ingest.numeric_context(issue, CUT))
        self.assertIn("38754", ingest.numeric_context(issue, "2026-09-02T00:00:00Z"))


def finding(fid, source, claim, at, entities=("navy",), status="current"):
    return {"id": fid, "source": source, "claim": claim, "settled_at": at,
            "entities": list(entities), "status": status, "kind": "result"}


class SelectFindingsTest(unittest.TestCase):
    """TAM-856: bound the context without hiding what supersession needs."""

    def setUp(self):
        self.issue = {"key": "TAM-20", "parent": "TAM-1", "entities": ["navy"], "subtasks": [],
                      "links": [{"type": "relates_to", "to": "TAM-7"}]}
        self.issues = {"TAM-20": self.issue, "TAM-21": {"key": "TAM-21", "parent": "TAM-1"},
                       "TAM-99": {"key": "TAM-99", "parent": None}}
        self.pool = [finding(f"F{i}", "TAM-99", f"unrelated filler claim number {i}",
                             f"2026-08-{i:02d}T00:00:00Z") for i in range(1, 21)]
        self.pool += [
            finding("F30", "TAM-7", "linked issue claim, no shared words", "2026-08-21T00:00:00Z"),
            finding("F31", "TAM-21", "sibling claim, no shared words", "2026-08-22T00:00:00Z"),
            finding("F32", "TAM-99", "job 38577 recall_ceiling measured", "2026-08-23T00:00:00Z"),
            finding("F33", "TAM-99", "other entity", "2026-08-24T00:00:00Z", entities=["yolo2e"]),
            finding("F34", "TAM-7", "superseded already", "2026-08-25T00:00:00Z", status="superseded"),
        ]
        self.text = "Retrain on job 38577; the recall_ceiling persists."

    def select(self, limit):
        return [f["id"] for f in ingest.select_findings(self.pool, self.issue, self.issues,
                                                        limit, self.text)]

    def test_zero_limit_shows_all_current_same_entity(self):
        got = self.select(0)
        self.assertEqual(len(got), 23)
        self.assertNotIn("F33", got)                  # other entity
        self.assertNotIn("F34", got)                  # not current

    def test_cap_keeps_related_and_overlapping(self):
        got = self.select(3)
        self.assertEqual(set(got), {"F30", "F31", "F32"})

    def test_cap_is_respected_and_order_is_stable(self):
        got = self.select(5)
        self.assertEqual(len(got), 3)                 # filler has no distinctive overlap
        self.assertEqual(got, sorted(got, key=lambda i: int(i[1:])))

    def test_related_keys(self):
        self.assertEqual(ingest.related_keys(self.issue, self.issues),
                         {"TAM-20", "TAM-1", "TAM-21", "TAM-7"})


import fetch  # noqa: E402


def c(at, author="agent"):
    return {"created_at": at, "author": author, "body": "x"}


class QuietEventsTest(unittest.TestCase):
    """TAM-857: a second trigger for knowledge in issues that never close."""

    def issue(self, comments, moves=()):
        hist = [{"kind": "created", "new": "backlog", "at": "2026-08-01T00:00:00Z"}]
        hist += [{"kind": "transitioned", "new": s, "at": t} for t, s in moves]
        return {"key": "TAM-139", "entities": ["yolo2e"], "comments": comments, "history": hist}

    def test_fires_after_a_burst_goes_quiet(self):
        i = self.issue([c("2026-08-30T06:00:00Z"), c("2026-08-30T14:45:00Z")])
        self.assertEqual(fetch.quiet_events(i, 24), ["2026-08-31T14:45:00Z"])

    def test_separate_bursts_fire_separately(self):
        i = self.issue([c("2026-08-01T10:00:00Z"), c("2026-08-05T10:00:00Z")])
        self.assertEqual(fetch.quiet_events(i, 24), ["2026-08-02T10:00:00Z", "2026-08-06T10:00:00Z"])

    def test_scanner_comments_are_not_activity(self):
        i = self.issue([c("2026-08-01T10:00:00Z"), c("2026-08-01T20:00:00Z", "scanner")])
        self.assertEqual(fetch.quiet_events(i, 24), ["2026-08-02T10:00:00Z"])

    def test_skipped_when_the_issue_settles_inside_the_window(self):
        i = self.issue([c("2026-08-01T10:00:00Z")], moves=[("2026-08-01T12:00:00Z", "done")])
        self.assertEqual(fetch.quiet_events(i, 24), [])

    def test_comments_after_the_issue_settled_still_fire(self):
        """Comments added while an issue waits in review were never read (54 on 2026-12-02)."""
        i = self.issue([c("2026-08-05T10:00:00Z")], moves=[("2026-08-01T12:00:00Z", "review")])
        self.assertEqual(fetch.quiet_events(i, 24), ["2026-08-06T10:00:00Z"])
        rows = fetch.events_for(i, 24)
        self.assertEqual([(r["kind"], r.get("status")) for r in rows], [("settle", None), ("quiet", "review")])

    def test_processed_ids_follow_their_step_when_numbering_shifts(self):
        old = [{"key": "TAM-5", "n": 1, "settled_at": "a1"}, {"key": "TAM-5", "n": 2, "settled_at": "a3"}]
        new = [{"key": "TAM-5", "n": 1, "settled_at": "a1"}, {"key": "TAM-5", "n": 2, "settled_at": "a2"},
               {"key": "TAM-5", "n": 3, "settled_at": "a3"}]
        self.assertEqual(fetch.renumber_processed(old, new, ["TAM-5#1", "TAM-5#2", "TAM-9#1"]),
                         ["TAM-5#1", "TAM-5#3", "TAM-9#1"])
        twin = [{"key": "TAM-7", "n": 1, "settled_at": "b", "kind": "settle"},
                {"key": "TAM-7", "n": 2, "settled_at": "b", "kind": "settle"}]
        self.assertEqual(fetch.renumber_processed(twin, twin, ["TAM-7#1", "TAM-7#2"]),
                         ["TAM-7#1", "TAM-7#2"])            # review and done in one second

    def test_zero_hours_is_settle_only(self):
        i = self.issue([c("2026-08-01T10:00:00Z")], moves=[("2026-08-03T00:00:00Z", "done")])
        self.assertEqual([r["kind"] for r in fetch.events_for(i, 0)], ["settle"])

    def test_events_are_numbered_across_kinds(self):
        i = self.issue([c("2026-08-01T10:00:00Z")], moves=[("2026-08-05T00:00:00Z", "done")])
        rows = fetch.events_for(i, 24)
        self.assertEqual([(r["kind"], r["n"], r["steps"]) for r in rows],
                         [("quiet", 1, 2), ("settle", 2, 2)])

    def test_quiet_step_prompt_says_the_issue_is_open(self):
        i = dict(ISSUE, key="TAM-139")
        row = {"settled_at": CUT, "kind": "quiet", "n": 1, "steps": 1}
        self.assertIn("still OPEN", ingest.build_prompt(i, [], row))
        self.assertNotIn("still OPEN", ingest.build_prompt(i, [], dict(row, kind="settle")))
        late = ingest.build_prompt(i, [], dict(row, status="review"))
        self.assertNotIn("still OPEN", late)
        self.assertIn("is REVIEW, and comments were added after it settled", late)


import contradict  # noqa: E402


class ContradictionPassTest(unittest.TestCase):
    """TAM-858: a separate pass links findings across issues."""

    def setUp(self):
        self.new = [finding("F10", "TAM-95", "merged misses are mostly NMS suppression", "2026-08-30T00:00:00Z")]
        self.old = [finding("F1", "TAM-33", "00041 merging is genuine model fusion, not NMS", "2026-08-20T00:00:00Z"),
                    finding("F2", "TAM-95", "same-issue finding", "2026-08-29T00:00:00Z"),
                    finding("F3", "TAM-7", "yolo2e only", "2026-08-19T00:00:00Z", entities=["yolo2e"]),
                    finding("F4", "TAM-33", "already gone", "2026-08-21T00:00:00Z", status="superseded")]
        self.issue = {"key": "TAM-95", "parent": None, "subtasks": [], "links": []}

    def test_candidates_exclude_same_issue_other_entity_and_non_current(self):
        got = [f["id"] for f in contradict.candidates(self.new, self.old, self.issue, {})]
        self.assertEqual(got, ["F1"])

    def test_validate_rejects_unknown_ids_and_same_issue(self):
        cands = [self.old[0]]
        got = contradict.validate([
            {"new": "F10", "old": "F1", "relation": "disputed", "reason": "r"},
            {"new": "F10", "old": "F2", "relation": "disputed", "reason": "not a candidate"},
            {"new": "F99", "old": "F1", "relation": "disputed", "reason": "unknown new"},
            {"new": "F10", "old": "F1", "relation": "contradicts", "reason": "bad relation"},
        ], self.new, cands)
        self.assertEqual([l["valid"] for l in got], [True, False, False, False])

    def test_apply_each_relation(self):
        def fresh():
            a = finding("A", "TAM-95", "a", "2026-08-30T00:00:00Z")
            b = finding("B", "TAM-33", "b", "2026-08-20T00:00:00Z")
            return {"A": a, "B": b}
        for rel, a_status, b_status in (("new_supersedes_old", "current", "superseded"),
                                        ("old_supersedes_new", "superseded", "current"),
                                        ("disputed", "current", "current")):
            by = fresh()
            n = contradict.apply([{"new": "A", "old": "B", "relation": rel, "valid": True}], by)
            self.assertEqual((n, by["A"]["status"], by["B"]["status"]), (1, a_status, b_status), rel)
        by = fresh()
        contradict.apply([{"new": "A", "old": "B", "relation": "disputed", "valid": True}], by)
        self.assertEqual((by["A"]["disputed_with"], by["B"]["disputed_with"]), (["B"], ["A"]))

    def test_invalid_links_are_not_applied(self):
        by = {"A": finding("A", "TAM-95", "a", "x"), "B": finding("B", "TAM-33", "b", "x")}
        self.assertEqual(contradict.apply([{"new": "A", "old": "B", "relation": "disputed",
                                            "valid": False}], by), 0)

    def test_state_before_replays_earlier_pass_links(self):
        F = [finding("F1", "TAM-33", "x", "2026-08-20T00:00:00Z"),
             finding("F2", "TAM-95", "y", "2026-08-25T00:00:00Z")]
        links = [{"new": "F2", "old": "F1", "relation": "new_supersedes_old", "valid": True}]
        st = {f["id"]: f["status"] for f in contradict.state_before(F, "2026-08-26T00:00:00Z", links)}
        self.assertEqual(st, {"F1": "superseded", "F2": "current"})
        st = {f["id"]: f["status"] for f in contradict.state_before(F, "2026-08-24T00:00:00Z", links)}
        self.assertEqual(st, {"F1": "current"})        # F2 not recorded yet


class CheckTest(unittest.TestCase):
    def run_check(self, r, findings=()):
        text = norm(ingest.digest(ISSUE, CUT))
        return ingest.check(r, ISSUE, list(findings), ingest.numeric_context(ISSUE, CUT), text, CUT)

    def test_verbatim_quote_accepted(self):
        _, status, checks, _ = self.run_check(raw(quote="best  mAP50 0.8572\nat epoch 154"))
        self.assertEqual(status, "current")
        self.assertTrue(checks["quote_ok"])

    def test_paraphrased_quote_rejected(self):
        _, status, checks, _ = self.run_check(raw(quote="the best mAP50 was 0.8572"))
        self.assertEqual(status, "rejected")
        self.assertFalse(checks["quote_ok"])

    def test_quote_from_after_the_cutoff_rejected(self):
        _, status, _, _ = self.run_check(raw(quote="Later: 0.9001, LATER COMMENT."))
        self.assertEqual(status, "rejected")

    def test_number_not_in_source_flagged(self):
        _, status, checks, _ = self.run_check(raw(claim="Best mAP50 0.8580"))
        self.assertEqual(status, "current")           # quote is fine; the number is flagged
        self.assertEqual(checks["numbers_unverified"], ["0.8580"])

    def test_restating_an_earlier_finding_of_the_same_issue_supersedes_it(self):
        claim = "Best mAP50 0.8572 at epoch 154 on the navy_v2 baseline_run checkpoint"
        early = finding("F1", "TAM-9", claim, "2026-07-01T00:00:00Z")
        other = finding("F2", "TAM-8", claim, "2026-07-01T00:00:00Z")       # another issue
        later = finding("F3", "TAM-9", claim, "2026-09-01T00:00:00Z")       # not earlier
        _, status, checks, sup = self.run_check(raw(claim=claim + ", checked twice"),
                                                [early, other, later])
        self.assertEqual((status, sup, checks.get("restates")), ("current", ["F1"], "F1"))
        text = norm(ingest.digest(ISSUE, CUT))
        _, _, checks, sup = ingest.check(raw(claim="A different claim about warmup_epochs schedules"),
                                         ISSUE, [early], ingest.numeric_context(ISSUE, CUT), text, CUT)
        self.assertEqual((sup, checks.get("restates")), ([], None))

    def test_entity_the_issue_does_not_carry_is_dropped(self):
        ents, status, checks, _ = self.run_check(raw(entities=["yolo2e"]))
        self.assertEqual((ents, status), ([], "rejected"))
        self.assertEqual(checks["entities_dropped"], ["yolo2e"])

    def test_supersedes_only_current_same_entity_findings(self):
        prior = [{"id": "F1", "entities": ["navy"], "status": "current"},
                 {"id": "F2", "entities": ["yolo2e"], "status": "current"},
                 {"id": "F3", "entities": ["navy"], "status": "superseded"}]
        _, _, checks, good = self.run_check(raw(kind="supersedes", supersedes=["F1", "F2", "F3", "F9"]),
                                            prior)
        self.assertEqual(good, ["F1"])
        self.assertEqual(checks["supersedes_invalid"], ["F2", "F3", "F9"])


class NumbersTest(unittest.TestCase):
    def test_trivial_integers_ignored(self):
        self.assertEqual(numbers_in("epoch 3 of 50, mAP 0.86, 1,234 boxes, 98.8%"),
                         {"50", "0.86", "1234", "98.8"})


if __name__ == "__main__":
    unittest.main()


import os  # noqa: E402
import tempfile  # noqa: E402
from unittest import mock  # noqa: E402

import publish  # noqa: E402

from .base import TamTestCase  # noqa: E402
from .test_adapters import HttpMixin  # noqa: E402


def rec(fid, source, claim, settled, status="current", **kw):
    return {"id": fid, "source": source, "entities": ["navy"], "kind": "result", "claim": claim,
            "quote": claim, "settled_at": settled, "status": status, **kw}


class LoadLinksTest(unittest.TestCase):
    def test_dedupes_drops_skips_invalid_and_orders_by_step(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d, "a.json"), Path(d, "b.json")
            a.write_text(json.dumps({"links": [
                {"new": "F5", "old": "F1", "relation": "disputed", "valid": True, "step": "TAM-9#1"},
                {"new": "F3", "old": "F1", "relation": "new_supersedes_old", "valid": True, "step": "TAM-7#1"},
                {"new": "F4", "old": "F2", "relation": "old_supersedes_new", "valid": True, "step": "TAM-7#1"},
                {"new": "F6", "old": "F2", "relation": "disputed", "valid": False, "step": "TAM-7#1"}]}))
            b.write_text(json.dumps({"links": [
                {"new": "F3", "old": "F1", "relation": "new_supersedes_old", "valid": True, "step": "TAM-7#1"}]}))
            order = [{"key": "TAM-7", "n": 1}, {"key": "TAM-9", "n": 1}]
            got = publish.load_links([a, b], ["F4:F2"], order)
        self.assertEqual([(l["new"], l["old"]) for l in got], [("F3", "F1"), ("F5", "F1")])


class CitesTest(unittest.TestCase):
    def test_only_ingest_ids_absent_from_the_issue_text_count(self):
        r = {"claim": "Replaces F12 and F3; fold F1 and filter F821 as in the issue"}
        self.assertEqual(publish.cites(r, {"F12", "F3", "F1", "F821"}, "results for F1 and F821"),
                         ["F12", "F3"])


class PublishTest(HttpMixin, TamTestCase):
    """TAM-866: an ingest run reaches the board, and re-running it changes nothing."""

    def setUp(self):
        super().setUp()
        self.config.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.token_path.write_text("publish-token\n")
        self.start_api()
        env = mock.patch.dict(os.environ, {"TAM_API_URL": self.base, "TAM_API_TOKEN": self.token})
        env.start()
        self.addCleanup(env.stop)
        self.k1 = self.mk("Train navy", labels=["navy"]).key
        self.k2 = self.mk("Retrain navy", labels=["navy"]).key
        self.W = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.W, ignore_errors=True))
        self.log = []

    def run_publish(self, records, **kw):
        return publish.publish(self.W, records, publish.Api(), "test-model run", log=self.log.append, **kw)

    def board(self):
        return {f["claim"]: f["status"] for f in self.svc.list_findings(status=publish.ALL_STATUSES)}

    def run_records(self):
        F = [rec("F1", self.k1, "mAP50 0.81", "2026-08-01T00:00:00Z"),
             rec("F2", self.k1, "lr 0.01 diverges", "2026-08-01T00:00:00Z"),
             rec("F3", self.k2, "mAP50 0.86", "2026-08-10T00:00:00Z", supersedes=["F1"]),
             rec("F4", self.k2, "lr 0.01 is fine with warmup", "2026-08-10T00:00:00Z")]
        F[0]["status"] = "superseded"
        records, n = publish.prepare(F, [{"new": "F4", "old": "F2", "relation": "disputed"}])
        self.assertEqual(n, 1)
        return records

    def test_adopt_brings_back_reviews_made_on_the_board(self):
        records = self.run_records()
        self.run_publish(records)
        ids = publish.read_json(self.W / "published.json")["ids"]
        self.svc.review_finding(ids["F2"], "rejected")
        self.svc.link_findings(ids["F4"], ids["F3"], "supersedes")
        res = self.run_publish(records)
        self.assertEqual(len(res["mismatches"]), 2)                    # not adopted: reported
        res = self.run_publish(records, adopt=True)
        self.assertEqual((sorted(res["adopted"]), res["mismatches"]), (["F2", "F3"], []))
        by = {r["id"]: r for r in records}
        self.assertEqual((by["F2"]["status"], by["F3"]["status"], by["F3"]["superseded_by"]),
                         ("rejected", "superseded", "F4"))

    def test_findings_added_on_the_board_join_the_workdir_once(self):
        records = self.run_records()
        (self.W / "issues").mkdir()
        for k in (self.k1, self.k2):
            (self.W / "issues" / f"{k}.json").write_text(json.dumps({"key": k}))
        self.run_publish(records)
        ids = publish.read_json(self.W / "published.json")["ids"]
        mine = self.svc.add_findings(self.k2, [{"kind": "result", "claim": "user correction",
                                               "quote": "user correction", "entities": ["navy"],
                                               "supersedes": [ids["F4"]]}])[0]
        other = self.mk("Not in the snapshot", labels=["navy"]).key
        self.svc.add_findings(other, [{"kind": "result", "claim": "elsewhere", "quote": "elsewhere",
                                       "entities": ["navy"]}])
        res = self.run_publish(records, adopt=True)
        self.assertEqual((sorted(res["adopted"]), res["mismatches"]), (["F4", "F5"], []))
        f5 = records[-1]
        self.assertEqual((f5["claim"], f5["source"], f5["supersedes"], f5["checks"]["tam_id"]),
                         ("user correction", self.k2, ["F4"], mine["id"]))
        self.assertEqual(publish.read_json(self.W / "published.json")["ids"]["F5"], mine["id"])
        res = self.run_publish(records, adopt=True)
        self.assertEqual((res["import"], res["adopted"], len(records)), (0, [], 5))

    def test_first_publish_preserves_statuses_and_links(self):
        res = self.run_publish(self.run_records())
        self.assertEqual((res["import"], res["mismatches"]), (4, []))
        self.assertEqual(self.board(), {"mAP50 0.81": "superseded", "lr 0.01 diverges": "current",
                                        "mAP50 0.86": "current", "lr 0.01 is fine with warmup": "current"})
        f4 = self.svc.get_finding(publish.read_json(self.W / "published.json")["ids"]["F4"])
        self.assertTrue(f4["disputed_with"])
        self.assertEqual(f4["generated_by"], "test-model run")

    def test_rerun_sends_nothing(self):
        records = self.run_records()
        self.run_publish(records)
        res = self.run_publish(records)
        self.assertEqual((res["import"], res["links"], res["mismatches"]), (0, 0, []))
        self.assertEqual(len(self.svc.list_findings(status=publish.ALL_STATUSES)), 4)

    def test_later_findings_link_to_earlier_publishes(self):
        records = self.run_records()
        self.run_publish(records)
        records.append(rec("F5", self.k2, "mAP50 0.88", "2026-08-20T00:00:00Z", supersedes=["F3"]))
        records[2]["status"] = "superseded"
        res = self.run_publish(records)
        self.assertEqual((res["import"], res["links"], res["mismatches"]), (1, 1, []))
        self.assertEqual(self.board()["mAP50 0.86"], "superseded")
        self.assertEqual(self.run_publish(records)["links"], 0)

    def test_refuses_a_board_that_already_has_the_run_unless_forced(self):
        records = self.run_records()
        self.run_publish(records)
        (self.W / "published.json").unlink()
        with self.assertRaises(SystemExit):
            self.run_publish(records)
        self.assertEqual(len(self.svc.list_findings(status=publish.ALL_STATUSES)), 4)
        self.run_publish(records, force=True)
        self.assertEqual(len(self.svc.list_findings(status=publish.ALL_STATUSES)), 8)

    def test_dry_run_sends_nothing(self):
        res = self.run_publish(self.run_records(), dry_run=True)
        self.assertEqual(res["import"], 4)
        self.assertEqual(self.svc.list_findings(status=publish.ALL_STATUSES), [])
        self.assertFalse((self.W / "published.json").exists())


import run as ki_run  # noqa: E402
from tam import digest as digest_mod  # noqa: E402


class SeedTest(unittest.TestCase):
    """TAM-868: production starts from the published pilot, under today's label names."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.pilot, self.W = self.tmp / "pilot", self.tmp / "prod"
        self.pilot.mkdir()
        (self.pilot / "findings.json").write_text(json.dumps(
            [rec("F1", "TAM-1", "a", "2026-08-01T00:00:00Z"),
             dict(rec("F2", "TAM-2", "b", "2026-08-02T00:00:00Z"), entities=["navy", "yolo2e"])]))
        (self.pilot / "calls.jsonl").write_text(
            '{"step": "TAM-1#1", "cost_usd": 0.1}\n{"step": "TAM-2#1", "error": "boom"}\n')
        self.vocab = self.tmp / "vocab.json"
        self.vocab.write_text(json.dumps({"_c": "x", "data/": ["navy"], "model/": ["yolo2e"]}))

    def test_refuses_an_unpublished_pilot(self):
        with self.assertRaises(SystemExit):
            ki_run.seed(self.W, self.pilot, self.vocab)

    def test_renames_entities_and_marks_finished_steps(self):
        (self.pilot / "published.json").write_text('{"ids": {"F1": 1, "F2": 2}, "links": []}')
        ki_run.seed(self.W, self.pilot, self.vocab)
        f = json.loads((self.W / "findings.json").read_text())
        self.assertEqual([x["entities"] for x in f], [["data/navy"], ["data/navy", "model/yolo2e"]])
        self.assertEqual(json.loads((self.W / "processed.json").read_text()), ["TAM-1#1"])
        self.assertTrue((self.W / "published.json").exists())
        with self.assertRaises(SystemExit):                 # never overwrite a live workdir
            ki_run.seed(self.W, self.pilot, self.vocab)

    def test_applies_the_links_the_pilot_was_published_with(self):
        (self.pilot / "published.json").write_text('{"ids": {"F1": 1, "F2": 2}, "links": []}')
        links = self.tmp / "links.json"
        links.write_text(json.dumps({"links": [{"new": "F2", "old": "F1", "relation": "new_supersedes_old",
                                                "valid": True, "step": "TAM-2#1"}]}))
        ki_run.seed(self.W, self.pilot, self.vocab, links=[links])
        f = {x["id"]: x["status"] for x in json.loads((self.W / "findings.json").read_text())}
        self.assertEqual(f, {"F1": "superseded", "F2": "current"})

    def test_due_steps_skip_processed_and_future(self):
        self.W.mkdir()
        (self.W / "order.json").write_text(json.dumps([
            {"key": "TAM-1", "n": 1, "settled_at": "2026-08-01T00:00:00Z"},
            {"key": "TAM-1", "n": 2, "settled_at": "2026-09-01T00:00:00Z"},
            {"key": "TAM-3", "n": 1, "settled_at": "2026-12-31T00:00:00Z"}]))
        (self.W / "processed.json").write_text('["TAM-1#1"]')
        due, pending = ki_run.due_steps(self.W, "2026-12-02T00:00:00Z")
        self.assertEqual((len(due), [f"{r['key']}#{r['n']}" for r in pending]), (2, ["TAM-1#2"]))

    def test_claude_bin_takes_the_newest_extension(self):
        for v in ("2.1.9", "2.1.334", "2.1.40"):
            b = self.tmp / ".vscode" / "extensions" / f"anthropic.claude-code-{v}-linux-x64" / \
                "resources" / "native-binary" / "claude"
            b.parent.mkdir(parents=True)
            b.write_text("#!/bin/sh\n")
            b.chmod(0o755)
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}), \
                mock.patch.object(Path, "home", return_value=self.tmp):
            os.environ.pop("TAM_KI_CLAUDE_BIN", None)
            self.assertIn("claude-code-2.1.334-", ki_run.claude_bin())


class RunDryTest(HttpMixin, TamTestCase):
    """A dry run snapshots every entity label and counts what is due, calling no model."""

    def setUp(self):
        super().setUp()
        self.config.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.token_path.write_text("run-token\n")
        self.start_api()
        env = mock.patch.dict(os.environ, {"TAM_API_URL": self.base, "TAM_API_TOKEN": self.token})
        env.start()
        self.addCleanup(env.stop)
        self.W = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.W, ignore_errors=True))

    def test_counts_settled_entity_issues_only(self):
        a = self.mk("Train", labels=["data/navy"]).key
        self.svc.add_comment(a, "mAP50 0.81", author="agent")
        self.advance_to(a, "done")
        self.mk("Unlabelled", labels=["misc"])
        b = self.mk("Open", labels=["model/yolo2e"]).key           # never settled, no comments
        args = argparse.Namespace(dry_run=True, max_run_usd=5.0, quiet_hours=24.0,
                                  model="m")
        with mock.patch.object(ki_run, "now_iso", return_value="2099-01-01T00:00:00Z"):
            r = ki_run.run(self.W, args, log=lambda *_: None)
        self.assertIsNone(r["error"])
        self.assertEqual((r["entities"], r["steps_due"], r["steps_pending"]), (2, 1, 1))
        self.assertTrue((self.W / "issues" / f"{a}.json").exists())
        self.assertTrue((self.W / "issues" / f"{b}.json").exists())


class DigestIngestTest(TamTestCase):
    def write(self, **report):
        d = self.config.data_dir / "ingest"
        d.mkdir(parents=True, exist_ok=True)
        (d / "last_run.json").write_text(json.dumps(report))

    def test_absent_report_renders_nothing(self):
        self.assertIsNone(digest_mod.ingest_report(self.config, "2026-12-02T08:00:00Z"))
        self.assertEqual(digest_mod.render_ingest(None), [])

    def test_failed_and_stale_runs_are_flagged(self):
        self.write(started_at="2026-12-02T05:15:00Z", finished_at="2026-12-02T05:20:00Z",
                   steps_done=3, steps_pending=0, cost_usd=0.25, max_run_usd=5,
                   findings_new={"current": 4, "rejected": 1}, published={"findings": 5, "links": 1},
                   error="TAM-9#2: claude exited 1")
        r = digest_mod.ingest_report(self.config, "2026-12-02T08:00:00Z")
        self.assertFalse(r["stale"])
        text = "\n".join(digest_mod.render_ingest(r))
        self.assertIn("3 step(s), $0.25 of $5.00; 4 new finding(s), 1 rejected", text)
        self.assertIn("FAILED: TAM-9#2", text)
        self.assertTrue(digest_mod.ingest_report(self.config, "2026-12-04T08:00:00Z")["stale"])

    def test_the_digest_carries_it(self):
        self.write(started_at="2026-12-02T05:15:00Z", finished_at="2026-12-02T05:20:00Z",
                   steps_done=0, cost_usd=0, max_run_usd=5, error="boom")
        payload = digest_mod.build(self.svc)
        self.assertEqual(payload["knowledge_ingest"]["error"], "boom")
        self.assertIn("knowledge ingest failed", payload["summary"])
        self.assertIn("## Knowledge ingest", digest_mod.render_markdown(payload))
