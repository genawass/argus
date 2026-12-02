"""Digest assembly, and what the WIP number is allowed to count."""

from tam import digest

from .base import TamTestCase


class DigestWipTest(TamTestCase):
    def test_wip_counts_leaf_issues_only(self):
        """A container is in_progress because its children are, not because
        anyone is working on it, so it must not consume WIP."""
        epic = self.mk("Epic")
        child = self.mk("Child", parent=epic.key)
        solo = self.mk("Standalone")
        for key in (epic.key, child.key, solo.key):
            self.advance_to(key, "in_progress")

        payload = digest.build(self.svc)

        self.assertEqual(len(payload["sections"]["in_progress"]), 3)
        self.assertEqual(payload["wip"]["count"], 2)

    def test_container_with_only_closed_children_still_excluded(self):
        """Closing the children does not turn a container back into work."""
        epic = self.mk("Epic")
        child = self.mk("Child", parent=epic.key)
        self.advance_to(epic.key, "in_progress")
        self.advance_to(child.key, "done")

        payload = digest.build(self.svc)

        self.assertEqual(payload["wip"]["count"], 0)

    def test_wip_over_limit_reflects_leaf_count(self):
        """The `over` flag follows the corrected count, not the raw one."""
        epic = self.mk("Epic")
        self.advance_to(epic.key, "in_progress")
        for n in range(self.config.wip_limit):
            child = self.mk(f"Child {n}", parent=epic.key)
            self.advance_to(child.key, "in_progress")

        payload = digest.build(self.svc)

        self.assertEqual(payload["wip"]["count"], self.config.wip_limit)
        self.assertFalse(payload["wip"]["over"])


class DigestJobsTest(TamTestCase):
    """Only jobs that ended since the last digest, on open issues, are listed (2026-12-02:
    the digest had grown to "641 job(s) stopped", every bad watch ever recorded)."""

    def watch(self, key, ref, state, scanned=True):
        from tam.core import observe
        self.svc.add_watch(key, "process", ref)
        w = next(x for x in self.svc.list_watches(key) if x["ref"] == ref)
        observe.update_watch_state(self.svc, w["id"], state)
        if scanned:
            self.svc.add_comment(key, f"[scan] process:{ref} changed running -> {state}",
                                 author="scanner")
        return w

    def test_new_open_listed_old_counted_closed_dropped(self):
        open_ = self.mk("Open")
        closed = self.mk("Closed")
        self.watch(open_.key, "old", "stopped")
        self.svc.conn.execute("UPDATE comment SET created_at = '2020-01-01T00:00:00Z'")
        self.svc.conn.execute("UPDATE watch SET created_at = '2020-01-01T00:00:00Z'")
        self.watch(open_.key, "new", "failed")
        self.watch(closed.key, "gone", "stopped")
        self.advance_to(closed.key, "done")

        new, older = digest._jobs_needing_attention(
            self.svc, self.svc.list_watches(), "2021-01-01T00:00:00Z")

        self.assertEqual([w["ref"] for w in new], ["new"])
        self.assertTrue(new[0]["ended_at"] >= "2021")
        self.assertEqual(older, 1)

    def test_unscanned_watch_dates_from_creation_and_renders(self):
        issue = self.mk("Open")
        self.watch(issue.key, "already-dead", "missing", scanned=False)

        payload = digest.build(self.svc)
        text = digest.render_markdown(payload)

        self.assertEqual(len(payload["watches_needing_attention"]), 1)
        self.assertIn("1 job(s) stopped or failed", text)
        self.assertIn("process:already-dead  ->  missing", text)


class DigestStaleTest(TamTestCase):
    """Only issues that went stale since the last digest are listed; the rest are counted."""

    def test_newly_stale_listed_older_counted(self):
        stale = [
            {"key": "A", "status": "review", "updated_at": "2026-11-24T12:00:00Z"},
            {"key": "B", "status": "review", "updated_at": "2026-11-01T00:00:00Z"},
            {"key": "C", "status": "backlog", "updated_at": "2026-10-01T00:00:00Z"},
        ]
        new, older = digest._newly_stale(stale, "2026-12-01T08:00:00Z", 7)

        self.assertEqual([i["key"] for i in new], ["A"])
        self.assertEqual(older, {"count": 2, "by_status": {"review": 1, "backlog": 1}})
        self.assertIn("2 quiet longer, already reported: ", digest._stale_older_line(older))
