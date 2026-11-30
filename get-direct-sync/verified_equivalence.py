"""Read back a previously delivered source whose only new field is Get's completed default."""
import hashlib
import json
from urllib.parse import urlencode

from core import CheckpointFailure, Hold, canonical, digest, requires_binary_assets, same_observed_version, source_version
from media_delivery import checked_asset, manifest_assets
from notion_projection import FIELDS, _desired, _same
from notion_sink import plain, rich, utf16_chunks
from render import render_text, source_title
from source_index import _checked_target, read_verified_source


def _files(store, snapshot, receipt):
    manifest = store.get('asset_manifest:' + snapshot['id'] + ':' + snapshot['version'])
    assets = manifest_assets(snapshot, manifest)
    media = receipt.get('media', {})
    if (receipt.get('binary_assets_verified') is not True or media.get('binary_assets_verified') is not True
            or media.get('version') != snapshot['version'] or media.get('media_coverage') != manifest['coverage']
            or len(media.get('assets', [])) != len(assets)):
        raise Hold('binary_assets_not_verified')
    return zip(assets, media['assets'])


def _github(github, store, item, receipt):
    sink = github.text.sink
    if (sink.http.request('GET', '/repos/' + sink.repo) or {}).get('private') is not True:
        raise Hold('private_repository_required')
    sid = item['id']
    path = 'get-direct/' + sink.namespace + '/' + sid + '.json'
    response = sink.http.request('GET', '/repos/' + sink.repo + '/contents/' + path + '?' + urlencode({'ref': sink.branch}))
    if not response:
        raise Hold('target_missing')
    body = sink.content(response)
    if response.get('sha') != receipt.get('sha') or hashlib.sha256(body).hexdigest() != receipt.get('body_hash'):
        if receipt['version'] != item['version'] and body == canonical({'owner':'get-direct-v1/' + sink.namespace, **item}).encode():
            return None  # Resume the normal GitHub operation after a lost current-file write response.
        raise Hold('target_ownership_or_edit_conflict')
    _checked_target(sink, receipt['markdown'], receipt['relative_path'])
    source = read_verified_source(sink, sid, receipt)
    if json.loads(body) != source or not same_observed_version(item, source['version']):
        raise Hold('target_ownership_or_edit_conflict')
    if requires_binary_assets(source):
        for asset, saved in _files(store, source, receipt):
            path = '/repos/' + sink.repo + '/contents/get-direct/' + sink.namespace + '/assets/' + asset['sha256'] + '.bin'
            result = sink.http.request('GET', path + '?' + urlencode({'ref': sink.branch}))
            if (not result or result.get('sha') != saved.get('blob_sha') or saved.get('target') != path
                    or saved.get('sha256') != asset['sha256'] or saved.get('bytes') != asset['bytes']):
                raise Hold('media_github_readback_mismatch')
            checked_asset(asset, sink.content(result))
    return source


def _notion(notion, store, source, receipt):
    projected = notion.text
    sink = projected.text
    sid = source['id']
    db = sink.preflight()
    pages = sink.pages(sid)
    pid = receipt['page_id']
    if len(pages) != 1 or pages[0].get('id') != pid:
        raise Hold('page_ownership_mismatch')
    props = projected._page(pid, sid)
    if (plain(props.get(sink.titleprop, {}).get('title', [])) != receipt['title']
            or receipt['title'] != utf16_chunks(source_title(source))[0]):
        raise Hold('managed_title_modified')
    if receipt.get('content_sha256') != hashlib.sha256(render_text(source).encode()).hexdigest():
        raise Hold('managed_content_modified')
    blocks = sink.children(pid)
    sink.verify_text_receipt(blocks, sid, receipt)
    available = {k: v for k, v in db['properties'].items() if k in FIELDS}
    wanted, missing = _desired(source['note'], available)
    projection = receipt.get('projection', {})
    prior_fields = set(projection.get('managed_fields', [])) | set(projection.get('observed_fields', []))
    if (missing or projection.get('status') not in (None, 'verified') or not prior_fields.issubset(available)
            or available and projection.get('status') != 'verified'
            or not all(_same(props.get(k), v, FIELDS[k][1]) for k, v in wanted.items())):
        raise Hold('managed_content_modified')
    if requires_binary_assets(source):
        if receipt.get('media', {}).get('page_id') != pid:
            raise Hold('page_ownership_mismatch')
        for index, (asset, saved) in enumerate(_files(store, source, receipt)):
            toggle = next((b for b in blocks if b['id'] == saved['toggle_id']), None)
            caption, kind = saved.get('caption'), saved.get('kind', 'file')
            label = sink.owner + ':media:' + sid + ':' + source['version'] + ':' + asset['sha256'] + ':' + str(index)
            if caption:
                headers = [sink.display_title(caption, sink.origin(sid, source['version']))]
            else:
                headers = [rich(label)]
                if sink.source_base:
                    headers.append(notion.media.legacy_media_header(sid, source['version'], index))

            if not toggle or not any(sink.matches_container(toggle, 'toggle', h) for h in headers):
                raise Hold('managed_content_modified')
            check = notion.media._verify_block(toggle, asset, kind=kind, caption=caption)
            if any(saved.get(k) != v for k, v in check.items()):
                raise Hold('managed_content_modified')


def verify_equivalent(store, item, sinks):
    """Return exact verified receipt fingerprints or None so the normal writer can resume."""
    sid, observed = item['id'], item['version']
    gh, nt = (store.receipt(name, sid) or {} for name in ('github','notion'))
    old = nt.get('version')
    if (not old or old == observed or gh.get('version') not in (old, observed)
            or not same_observed_version(item, old) or source_version(item['note']) != observed
            or not store.db.execute('SELECT 1 FROM delivered WHERE id=? AND version=?', (sid,old)).fetchone()):
        return None
    notion = sinks['notion']
    sink = notion.text.text
    nk = sink.database + ':' + sink.namespace + ':' + sid
    state = store.get('notion:' + nk) or {}
    if (state.get('phase') != 'verified' or state.get('receipt', {}).get('version') != old
            or (store.get('projection:notion:' + nk) or {}).get('pending')
            or store.get('text_receipt:notion:' + sid + ':' + observed)
            or store.get('media_intent:notion:' + sid + ':' + observed)):
        # The new revision already has a journaled Notion operation; reconcile that exact operation.
        return None
    github = sinks['github'].text.sink
    if gh['version'] == old:
        md = store.get('markdown:' + github.repo + ':' + github.branch + ':' + github.namespace + ':' + sid) or {}
        if (md.get('phase') == 'write_intent' or store.get('text_receipt:github:' + sid + ':' + observed)
                or store.get('immutable:' + github.repo + ':' + github.branch + ':get-direct/' + github.namespace
                             + '/versions/' + sid + '/' + observed + '.json')):
            return None
    held = store.db.execute('SELECT reason FROM held WHERE id=? AND version IN (?,?)',
                            (sid, old, observed)).fetchall()
    if any(reason != 'equivalent_readback_failed' for reason, in held):
        return None
    target = 'github'
    try:
        source = _github(sinks['github'], store, item, gh)
        if source is None:
            return None
        if source['version'] != old:
            old_receipt = store.get('text_receipt:github:' + sid + ':' + old) or {}
            source = read_verified_source(github, sid, old_receipt)
        target = 'notion'
        if source['version'] != old or ('legacy_summary' in item and
                source.get('legacy_summary', source['note']['content']) != item['legacy_summary']):
            raise Hold('managed_content_modified')
        if requires_binary_assets(source):
            def media_hashes(receipt):
                return [(a['sha256'], a['bytes']) for a in receipt['media']['assets']]
            if media_hashes(gh) != media_hashes(nt):
                raise Hold('binary_assets_not_verified')
        _notion(notion, store, source, nt)
    except CheckpointFailure:
        raise
    except Exception as exc:
        reason = str(exc)
        conflicts = {'duplicate_source_pages','page_ownership_mismatch','page_parent_mismatch',
                     'managed_content_modified','managed_title_modified'}
        if reason in ('metadata_page_identity_mismatch','media_managed_block_modified','media_managed_caption_modified'):
            reason = 'managed_content_modified'
        error = Hold(reason if target == 'notion' and reason in conflicts else 'equivalent_readback_failed')
        error.verification_sink = target
        raise error from None
    return {'observed': observed, 'github': gh['version'], 'notion': old,
            'receipt_hashes': [digest(gh), digest(nt)], 'snapshot_hash': digest(item)}
