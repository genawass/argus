"""Knowledge lint (TAM-860): each check, and the navy replay that motivated it."""

from datetime import datetime, timedelta, timezone

from tam import digest, lint

from .base import TamTestCase

ROOT = "/data/detection"
ROOTS = {"/workspace/data/detection": ROOT, "": ROOT}
FIXED = f"{ROOT}/navy_v6_fixed"
OLD = f"{ROOT}/navy_v6"


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# Issues and events in these tests are stamped with the real clock, so "now" for
# the lint has to follow it: a fixed date goes stale the day it is reached.
AS_OF = ago(-1)


class FakeFS:
    def __init__(self, present=(), deprecated=()):
        self.present, self.deprecated = set(present), set(deprecated)

    def exists(self, path):
        return any(path == p or path.startswith(p + "/") for p in self.present)

    def marked_deprecated(self, directory):
        return directory in self.deprecated


def f(claim, quote=None, kind="result", entities=("navy",)):
    return {"kind": kind, "claim": claim, "quote": quote or claim, "entities": list(entities)}


def at(conn, table, when, where="1=1", args=()):
    conn.execute(f"UPDATE {table} SET {'at' if table in ('metric', 'param', 'event') else 'created_at'}=? "
                 f"WHERE {where}", (when, *args))


class FindingsLintTest(TamTestCase):
    def lint(self, **kw):
        return lint.findings_lint(self.svc.conn, kw.pop("as_of", AS_OF), **kw)

    def setUp(self):
        super().setUp()
        self.a = self.mk("Train navy", labels=["navy"]).key
        self.advance_to(self.a, "done")

    def add(self, finding, key=None, observed="2026-11-01T00:00:00Z"):
        return self.svc.add_findings(key or self.a, [finding], observed_at=observed)[0]

    def test_source_reopened_or_cancelled_after_the_finding(self):
        x = self.add(f("mAP50 0.857"))
        self.svc.transition(self.a, "in_progress", reason="re-run on fixed labels")
        hit = self.lint()["source_reopened"]
        self.assertEqual([(h["finding"], h["from"], h["to"]) for h in hit],
                         [(x["id"], "done", "in_progress")])
        # As of before the reopen, nothing to say.
        self.assertEqual(self.lint(as_of="2026-11-15T00:00:00Z")["source_reopened"], [])

    def test_metric_moved_when_a_newer_value_matches_no_claimed_number(self):
        self.svc.record_metric(self.a, "mAP50", 0.8572)          # what the finding quotes
        at(self.svc.conn, "metric", "2026-10-01T00:00:00Z")
        x = self.add(f("Best mAP50 0.857 at epoch 154"))
        self.svc.record_metric(self.a, "mAP50", 0.857)           # re-recorded, same value
        self.assertEqual(self.lint()["metric_moved"], [])
        self.svc.record_metric(self.a, "mAP50", 0.8811)
        hit = self.lint()["metric_moved"]
        self.assertEqual([(h["finding"], h["metric"], h["value"]) for h in hit],
                         [(x["id"], "mAP50", 0.8811)])

    def test_unquoted_series_and_training_curves_are_ignored(self):
        self.add(f("Best mAP50 0.857"))
        self.svc.record_metric(self.a, "mAP50", 0.9)             # finding never quoted this series
        self.svc.record_metric(self.a, "mAP50", 0.7, step=3)     # an epoch, not a summary
        self.assertEqual(self.lint()["metric_moved"], [])

    def test_percentages_and_precision_compare_either_way(self):
        self.assertTrue(lint._same(0.336, "33.6"))
        self.assertTrue(lint._same(0.348, "0.34848"))
        self.assertFalse(lint._same(0.336, "0.35"))

    def test_metric_older_than_the_finding_or_not_named_is_ignored(self):
        self.svc.record_metric(self.a, "mAP50", 0.5)
        at(self.svc.conn, "metric", "2026-10-01T00:00:00Z")
        self.add(f("Best mAP50 0.857"))
        self.svc.record_metric(self.a, "recall", 0.1)             # not in the claim
        self.assertEqual(self.lint()["metric_moved"], [])

    def test_entity_behind_lists_issues_closed_since_its_newest_finding(self):
        self.svc.conn.execute("UPDATE issue SET closed_at='2026-10-01T00:00:00Z' WHERE key=?", (self.a,))
        self.add(f("old result"))
        b = self.mk("Later navy run", labels=["navy"]).key
        self.advance_to(b, "done")
        hit = self.lint()["entity_behind"]
        self.assertEqual([(h["entity"], h["issues"]) for h in hit], [("navy", [b])])

    def test_unverified_shown_lists_what_open_issues_are_handed(self):
        old = self.add(f("navy fact"))
        checked = self.add(f("navy checked"))
        self.svc.review_finding(checked["id"], "verified")
        reader = self.mk("Open navy work", labels=["navy"]).key
        closed = self.mk("Closed navy work", labels=["navy"]).key
        self.advance_to(closed, "done")
        res = lint.run(self.svc, as_of=AS_OF)["findings"]
        self.assertEqual([(x["finding"], x["shown_on"]) for x in res["unverified_shown"]],
                         [(old["id"], [reader])])
        self.assertEqual(res["unverified_shown_total"], 1)
        self.assertIn("1 unverified finding(s) shown on open issues; most shown: "
                      f"F{old['id']} (1)", "\n".join(lint.render(lint.run(self.svc, as_of=AS_OF))))

    def test_disputed_pairs_wait_until_one_side_is_reviewed(self):
        x, y = self.add(f("a 0.5")), self.add(f("b 0.6"))
        self.svc.link_findings(y["id"], x["id"], "disputed", reason="different splits")
        self.assertEqual(len(self.lint()["disputed"]), 1)
        self.svc.conn.execute("UPDATE finding SET verified_at='2999-01-01T00:00:00Z' WHERE id=?", (x["id"],))
        self.assertEqual(self.lint()["disputed"], [])

    def test_missing_findings_schema_is_silent(self):
        for t in ("finding_link", "finding_entity", "finding"):
            self.svc.conn.execute(f"DROP TABLE {t}")
        self.assertIsNone(self.lint())


class ProvenanceTest(TamTestCase):
    def setUp(self):
        super().setUp()
        self.config.dataset_roots = ROOTS
        self.config.datasets = {"navy": {"canonical": FIXED, "since": "2026-08-20T00:00:00Z",
                                         "source": "TAM-86", "sha256": "abc"}}

    def run_(self, as_of=AS_OF, fs=None):
        fs = fs or FakeFS(present=[FIXED, OLD])
        return lint.run(self.svc, as_of=as_of, fs=fs)["provenance"]

    def checks(self, flags):
        return sorted((x["check"], x.get("issue") or x.get("entity")) for x in flags)

    def run_on(self, value, labels=("navy",), name="dataset"):
        key = self.mk("run", labels=list(labels)).key
        self.svc.set_params(key, {name: value})
        return key

    def test_resolve_maps_container_relative_and_host_paths(self):
        self.assertEqual(lint.resolve("navy_v6/data.yaml", ROOTS), (f"{OLD}/data.yaml", OLD))
        self.assertEqual(lint.resolve("/workspace/data/detection/navy_v6_fixed/a.yaml", ROOTS),
                         (f"{FIXED}/a.yaml", FIXED))
        self.assertEqual(lint.resolve(f"{FIXED}/labels", ROOTS), (f"{FIXED}/labels", FIXED))
        self.assertEqual(lint.resolve("/elsewhere/x", ROOTS), ("/elsewhere/x", None))

    def test_canonical_run_on_a_healthy_disk_is_clean(self):
        self.run_on("navy_v6_fixed/data.yaml")
        self.assertEqual(self.run_(), [])

    def test_canonical_missing(self):
        self.assertEqual(self.checks(self.run_(fs=FakeFS(present=[OLD]))),
                         [("canonical_missing", "navy")])

    def test_run_path_missing(self):
        k = self.run_on(f"{ROOT}/other_set/data.yaml", labels=("misc",))
        n = self.run_on("navy_v6_gone/data.yaml")                # registered entity, relative
        self.assertIn(("path_missing", k), self.checks(self.run_()))
        self.assertIn(("not_canonical", n), self.checks(self.run_()))

    def test_unknown_location_or_non_path_values_are_not_guessed(self):
        self.run_on("other_set/data.yaml", labels=("misc",))     # may be node-local
        self.run_on("/workspace/data/detection/coco/coco.yaml", labels=("misc",))
        self.run_on("NUDT train (80 seq)", labels=("navy",))
        self.run_on("controlled-v0.4, controlled-v0.5", labels=("navy",), name="datasets")
        self.assertEqual(self.run_(), [])

    def test_not_canonical_after_the_registration_date_only(self):
        k = self.run_on("navy_v6/data.yaml")
        self.assertEqual(self.checks(self.run_()), [("not_canonical", k)])
        at(self.svc.conn, "param", "2026-08-01T00:00:00Z")
        self.assertEqual(self.run_(as_of="2026-08-02T00:00:00Z"), [])

    def test_allowed_copies_are_not_flagged(self):
        self.config.datasets["navy"]["allowed"] = ["navy_v6"]
        self.run_on("navy_v6/data.yaml")
        self.assertEqual(self.run_(), [])

    def test_deprecated_by_name_marker_or_registry(self):
        dep = f"{ROOT}/navy_v6_prefix_deprecated"
        a = self.run_on("navy_v6_prefix_deprecated/data.yaml", labels=("misc",))
        b = self.run_on("navy_v6/data.yaml", labels=("misc",))
        fs = FakeFS(present=[FIXED, OLD, dep], deprecated=[OLD])
        self.assertEqual(self.checks(self.run_(fs=fs)), [("deprecated", a), ("deprecated", b)])

    def test_fingerprint_mismatch(self):
        k = self.run_on("abc", name="dataset_sha256")
        self.assertEqual(self.run_(), [])
        self.svc.set_params(k, {"dataset_sha256": "def"})
        self.assertEqual(self.checks(self.run_()), [("fingerprint", k)])

    def test_non_dataset_params_are_ignored(self):
        self.run_on("navy_v6/weights.pt", name="weights")
        self.run_on("/nfs/slurm_logs/x.out", name="log")
        self.assertEqual(self.run_(), [])

    def test_long_closed_runs_are_out_of_scope(self):
        k = self.run_on("gone/data.yaml", labels=("misc",))
        self.advance_to(k, "done")
        self.svc.conn.execute("UPDATE event SET at='2026-01-01T00:00:00Z' WHERE issue_key=?", (k,))
        self.assertEqual(self.run_(), [])


class NavyReplayTest(TamTestCase):
    """TAM-846 in miniature: what the lint would have said on 2026-11-09.

    TAM-86 made `_fixed` canonical on 2026-08-20; later navy runs kept citing
    the old directory; on 2026-11-05 both copies were deleted, and on 2026-11-09
    only the pre-fix copy came back.
    """

    def setUp(self):
        super().setUp()
        self.config.dataset_roots = ROOTS
        self.config.datasets = {"navy": {"canonical": FIXED, "since": "2026-08-20T10:20:47Z",
                                         "source": "TAM-86"}}
        self.run = self.mk("YOLO2E navy NIR", labels=["navy", "yolo2e"]).key
        self.svc.set_params(self.run, {"dataset": "/workspace/data/detection/navy_v6/data_nir_v6.yaml"})
        self.svc.conn.execute("UPDATE param SET at='2026-08-30T15:09:41Z'")
        self.svc.conn.execute("UPDATE issue SET created_at='2026-08-30T15:00:00Z'")

    def test_the_nov_9_restore_is_flagged(self):
        fs = FakeFS(present=[OLD])                    # disk after the 2026-11-09 restore
        flags = lint.run(self.svc, as_of="2026-11-09", fs=fs)["provenance"]
        got = {(x["check"], x.get("issue") or x.get("entity")) for x in flags}
        self.assertIn(("canonical_missing", "navy"), got)
        self.assertIn(("not_canonical", self.run), got)

    def test_the_digest_shows_both_sections(self):
        self.svc.add_findings(self.run, [f("navy NIR mAP50 0.81")], observed_at="2026-09-01T00:00:00Z")
        self.svc.link_findings(
            self.svc.add_findings(self.run, [f("navy NIR mAP50 0.79")])[0]["id"], 1, "disputed")
        fs = FakeFS(present=[OLD])
        payload = digest.build(self.svc, "2026-11-09")
        payload["knowledge_lint"] = lint.run(self.svc, as_of="2026-11-09", fs=fs)
        text = digest.render_markdown({**payload, "summary": digest._summary(payload)})
        self.assertIn("## Knowledge lint", text)
        self.assertIn("## Dataset provenance", text)
        self.assertIn("canonical_missing", text)
        self.assertIn("dataset provenance flag", digest._summary(payload))


class FingerprintTest(TamTestCase):
    def test_changes_with_label_content_and_layout_not_mtime(self):
        import importlib.util, os
        spec = importlib.util.spec_from_file_location(
            "dataset_fingerprint", os.path.join(os.path.dirname(__file__), "..", "tools", "dataset_fingerprint.py"))
        fp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fp)
        d = self.root / "ds"
        (d / "labels" / "train").mkdir(parents=True)
        (d / "images").mkdir()
        (d / "labels" / "train" / "a.txt").write_text("0 0.5 0.5 0.1 0.1\n")
        (d / "images" / "a.jpg").write_bytes(b"x")
        first, n = fp.fingerprint(str(d))
        self.assertEqual(n, 1)
        os.utime(d / "labels" / "train" / "a.txt", (0, 0))
        (d / "images" / "a.jpg").write_bytes(b"y")
        self.assertEqual(fp.fingerprint(str(d))[0], first)
        (d / "labels" / "train" / "a.txt").write_text("1 0.5 0.5 0.1 0.1\n")
        self.assertNotEqual(fp.fingerprint(str(d))[0], first)
        (d / "labels" / "train" / "a.txt").write_text("0 0.5 0.5 0.1 0.1\n")
        (d / "labels" / "train" / "a.txt").rename(d / "labels" / "train" / "b.txt")
        self.assertNotEqual(fp.fingerprint(str(d))[0], first)
