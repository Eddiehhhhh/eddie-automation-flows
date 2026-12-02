from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
import link_get_recordings_to_calendar as flow

D = '1' * 32
W = '2' * 32
M = '3' * 32
OTHER = '4' * 32


def relation(*ids):
    return {'type': 'relation', 'relation': [{'id': value} for value in ids]}


def note(raw='', original='', stored='2026-08-07', tags=('录音卡笔记',)):
    def rich(value):
        return {'rich_text': [{'plain_text': value}] if value else []}
    return {'properties': {
        '笔记类型': {'select': {'name': '文字笔记'}},
        '标签': {'multi_select': [{'name': tag} for tag in tags]},
        '内容类型': rich(raw), 'Get 创建时间': rich(original),
        '创建时间原值': rich(''), '创建时间': {'date': {'start': stored}},
    }}


class RecordingLinks(unittest.TestCase):
    def test_legacy_tag_and_local_midnight(self):
        self.assertEqual(flow.recording_date(note()), '2026-08-07')
        self.assertEqual(flow.recording_date(note(raw='recorder_flash_audio', tags=(),
                                                  original='2026-08-08T18:04:00Z')), '2026-08-09')
        with self.assertRaisesRegex(flow.Held, 'outside_scope'):
            flow.recording_date(note(tags=('我的录音卡笔记摘录',)))
        with self.assertRaisesRegex(flow.Held, 'invalid_source_date'):
            flow.recording_date(note(original='n/a'))

    def test_conflicting_original_dates(self):
        p = note(original='2026-08-07')
        p['properties']['创建时间原值'] = {'rich_text': [{'plain_text':'2026-08-09'}]}
        with self.assertRaisesRegex(flow.Held, 'source_date_conflict'):
            flow.recording_date(p)

    def test_cross_month_and_duplicate_days(self):
        day = {'id': D, 'properties': {flow.WEEK: relation(W)}}
        self.assertEqual(flow.resolve_targets([day], [M], lambda _: [M, OTHER]),
                         {flow.DAY: D, flow.WEEK: W, flow.MONTH: M})
        other_day = {'id': OTHER, 'properties': {flow.WEEK: relation()}}
        self.assertEqual(flow.resolve_targets([day, other_day], [M], lambda _: [M]),
                         {flow.WEEK: W, flow.MONTH: M})

    def test_reciprocal_duplicate_selection(self):
        days = [{'id': key, 'properties': {flow.WEEK: relation(W)}} for key in [D, OTHER]]
        def confirmed(day, week, month):
            return (day, week, month) == (D, W, M)
        self.assertEqual(flow.resolve_targets(days, [M], lambda _: [M], confirmed)[flow.DAY], D)
        self.assertNotIn(flow.DAY, flow.resolve_targets(days, [M], lambda _: [M], lambda *_: True))

    def test_fill_empty_and_preserve(self):
        wanted = {flow.DAY: D, flow.WEEK: W, flow.MONTH: M}
        p = {'properties': {flow.DAY: relation(D), flow.WEEK: relation(), flow.MONTH: relation(M)}}
        self.assertEqual(flow.missing(p, wanted), {flow.WEEK: {'relation': [{'id': W}]}})
        p['properties'][flow.WEEK] = relation(W)
        self.assertFalse(flow.missing(p, wanted))
        p['properties'][flow.DAY] = relation(OTHER)
        with self.assertRaisesRegex(flow.Held, 'existing_relation_conflict'):
            flow.missing(p, wanted)
        p['properties'][flow.DAY]['has_more'] = True
        with self.assertRaisesRegex(flow.Held, 'incomplete_relation'):
            flow.missing(p, wanted)

    def test_apply_rechecks_then_reads_back_and_counts_noop(self):
        from contextlib import redirect_stdout
        from copy import deepcopy
        from io import StringIO
        from unittest.mock import patch
        import json

        def db(database_id, field_types):
            properties = {}
            for field, kind in field_types.items():
                prop = {'id': field, 'type': kind}
                if kind in ('select', 'multi_select'):
                    prop[kind] = {'options': [{'name': '录音卡笔记'}]}
                elif kind == 'relation':
                    prop[kind] = {'database_id': {'日记中心': D, '周复盘': W,
                                                   '月复盘': M, flow.WEEK_MONTH: M}[field]}
                properties[field] = prop
            return {'id': database_id, 'properties': properties}

        def page(page_id, parent, properties):
            return {'id': page_id, 'object': 'page', 'parent': {'database_id': parent}, 'properties': properties}

        props = note()['properties']
        source_db = db(OTHER, {k: next(iter(v)) for k, v in props.items()} |
                       dict.fromkeys([flow.DAY, flow.WEEK, flow.MONTH], 'relation'))
        day_db = db(D, {'日期': 'date', flow.WEEK: 'relation'})
        week_db = db(W, {flow.WEEK_MONTH: 'relation'})
        month_db = db(M, {'日期 ': 'date'})
        daily = page(D, D, {'日期': {'date': {'start': '2026-08-07'}}, flow.WEEK: relation(W)})
        month = page(M, M, {'日期 ': {'date': {'start': '2026-08-17'}}})
        week = page(W, W, {flow.WEEK_MONTH: relation(M)})
        source = page(OTHER, OTHER, props | {name: relation() for name in (flow.DAY, flow.WEEK, flow.MONTH)})
        pages = {W: week, OTHER: source}
        def query(_, database, filter_, *, property_ids):
            self.assertTrue(property_ids)
            return [deepcopy({D: daily, M: month, OTHER: source}[database])]
        def request(_, method, path):
            self.assertEqual(method, 'GET')
            return deepcopy(pages[path.split('/')[-1]])
        def write(_, page_id, update):
            for name, value in update.items():
                pages[page_id]['properties'][name] = {'type': 'relation', **value}

        output = StringIO()
        with (patch.object(flow, 'load_notion_api_key', return_value='test'),
              patch.object(flow, 'require_env', side_effect=lambda name:
                           json.dumps({'notion_database_id': OTHER}) if name == 'GET_SYNC_CONFIG_JSON' else D),
              patch.object(flow, 'resolve_database', side_effect=lambda _, identity, __:
                           {OTHER: source_db, D: day_db, W: week_db, M: month_db}[identity]),
              patch.object(flow, 'paginate_database', side_effect=query),
              patch.object(flow, 'notion_request', side_effect=request) as get,
              patch.object(flow, 'update_page', side_effect=write) as update,
              redirect_stdout(output)):
            flow.main(True, limit_writes=0)
            update.assert_not_called()
            flow.main(True)
            self.assertEqual(get.call_count, 4)
            flow.main(True)
            update.assert_called_once()
        reports = list(map(json.loads, output.getvalue().splitlines()))
        self.assertEqual(reports[0]['would_link'], 1)
        self.assertEqual(reports[1]['linked_and_verified'], 1)
        self.assertEqual(reports[2]['already_linked'], 1)
