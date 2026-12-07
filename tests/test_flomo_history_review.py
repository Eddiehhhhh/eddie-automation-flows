"""Synthetic proofs for the bounded, independent historical review."""
import subprocess
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sync_notion_flomo_to_raw as m
import test_flomo_property_proof as fixtures


class HistoryReviewTests(unittest.TestCase):
    def setUp(self):
        self.source = fixtures.ProofTests()
        self.source.setUp()
        self.addCleanup(self.source.doCleanups)
        self.root = self.source.root
        self.run_sync = lambda: self.source.run_sync(property_proof_enabled=True)

    def save_review(self, *entries):
        hashes = {k: [] for k in m.REVIEW_KINDS}
        for kind, mid, ident in entries:
            hashes[kind].append(m.history_receipt(kind, mid, ident, self.source.record(mid)))
        body = {'version': 1, 'observed_at': '2026-01-01T00:00:00Z', 'receipt_hashes': hashes,
                'observation_sha256': m.digest(b'synthetic observation')}
        (self.root / m.HISTORY_REVIEW).write_bytes(m.encoded(body))
        return body

    def test_review_retains_warning_and_new_work_and_rejects_hidden_change(self):
        self.assertTrue(self.run_sync()['complete'])
        self.source.rows[0]['properties']['日记']['relation'] = []
        first = self.run_sync()
        self.assertFalse(m.incremental_complete(first))
        self.assertEqual(first['held'], {'memo-a': 'relation_visibility_unverified'})
        self.save_review(('relation_visibility_unverified', 'memo-a', 'page-a'))
        self.source.rows.append(fixtures.source('memo-b', 'page-b'))
        after = self.run_sync()
        self.assertEqual(after['written'], 1)
        self.assertTrue(m.incremental_complete(after))
        self.assertFalse(after['capture_complete'])
        self.assertFalse(after['property_proof_complete'])
        self.assertEqual(after['reviewed_history'], first['held'])
        # A surviving historical edge does not suppress a different page or source version.
        self.source.rows[1]['properties']['日记']['relation'] = []
        self.assertFalse(m.incremental_complete(self.run_sync()))
        self.source.rows[0]['properties']['Tags']['multi_select'] = []
        changed = self.run_sync()
        self.assertNotIn('memo-a', changed['reviewed_history'])
        self.assertEqual(m.safe_partial_diagnostic(changed)['unreviewed_held_count'], 2)
        self.assertFalse(m.incremental_complete(changed))
        self.assertFalse(m.incremental_complete(self.run_sync()))

    def test_deleted_snapshot_retained_and_restored_with_changed_identity_fails(self):
        self.run_sync()
        original = (self.root / m.STATE).read_bytes()
        self.save_review(('source_identity_not_observed', 'memo-a', 'page-a'))
        source = self.source.rows.pop()
        absent = self.run_sync()
        self.assertTrue(m.incremental_complete(absent))
        self.assertIn('memo-a::page-a', absent['held'])
        self.assertEqual((self.root / m.STATE).read_bytes(), original)
        source['properties']['Link']['url'] = None
        self.source.rows.append(source)
        returned = self.run_sync()
        self.assertEqual(returned['reviewed_history'], {})
        self.assertFalse(m.incremental_complete(returned))

    def test_review_cannot_hide_damaged_files_partial_inventory_pending_or_other_errors(self):
        self.run_sync()
        self.source.rows[0]['properties']['日记']['relation'] = []
        self.run_sync()
        self.save_review(('relation_visibility_unverified', 'memo-a', 'page-a'))
        good = self.run_sync()
        self.assertFalse(m.incremental_complete({**good, 'pending': 1}))
        self.assertFalse(m.incremental_complete({**good, 'inventory_complete': False}))
        fake = {'memo-a': 'stage_edited'}
        self.assertFalse(m.incremental_complete({**good, 'held': fake, 'reviewed_history': fake}))
        path = next(iter(self.source.record()['files']))
        (self.root / m.STAGE / path).write_bytes(b'changed')
        self.assertFalse(m.incremental_complete(self.run_sync()))

    def test_malformed_digest_is_rejected(self):
        self.run_sync()
        data = self.save_review()
        data['receipt_hashes']['relation_visibility_unverified'] = ['*']
        (self.root / m.HISTORY_REVIEW).write_bytes(m.encoded(data))
        with self.assertRaisesRegex(ValueError, 'invalid_history_review'):
            self.run_sync()

    def test_changed_remote_review_fails_readback(self):
        self.run_sync()
        self.source.rows[0]['properties']['日记']['relation'] = []
        self.run_sync()
        self.save_review(('relation_visibility_unverified', 'memo-a', 'page-a'))
        self.assertTrue(m.incremental_complete(self.run_sync()))
        def git(args, **kwargs):
            command = args[3:]
            if command == ['fetch', 'origin', 'main']:
                output = ''
            elif command[0] == 'rev-parse':
                ref, name = command[1].split(':', 1)
                if name == str(m.STAGE):
                    output = 'stage-tree'
                elif ref == 'origin/main' and name == str(m.HISTORY_REVIEW):
                    output = 'other-remote-hash'
                else:
                    raw = (self.root / name).read_bytes()
                    output = m.hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
            else:
                self.fail(command)
            return subprocess.CompletedProcess(args, 0, stdout=output, stderr='')
        with patch.object(m.subprocess, 'run', side_effect=git):
            with self.assertRaisesRegex(ValueError, 'private_state_readback_failed'):
                m.verify_remote_state(self.root)
