import atexit
import collections
import logging
import os
import threading
import time

from huey import signals as S


logger = logging.getLogger('huey.stats')


def _short(task):
    return task.rsplit('.', 1)[-1]


class Backend(object):
    def __init__(self, retention_hours=48, max_events=2000, inflight_hours=6):
        self.retention = retention_hours * 3600
        self.max_events = max_events
        self.inflight_retention = inflight_hours * 3600

    def write(self, events):
        """
        Store a batch of events and sync the in-flight tasks.
        """
        raise NotImplementedError

    def read_events(self):
        """
        Return events, newest first.
        """
        raise NotImplementedError

    def read_inflight(self):
        """
        Return running tasks, longest-running first.
        """
        raise NotImplementedError

    def prune(self, now):
        """
        Prune the events based on retention settings.
        """
        pass

    def after_fork(self):
        """
        Called in a forked child, before it writes anything.
        """
        pass

    def disconnect(self):
        """
        Called by the writer thread as it exits.
        """
        pass

    def _inflight_changes(self, events):
        # The last executing or terminal event of a task says whether it is
        # still running. Maps the task id to that executing event, or to None.
        changes = {}
        for row in events:
            if row['signal'] == S.SIGNAL_EXECUTING:
                changes[row['task_id']] = row
            elif row['signal'] in S.TERMINAL:
                changes[row['task_id']] = None
        return changes

    def counts(self, since):
        return dict(collections.Counter(
            row['signal'] for row in self.read_events()
            if row['ts'] > since))

    def recent(self, limit):
        return self.read_events()[:limit]

    def search(self, signal, task, q, limit, offset):
        rows = self.read_events()
        if signal:
            rows = [row for row in rows if row['signal'] == signal]
        if task:
            rows = [row for row in rows if row['task'] == task]
        if q:
            q = q.lower()
            rows = [row for row in rows
                    if q in row['task_id'].lower()
                    or q in row['task'].lower()
                    or q in (row['error'] or '').lower()]
        return len(rows), rows[offset:offset + limit]

    def distinct(self, field):
        return sorted(set(row[field] for row in self.read_events()))

    def totals(self):
        # Number of events and their total duration, by (task, signal).
        counts, durations = collections.Counter(), collections.Counter()
        for row in self.read_events():
            key = row['task'], row['signal']
            counts[key] += 1
            durations[key] += row['duration'] or 0.0
        return counts, durations

    def finished(self, since):
        # (ts, signal) of each task that finished.
        return [(row['ts'], row['signal']) for row in self.read_events()
                if row['ts'] > since and row['signal'] in S.FINISHED]


class MemoryBackend(Backend):
    def __init__(self, **kwargs):
        super(MemoryBackend, self).__init__(**kwargs)
        # Oldest write first. Appending past the cap drops from the front.
        self._events = collections.deque(maxlen=self.max_events)
        self._inflight = {}
        self._lock = threading.Lock()

    def write(self, events):
        with self._lock:
            self._events.extend(events)
            for task_id, row in self._inflight_changes(events).items():
                if row is None:
                    self._inflight.pop(task_id, None)
                else:
                    self._inflight[task_id] = {
                        'task_id': task_id,
                        'task': row['task'],
                        'started': row['ts']}

    def read_events(self):
        with self._lock:
            events = list(self._events)
        # Last-written first. The sort is stable, so events with the same ts
        # stay that way.
        events.reverse()
        events.sort(key=lambda row: row['ts'], reverse=True)
        return events

    def read_inflight(self):
        with self._lock:
            rows = list(self._inflight.values())
        return sorted(rows, key=lambda row: row['started'])

    def prune(self, now):
        with self._lock:
            self._events = collections.deque(
                (row for row in self._events
                 if row['ts'] >= now - self.retention),
                maxlen=self.max_events)
            self._inflight = {
                task_id: row for task_id, row in self._inflight.items()
                if row['started'] >= now - self.inflight_retention}

    def after_fork(self):
        self._lock = threading.Lock()


class HueyStats(object):
    """
    Records the signals of a huey instance, and provides stats.

    Events are buffered and written to the backend from a thread.
    """
    def __init__(self, huey, backend, capture_args=False, flush_interval=0.5,
                 flush_max=200):
        self.huey = huey
        self.backend = backend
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
        if self._stop.is_set():
            return
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._buf = []
        self._start = {}
        self.backend.after_fork()
        self._start_writer()

    def _on_signal(self, signal, task, exc=None):
        try:
            now = time.time()
            t = type(task)
            duration = None
            if signal == S.SIGNAL_EXECUTING:
                self._start[task.id] = now
            elif signal in S.TERMINAL:
                started = self._start.pop(task.id, None)
                if started is not None:
                    duration = now - started

            if signal == S.SIGNAL_ERROR and exc:
                error = repr(exc)[:1000]
            else:
                error = None

            row = {
                'ts': now,
                'task_id': str(task.id),
                'task': '%s.%s' % (t.__module__, t.__name__),
                'signal': signal,
                'duration': duration,
                'error': error,
                'args': self._format_args(task),
            }

            with self._lock:
                self._buf.append(row)
                pending = len(self._buf)
            if pending >= self._flush_max:
                self._wake.set()
        except Exception:
            logger.exception('stats event dropped.')

    def _format_args(self, task):
        if self.capture_args:
            try:
                return ('%r %r' % (task.args, task.kwargs))[:400]
            except Exception:
                return '<unrepresentable>'

    def _writer_loop(self):
        while not self._stop.is_set():
            self._wake.wait(self._flush_interval)
            self._wake.clear()
            self._flush()
        self.backend.disconnect()

    def _flush(self):
        # Held for the whole write, so a shutdown flush waits on the writer.
        with self._flush_lock:
            with self._lock:
                batch = self._buf
                self._buf = []
            if not batch:
                return
            try:
                self.backend.write(batch)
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
            self.backend.prune(now)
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

    # Queries.

    def _format_event(self, row, fmt='%H:%M:%S'):
        return {
            'ts': row['ts'],
            'time': time.strftime(fmt, time.localtime(row['ts'])),
            'task': _short(row['task']),
            'task_full': row['task'],
            'task_id': row['task_id'],
            'signal': row['signal'],
            'duration': row['duration'],
            'error': row['error'],
            'args': row.get('args'),
        }

    def window_counts(self, seconds=86400):
        return self.backend.counts(time.time() - seconds)

    def overview(self, seconds=86400):
        window = self.window_counts(seconds)
        completed = window.get(S.SIGNAL_COMPLETE, 0)
        errors = window.get(S.SIGNAL_ERROR, 0)
        total = completed + errors
        return {
            'completed': completed,
            'errors': errors,
            'retries': window.get(S.SIGNAL_RETRYING, 0),
            'error_rate': (errors / total) if total else 0,
            'inflight': len(self.backend.read_inflight()),
        }

    def recent_events(self, limit=50):
        return [self._format_event(row)
                for row in self.backend.recent(limit)]

    def search_events(self, signal=None, task=None, q=None, limit=100,
                      offset=0):
        """
        Filtered slice of the event log, newest first. Returns the total
        number of matching rows along with the requested page of them.
        """
        total, rows = self.backend.search(signal, task, q, limit, offset)
        return total, [self._format_event(row, '%Y-%m-%d %H:%M:%S')
                       for row in rows]

    def event_signals(self):
        return self.backend.distinct('signal')

    def event_tasks(self):
        return self.backend.distinct('task')

    def inflight(self):
        now = time.time()
        return [
            {'task': _short(row['task']),
             'id': row['task_id'],
             'started': row['started'],
             'elapsed': now - row['started']}
            for row in self.backend.read_inflight()]

    def task_breakdown(self):
        counts, durations = self.backend.totals()
        out = []
        for task in sorted(set(task for task, _ in counts)):
            completed = counts[task, S.SIGNAL_COMPLETE]
            duration = durations[task, S.SIGNAL_COMPLETE]
            out.append({
                'task': _short(task),
                'full': task,
                'executed': counts[task, S.SIGNAL_EXECUTING],
                'completed': completed,
                'errors': counts[task, S.SIGNAL_ERROR],
                'retries': counts[task, S.SIGNAL_RETRYING],
                'avg': (duration / completed) if completed else None})
        out.sort(key=lambda r: (r['executed'], r['completed']), reverse=True)
        return out

    def throughput(self, minutes=60):
        now = time.time()
        buckets = {signal: [0] * minutes for signal in sorted(S.FINISHED)}
        for ts, signal in self.backend.finished(now - minutes * 60):
            idx = int((now - ts) // 60)
            if 0 <= idx < minutes:
                buckets[signal][minutes - 1 - idx] += 1
        return buckets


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
        return [
            {'task': type(t).__name__,
             'id': t.id,
             'priority': t.priority,
             'eta': t.eta}
            for t in huey.pending(limit)]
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
            name, task_id = _short(message.name), message.id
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
        out.append({
            'full': full,
            'task': task_class.__name__,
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
            known.append({
                'full': full,
                'task': _short(full),
                'revoked': False,
                'registered': False,
                'stats': row})

    return {
        'live': live_counts(huey),
        'overview': stats.overview(),
        'known': known,
        'inflight': stats.inflight(),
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


def enable_stats(huey, db=None, backend=None, capture_args=False,
                 flush_interval=0.5, flush_max=200, **options):
    stats = getattr(huey, '_stats', None)
    if stats is None:
        if backend is None:
            # Imported here, so peewee is only needed when a db is given.
            from huey.contrib.stats.sql import PeeweeBackend
            backend = PeeweeBackend(db, huey.name, **options)
        elif db is not None or options:
            raise TypeError('Pass a db and its options, or a backend, but '
                            'not both.')
        stats = HueyStats(huey, backend, capture_args, flush_interval,
                          flush_max)
        huey._stats = stats
        stats.connect()
    return stats
