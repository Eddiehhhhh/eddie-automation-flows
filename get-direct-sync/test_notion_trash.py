import base64
import json
import unittest
from unittest.mock import patch

from core import snapshot
from notion_trash import recheck_restored, validate_pages
from source_index import publish
import test_verified_equivalence as shared


class TrashTests(unittest.TestCase):
    def setUp(self):
        self.fixture = shared.Tests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.pid = f.store.receipt('notion','1')['page_id']
        self.pages = {'1': self.pid}
        f.store.set('sync_policy', {'paused_ids': [], 'notion_trash_pages': self.pages})
        self.page = f.nt.pages[self.pid]
        self.trash(True)
        self.page['object'] = 'page'
        original = f.nt.request
        def lookup(method, path, body=None):
            result = original(method, path, body)
            if path.endswith('/query'):
                sid = body['filter']['rich_text']['equals']
                result['results'] = [p for p in result['results'] if not p.get('in_trash')
                                     and p['properties']['Get ID']['rich_text'][0]['text']['content'] == sid]
            return result
        f.nt.request = lookup

    def trash(self, flag):
        self.page.update(archived=flag, in_trash=flag)

    def test_exact_github_only_and_future_revision_then_restore_same_page(self):
        f = self.fixture
        f.store._held('notion', '1', f.new['version'], Exception('page_create_or_missing_requires_reconcile'))
        for text in (None, 'future revision'):
            revision = snapshot(dict(f.new['note'], content=text)) if text else f.new
            if text:
                f.store.accept([revision])
            f.nt.calls.clear()
            report = f.drain()
            self.assertEqual(report['notion_trash_preserved'], 1)
            self.assertEqual(report['notion'], {'held':0,'verified':0})
            self.assertTrue(all(m=='GET' or p.endswith('/query') for m,p,b in f.nt.calls))
            self.assertEqual(f.store.receipt('github','1')['version'], revision['version'])
            self.assertEqual(f.store.receipt('notion','1')['version'], f.old['version'])
            self.assertEqual(f.store.enqueue([revision])['enqueued'], 0)
            self.assertTrue(f.store.trash_disposition('1', revision['version']))
            self.assertEqual(recheck_restored(f.store,f.sinks,self.pages,set()), 0)
            self.assertEqual(f.store.pending_count(), 0)
        self.assertEqual(list(f.store.db.execute('SELECT version FROM delivered')), [(f.old['version'],)])
        self.assertEqual(list(f.store.db.execute('SELECT * FROM held')), [])
        index = publish(f.store,f.git,f.cfg)
        self.assertEqual(index['summary']['both_destinations_verified'],0)
        path = '/repos/owner/private/contents/Raw/Get/current.json'
        row = json.loads(base64.b64decode(f.git.files[path]['content']))['notes']['1']
        self.assertEqual(row['status'],'notion_in_trash_by_request')
        self.trash(False)
        self.assertEqual(recheck_restored(f.store,f.sinks,self.pages,set()), 0)
        self.assertEqual(f.store.pending_count(), 1)
        self.assertEqual(f.drain()['notion']['verified'], 1)
        self.assertEqual(f.store.receipt('notion','1')['page_id'], self.pid)
        self.assertIsNone(f.store.trash_disposition('1', revision['version']))

    def test_changed_owner_and_failed_github_read_leave_pending(self):
        f = self.fixture
        owner = self.page['properties']['Sync Owner']['rich_text'][0]['text']
        original = owner['content']
        owner['content'] = 'other'
        self.assertEqual(f.drain()['notion']['held'], 1)
        self.assertEqual(f.store.pending_count(), 1)
        self.assertFalse(f.store.get('notion_trash:1'))
        owner['content'] = original
        with patch('notion_trash._github', side_effect=TimeoutError()):
            self.assertEqual(f.drain()['pending'], 1)
        self.assertEqual(f.drain()['notion_trash_preserved'], 1)

    def test_invalid_policy_rejected(self):
        pid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        self.assertEqual(validate_pages({'5':pid}), {'5':pid})
        for mapping in ([], {'str':pid}, {'5':pid, '6':pid}, {'5':'arbitrary/path'}):
            with self.assertRaises((ValueError,RuntimeError)):
                validate_pages(mapping)
