import atexit
import logging
import os
import threading
import time

import peewee

from huey import signals as S


# Signals for when a task stops running. Task itself may still be retried, but
# it will be re-enqueued in that case.
TERMINAL = frozenset((
    S.SIGNAL_COMPLETE, S.SIGNAL_ERROR, S.SIGNAL_CANCELED, S.SIGNAL_INTERRUPTED,
    S.SIGNAL_EXPIRED, S.SIGNAL_REVOKED, S.SIGNAL_TIMEOUT, S.SIGNAL_LOCKED,
    S.SIGNAL_RATE_LIMITED, S.SIGNAL_RETRYING))

database = peewee.DatabaseProxy()

logger = logging.getLogger('huey.stats')


class BaseModel(peewee.Model):
    class Meta:
        database = database


class HueyEvent(BaseModel):
    ts = peewee.DoubleField(index=True)
    queue = peewee.CharField(index=True)
    task_id = peewee.CharField()
    task = peewee.CharField(index=True)
    signal = peewee.CharField()
    duration = peewee.DoubleField(null=True)
    error = peewee.TextField(null=True)
    args = peewee.TextField(null=True)

    class Meta:
        table_name = 'huey_event'


class HueyInflight(BaseModel):
    task_id = peewee.CharField(primary_key=True)
    queue = peewee.CharField(index=True)
    task = peewee.CharField()
    started = peewee.DoubleField()

    class Meta:
        table_name = 'huey_inflight'


MODELS = (HueyEvent, HueyInflight)


def _unwrap_proxy(obj):
    return obj.obj if isinstance(obj, peewee.Proxy) else obj

def _resolve_db(db):
    obj = _unwrap_proxy(db)
    if not isinstance(obj, peewee.Database):
        obj = _unwrap_proxy(getattr(obj, 'database', None))
    if isinstance(obj, peewee.Database):
        return obj
    raise TypeError('Expected a peewee Database or flask_peewee Database, got '
                    '%r' % (db,))


class HueyStats(object):
    def __init__(self, huey, db, retention_hours=48, max_events=2000,
                 inflight_hours=6, capture_args=False, create_tables=True,
                 flush_interval=0.5, flush_max=200):
        self.huey = huey
        self.name = huey.name
        self.db = _resolve_db(db)
        self.retention = retention_hours * 3600
        self.inflight_retention = inflight_hours * 3600
        self.max_events = max_events
        self.capture_args = capture_args
        self._flush_interval = flush_interval
        self._flush_max = flush_max

        self._buf = []
        self._start = {}
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._writer = None
        self._connected = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._prune_at = 0

        if database.obj is None:
            database.initialize(self.db)
        if create_tables:
            # Don't leave a live socket for forked children to inherit.
            was_closed = self.db.is_closed()
            self.db.create_tables(MODELS, safe=True)
            if was_closed:
                self.db.close()

    def connect(self):
        if self._connected:
            return
        self._connected = True
        self.huey.signal()(self._on_signal)
        # Worker processes exit via os._exit, which skips atexit-based flush.
        self.huey.on_shutdown('huey_stats_flush')(self._flush)
        if hasattr(os, 'register_at_fork'):
            os.register_at_fork(after_in_child=self._reset_after_fork)
        self._start_writer()
        atexit.register(self.close)

    def _start_writer(self):
        self._writer = threading.Thread(target=self._writer_loop, daemon=True)
        self._writer.start()

    def _reset_after_fork(self):
        # The writer, its locks and buffered rows stay with the parent.
        # Inherited conns share the parent's socket, so discard, don't close.
        if self._stop.is_set():
            return
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._buf = []
        self._start = {}
        if hasattr(self.db, 'dispose'):
            self.db.dispose()
        else:
            self.db._state.reset()  # peewee < 4.5, no pool support.
        self._start_writer()

    def _on_signal(self, signal, task, exc=None):
        try:
            now = time.time()
            t = type(task)
            duration = None
            if signal == S.SIGNAL_EXECUTING:
                self._start[task.id] = now
            elif signal in TERMINAL:
                started = self._start.pop(task.id, None)
                if started is not None:
                    duration = now - started
            row = {
                'ts': now, 'queue': self.name, 'task_id': str(task.id),
                'task': '%s.%s' % (t.__module__, t.__name__), 'signal': signal,
                'duration': duration,
                'error': repr(exc)[:1000] if (signal == S.SIGNAL_ERROR and exc)
                    else None,
                'args': self._format_args(task) if self.capture_args
                    else None}
            with self._lock:
                self._buf.append(row)
                pending = len(self._buf)
            if pending >= self._flush_max:
                self._wake.set()
        except Exception:
            logger.exception('stats event dropped.')

    def _format_args(self, task):
        try:
            return ('%r %r' % (task.args, task.kwargs))[:400]
        except Exception:
            return '<unrepresentable>'

    def _writer_loop(self):
        while not self._stop.is_set():
            self._wake.wait(self._flush_interval)
            self._wake.clear()
            self._flush()
        if not self.db.is_closed():
            self.db.close()

    def _flush(self):
        # Held for the whole write, so a shutdown flush waits on the writer.
        with self._flush_lock:
            with self._lock:
                batch = self._buf
                self._buf = []
            if not batch:
                return
            # Applied in task_id order so concurrent writers can't deadlock.
            inflight = {}
            for row in batch:
                if row['signal'] == S.SIGNAL_EXECUTING:
                    inflight[row['task_id']] = row
                elif row['signal'] in TERMINAL:
                    inflight[row['task_id']] = None
            try:
                with self.db.atomic():
                    for chunk in peewee.chunked(batch, 100):
                        HueyEvent.insert_many(chunk).execute()
                    for task_id in sorted(inflight):
                        row = inflight[task_id]
                        HueyInflight.delete().where(
                            HueyInflight.task_id == task_id).execute()
                        if row is not None:
                            HueyInflight.insert(
                                task_id=task_id, queue=row['queue'],
                                task=row['task'], started=row['ts']).execute()
            except Exception:
                logger.exception('stats flush failed, dropping %s events.',
                                 len(batch))
                return
            self._maybe_prune()

    def _maybe_prune(self):
        now = time.time()
        if now < self._prune_at:
            return
        self._prune_at = now + 60
        try:
            with self.db.atomic():
                (HueyEvent.delete()
                 .where(HueyEvent.queue == self.name,
                        HueyEvent.ts < now - self.retention).execute())
                cutoff = (HueyEvent.select(HueyEvent.id)
                          .where(HueyEvent.queue == self.name)
                          .order_by(HueyEvent.id.desc())
                          .limit(1).offset(self.max_events).scalar())
                if cutoff is not None:
                    (HueyEvent.delete()
                     .where(HueyEvent.queue == self.name,
                            HueyEvent.id <= cutoff).execute())
                (HueyInflight.delete()
                 .where(HueyInflight.queue == self.name,
                        HueyInflight.started < now - self.inflight_retention)
                 .execute())
        except Exception:
            logger.exception('stats prune failed.')

    def close(self):
        if self._stop.is_set():
            return
        self._stop.set()
        self._wake.set()
        if self._writer is not None:
            self._writer.join(timeout=2)
        # Drain rows appended during the writer's final flush.
        self._flush()

    def _events(self):
        return HueyEvent.select().where(HueyEvent.queue == self.name)

    def window_counts(self, seconds=86400):
        rows = (self._events()
                .where(HueyEvent.ts > time.time() - seconds)
                .select(HueyEvent.signal, peewee.fn.COUNT(HueyEvent.id).alias('n'))
                .group_by(HueyEvent.signal).tuples())
        return {signal: n for signal, n in rows}

    def _format_event(self, row, fmt='%H:%M:%S'):
        return {'ts': row['ts'],
                'time': time.strftime(fmt, time.localtime(row['ts'])),
                'task': row['task'].rsplit('.', 1)[-1],
                'task_full': row['task'], 'task_id': row['task_id'],
                'signal': row['signal'], 'duration': row['duration'],
                'error': row['error'], 'args': row.get('args')}

    def recent_events(self, limit=50):
        rows = (self._events().order_by(HueyEvent.ts.desc(),
                                        HueyEvent.id.desc())
                .limit(limit).dicts())
        return [self._format_event(r) for r in rows]

    def search_events(self, signal=None, task=None, q=None, limit=100,
                      offset=0):
        """
        Filtered slice of the event log, newest first. Returns the total
        number of matching rows along with the requested page of them.
        """
        query = self._events()
        if signal:
            query = query.where(HueyEvent.signal == signal)
        if task:
            query = query.where(HueyEvent.task == task)
        if q:
            query = query.where(HueyEvent.task_id.contains(q) |
                                HueyEvent.task.contains(q) |
                                HueyEvent.error.contains(q))
        total = query.count()
        rows = (query.order_by(HueyEvent.ts.desc(), HueyEvent.id.desc())
                .limit(limit).offset(offset).dicts())
        return total, [self._format_event(r, '%Y-%m-%d %H:%M:%S')
                       for r in rows]

    def event_signals(self):
        rows = (self._events().select(HueyEvent.signal).distinct()
                .order_by(HueyEvent.signal).tuples())
        return [signal for signal, in rows]

    def event_tasks(self):
        rows = (self._events().select(HueyEvent.task).distinct()
                .order_by(HueyEvent.task).tuples())
        return [task for task, in rows]

    def inflight(self):
        now = time.time()
        rows = (HueyInflight.select()
                .where(HueyInflight.queue == self.name)
                .order_by(HueyInflight.started).dicts())
        return [{'task': r['task'].rsplit('.', 1)[-1], 'id': r['task_id'],
                 'started': r['started'], 'elapsed': now - r['started']}
                for r in rows]

    def task_breakdown(self):
        agg = {}
        rows = (self._events()
                .select(HueyEvent.task, HueyEvent.signal,
                        peewee.fn.COUNT(HueyEvent.id).alias('n'),
                        peewee.fn.SUM(HueyEvent.duration).alias('dur'))
                .group_by(HueyEvent.task, HueyEvent.signal).tuples())
        for task, signal, n, dur in rows:
            agg.setdefault(task, {})[signal] = (n, dur or 0.0)
        out = []
        for task, signals in agg.items():
            completed, comp_dur = signals.get(S.SIGNAL_COMPLETE, (0, 0.0))
            out.append({
                'task': task.rsplit('.', 1)[-1], 'full': task,
                'executed': signals.get(S.SIGNAL_EXECUTING, (0, 0.0))[0],
                'completed': completed,
                'errors': signals.get(S.SIGNAL_ERROR, (0, 0.0))[0],
                'retries': signals.get(S.SIGNAL_RETRYING, (0, 0.0))[0],
                'avg': (comp_dur / completed) if completed else None})
        out.sort(key=lambda r: (r['executed'], r['completed']), reverse=True)
        return out

    def throughput(self, minutes=60):
        now = time.time()
        rows = (self._events()
                .where(HueyEvent.ts > now - minutes * 60,
                       HueyEvent.signal.in_([S.SIGNAL_COMPLETE, S.SIGNAL_ERROR]))
                .select(HueyEvent.ts, HueyEvent.signal).tuples())
        complete = [0] * minutes
        error = [0] * minutes
        for ts, signal in rows:
            idx = int((now - ts) // 60)
            if 0 <= idx < minutes:
                slot = minutes - 1 - idx
                if signal == S.SIGNAL_ERROR:
                    error[slot] += 1
                else:
                    complete[slot] += 1
        return {'complete': complete, 'error': error}

    def overview(self, seconds=86400):
        window = self.window_counts(seconds)
        completed = window.get(S.SIGNAL_COMPLETE, 0)
        errors = window.get(S.SIGNAL_ERROR, 0)
        total = completed + errors
        return {'completed': completed, 'errors': errors,
                'retries': window.get(S.SIGNAL_RETRYING, 0),
                'error_rate': (errors / total) if total else 0,
                'inflight': HueyInflight.select().where(
                    HueyInflight.queue == self.name).count()}


def live_counts(huey):
    data = {}
    for key, method in (('pending', huey.pending_count),
                        ('scheduled', huey.scheduled_count),
                        ('results', huey.result_count),
                        ('dlq', huey.storage.dlq_size)):
        try:
            data[key] = method()
        except Exception:
            data[key] = None
    return data


def pending_tasks(huey, limit=50):
    try:
        return [{'task': type(t).__name__, 'id': t.id, 'priority': t.priority,
                 'eta': t.eta} for t in huey.pending(limit)]
    except Exception:
        return []


def scheduled_tasks(huey, limit=50):
    try:
        return [{'task': type(t).__name__, 'id': t.id, 'eta': t.eta}
                for t in huey.scheduled(limit)]
    except Exception:
        return []


def dlq_tasks(huey, limit=50):
    try:
        items = huey.storage.dlq_items(limit, receipts=True)
    except Exception:
        return []

    # Read the message instead of the task, which may not be imported in this
    # process. Tasks that cannot be deserialized also end up in the DLQ.
    accum = []
    for data, receipt in items:
        try:
            message = huey.serializer.deserialize(data)
            name, task_id = message.name.rsplit('.', 1)[-1], message.id
        except Exception:
            name, task_id = '(unreadable)', None
        accum.append({'task': name, 'id': task_id, 'receipt': receipt})
    return accum


def known_tasks(huey):
    out = []
    for full, task_class in sorted(huey._registry._registry.items()):
        try:
            revoked = huey.is_revoked(task_class)
        except Exception:
            revoked = False
        out.append({'full': full, 'task': task_class.__name__,
                    'revoked': revoked})
    return out


def dashboard_context(huey, stats, list_limit=50, event_limit=50,
                      throughput_minutes=60):
    stats_map = {row['full']: row for row in stats.task_breakdown()}
    known = known_tasks(huey)
    for row in known:
        row['stats'] = stats_map.get(row['full'])
        row['registered'] = True
    # Tasks that ran but aren't imported in this (e.g. web) process.
    seen = {row['full'] for row in known}
    for full, row in sorted(stats_map.items()):
        if full not in seen:
            known.append({'full': full, 'task': full.rsplit('.', 1)[-1],
                          'revoked': False, 'registered': False,
                          'stats': row})
    return {'live': live_counts(huey), 'overview': stats.overview(),
            'known': known, 'inflight': stats.inflight(),
            'events': stats.recent_events(event_limit),
            'pending': pending_tasks(huey, list_limit),
            'scheduled': scheduled_tasks(huey, list_limit),
            'dlq': dlq_tasks(huey, list_limit),
            'throughput': stats.throughput(throughput_minutes)}


def run_action(huey, op, form):
    if op == 'revoke_task':
        huey.revoke_all(huey._registry.string_to_task(form['task']))
    elif op == 'restore_task':
        huey.restore_all(huey._registry.string_to_task(form['task']))
    elif op == 'revoke_id':
        huey.revoke_by_id(form['id'])
    elif op == 'restore_id':
        huey.restore_by_id(form['id'])
    elif op == 'flush_queue':
        huey.storage.flush_queue()
    elif op == 'flush_results':
        huey.storage.flush_results()
    elif op == 'flush_schedule':
        huey.storage.flush_schedule()
    elif op == 'flush_locks':
        huey.flush_locks()
    elif op == 'flush_dlq':
        huey.storage.flush_dlq()
    elif op == 'dlq_requeue':
        huey.storage.dlq_requeue(receipt=form.get('receipt'))
    elif op == 'dlq_discard':
        huey.storage.ack(form['receipt'])


def enable_stats(huey, db, **kwargs):
    stats = getattr(huey, '_stats', None)
    if stats is None:
        stats = HueyStats(huey, db, **kwargs)
        huey._stats = stats
        stats.connect()
    return stats
