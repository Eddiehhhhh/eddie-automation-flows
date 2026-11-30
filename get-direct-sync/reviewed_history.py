"""Read a version-pinned, private opt-in for bounded hourly history recovery."""
import base64
from collections import Counter
import hashlib
import json
import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from assets import asset_references, recording_images
from core import Hold, requires_binary_assets, snapshot
from render import tag_names
from retry import HTTPFailure, RetryStopped, TransportFailure

SCHEMA = 'get-reviewed-hourly-history-v1'
LIMIT = 5
RUNTIME_SECONDS = 30 * 60
# Leave enough time before cut-off for a bounded network request, checkpoint and release.
RESERVE_SECONDS = 180
RATE_LIMIT_RESERVE = 1500
SOURCE_ID = re.compile(r'[0-9]{1,40}')
SHA1 = re.compile(r'[a-f0-9]{40}')
SHA256 = re.compile(r'[a-f0-9]{64}')


def clock_parent(env):
    if (env.get('GITHUB_EVENT_NAME') != 'workflow_dispatch' or env.get('GITHUB_REF') != 'refs/heads/main'
            or env.get('GITHUB_ACTOR') != 'github-actions[bot]'
            or env.get('GITHUB_TRIGGERING_ACTOR') != 'github-actions[bot]'
            or env.get('GITHUB_RUN_ATTEMPT') != '1'):
        return None
    key = env.get('GET_HOURLY_DISPATCH_KEY', '')
    match = re.fullmatch(r'clock-([1-9][0-9]{0,24})', key)
    return match[1] if match else None


def plan_at_head(http, cfg):
    prefix = '/repos/' + cfg['private_repo']
    metadata = http.request('GET', prefix)
    if not metadata or metadata.get('private') is not True or metadata.get('default_branch') != 'main':
        raise Hold('history_plan_private_main_required')
    ref = http.request('GET', prefix + '/git/ref/heads/main')
    head = (ref or {}).get('object', {}).get('sha', '')
    if not SHA1.fullmatch(head):
        raise Hold('history_plan_invalid_head')
    path = 'get-direct/' + cfg['namespace'] + '/reviewed-backfill.json'
    item = http.request('GET', prefix + '/contents/' + path + '?ref=' + head)
    if item is None:
        return None
    if (item.get('type') != 'file' or item.get('path') != path or item.get('encoding') != 'base64'
            or type(item.get('size')) is not int or not 0 <= item['size'] <= 800000):
        raise Hold('history_plan_invalid')
    raw = base64.b64decode(item['content'].replace('\n', ''), validate=True)
    blob = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
    if len(raw) != item['size'] or item.get('sha') != blob:
        raise Hold('history_plan_invalid')
    plan = json.loads(raw)
    if (not isinstance(plan, dict) or set(plan) != {'schema', 'namespace', 'excluded_source_ids', 'reviewed'}
            or plan['schema'] != SCHEMA or plan['namespace'] != cfg['namespace']
            or not isinstance(plan['excluded_source_ids'], list) or len(plan['excluded_source_ids']) > 10000
            or any(not isinstance(sid, str) or not SOURCE_ID.fullmatch(sid) for sid in plan['excluded_source_ids'])
            or not isinstance(plan['reviewed'], list) or len(plan['reviewed']) > 1000):
        raise Hold('history_plan_invalid')
    seen = set()
    for row in plan['reviewed']:
        fields = {'source_id', 'source_version', 'path', 'local_blob', 'reviewed_revision'}
        if (not isinstance(row, dict) or set(row) - {'preserve_local_summary'} != fields
                or any(not isinstance(row[key], str) for key in fields)
                or 'preserve_local_summary' in row and row['preserve_local_summary'] is not True):
            raise Hold('history_plan_invalid')
        sid, version, old_path = row['source_id'], row['source_version'], row['path']
        if (not SOURCE_ID.fullmatch(sid) or sid in seen or not SHA256.fullmatch(version)
                or not SHA1.fullmatch(row['local_blob'])
                or not old_path.startswith('Raw/03 Get/') or not old_path.endswith('.md')
                or '\\' in old_path or any(ord(c) < 32 for c in old_path)
                or any(part in ('', '.', '..') for part in old_path.split('/'))
                or row['reviewed_revision'] != hashlib.sha256((sid + ':' + version).encode()).hexdigest()):
            raise Hold('history_plan_invalid')
        seen.add(sid)
    return blob, plan


def restore_summary_image(summary, note, source_assets):
    local = recording_images({**note, 'content': summary})
    upstream = [item for item in source_assets if item['field'].startswith('content/image/')]
    if len(local) != 1 or len(upstream) != 1:
        raise Hold('legacy_summary_requires_review')
    old_link, live_link = local[0]['url'], upstream[0]['url']
    old, live = urlsplit(old_link), urlsplit(live_link)
    signing_keys = {'Expires', 'OSSAccessKeyId', 'Signature'}
    old_params, live_params = parse_qsl(old.query), parse_qsl(live.query)
    # The old Get export requested a resized image of this same provider object.
    if (old.scheme != 'https' or live.scheme != 'https'
            or old.netloc != 'get-notes.umiwi.com' or live.netloc != old.netloc
            or old.fragment or live.fragment or not live.path
            or unquote(old.path) != unquote(live.path)
            or len(live_params) != 3 or {k for k, _ in live_params} != signing_keys
            or len(old_params) != 4 or {k for k, _ in old_params} != signing_keys | {'x-oss-process'}
            or dict(old_params)['x-oss-process'] != 'image/resize,m_lfit,w_720,h_3240'):
        raise Hold('legacy_summary_requires_review')
    return summary.replace('![](' + old_link + ')', '图片见附件', 1)


def check_candidate(row, plan_blob, cfg, get, github, notion, *, allow_media=False):
    sid, version = row['source_id'], row['source_version']
    original = get.request('GET', '/open/api/v1/resource/note/detail?' +
                           urlencode({'id': sid, 'image_quality': 'original'}))
    if original is None:
        return None, 'source_missing'
    if original.get('success') is not True:
        raise Hold('history_source_unavailable')
    try:
        snap = snapshot(original.get('data', {}).get('note', {}))
        if any(re.search(r'\bflomo\b', name, re.I) for name in tag_names(snap['note'].get('tags', []))):
            return None, 'flomo_excluded'
        binary = requires_binary_assets(snap)
        source_assets = asset_references(snap['note'])
        kind = snap['note'].get('note_type')
        reviewed_text = (kind == 'plain_text' or allow_media and kind == 'link') and not binary and not source_assets
        reviewed_media = allow_media and binary and bool(source_assets)
        if (snap['id'] != sid or snap['version'] != version or not snap['note']['content'].strip()
                or not (reviewed_text or reviewed_media)):
            return None, 'source_changed'
    except Hold:
        return None, 'source_changed'
    prefix = '/repos/' + cfg['private_repo']
    ref = github.request('GET', prefix + '/git/ref/heads/main')
    head = (ref or {}).get('object', {}).get('sha', '')
    if not SHA1.fullmatch(head):
        raise Hold('history_plan_invalid_head')
    current_plan = github.request('GET', prefix + '/contents/get-direct/' + cfg['namespace'] + '/reviewed-backfill.json?ref=' + head)
    if not current_plan or current_plan.get('sha') != plan_blob:
        raise Hold('history_plan_changed')
    path = row['path']
    legacy = github.request('GET', prefix + '/contents/' + quote(path, safe='/') + '?ref=' + head)
    if (not legacy or legacy.get('type') != 'file' or legacy.get('path') != path
            or legacy.get('sha') != row['local_blob'] or legacy.get('encoding') != 'base64'
            or type(legacy.get('size')) is not int or not 0 < legacy['size'] <= 500000):
        return None, 'legacy_changed'
    data = base64.b64decode(legacy['content'].replace('\n', ''), validate=True)
    if hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest() != row['local_blob']:
        return None, 'legacy_body_changed'
    body = data.partition(b'\n---\n')[2]
    if row.get('preserve_local_summary'):
        if not allow_media:
            return None, 'explicit_history_required'
        audio = snap['note'].get('audio')
        original = audio.get('original') if isinstance(audio, dict) else None
        if not isinstance(original, str) or len(original.strip()) < 50 or not binary:
            return None, 'source_changed'
        original = original.strip()
        try:
            text = body.decode('utf-8').strip()
        except UnicodeDecodeError:
            return None, 'legacy_body_changed'
        if not text.endswith(original) or text.count(original) != 1:
            return None, 'legacy_transcript_changed'
        summary = re.sub(r'(?:\n|^)#{1,6}[ \t]+(?:录音原文|原文|逐字稿)[ \t]*$',
                         '', text[:-len(original)].rstrip()).strip()
        if '![' in summary:
            try:
                summary = restore_summary_image(summary, snap['note'], source_assets)
            except (Hold, ValueError):
                return None, 'legacy_summary_requires_review'
        if (not summary or '![' in summary or re.search(r'OSSAccessKeyId=|[?&]Signature=', summary)):
            return None, 'legacy_summary_requires_review'
        snap['legacy_summary'] = summary
        snap['legacy_source'] = {'relative_path': path, 'git_blob': row['local_blob']}
    elif snap['note']['content'].strip().encode() not in body:
        return None, 'legacy_body_changed'
    # Refuse any existing page. Runtime Notion ownership checks also protect the write-after-query race.
    if notion.pages(sid):
        return None, 'notion_exists'
    return snap, None


def rest_budget_available(http):
    try:
        limit = http.request('GET', '/rate_limit')
        remaining = limit['resources']['core']['remaining']
    except (Hold, HTTPFailure, RetryStopped, TransportFailure, KeyError, TypeError):
        return False
    return type(remaining) is int and remaining >= RATE_LIMIT_RESERVE


def should_resume_migration(report):
    if report.get('phase') == 'sync':
        return report.get('pending') == 0 and report.get('resume_history_from_clock') is True
    history = report.get('reviewed_history') or {}
    return (report.get('phase') == 'history' and report.get('pending') == 0
            and not history.get('deferred') and history.get('remaining_approved', 0) > 0
            and (report.get('notion', {}).get('verified', 0) > 0 or bool(history.get('newly_suspended'))
                 or report.get('preserved_existing_pages', 0) > 0))


def candidates(plan, cfg, store, get, github, notion, paused_ids, report, available, *, check_limit=LIMIT,
               allow_media=False):
    blob, value = plan
    key = 'reviewed_hourly_history'
    previous = store.get(key) or {}
    skipped = dict(previous.get('skipped', {})) if previous.get('plan_blob') == blob else {}
    excluded = set(value['excluded_source_ids']) | set(paused_ids)
    inventory = dict(store.db.execute('SELECT id,version FROM inventory'))
    def covered(sid, version):
        return (store.db.execute('SELECT 1 FROM delivered WHERE id=? AND version=?', (sid,version)).fetchone()
                or store.verified_equivalence(sid, version) or store.trash_disposition(sid, version)
                or all((store.receipt(sink, sid) or {}).get('version') == version for sink in ('github','notion')))

    report.update(approved=len(value['reviewed']), checked=0, enqueued=0, suspended=len(skipped))
    recorded = Counter()
    for row in value['reviewed']:
        sid, version, rev = row['source_id'], row['source_version'], row['reviewed_revision']
        if rev in skipped or covered(sid,version):
            continue
        if not available() or report['checked'] >= check_limit:
            break
        if not rest_budget_available(github):
            report['deferred'] = 'rest_budget'
            break
        report['checked'] += 1
        if sid in excluded or (store.get('source_hold:' + sid) or {}).get('status') == 'held':
            snap, reason = None, 'paused'
        elif row.get('preserve_local_summary') and not allow_media:
            continue
        elif row.get('preserve_local_summary') and store.receipt('github', sid):
            snap, reason = None, 'github_existing_projection'
        elif inventory.get(sid) != version:
            snap, reason = None, 'inventory_changed'
        else:
            try:
                snap, reason = check_candidate(row, blob, cfg, get, github, notion, allow_media=allow_media)
            except (Hold, HTTPFailure, RetryStopped, TransportFailure, KeyError, ValueError, TypeError):
                report['deferred'] = 'precheck_unavailable'
                break
        if reason is not None:
            skipped[rev] = reason
            recorded[reason] += 1
        elif not available():
            break
        else:
            yield snap
            if store.pending_count():
                break
    if recorded:
        store.set(key, {'plan_blob': blob, 'skipped': skipped})
        report['suspended'] = len(skipped)
        report['newly_suspended'] = dict(recorded)
    report['remaining_approved'] = sum(
        row['reviewed_revision'] not in skipped
        and not store.get('existing_page_conflict:' + row['source_id'])
        and not covered(row['source_id'], row['source_version'])
        for row in value['reviewed']
    )


def verify_clock(http, runtime_repo, run_id):
    if not isinstance(runtime_repo, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', runtime_repo):
        return False
    row = http.request('GET', '/repos/' + runtime_repo + '/actions/runs/' + run_id)
    if not isinstance(row, dict):
        return False
    return (str(row.get('id')) == run_id and row.get('path') == '.github/workflows/get-cloud-clock.yml'
            and row.get('head_branch') == 'main' and row.get('event') == 'workflow_dispatch'
            and row.get('status') in ('in_progress', 'completed')
            and (row.get('repository') or {}).get('full_name') == runtime_repo
            and (row.get('head_repository') or {}).get('full_name') == runtime_repo
            and (row.get('head_repository') or {}).get('fork') is False)
