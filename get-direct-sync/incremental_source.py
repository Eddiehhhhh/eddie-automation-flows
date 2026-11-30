"""Bounded details with complete-list detection and persistent fair audits."""
import bisect
from contextlib import closing
from pathlib import Path
import tempfile
import zlib

from core import Hold, Store, canonical, digest, identity
from remote_state import MAX_COMPRESSED, MAX_RAW

# Leave space for delivery intents, receipts and the source index.
ADMISSION_COMPRESSED_LIMIT = MAX_COMPRESSED - 512 * 1024

class IncrementalSelector:
    def __init__(self,store,paused_ids=(),detail_budget=100,audit_reserve=25,window=False):
        if type(detail_budget) is not int or type(audit_reserve) is not int or not 0<audit_reserve<=detail_budget:raise Hold('invalid_source_budget')
        self.store=store;self.paused=set(map(str,paused_ids));self.budget=detail_budget
        self.previous=dict(store.db.execute('SELECT id,summary_hash FROM source_summaries'))
        self.state=store.get('incremental_source_v1') or {}
        self.window=window
        self.deferred=[nid for nid in self.state.get('deferred_ids',[]) if nid not in self.paused]
        self.window_result={}
        self.audit_order=[]
        if not window:
            known=set(self.previous)|{row[0] for row in store.db.execute('SELECT id FROM inventory')}
            known.update(row[0].split(':',1)[1] for row in store.db.execute("SELECT k FROM journal WHERE k LIKE 'source_hold:%'"))
            known=sorted(known-self.paused)
            offset=bisect.bisect(known,self.state.get('audit_cursor',''))
            self._set_audit((known[offset:]+known[:offset])[:audit_reserve])
        self.selected=set();self.changed=[];self.changed_seen=set();self.new_changed=0;self.committed=False

    def window_position(self):
        cursor = self.state.get('sweep_cursor')
        cycle = self.state.get('sweep_cycle', 0)
        if ((cursor is not None and (type(cursor) not in (str, int) or not 0 < len(str(cursor)) <= 256
                                    or not str(cursor).isprintable()))
                or type(cycle) is not int or cycle < 0):
            raise Hold('invalid_incremental_window')
        return cursor, cycle

    def prepare_window(self, observed, audit_order, cursor, cycle):
        self.window_observed = set(observed)
        self.window_result = {'sweep_cursor': cursor, 'sweep_cycle': cycle}
        held = [sid for sid in observed if sid not in self.paused and
                (self.store.get('source_hold:' + sid) or {}).get('status') == 'held']
        audit = [sid for sid in dict.fromkeys(held[:10] + audit_order) if sid not in self.paused]
        self._set_audit(audit[:self.budget])

    def _set_audit(self, audit_order):
        self.audit_order=audit_order;self.audit=set(audit_order)
        self.changed_limit=self.budget-len(self.audit)
        self.deferred=[nid for nid in self.deferred if nid not in self.audit]
        # Leave capacity for newly observed changes even while an old backlog exists.
        fresh_slots=min(25,max(1,self.changed_limit//3)) if self.changed_limit else 0
        deferred_slots=self.changed_limit-fresh_slots
        deferred = self.deferred if not self.window else [sid for sid in self.deferred if sid in self.window_observed]
        self.reserved=set(deferred[:deferred_slots])
    def __call__(self,summary):
        nid=identity(summary)
        if nid in self.paused:return False
        changed=self.previous.get(nid)!=digest(summary) or self.window and nid in self.deferred
        if changed and nid not in self.changed_seen:self.changed.append(nid);self.changed_seen.add(nid)
        chosen=nid in self.audit
        if not chosen and changed:
            if nid in self.reserved:chosen=True
            elif nid not in self.deferred and self.new_changed<self.changed_limit-len(self.reserved):
                self.new_changed+=1;chosen=True
        if chosen:self.selected.add(nid)
        return chosen
    def scan_state(self,source,snapshots,deferred=()):
        if self.committed or not getattr(source,'scan_complete',False):raise Hold('incomplete_source_scan')
        holds=getattr(source,'holds',[])
        finished=[*snapshots,*holds]
        if {s['id'] for s in finished}!=self.selected or len(finished)!=len(self.selected):raise Hold('source_selection_mismatch')
        if any(s.get('summary_hash')!=source.summaries.get(s['id']) for s in finished):raise Hold('source_summary_mismatch')
        pending=[nid for nid in self.deferred+self.changed if nid not in self.selected and
                 (nid in self.changed_seen or self.window and nid not in self.window_observed)]
        pending=list(dict.fromkeys([*pending, *deferred]))
        return {'audit_cursor':self.audit_order[-1] if self.audit_order else self.state.get('audit_cursor',''),
               'deferred_ids':pending, **self.window_result}
    def commit(self,source,snapshots):
        state=self.scan_state(source,snapshots)
        result=self.store.accept(snapshots,scan_state=state,held_summaries=source.holds)
        self.committed=True
        return result


def record_source_holds(store, snapshots, staged_holds):
    new_source_holds = []
    for value in staged_holds:
        previous = store.get('source_hold:' + value['id'])
        if (previous and previous.get('status') == 'held' and
                all(previous.get(k) == value[k] for k in ('version', 'reason'))):
            continue
        new_source_holds.append(value['id'])
        history_key = 'source_hold_history:' + value['id'] + ':' + value['version']
        if store.get(history_key) is None:
            store.set(history_key, value)
        store.set('source_hold:' + value['id'], dict(value, status='held'))
    for s in snapshots:
        current_key = 'source_hold:' + s['id']
        previous = store.get(current_key)
        if previous and previous.get('status') != 'resolved':
            store.set('source_hold_history:' + s['id'] + ':' + previous['version'], previous)
            store.set(current_key, {'status': 'resolved', 'version': s['version'],
                                    'previous_version': previous['version']})
    return new_source_holds


def admit_window(selector, source, snapshots, batch_size, recent_floor):
    """Publish one bounded source transaction; a large revision cannot freeze the old outbox."""
    store = selector.store
    inventory = dict(store.db.execute('SELECT id,version FROM inventory'))
    holds = source.holds
    changed = [s for s in snapshots if inventory.get(s['id']) != s['version']]
    for hold in holds:
        prior = store.get('source_hold:' + hold['id']) or {}
        if prior.get('status') != 'held' or any(prior.get(k) != hold[k] for k in ('version', 'reason')):
            changed.append(hold)
    fresh = {s['id'] for s in changed if s['id'] not in inventory
             and str(s['note'].get('created_at') or '')[:10] >= recent_floor}
    previous = set(selector.state.get('deferred_ids', []))
    changed.sort(key=lambda s: (s['id'] not in fresh, s['id'] not in previous))
    slots = max(1, batch_size // 2) if store.pending_count() >= batch_size else batch_size
    waiting = changed[slots:]
    oversized = []
    candidates = changed[:slots]
    with tempfile.TemporaryDirectory(prefix='get-source-admission-') as directory:
        path = Path(directory) / 'preview.sqlite'
        preview = Store(path)
        with closing(preview.db):
            while True:
                store.db.backup(preview.db)
                before = preview.db.total_changes
                deferred = [s['id'] for s in waiting] + oversized
                skipped = set(deferred)
                admitted = [s for s in snapshots if s['id'] not in skipped]
                admitted_holds = [h for h in holds if h['id'] not in skipped]
                new_holds = record_source_holds(preview, admitted, admitted_holds)
                state = selector.scan_state(source, snapshots, deferred)
                preview.accept(admitted, scan_state=state, held_summaries=admitted_holds)
                if path.stat().st_size <= MAX_RAW and len(zlib.compress(path.read_bytes())) <= ADMISSION_COMPRESSED_LIMIT:
                    # Copy the exact SQLite image checked above, including row IDs used by the drain cursor.
                    if preview.db.total_changes != before:
                        preview.db.backup(store.db)
                        store._checkpoint()
                    selector.committed = True
                    priority = next((s['id'] for s in admitted if s['id'] in fresh), None)
                    return admitted, new_holds, priority, len(deferred)
                if not candidates:
                    # Preserve the last persisted scan window so the source is retried after drain.
                    return [], [], None, len(changed)
                largest = max(candidates, key=lambda s: len(canonical(s).encode()))
                candidates.remove(largest)
                oversized.append(largest['id'])
                if waiting:
                    candidates.append(waiting.pop(0))
