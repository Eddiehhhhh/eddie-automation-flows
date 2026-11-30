"""Preserve a specifically authorized original Notion page in the trash."""
from uuid import UUID

from core import CheckpointFailure, Hold, canonical, digest, identity, source_version
from notion_sink import plain
from source_index import read_verified_source
from verified_equivalence import _github


def validate_pages(pages):
    if not isinstance(pages, dict) or len(pages) > 10000:
        raise Hold('invalid_notion_trash_policy')
    for sid, pid in pages.items():
        if (not isinstance(sid, str) or not sid.isascii() or not sid.isdigit()
                or not isinstance(pid, str) or str(UUID(pid)) != pid):
            raise Hold('invalid_notion_trash_policy')
    if len(set(pages.values())) != len(pages):
        raise Hold('invalid_notion_trash_policy')
    return pages


def in_trash(store, sink, sid, pid):
    state = store.get('notion:' + sink.database + ':' + sink.namespace + ':' + sid) or {}
    receipt = store.receipt('notion', sid) or {}
    if state.get('page_id') != pid or receipt.get('page_id') != pid:
        raise Hold('trash_page_identity_unverified')
    sink.preflight()
    page = sink.request('GET', '/pages/' + pid) or {}
    props = page.get('properties', {})
    if (page.get('object') != 'page' or page.get('id') != pid
            or page.get('parent', {}).get('database_id', '').replace('-', '') != sink.database.replace('-', '')
            or plain(props.get(sink.idprop, {}).get('rich_text', [])) != sid
            or plain(props.get(sink.ownerprop, {}).get('rich_text', [])) != sink.owner
            or type(page.get('in_trash')) is not bool
            or page.get('archived', page['in_trash']) is not page['in_trash']):
        raise Hold('trash_page_identity_unverified')
    live = sink.pages(sid)
    if [row.get('id') for row in live] != ([] if page['in_trash'] else [pid]):
        raise Hold('trash_page_lookup_conflict')
    return page['in_trash']


def verify_trash(store, item, sinks, pid):
    sid, version = item['id'], item['version']
    try:
        if not in_trash(store, sinks['notion'].text.text, sid, pid):
            return None
        receipt = store.receipt('github', sid) or {}
        if (receipt.get('version') != version or identity(item['note']) != sid
                or source_version(item['note']) != version
                or store.db.execute("SELECT 1 FROM held WHERE sink='github' AND id=? AND version=?",
                                    (sid, version)).fetchone()):
            raise Hold('unverified_receipt')
        source = _github(sinks['github'], store, item, receipt)
        if not source or source['version'] != version:
            raise Hold('unverified_receipt')
    except CheckpointFailure:
        raise
    except Exception:
        raise Hold('trash_readback_failed') from None
    return {'page_id': pid, 'version': version, 'github_receipt_sha256': digest(receipt)}


def recheck_restored(store, sinks, pages, paused_ids):
    failures = 0
    for sid, pid in pages.items():
        if sid in paused_ids or store.db.execute('SELECT 1 FROM pending WHERE id=?', (sid,)).fetchone():
            continue
        proof = store.get('notion_trash:' + sid)
        if not proof:
            continue
        try:
            if not store.trash_disposition(sid, proof['version']) or proof['page_id'] != pid:
                raise Hold('trash_readback_failed')
            if in_trash(store, sinks['notion'].text.text, sid, pid):
                continue
            source = read_verified_source(sinks['github'].text.sink, sid, store.receipt('github', sid))
            del source['owner']
            if proof['version'] != source['version'] or identity(source['note']) != sid:
                raise Hold('trash_readback_failed')
        except CheckpointFailure:
            raise
        except Exception:
            failures += 1
            continue
        # Keep the usual revision ordering and write-intent reconciliation when the user restores a page.
        with store.db:
            store.db.execute('INSERT INTO pending VALUES(?,?,?)', (sid, source['version'], canonical(source)))
            store.db.execute('DELETE FROM journal WHERE k=?', ('notion_trash:' + sid,))
        store._checkpoint()
    return failures
