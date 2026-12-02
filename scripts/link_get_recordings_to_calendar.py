"""Fill missing calendar relations on Get recorder pages; default to a read-only run."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
from functools import lru_cache
import json
import sys
import time
from uuid import UUID
from zoneinfo import ZoneInfo

from link_notion_workout_to_diary import (
    load_notion_api_key, notion_request, paginate_database, property_choice,
    require_env, resolve_database, rich_text_plain_text, update_page,
)

DAY, WEEK, MONTH = '日记中心', '周复盘', '月复盘'
WEEK_MONTH = '🌙 月复盘'
LABELS = {'录音卡笔记', '录音卡闪念笔记'}
TYPES = {'recorder_audio', 'recorder_flash_audio'}
SHANGHAI = ZoneInfo('Asia/Shanghai')


class Held(Exception):
    """A page can be reconsidered on the next scan."""


def day_of(value):
    try:
        moment = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        raise Held('invalid_source_date') from None
    if moment.tzinfo:
        moment = moment.astimezone(SHANGHAI)
    return moment.date().isoformat()


def recording_date(page):
    props = page['properties']
    kind = (props['笔记类型']['select'] or {}).get('name')
    raw_type = rich_text_plain_text(props['内容类型']['rich_text'])
    tags = {item['name'] for item in props['标签']['multi_select']}
    if kind not in LABELS and raw_type not in TYPES and not tags.intersection(LABELS):
        raise Held('outside_scope')
    original = [rich_text_plain_text(props[key]['rich_text']).strip()
                for key in ('Get 创建时间', '创建时间原值')]
    dates = {day_of(value) for value in original if value}
    if len(dates) > 1:
        raise Held('source_date_conflict')
    if dates:
        return dates.pop()
    stored = (props['创建时间']['date'] or {}).get('start')
    if not stored:
        raise Held('source_date_missing')
    return day_of(stored)


def id_of(value):
    return UUID(value).hex


def active_in(page, database):
    return (page.get('object') == 'page' and not page.get('archived') and not page.get('in_trash')
            and id_of(page['parent']['database_id']) == id_of(database))


def links(page, name):
    prop = page['properties'][name]
    if prop['type'] != 'relation' or prop.get('has_more'):
        raise Held('incomplete_relation')
    return [id_of(row['id']) for row in prop['relation']]


def missing(page, targets, planned_fields=()):
    changes = {}
    for name, target in targets.items():
        previous = [] if name in planned_fields else links(page, name)
        if not previous:
            changes[name] = {'relation': [{'id': target}]}
        elif previous != [id_of(target)]:
            raise Held('existing_relation_conflict')
    return changes


def required_target(db, field):
    _, prop = property_choice(db, field, 'relation')
    return prop['relation']['database_id']


def resolve_targets(days, months, weekly_months, reciprocal_day=None):
    wanted = {}
    # Distinct same-date diary pages can still agree on a single review week.
    if len(days) == 1:
        wanted[DAY] = days[0]['id']
    week_sets = [links(day, WEEK) for day in days]
    candidates = {item for values in week_sets for item in values}
    if len(candidates) == 1:
        week_id = next(iter(candidates))
        linked_months = weekly_months(week_id)
        wanted[WEEK] = week_id
        matching = set(linked_months).intersection(months)
        if len(matching) == 1:
            wanted[MONTH] = next(iter(matching))
        # A week spanning two months can lack the new month's link.
    if MONTH not in wanted and len(months) == 1:
        wanted[MONTH] = months[0]
    if len(days) > 1 and WEEK in wanted and MONTH in wanted and reciprocal_day:
        # A duplicate is canonical only when both period parents point back to it.
        confirmed = [day for day in days if reciprocal_day(day['id'], wanted[WEEK], wanted[MONTH])]
        if len(confirmed) == 1 and links(confirmed[0], WEEK) == [id_of(wanted[WEEK])]:
            wanted[DAY] = confirmed[0]['id']
    return wanted


def main(apply, limit_writes=None):
    token = load_notion_api_key()
    source = json.loads(require_env('GET_SYNC_CONFIG_JSON'))['notion_database_id']
    source_db = resolve_database(token, source, '')
    diary = resolve_database(token, require_env('NOTION_DIARY_DATABASE_ID'), '')
    week = resolve_database(token, required_target(diary, WEEK), '')
    month = resolve_database(token, required_target(week, WEEK_MONTH), '')
    planned_fields = set()
    for field, target in ((DAY, diary), (WEEK, week), (MONTH, month)):
        if not apply and field not in source_db['properties']:
            planned_fields.add(field)
            continue
        property_choice(source_db, field, 'relation', relation_target_database_id=target['id'])
    for field, kind in [('笔记类型', 'select'), ('标签', 'multi_select'), ('内容类型', 'rich_text'),
                        ('Get 创建时间', 'rich_text'), ('创建时间原值', 'rich_text'), ('创建时间', 'date')]:
        property_choice(source_db, field, kind)
    property_choice(diary, '日期', 'date')
    property_choice(month, '日期 ', 'date')

    def query(db, fields, filters=None):
        ids = [db['properties'][name]['id'] for name in fields if name in db['properties']]
        return paginate_database(token, db['id'], filters, property_ids=ids)

    days = defaultdict(list)
    for item in query(diary, ['日期', WEEK]):
        date_value = item['properties']['日期']['date']
        if date_value and active_in(item, diary['id']):
            days[day_of(date_value['start'])].append(item)

    months = defaultdict(list)
    for item in query(month, ['日期 ']):
        value = item['properties']['日期 ']['date']
        if value and active_in(item, month['id']):
            start = day_of(value['start'])[:7]
            end = day_of(value.get('end') or value['start'])[:7]
            if start == end:
                months[start].append(id_of(item['id']))

    @lru_cache(maxsize=512)
    def weekly_months(page_id):
        item = notion_request(token, 'GET', '/pages/' + page_id)
        if not active_in(item, week['id']):
            raise Held('calendar_page_unavailable')
        return links(item, WEEK_MONTH)

    def reciprocal_day(day_id, week_id, month_id):
        for db, target in ((week, week_id), (month, month_id)):
            name, _ = property_choice(db, '📅 日记中心', 'relation', relation_target_database_id=diary['id'])
            records = query(db, ['日期 '], {'property': name, 'relation': {'contains': day_id}})
            if not any(id_of(row['id']) == id_of(target) for row in records):
                return False
        return True

    @lru_cache(maxsize=1024)
    def targets(date):
        return resolve_targets(days[date], months[date[:7]], weekly_months, reciprocal_day)

    filters = [{'property': '内容类型', 'rich_text': {'equals': v}} for v in sorted(TYPES)]
    for field, kind, operator in [('标签', 'multi_select', 'contains'), ('笔记类型', 'select', 'equals')]:
        options = {item['name'] for item in source_db['properties'][field][kind]['options']}
        for label in sorted(LABELS.intersection(options)):
            filters.append({'property': field, kind: {operator: label}})
    counts = Counter()
    counts['schema_fields_to_add'] = len(planned_fields)
    fields = ['内容类型', '笔记类型', '标签', '创建时间', '创建时间原值', 'Get 创建时间', DAY, WEEK, MONTH]
    # Collect the current selection before any PATCH so mutations cannot shift pagination.
    for note in list(query(source_db, fields, {'or': filters})):
        counts['recordings'] += 1
        try:
            if not active_in(note, source):
                raise Held('source_page_unavailable')
            when = recording_date(note)
            wanted = targets(when)
            for field, code in ((DAY, 'day'), (WEEK, 'week'), (MONTH, 'month')):
                if field not in wanted:
                    counts['unresolved_' + code] += 1
                elif field in planned_fields or not links(note, field):
                    counts['missing_' + code] += 1
                elif links(note, field) == [id_of(wanted[field])]:
                    counts['correct_' + code] += 1
            if not missing(note, wanted, planned_fields):
                counts['already_linked' if len(wanted) == 3 else 'partial_or_pending'] += 1
                continue
            if not apply or (limit_writes is not None and counts['linked_and_verified'] >= limit_writes):
                counts['would_link'] += 1
                continue
            # Each write includes two reads; pace the first historical run within Notion's limit.
            time.sleep(1)
            current = notion_request(token, 'GET', '/pages/' + note['id'])
            if not active_in(current, source) or recording_date(current) != when:
                raise Held('source_changed')
            patch = missing(current, wanted)
            if not patch:
                counts['already_linked'] += 1
                continue
            update_page(token, current['id'], patch)
            check = notion_request(token, 'GET', '/pages/' + current['id'])
            if (not active_in(check, source) or recording_date(check) != when
                    or any(links(check, key) != [id_of(value)] for key, value in wanted.items())):
                raise RuntimeError('calendar relation readback failed')
            counts['linked_and_verified'] += 1
            if counts['linked_and_verified'] % 25 == 0:
                print(f"Verified {counts['linked_and_verified']} recording pages", file=sys.stderr, flush=True)
        except Held as exc:
            counts[str(exc)] += 1
    print(json.dumps(counts, sort_keys=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit-writes', type=int)
    args = parser.parse_args()
    if args.limit_writes is not None and args.limit_writes < 0:
        parser.error('--limit-writes must be zero or greater')
    try:
        main(args.apply, args.limit_writes)
    except (ValueError, KeyError, TypeError, RuntimeError, OSError) as exc:
        print('Calendar linking stopped:', type(exc).__name__, file=sys.stderr)
        sys.exit(1)
