import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import Store, canonical, snapshot
from notion_projection import ProjectedNotionSink
from notion_sink import NotionSink
from runner import CompleteSink, complete
from source_index import publish
from test_core import note
from test_notion_sink import Fake
from test_vault_sink import Git
from vault_sink import VaultGitHubSink
from verified_equivalence import _github, _notion, verify_equivalent


class Tests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.db.close)
        self.git, self.nt = Git(), Fake()
        self.cfg = {'private_repo':'owner/private', 'data_branch':'proof', 'namespace':'test', 'raw_prefix':'Raw/Get'}
        gh = VaultGitHubSink(self.git, 'owner/private', 'proof', 'test', self.store, raw_prefix='Raw/Get')
        nt = NotionSink(self.nt, 'db', self.store, namespace='test', source_base='https://github.com/owner/private/blob/proof')
        projected = ProjectedNotionSink(nt, self.nt, 'db', self.store, 'test')
        self.sinks = {'github':CompleteSink('github', gh, None, self.store, None, None),
                      'notion':CompleteSink('notion', projected, None, self.store, None, None)}
        self.old = {**snapshot(note()), 'legacy_summary':'Retained historical summary'}
        self.new = snapshot(dict(self.old['note'], generation_status='completed'))
        self.store.accept([])
        self.store.accept([self.old])
        self.assertEqual(self.drain()['pending'], 0)
        self.store.accept([self.new])
        self.git.calls.clear()
        self.nt.calls.clear()

    def drain(self):
        return self.store.drain(self.sinks, preserve_existing=True, verify_equivalent=verify_equivalent)

    def assert_no_target_writes(self):
        self.assertTrue(all(method == 'GET' for method, path in self.git.calls))
        self.assertTrue(all(method == 'GET' or method == 'POST' and path.endswith('/query')
                            for method, path, body in self.nt.calls))

    def test_reads_both_destinations_without_fabricating_delivery_or_reenqueuing(self):
        self.assertEqual(self.drain()['equivalent_verified'], 1)
        self.assert_no_target_writes()
        self.assertEqual(self.store.pending_count(), 0)
        self.assertTrue(complete(self.store, self.new))
        self.assertEqual(self.store.enqueue([self.new])['enqueued'], 0)
        self.assertEqual(list(self.store.db.execute('SELECT version FROM delivered')), [(self.old['version'],)])
        for name in self.sinks:
            self.assertEqual(self.store.receipt(name, '1')['version'], self.old['version'])
        self.assertEqual(self.drain()['pending'], 0)
        edited = snapshot(dict(self.new['note'], content='real edit'))
        self.store.accept([edited])
        self.assertEqual(self.drain()['notion']['verified'], 1)
        self.assertFalse(complete(self.store, self.new))

    def test_partially_written_github_keeps_exact_revisions_visible_in_index(self):
        receipt = self.sinks['github'].sync(self.new, self.store.receipt('github','1'))
        with self.store.db:
            self.store.db.execute("UPDATE receipts SET value=? WHERE sink='github' AND id='1'", (canonical(receipt),))
        self.git.calls.clear()
        self.assertEqual(self.drain()['equivalent_verified'], 1)
        self.assert_no_target_writes()
        self.assertEqual(publish(self.store, self.git, self.cfg)['summary']['both_destinations_verified'], 1)
        path = '/repos/owner/private/contents/Raw/Get/current.json'
        entry = json.loads(base64.b64decode(self.git.files[path]['content']))['notes']['1']
        self.assertEqual(entry['version'], self.new['version'])
        self.assertEqual(entry['observed_equivalent_version'], self.new['version'])
        self.assertEqual(entry['notion_verified_version'], self.old['version'])
        self.assertEqual(entry['status'], 'verified')

    def test_human_edit_preserves_external_page_and_original_pending_evidence(self):
        receipt = self.store.receipt('notion','1')
        block = self.nt.blocks[receipt['block_id']][0]
        block[block['type']]['rich_text'][0]['text']['content'] = 'user change'
        result = self.drain()
        self.assertEqual(result['preserved_existing'], 1)
        self.assert_no_target_writes()
        self.assertEqual(self.store.get('existing_page_conflict:1')['revisions'], [self.new])
        self.assertFalse(complete(self.store, self.new))

    def test_disappeared_projected_field_is_not_verified(self):
        old = self.store.receipt('notion','1')
        old['projection'] = {'status':'verified', 'observed_fields':['旧属性']}
        with self.store.db:
            self.store.db.execute("UPDATE receipts SET value=? WHERE sink='notion' AND id='1'", (canonical(old),))
        self.assertEqual(self.drain()['preserved_existing'], 1)
        self.assert_no_target_writes()
        self.assertFalse(complete(self.store, self.new))

    def test_failed_read_retries_read_only_then_succeeds(self):
        with patch('verified_equivalence._github', side_effect=TimeoutError()):
            self.assertEqual(self.drain()['pending'], 1)
        self.assertEqual(self.drain()['equivalent_verified'], 1)
        self.assert_no_target_writes()
        self.assertEqual(list(self.store.db.execute('SELECT * FROM held')), [])

    def test_uncertain_notion_write_uses_normal_reconciliation(self):
        key = 'notion:db:test:1'
        self.store.set(key, {'phase':'writing', 'version':self.new['version']})
        self.assertIsNone(verify_equivalent(self.store, self.new, self.sinks))
        self.assertEqual(self.git.calls, [])
        self.assertEqual(self.nt.calls, [])
        self.assertEqual(self.store.pending_count(), 1)

    def test_lost_current_file_response_resumes_github_then_verifies_original_notion(self):
        self.sinks['github'].text.sink.sync(self.new, self.store.receipt('github','1'))
        result = self.drain()
        self.assertEqual(result['equivalent_verified'], 1)
        self.assertEqual(result['github']['verified'], 1)
        self.assertFalse(any(method == 'PATCH' or path == '/v1/pages' for method,path,body in self.nt.calls))
        self.assertEqual(self.store.receipt('notion','1')['version'], self.old['version'])

    def test_failed_proof_does_not_block_another_source(self):
        other = snapshot(note('2'))
        self.store.accept([other])
        request = self.nt.request
        def filter_pages(method, path, body=None):
            if path.endswith('/query') and body['filter']['rich_text']['equals'] == '2':
                return {'results':[], 'has_more':False}
            return request(method, path, body)
        with patch('verified_equivalence._github', side_effect=TimeoutError()), patch.object(self.nt, 'request', filter_pages):
            result = self.drain()
        self.assertEqual((result['pending'], result['github']['held']), (1, 1))
        self.assertTrue(complete(self.store, other))

    def test_existing_binary_bytes_are_checked_at_both_destinations(self):
        from test_media_delivery import MediaTests
        from media_delivery import GitHubMedia
        fixture = MediaTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        s = fixture.snap
        manifest = fixture.manifest
        store = self.store
        store.set('asset_manifest:' + s['id'] + ':' + s['version'], manifest)
        gh = Git()
        sink = VaultGitHubSink(gh,'owner/private','proof','test',store,raw_prefix='Raw/Get')
        # Use another journal since the previous test fixture owns a different note with this ID.
        sink.journal = Store(':memory:')
        self.addCleanup(sink.journal.db.close)
        g = sink.sync(s)
        gh_media = GitHubMedia(gh,'owner/private','proof','test')
        g.update(media=gh_media.sync_manifest(s,manifest,fixture.root),binary_assets_verified=True)
        old_g_writes = gh.count
        self.assertEqual(_github(SimpleNamespace(text=sink),store,s,g)['version'],s['version'])
        self.assertEqual(gh.count,old_g_writes)
        n = {**fixture.receipt,'media':fixture.sync(),'binary_assets_verified':True}
        adapter = SimpleNamespace(text=ProjectedNotionSink(fixture.text,fixture.http,'db',store,'test'),
                                  media=fixture.sink)
        before = fixture.http.upload_writes
        _notion(adapter,store,s,n)
        fixture.http.file_bytes[next(iter(fixture.http.file_bytes))] = b'changed'
        with self.assertRaisesRegex(Exception, 'mismatch'):
            _notion(adapter,store,s,n)
        self.assertEqual(fixture.http.upload_writes,before)
