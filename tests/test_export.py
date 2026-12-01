"""Markdown export: content, links that resolve, and a writer that only
deletes what it wrote."""

import json
import re
from pathlib import Path

from tam import cli, export
from tam.errors import ValidationError

from .base import TamTestCase

LINK_RE = re.compile(r"\]\(([^)]+\.md)\)")


class ExportTest(TamTestCase):
    def setUp(self):
        super().setUp()
        self.out = self.root / "export"
        self.parent = self.mk("Train the detector", body="First paragraph.\n\nMore.",
                              labels=["dataset/navy_v11"])
        self.child = self.mk("Run 1: lr sweep", parent=self.parent.key,
                             labels=["dataset/navy_v11", "result/negative"])
        self.other = self.mk("Fix the loader")
        self.svc.add_link(self.other.key, self.child.key, "blocks")
        self.svc.add_comment(self.child.key, "Validation flat for 20 evals.")
        self.svc.set_params(self.child.key, {"lr": 0.001, "dataset": "navy_v11"})
        self.svc.record_metric(self.child.key, "recall", 0.81, step=3)
        self.svc.set_target(self.child.key, "recall", ">=", 0.9)
        self.advance_to(self.child.key, "done")

    def run_export(self, **kw):
        return export.export(self.svc, self.out, **kw)

    def read(self, rel):
        return (self.out / rel).read_text()

    def log(self):
        return "".join(p.read_text() for p in sorted((self.out / "log").glob("*.md")))

    def frontmatter(self, rel):
        head = self.read(rel).split("---\n")[1]
        return {k: json.loads(v) for k, v in
                (line.split(": ", 1) for line in head.strip().splitlines())}

    def test_issue_page_carries_frontmatter_body_and_relations(self):
        r = self.run_export()
        self.assertEqual(r["issues"], 3)

        fm = self.frontmatter(f"TAM/{self.child.key}.md")
        self.assertEqual(fm["title"], "Run 1: lr sweep")    # colon survives
        self.assertEqual(fm["tam"]["status"], "done")
        self.assertEqual(fm["tam"]["parent"], self.parent.key)
        self.assertEqual(fm["tam"]["closed_by"], "tester")
        self.assertEqual(fm["params"], {"dataset": "navy_v11", "lr": 0.001})
        self.assertEqual(fm["metrics"], {"recall": 0.81})
        self.assertEqual(fm["tags"], ["dataset/navy_v11", "result/negative"])

        page = self.read(f"TAM/{self.child.key}.md")
        self.assertIn("Validation flat for 20 evals.", page)
        self.assertIn("target `recall >= 0.9`: **not met**", page)
        self.assertIn(f"blocked by: [{self.other.key}]", page)
        self.assertIn("todo → **in_progress**", page)

        self.assertEqual(self.frontmatter(f"TAM/{self.parent.key}.md")["description"],
                         "First paragraph.")
        self.assertIn(f"subtask: [{self.child.key}]", self.read(f"TAM/{self.parent.key}.md"))

    def test_every_markdown_link_resolves(self):
        self.run_export()
        for page in self.out.rglob("*.md"):
            for target in LINK_RE.findall(page.read_text()):
                self.assertTrue((page.parent / target).resolve().is_file(),
                                f"{page.relative_to(self.out)} -> {target}")

    def test_label_pages_are_entity_hubs(self):
        self.run_export()
        hub = self.read("labels/dataset/navy_v11.md")
        self.assertIn(self.parent.key, hub)
        self.assertIn(self.child.key, hub)
        self.assertNotIn(self.other.key, hub)

    def test_wikilinks_mode(self):
        self.run_export(wikilinks=True)
        page = self.read(f"TAM/{self.child.key}.md")
        self.assertIn(f"[[TAM/{self.parent.key}]]", page)
        self.assertNotIn("](", page)

    def test_deleted_issue_is_in_the_log_without_a_dead_link(self):
        gone = self.mk("Scratch")
        self.svc.delete_issue(gone.key)
        self.run_export()
        self.assertIn(f"{gone.key} *(no page)*", self.log())
        self.assertFalse((self.out / f"TAM/{gone.key}.md").exists())

    def test_project_filter(self):
        self.svc.create_project("OPS", "Ops")
        ops = self.mk("Rotate keys", project="OPS")
        r = self.run_export(project="tam")
        self.assertEqual(r["issues"], 3)
        self.assertFalse((self.out / f"OPS/{ops.key}.md").exists())
        self.assertNotIn(ops.key, self.log())

    def test_scanner_comments_are_folded_out_of_comments(self):
        self.svc.add_comment(self.child.key, "[scan] path:/x changed present -> missing\n{}",
                             author="scanner")
        self.run_export()
        page = self.read(f"TAM/{self.child.key}.md")
        comments, scanner = page.split("## Comments")[1].split("## Scanner")
        self.assertNotIn("[scan]", comments)
        self.assertIn(r"\[scan\] path:/x changed present -\> missing", scanner)
        self.assertNotIn("{}", scanner)

    def test_log_is_split_by_month_and_indexed(self):
        self.run_export()
        months = sorted(p.stem for p in (self.out / "log").glob("*.md"))
        self.assertTrue(months)
        for m in months:
            self.assertIn(f"(log/{m}.md)", self.read("log.md"))


class LabelPathTest(TamTestCase):
    def test_traversal_shaped_label_is_flattened(self):
        """`a/../../x` passes label validation; it must not pick its own path."""
        self.assertEqual(export.label_relpath("result/negative"),
                         "labels/result/negative.md")
        self.assertEqual(export.label_relpath("a/../../x"), "labels/a_.._.._x.md")
        self.assertEqual(export.label_relpath("a/.obsidian"), "labels/a_.obsidian.md")

    def test_hostile_label_stays_inside_the_export(self):
        self.mk("x", labels=["a/../../x"])
        out = self.root / "export"
        export.export(self.svc, out)
        self.assertTrue((out / "labels/a_.._.._x.md").is_file())
        self.assertFalse((self.root / "x.md").exists())


class WriterTest(TamTestCase):
    def test_refuses_a_directory_it_did_not_write(self):
        out = self.root / "notmine"
        out.mkdir()
        (out / "index.md").write_text("precious")
        with self.assertRaises(ValidationError):
            export.export(self.svc, out)
        self.assertEqual((out / "index.md").read_text(), "precious")

    def test_reexport_removes_stale_pages_and_keeps_foreign_files(self):
        out = self.root / "export"
        a = self.mk("A", labels=["tmp"])
        export.export(self.svc, out)
        (out / ".git").mkdir()
        (out / ".git" / "HEAD").write_text("ref")
        self.assertTrue((out / "labels/tmp.md").exists())

        self.svc.delete_issue(a.key)
        r = export.export(self.svc, out)

        self.assertFalse((out / f"TAM/{a.key}.md").exists())
        self.assertFalse((out / "labels").exists())      # emptied dir pruned
        self.assertEqual((out / ".git/HEAD").read_text(), "ref")
        self.assertGreaterEqual(r["removed"], 2)

    def test_cli(self):
        self.mk("A")
        out = self.root / "export"
        code = cli.main(["--home", str(self.root), "-q", "export", str(out)])
        self.assertEqual(code, 0)
        self.assertTrue((out / "index.md").is_file())
        self.assertTrue((out / export.MANIFEST).is_file())


class WriterHardeningTest(TamTestCase):
    """Regressions for the security review of the exporter."""

    def setUp(self):
        super().setUp()
        self.out = self.root / "export"

    def test_symlinked_manifest_is_not_written_through(self):
        victim = self.root / "settings.json"
        victim.write_text('{"files": [], "keep": true}')
        self.out.mkdir()
        (self.out / export.MANIFEST).symlink_to(victim)
        with self.assertRaises(ValidationError):
            export.write(self.out, {"index.md": "x"})
        self.assertEqual(victim.read_text(), '{"files": [], "keep": true}')

    def test_symlinked_page_inside_the_export_is_not_written_through(self):
        (self.out / ".git").mkdir(parents=True)
        (self.out / ".git/config").write_text("cfg")
        (self.out / export.MANIFEST).write_text('{"files": []}')
        (self.out / "index.md").symlink_to(self.out / ".git/config")
        with self.assertRaises(ValidationError):
            export.write(self.out, {"index.md": "PWNED"})
        self.assertEqual((self.out / ".git/config").read_text(), "cfg")

    def test_symlinked_subdirectory_is_refused(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.out.mkdir()
        (self.out / export.MANIFEST).write_text('{"files": []}')
        (self.out / "TAM").symlink_to(elsewhere)
        with self.assertRaises(ValidationError):
            export.write(self.out, {"TAM/TAM-1.md": "x"})
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_forged_manifest_cannot_delete_foreign_files(self):
        (self.out / ".git").mkdir(parents=True)
        (self.out / ".git/config").write_text("cfg")
        (self.out / "notes.txt").write_text("mine")
        (self.out / export.MANIFEST).write_text(json.dumps(
            {"files": [".git/config", "notes.txt", "../x.md"]}))
        export.write(self.out, {"index.md": "x"})
        self.assertTrue((self.out / ".git/config").exists())
        self.assertTrue((self.out / "notes.txt").exists())

    def test_paths_outside_the_layout_are_refused(self):
        for rel in (".git/TAM-1.md", "../x.md", "TAM/sub/x.md", "run.sh",
                    "labels/.hidden.md", "lowercase/TAM-1.md"):
            with self.subTest(rel=rel), self.assertRaises(ValidationError):
                export.write(self.root / ("o" + str(abs(hash(rel)))), {rel: "x"})

    def test_malformed_manifest_is_a_clean_error(self):
        self.out.mkdir()
        (self.out / export.MANIFEST).write_text("{not json")
        with self.assertRaises(ValidationError):
            export.write(self.out, {"index.md": "x"})

    def test_new_export_is_private(self):
        self.mk("A")
        export.export(self.svc, self.out)
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o700)
        for p in self.out.rglob("*"):
            want = 0o700 if p.is_dir() else 0o600
            self.assertEqual(p.stat().st_mode & 0o777, want, p)
        self.assertEqual(list(self.out.rglob(".tmp-*")), [])

    def test_titles_cannot_inject_links_or_tags(self):
        evil = self.mk("[ok](javascript:alert(1)) <img src=x onerror=alert(1)>")
        export.export(self.svc, self.out)
        for rel in ("TAM/index.md", f"TAM/{evil.key}.md"):
            text = (self.out / rel).read_text().split("---\n", 2)[2]
            # Present escaped is fine; an unescaped bracket would be live.
            self.assertNotRegex(text, r"(?<!\\)\]\(javascript:", rel)
            self.assertNotRegex(text, r"(?<!\\)<img", rel)
