"""Behavioral regressions for the September 2026 memory/doctrine audit.

Run: python3 -m unittest discover -s tests -v
All writes, commits, LFS objects, and hook installations use temporary fixtures.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import memory_provenance as provenance
import recover_session_jsonl as recovery
from install_memory_system import install
from memory_hooks import relevant_commit, short_term_due
from nightcap_memory import index_status, markdown_path
from session_refine import select_snapshot

LOCAL = "11111111-1111-4111-8111-111111111111"
FOREIGN = "22222222-2222-4222-8222-222222222222"


def memory(sid=LOCAL, nested=False, extra=""):
    metadata = f"metadata:\n  originSessionId: {sid}\n" if nested else f"originSessionId: {sid}\n"
    return ("---\nname: fixture\n" + metadata + extra + "---\nFixture body\n").encode()


class Fixtures(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nightcap-regression-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.record = self.base / "record"
        self.mem = self.record / "memory"
        self.mem.mkdir(parents=True)
        self.env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "NIGHTCAP_MEMORY_DIR": str(self.mem),
            "PYTHONDONTWRITEBYTECODE": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.git("init", "-q", "-b", "_session")
        self.git("config", "user.name", "Nightcap fixture")
        self.git("config", "user.email", "fixture@localhost")
        self.git("config", "commit.gpgsign", "false")
        (self.record / f"{LOCAL}.jsonl").write_text('{}\n')
        (self.mem / "MEMORY.md").write_text('[Topic](MEMORY-topic.md)\n')
        (self.mem / "MEMORY-topic.md").write_text('[Fixture](feedback_fixture.md)\n')

    def git(self, *args, check=True):
        result = subprocess.run(["git", "-C", str(self.record), *args], capture_output=True)
        if check and result.returncode:
            self.fail(result.stderr.decode(errors="replace"))
        return result

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "-qm", "Fixture state")

    def guard(self, persist=False):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return provenance.check(self.record, persist=persist)


class ProvenanceTests(Fixtures):
    def test_top_level_and_nested_supported(self):
        for nested in (False, True):
            self.assertEqual(provenance.provenance(memory(nested=nested))["originSessionId"], LOCAL)

    def test_staged_missing_malformed_foreign_and_conflicts_rejected(self):
        self.commit()
        examples = [b"No frontmatter\n", b"---\ndescription: x: invalid\n---\n",
            memory(FOREIGN), memory(extra=f"metadata:\n  originSessionId: {FOREIGN}\n"),
            memory(extra=f"originSessionId: {FOREIGN}\n")]
        for data in examples:
            with self.subTest(data=data):
                (self.mem / "feedback_new.md").write_bytes(data)
                self.git("add", "memory/feedback_new.md")
                self.assertEqual(self.guard(), 1)

    def test_every_edited_legacy_memory_must_validate(self):
        path = self.mem / "feedback_legacy.md"
        path.write_text("---\nname: old\n---\nOld body\n")
        self.commit()
        path.write_text(path.read_text() + "Edited body\n")
        self.git("add", "memory/feedback_legacy.md")
        self.assertEqual(self.guard(), 1)
        path.write_bytes(memory(nested=True))
        self.git("add", "memory/feedback_legacy.md")
        self.assertEqual(self.guard(), 0)

    def test_legacy_sentinel_only_unfreezes_a_pre_existing_unprovenanced_memory(self):
        """The sentinel asserts 'origin unknown', and the claim is checked against Git history."""
        sentinel = provenance.LEGACY_SENTINEL
        legacy = self.mem / "feedback_legacy.md"
        legacy.write_text("---\nname: old\n---\nOld body\n")
        self.commit()

        # Accepted: the file really is committed without provenance, so the claim is true.
        legacy.write_bytes(memory(sid=sentinel, extra="description: pre-guard\n"))
        self.git("add", "memory/feedback_legacy.md")
        self.assertEqual(self.guard(), 0)

        # Rejected: a BRAND-NEW file is absent from HEAD, so it cannot skip provenance this way.
        fresh = self.mem / "feedback_fresh.md"
        fresh.write_bytes(memory(sid=sentinel))
        self.git("add", "memory/feedback_fresh.md")
        self.assertEqual(self.guard(), 1)
        self.git("rm", "-q", "--cached", "memory/feedback_fresh.md")
        fresh.unlink()

        # Rejected: a memory that already carries a real session id cannot downgrade to the sentinel.
        provenanced = self.mem / "feedback_provenanced.md"
        provenanced.write_bytes(memory())
        self.commit()
        provenanced.write_bytes(memory(sid=sentinel))
        self.git("add", "memory/feedback_provenanced.md")
        self.assertEqual(self.guard(), 1)

    def test_legacy_sentinel_never_becomes_an_allowed_session_id(self):
        """It must not launder a foreign memory by entering the registry as evidence."""
        sentinel = provenance.LEGACY_SENTINEL
        legacy = self.mem / "feedback_legacy.md"
        legacy.write_text("---\nname: old\n---\nOld body\n")
        self.commit()
        legacy.write_bytes(memory(sid=sentinel))
        self.git("add", "memory/feedback_legacy.md")
        self.assertEqual(self.guard(persist=True), 0)
        self.commit()
        self.assertNotIn(sentinel, provenance.committed_ids(self.record))
        self.assertNotIn(sentinel, (self.record / ".provenance/registry").read_text())
        # And a foreign id is still rejected afterwards, so nothing was widened.
        (self.mem / "feedback_foreign.md").write_bytes(memory(FOREIGN))
        self.git("add", "memory/feedback_foreign.md")
        self.assertEqual(self.guard(), 1)

    def test_explicit_cross_project_move_needs_boolean_and_reason(self):
        self.commit()
        path = self.mem / "feedback_import.md"
        for extra, expected in [("cross-project-move: true\n", 1),
            ('cross-project-move: "true"\nreason: deliberate import\n', 1),
            ("cross-project-move: true\nreason: deliberate import\n", 0)]:
            path.write_bytes(memory(FOREIGN, extra=extra))
            self.git("add", "memory/feedback_import.md")
            self.assertEqual(self.guard(), expected)

    def test_tier_indexes_need_no_frontmatter(self):
        self.commit()
        (self.mem / "SHORT-TERM.md").write_text("- [Item](short-term/st_x.md) — expires 2026-10-15\n")
        self.git("add", "memory/SHORT-TERM.md")
        self.assertEqual(self.guard(), 0)
        (self.mem / "short-term").mkdir()
        (self.mem / "short-term/README.md").write_text("# Short-term memory\n")
        self.git("add", "memory/short-term/README.md")
        self.assertEqual(self.guard(), 0)
        (self.mem / "short-term/st_x.md").write_text("no frontmatter\n")
        self.git("add", "memory/short-term/st_x.md")
        self.assertNotEqual(self.guard(), 0)

    def test_checks_index_not_unstaged_worktree(self):
        self.commit()
        path = self.mem / "feedback_new.md"
        path.write_bytes(memory())
        self.git("add", "memory/feedback_new.md")
        path.write_bytes(memory(FOREIGN))
        self.assertEqual(self.guard(), 0)

    def test_installed_guard_retains_lfs_hooks_and_registry_survives_gc(self):
        prior = self.record / ".git/hooks/pre-commit"
        prior.write_text("#!/bin/sh\nprintf ran > previous-hook-ran\n")
        prior.chmod(0o755)
        lfs = self.record / ".git/hooks/pre-push"
        lfs.write_text("#!/bin/sh\nexit 0\n")
        old_lfs = lfs.read_bytes()
        user = self.base / "user.json"
        user.write_text(json.dumps({"permissions": {"allow": ["Read"]}}))
        project = self.base / "project.json"
        first = install(ROOT, self.mem, user, project)
        second = install(ROOT, self.mem, user, project)
        self.assertTrue(first["changed_paths"])
        self.assertTrue(Path(first["backup_dir"]).is_relative_to(self.record / ".git"))
        self.assertEqual(second["changed_paths"], [])
        self.assertEqual(json.loads(user.read_text())["permissions"], {"allow": ["Read"]})
        self.assertEqual(lfs.read_bytes(), old_lfs)
        (self.mem / "feedback_fixture.md").write_bytes(memory())
        self.commit()
        self.assertTrue((self.record / "previous-hook-ran").exists())
        self.assertIn(LOCAL, self.git("show", "HEAD:.provenance/registry").stdout.decode())
        (self.record / f"{LOCAL}.jsonl").unlink()
        (self.mem / "feedback_second.md").write_bytes(memory(nested=True))
        self.git("add", "memory/feedback_second.md")
        self.assertEqual(self.guard(), 0)
        (self.record / ".provenance/registry").write_text("")
        self.git("add", ".provenance/registry")
        self.assertEqual(self.guard(), 1)

    def test_memory_symlink_rejected(self):
        self.commit()
        outside = self.base / "outside.md"
        outside.write_bytes(memory())
        (self.mem / "feedback_alias.md").symlink_to(outside)
        self.git("add", "memory/feedback_alias.md")
        self.assertEqual(self.guard(), 1)

    def test_memory_replaced_by_symlink_rejected(self):
        path = self.mem / "feedback_existing.md"
        path.write_bytes(memory())
        self.commit()
        outside = self.base / "outside.md"
        outside.write_bytes(memory())
        path.unlink()
        path.symlink_to(outside)
        self.git("add", "memory/feedback_existing.md")
        self.assertEqual(self.guard(), 1)

    def test_installer_repairs_hook_execute_bit(self):
        user = self.base / "user.json"
        project = self.base / "project.json"
        result = install(ROOT, self.mem, user, project)
        hook = Path(result["pre_commit"])
        hook.chmod(0o644)
        repaired = install(ROOT, self.mem, user, project)
        self.assertIn(str(hook), repaired["changed_paths"])
        self.assertTrue(os.access(hook, os.X_OK))

    def test_malformed_import_is_not_local_registry_evidence(self):
        (self.mem / "feedback_import.md").write_bytes(memory(FOREIGN,
            extra="cross-project-move: true\nreason: x: malformed YAML\n"))
        self.commit()
        self.assertNotIn(FOREIGN, provenance.committed_ids(self.record))

    def test_nested_memory_cannot_bypass_guard(self):
        self.commit()
        directory = self.mem / "nested"
        directory.mkdir()
        (directory / "feedback_invalid.md").write_text("missing provenance\n")
        self.git("add", "memory/nested/feedback_invalid.md")
        self.assertEqual(self.guard(), 1)


class IndexHealthTests(Fixtures):
    def test_oversize_warns_before_the_limit_and_uses_the_right_limit_per_file(self):
        from nightcap_memory import index_sizes, ROOT_INDEX_LIMIT, TOPIC_INDEX_LIMIT
        # The root index loads whole at 24 KB; topic files get 30 KB. A file under the warn
        # threshold must stay silent, or the signal is worthless.
        (self.mem / "MEMORY.md").write_text("x" * 100)
        (self.mem / "MEMORY-topic.md").write_text("y" * 100)
        self.assertEqual(index_sizes(self.mem), [])

        (self.mem / "MEMORY.md").write_text("x" * int(ROOT_INDEX_LIMIT * 0.9))
        report = {r["name"]: r for r in index_sizes(self.mem)}
        self.assertIn("MEMORY.md", report)
        self.assertFalse(report["MEMORY.md"]["over"])
        self.assertEqual(report["MEMORY.md"]["limit"], ROOT_INDEX_LIMIT)

        (self.mem / "MEMORY.md").write_text("x" * (ROOT_INDEX_LIMIT + 1))
        self.assertTrue({r["name"]: r for r in index_sizes(self.mem)}["MEMORY.md"]["over"])

        # The SAME byte count is over for the root index and silent for a topic file, because the
        # topic limit is higher and that size is below even its warn threshold.
        (self.mem / "MEMORY-topic.md").write_text("y" * (ROOT_INDEX_LIMIT + 1))
        report = {r["name"]: r for r in index_sizes(self.mem)}
        self.assertTrue(report["MEMORY.md"]["over"])
        self.assertNotIn("MEMORY-topic.md", report)
        # Taken to 90% of ITS limit, the topic file warns without being over.
        (self.mem / "MEMORY-topic.md").write_text("y" * int(TOPIC_INDEX_LIMIT * 0.9))
        topic = {r["name"]: r for r in index_sizes(self.mem)}["MEMORY-topic.md"]
        self.assertEqual(topic["limit"], TOPIC_INDEX_LIMIT)
        self.assertFalse(topic["over"])

    def test_missing_targets_catches_renames_but_not_prose_mentions(self):
        from nightcap_memory import index_missing_targets
        (self.mem / "feedback_present.md").write_bytes(memory())
        (self.mem / "MEMORY-topic.md").write_text(
            # A real link to a real file: silent.
            "- [Present](feedback_present.md) fine\n"
            # Prose naming files that do not exist here must NOT be flagged -- indexes legitimately
            # mention CLAUDE.md and README.md, and matching bare names manufactures failures.
            "- CLAUDE.md and README.md and feedback_never_existed.md are discussed in prose\n")
        self.assertEqual(index_missing_targets(self.mem), [])

        # A link whose target was renamed away IS flagged.
        (self.mem / "MEMORY-topic.md").write_text("- [Gone](feedback_renamed_away.md)\n")
        found = index_missing_targets(self.mem)
        self.assertEqual([m["target"] for m in found], ["feedback_renamed_away.md"])

        # A link escaping the memory root is refused rather than followed.
        (self.mem / "MEMORY-topic.md").write_text("- [Escape](../../etc/passwd.md)\n")
        self.assertEqual([m["reason"] for m in index_missing_targets(self.mem)], ["escapes the memory root"])

    def test_tier_subdirectory_links_resolve(self):
        from nightcap_memory import index_missing_targets
        # Fixtures' MEMORY-topic.md links feedback_fixture.md without creating it; create it so this
        # test asserts the tier path and not the fixture's pre-existing dangling link.
        (self.mem / "feedback_fixture.md").write_bytes(memory())
        (self.mem / "short-term").mkdir(exist_ok=True)
        (self.mem / "short-term" / "st_live.md").write_bytes(memory())
        (self.mem / "SHORT-TERM.md").write_text("- [Live](short-term/st_live.md)\n")
        self.assertEqual(index_missing_targets(self.mem), [])

    def test_status_reports_both_without_acting(self):
        before = sorted(p.name for p in self.mem.iterdir())
        (self.mem / "MEMORY-topic.md").write_text("- [Gone](feedback_absent.md)\n" + "z" * 29000)
        from nightcap_memory import index_status
        s = index_status(self.mem)
        self.assertTrue(s["oversize"])
        self.assertTrue(s["missing_targets"])
        # Report-only: the check must never rewrite or split an index.
        self.assertEqual(sorted(p.name for p in self.mem.iterdir()),
                         sorted(before + ["MEMORY-topic.md"]) if "MEMORY-topic.md" not in before else before)


class HookTests(Fixtures):
    def test_preserved_copy_detects_drift_and_missing_originals(self):
        """A backup is only trustworthy at the moment it was last compared."""
        from nightcap_memory import preserved_copy_status
        import json as _json
        live = Path(self.record) / "live"
        live.mkdir()
        orig = live / "doc.md"
        orig.write_text("v1\n", encoding="utf-8")
        hand = Path(self.record) / "handoffs" / "set-a"
        hand.mkdir(parents=True)
        (hand / "doc.md").write_text("v1\n", encoding="utf-8")
        (hand / "manifest.json").write_text(
            _json.dumps({"copies": {"doc.md": str(orig)}}), encoding="utf-8")

        # identical -> clean
        s = preserved_copy_status()
        self.assertEqual(s["checked"], 1)
        self.assertEqual(s["drifted"], [])
        self.assertEqual(s["errors"], [])

        # original gains a correction the copy lacks -> drift, which is the real failure
        orig.write_text("v1\nv2 correction\n", encoding="utf-8")
        s = preserved_copy_status()
        self.assertEqual(len(s["drifted"]), 1)
        self.assertEqual(s["drifted"][0]["copy"], "doc.md")
        self.assertTrue(any("drifted" in e for e in s["errors"]))

        # original gone -> reported separately, NOT as drift: the copy may be all that is left
        orig.unlink()
        s = preserved_copy_status()
        self.assertEqual(s["drifted"], [])
        self.assertEqual(len(s["missing_original"]), 1)

    def test_preserved_copy_is_silent_without_handoffs(self):
        from nightcap_memory import preserved_copy_status
        s = preserved_copy_status()
        self.assertEqual(s["checked"], 0)
        self.assertEqual(s["errors"], [])

    def test_recovery_adoption_flags_only_the_uncited_file(self):
        """Recovery is find, extract, ADOPT: an extracted file nothing points at is lost."""
        from nightcap_memory import recovery_adoption_status
        rec = Path(self.record) / "recovered"
        rec.mkdir()
        (rec / "adopted_one.md").write_text("---\nname: adopted_one\n---\nbody\n", encoding="utf-8")
        (rec / "cited_one.md").write_text("---\nname: cited_one\n---\nbody\n", encoding="utf-8")
        (rec / "orphan_one.md").write_text("---\nname: orphan_one\n---\nbody\n", encoding="utf-8")

        # adopted: a canonical memory of that exact filename exists
        (self.mem / "adopted_one.md").write_bytes(memory())
        # cited: some canonical file mentions the name, without the file existing
        (self.mem / "MEMORY.md").write_text("- see cited_one for context\n", encoding="utf-8")

        status = recovery_adoption_status(recovery=rec)
        self.assertTrue(status["present"])
        self.assertIn("adopted_one", status["adopted"])
        self.assertIn("cited_one", status["cited"])
        self.assertEqual(status["orphaned"], ["orphan_one"])
        self.assertTrue(any("orphan_one" in e for e in status["errors"]))

        # citing the orphan clears it -- visibility is the property that matters
        (self.mem / "MEMORY.md").write_text(
            "- see cited_one and orphan_one\n", encoding="utf-8")
        self.assertEqual(recovery_adoption_status(recovery=rec)["orphaned"], [])

    def test_recovery_adoption_is_silent_without_a_recovery_dir(self):
        """No recovery directory is the normal case and must not raise or warn."""
        from nightcap_memory import recovery_adoption_status
        status = recovery_adoption_status(recovery=Path(self.record) / "does-not-exist")
        self.assertFalse(status["present"])
        self.assertEqual(status["errors"], [])
        self.assertEqual(status["orphaned"], [])

    def test_record_layer_detects_missing_transcript_lfs_pattern(self):
        """The 2026-09-10 regression: .gitattributes deleted, *.jsonl silently committed raw."""
        from nightcap_memory import record_layer_status
        attributes = self.record / ".gitattributes"

        # absent entirely -- the state that persisted for eight weeks
        self.assertFalse(attributes.exists())
        status = record_layer_status()
        self.assertFalse(status["lfs_pattern"])
        self.assertTrue(status["errors"])

        # present but without the transcript pattern -- the same failure, less obvious
        attributes.write_text("*.md diff=markdown\n", encoding="utf-8")
        status = record_layer_status()
        self.assertFalse(status["lfs_pattern"])
        self.assertTrue(any("filter=lfs" in e for e in status["errors"]))

        # the restored line
        attributes.write_text("*.jsonl filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
        status = record_layer_status()
        self.assertTrue(status["lfs_pattern"])
        self.assertEqual(status["errors"], [])

    def test_record_layer_counts_sibling_dirs_holding_loose_transcripts(self):
        """Transcripts in a project dir with no .git have no remote, provenance or backup."""
        from nightcap_memory import record_layer_status
        (self.record / ".gitattributes").write_text(
            "*.jsonl filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")

        sibling = self.record.parent / "-tmp-project-without-a-repo"
        sibling.mkdir()
        (sibling / "a.jsonl").write_text('{"x":1}\n', encoding="utf-8")
        (sibling / "b.jsonl").write_text('{"x":2}\n', encoding="utf-8")
        found = {d["dir"]: d for d in record_layer_status()["unrepoed_siblings"]}
        self.assertIn(sibling.name, found)
        self.assertEqual(found[sibling.name]["transcripts"], 2)
        self.assertGreater(found[sibling.name]["bytes"], 0)

        # a sibling that IS a checkout is not flagged -- it has its own record layer
        (sibling / ".git").mkdir()
        self.assertNotIn(sibling.name,
                         {d["dir"] for d in record_layer_status()["unrepoed_siblings"]})

    def test_topic_indexes_and_missing_root(self):
        (self.mem / "feedback_fixture.md").write_bytes(memory())
        self.assertEqual(index_status()["unindexed"], [])
        (self.mem / "MEMORY.md").unlink()
        self.assertTrue(index_status()["errors"])

    def test_commit_targets_include_git_C_cd_and_record_cwd(self):
        for cwd, command in [(ROOT, "git commit -m fixture"),
            (self.base, f'git -C "{self.record}" commit -m fixture'),
            (self.record, "git commit -m fixture"),
            (self.base, f'cd "{ROOT}" && git -c user.name=Fixture commit -m fixture')]:
            self.assertTrue(relevant_commit({"tool_name": "Bash", "cwd": str(cwd),
                "tool_input": {"command": command}}), command)
        self.assertFalse(relevant_commit({"tool_name": "Bash", "cwd": str(self.base),
            "tool_input": {"command": "git log --grep commit"}}))

    def test_advisory_uses_context_and_override(self):
        (self.mem / "feedback_unindexed.md").write_bytes(memory())
        payload = {"tool_name": "Bash", "cwd": str(self.record), "tool_input": {"command": "git commit"}}
        result = subprocess.run(["bash", str(ROOT / ".claude/hooks/pre-tool-use-memory-index-check.sh")],
            input=json.dumps(payload), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "PreToolUse")
        self.assertIn("feedback_unindexed.md", context["additionalContext"])
        self.assertIn(str(self.mem), context["additionalContext"])

    def test_doctrine_refreshes_all_session_boundaries(self):
        for source in ("startup", "resume", "clear", "compact", "fork"):
            result = subprocess.run(["bash", str(ROOT / "doctrine/hooks/on-session-start.sh")],
                input=json.dumps({"session_id": LOCAL, "source": source}), capture_output=True, text=True)
            context = json.loads(result.stdout)["hookSpecificOutput"]
            self.assertEqual(context["hookEventName"], "SessionStart")
            self.assertIn("orphan branches", context["additionalContext"])

    def test_draft_refinement_selects_own_session(self):
        older = self.base / f"20260910T100000Z_{LOCAL}_auto.jsonl"
        newer = self.base / f"20260910T110000Z_{FOREIGN}_auto.jsonl"
        older.write_text('{}\n')
        newer.write_text('{}\n')
        os.utime(older, (10, 10))
        os.utime(newer, (20, 20))
        self.assertEqual(select_snapshot(self.base, LOCAL), older)
        older.unlink()
        self.assertIsNone(select_snapshot(self.base, LOCAL))


class RecoveryTests(Fixtures):
    def lfs_fixture(self):
        self.git("lfs", "install", "--local", "--skip-repo")
        (self.record / ".gitattributes").write_text("*.jsonl filter=lfs diff=lfs merge=lfs -text\n")
        target = self.record / f"{LOCAL}.jsonl"
        original = b'{"old":1}\n{"old":2}\n'
        target.write_bytes(original)
        self.commit()
        pointer = self.git("show", f"HEAD:{target.name}").stdout
        target.write_bytes(b'{"new_head":99}\n')
        self.commit()
        damaged = pointer + b'{"append":3}\n'
        target.write_bytes(damaged)
        return target, damaged, original + b'{"append":3}\n'

    def test_prepare_and_apply_exact_lfs_object_in_session_repo(self):
        target, damaged, expected = self.lfs_fixture()
        index_before = self.git("ls-files", "--stage").stdout
        result = recovery.recover(target)
        self.assertEqual(result["status"], "prepared")
        self.assertEqual(Path(result["candidate"]).read_bytes(), expected)
        self.assertEqual(target.read_bytes(), damaged)
        result = recovery.recover(target, apply=True, sessions_dir=self.base / "sessions")
        self.assertEqual(result["branch"], "_session")
        self.assertEqual(target.read_bytes(), expected)
        self.assertEqual(self.git("ls-files", "--stage").stdout, index_before)

    def test_bad_appends_and_active_sessions_preserve_original(self):
        target, damaged, _ = self.lfs_fixture()
        target.write_bytes(damaged + b'not json\n{"valid_tail":4}\n')
        invalid = target.read_bytes()
        with self.assertRaises(ValueError):
            recovery.recover(target, apply=True)
        self.assertEqual(target.read_bytes(), invalid)
        target.write_bytes(damaged)
        sessions = self.base / "sessions"
        sessions.mkdir()
        (sessions / f"{os.getpid()}.json").write_text(json.dumps({"sessionId": LOCAL, "pid": os.getpid()}))
        with self.assertRaisesRegex(ValueError, "active"):
            recovery.recover(target, apply=True, sessions_dir=sessions)
        self.assertEqual(target.read_bytes(), damaged)

    def test_missing_git_root_still_preserves_backup(self):
        target = self.base / "outside.jsonl"
        data = b'version https://git-lfs.github.com/spec/v1\noid sha256:' + b'0' * 64 + b'\nsize 3\n{}\n'
        target.write_bytes(data)
        with self.assertRaises(ValueError):
            recovery.recover(target)
        copies = list((self.base / ".recovery-backups").glob("*/01-original.jsonl"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), data)


class ShortTermDueTests(unittest.TestCase):
    def test_weekly_review_and_expired_open_items_surface(self):
        from datetime import date
        with tempfile.TemporaryDirectory() as tmp:
            st = Path(tmp) / "short-term"
            st.mkdir()
            items = {
                "st_fresh.md": "expires: 2026-10-20, reviewed: 2026-10-03, status: open",
                "st_stale.md": "expires: 2026-10-20, reviewed: 2026-09-20, status: open",
                "st_never.md": "expires: 2026-10-20, status: open",
                "st_expired.md": "expires: 2026-10-01, reviewed: 2026-10-04, status: open",
                "st_done.md": "expires: 2026-09-01, status: done",
            }
            for name, meta in items.items():
                (st / name).write_text(f"---\nmetadata: {{{meta}}}\n---\nbody\n")
            due = "\n".join(short_term_due(Path(tmp), date(2026, 10, 5)))
            self.assertNotIn("st_fresh", due)
            self.assertNotIn("st_done", due)
            self.assertIn("st_stale.md (last reviewed 2026-09-20)", due)
            self.assertIn("st_never.md (never reviewed)", due)
            self.assertIn("st_expired.md (expired 2026-10-01, still open)", due)


if __name__ == "__main__":
    unittest.main()


class LargeUnmanagedFileTests(unittest.TestCase):
    """The LFS declaration check used to pass while a large raw file sat tracked.

    Declaring `*.jsonl filter=lfs` says nothing about a big `.txt`. These two cases are
    the whole point: the same file must be flagged when no pattern covers it and silent
    when one does. Written because the previous version of this check reported clean on a
    record layer that held a 27.9 MB unmanaged tool-result -- an assertion I had called
    tested when it covered only the declaration.
    """

    def _record(self, tmp, attributes, filename, megabytes):
        record = Path(tmp) / "record"
        (record / "memory").mkdir(parents=True)
        (record / ".git").mkdir()
        (record / ".gitattributes").write_text(attributes, encoding="utf-8")
        target = record / filename
        with open(target, "wb") as handle:        # sparse: no real bytes written
            handle.truncate(megabytes * 1024 * 1024)
        return record

    def test_large_file_outside_any_lfs_pattern_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = self._record(
                tmp, "*.jsonl filter=lfs diff=lfs merge=lfs -text\n", "huge.txt", 51)
            from nightcap_memory import record_layer_status
            status = record_layer_status(record / "memory")
            self.assertTrue(status["lfs_pattern"], "the jsonl declaration is still present")
            self.assertEqual(
                [item["path"] for item in status["large_unmanaged"]], ["huge.txt"])
            self.assertTrue(any("huge.txt" in line for line in status["errors"]))

    def test_large_file_covered_by_an_lfs_pattern_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = self._record(
                tmp, "*.jsonl filter=lfs diff=lfs merge=lfs -text\n", "huge.jsonl", 51)
            from nightcap_memory import record_layer_status
            status = record_layer_status(record / "memory")
            self.assertEqual(status["large_unmanaged"], [])
            self.assertEqual(status["errors"], [])

    def test_a_file_under_the_threshold_is_not_reported(self):
        """27.9 MB is the real case on disk, and it must stay quiet."""
        with tempfile.TemporaryDirectory() as tmp:
            record = self._record(tmp, "*.jsonl filter=lfs\n", "medium.txt", 28)
            from nightcap_memory import record_layer_status
            self.assertEqual(record_layer_status(record / "memory")["large_unmanaged"], [])


class ToolsDriftTests(unittest.TestCase):
    """tools/ has no manifest, so manifest-only drift detection could not see it.

    Written because preserved_copy_status reported CLEAN on 2026-11-05 while
    two committed tools sat 21 and 75 lines behind
    ~/bin -- the committed copies still carried two bugs fixed that morning. A check whose
    coverage stops at the directories that happen to have manifests is the kind that
    reassures without verifying.
    """

    def _tree(self, tmp, copy_text, live_text):
        record = Path(tmp) / "record"
        (record / "memory").mkdir(parents=True)
        (record / "tools").mkdir()
        (record / "tools" / "a-tool").write_text(copy_text, encoding="utf-8")
        live = Path(tmp) / "bin"
        live.mkdir()
        if live_text is not None:
            (live / "a-tool").write_text(live_text, encoding="utf-8")
        return record, live

    def test_drifted_tool_is_reported(self):
        from nightcap_memory import preserved_copy_status
        with tempfile.TemporaryDirectory() as tmp:
            record, live = self._tree(tmp, "old version\n", "new version\n")
            with unittest.mock.patch.dict(os.environ, {"TOOLS_LIVE_DIR": str(live)}):
                status = preserved_copy_status(record / "memory")
            self.assertTrue(any("a-tool" in line for line in status["errors"]), status)

    def test_identical_tool_is_silent(self):
        from nightcap_memory import preserved_copy_status
        with tempfile.TemporaryDirectory() as tmp:
            record, live = self._tree(tmp, "same\n", "same\n")
            with unittest.mock.patch.dict(os.environ, {"TOOLS_LIVE_DIR": str(live)}):
                status = preserved_copy_status(record / "memory")
            self.assertEqual(status["errors"], [])

    def test_missing_live_counterpart_is_not_drift(self):
        """The copy may be the only record left; absence must not read as staleness."""
        from nightcap_memory import preserved_copy_status
        with tempfile.TemporaryDirectory() as tmp:
            record, live = self._tree(tmp, "only copy\n", None)
            with unittest.mock.patch.dict(os.environ, {"TOOLS_LIVE_DIR": str(live)}):
                status = preserved_copy_status(record / "memory")
            self.assertEqual(status["errors"], [])


class ToolsCoverageReportingTests(unittest.TestCase):
    """A clean result must state how much it examined.

    'clean' with no coverage figure is precisely what let 21 and 75 lines of drift in
    tools/ sit unreported for hours: the check was honest and looking at nothing.
    """

    def test_coverage_counts_are_reported(self):
        from nightcap_memory import preserved_copy_status
        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "record"
            (record / "memory").mkdir(parents=True)
            (record / "tools").mkdir()
            (record / "tools" / "paired").write_text("x\n", encoding="utf-8")
            (record / "tools" / "orphan").write_text("y\n", encoding="utf-8")
            live = Path(tmp) / "bin"
            live.mkdir()
            (live / "paired").write_text("x\n", encoding="utf-8")
            with unittest.mock.patch.dict(os.environ, {"TOOLS_LIVE_DIR": str(live)}):
                status = preserved_copy_status(record / "memory")
            self.assertEqual(status["tools_checked"], 1)
            self.assertEqual(status["tools_unpaired"], 1)
            self.assertEqual(status["errors"], [])
