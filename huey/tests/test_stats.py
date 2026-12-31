import json
import os
import random
import subprocess
import sys
import threading
import time
import unittest
import warnings
from unittest import mock

try:
    import peewee
except ImportError:
    peewee = None

from huey import signals as S
from huey.api import RedisHuey
from huey.contrib import stats as stats_mod
from huey.contrib.hueystore import HueyStoreHuey
from huey.contrib.stats import HueyStats
from huey.contrib.stats import MemoryBackend
from huey.contrib.stats.hueystore import FIELDS
from huey.contrib.stats.hueystore import HueyStoreBackend
from huey.tests.base import BaseTestCase
from huey.tests.test_storage import REDIS_VERSION

if peewee is not None:
    from huey.contrib.stats import sql as sql_mod
    from huey.contrib.stats.sql import HueyEvent
    from huey.contrib.stats.sql import HueyInflight
    from huey.contrib.stats.sql import PeeweeBackend


def hueystore_has_events():
    # The event commands are newer than hueystore itself.
    try:
        HueyStoreHuey().storage.cmd('ELEN', 'huey-stats-test')
    except Exception:
        return False
    return True


class BaseStatsTestCase(BaseTestCase):
    def setUp(self):
        super(BaseStatsTestCase, self).setUp()
        self.stats = None

        @self.huey.task()
        def task_a():
            pass
        self.task_a = task_a

    def tearDown(self):
        if self.stats is not None:
            self.stats.close()
        super(BaseStatsTestCase, self).tearDown()

    def get_stats(self, capture_args=False, flush_interval=0.5, flush_max=200,
                  **options):
        # The remaining options are the backend's.
        self.stats = HueyStats(self.huey, self.get_backend(**options),
                               capture_args, flush_interval, flush_max)
        self.stats.connect()
        return self.stats


@unittest.skipIf(peewee is None, 'requires peewee')
class StatsTestCase(BaseStatsTestCase):
    db_file = '/tmp/huey-stats.db'

    def setUp(self):
        super(StatsTestCase, self).setUp()
        if os.path.exists(self.db_file):
            os.unlink(self.db_file)
        self.db = peewee.SqliteDatabase(self.db_file)
        sql_mod.database.initialize(self.db)

    def tearDown(self):
        super(StatsTestCase, self).tearDown()
        if os.path.exists(self.db_file):
            os.unlink(self.db_file)

    def get_backend(self, **options):
        return PeeweeBackend(self.db, self.huey.name, **options)


class MemoryStatsTestCase(BaseStatsTestCase):
    def get_backend(self, **options):
        return MemoryBackend(**options)


@unittest.skipIf(not hueystore_has_events(), 'requires hueystore with EADD')
class HueyStoreStatsTestCase(BaseStatsTestCase):
    def get_huey(self):
        return HueyStoreHuey('huey-stats-test', utc=False)

    def setUp(self):
        super(HueyStoreStatsTestCase, self).setUp()
        self.s.flush_all()

    def tearDown(self):
        super(HueyStoreStatsTestCase, self).tearDown()
        self.s.flush_all()

    def get_backend(self, **options):
        return HueyStoreBackend(self.s, **options)


def event(ts, task, signal, task_id='t', duration=None, error=None):
    return {'ts': ts, 'task_id': task_id, 'task': task, 'signal': signal,
            'duration': duration, 'error': error, 'args': None}


class TestPeeweeOptional(unittest.TestCase):
    def test_stats_without_peewee(self):
        # A None entry makes "import peewee" fail in the child process.
        code = '''
import sys
sys.modules['peewee'] = None

from huey import MemoryHuey
from huey.contrib.stats import MemoryBackend, enable_stats

huey = MemoryHuey()
stats = enable_stats(huey, backend=MemoryBackend(), flush_interval=60)

@huey.task()
def add(a, b):
    return a + b

add(1, 2)
huey.execute(huey.dequeue())
stats.close()
assert stats.overview()['completed'] == 1

# Only the peewee backend needs peewee.
try:
    enable_stats(MemoryHuey(), db=object())
except ImportError:
    sys.exit(0)
sys.exit(1)
'''
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
        self.assertEqual(subprocess.call([sys.executable, '-c', code],
                                         env=env), 0)


class TestStatsInit(StatsTestCase):
    def test_enable_stats(self):
        enable_stats = stats_mod.enable_stats
        self.stats = enable_stats(self.huey, self.db, max_events=5,
                                  capture_args=True)
        self.assertTrue(self.huey._stats is self.stats)
        self.assertTrue(self.stats.capture_args)
        self.assertTrue(self.stats._writer.is_alive())

        # The remaining options are the peewee backend's.
        backend = self.stats.backend
        self.assertTrue(isinstance(backend, PeeweeBackend))
        self.assertEqual(backend.max_events, 5)
        self.assertEqual(backend.name, self.huey.name)

        # Once per huey.
        self.assertTrue(enable_stats(self.huey, self.db) is self.stats)

    def test_enable_stats_backend(self):
        enable_stats = stats_mod.enable_stats
        backend = MemoryBackend(max_events=5)

        # A backend arrives with its options already set.
        self.assertRaises(TypeError, enable_stats, self.huey, self.db,
                          backend=backend)
        self.assertRaises(TypeError, enable_stats, self.huey, backend=backend,
                          max_events=5)

        self.stats = enable_stats(self.huey, backend=backend, flush_max=7)
        self.assertTrue(self.stats.backend is backend)
        self.assertEqual(self.stats._flush_max, 7)

    def test_init_closes_own_connection(self):
        PeeweeBackend(self.db, self.huey.name)
        self.assertTrue(self.db.is_closed())

    def test_init_preserves_open_connection(self):
        self.db.connect()
        PeeweeBackend(self.db, self.huey.name)
        self.assertFalse(self.db.is_closed())
        self.db.close()


class TestResolveDb(StatsTestCase):
    def test_proxy_unwrap(self):
        proxy = peewee.DatabaseProxy()
        proxy.initialize(self.db)
        self.assertTrue(sql_mod._resolve_db(proxy) is self.db)

        class Wrapper(object):
            database = proxy
        self.assertTrue(sql_mod._resolve_db(Wrapper()) is self.db)

        self.assertRaises(TypeError, sql_mod._resolve_db, object())
        self.assertRaises(TypeError, sql_mod._resolve_db,
                          peewee.DatabaseProxy())


class TestStatsShutdown(StatsTestCase):
    def test_close_drains_what_the_writer_left_behind(self):
        # Real trigger: the writer takes a batch, more rows arrive while it is
        # writing, and the stop flag is set before it finishes. It re-checks
        # the flag before flushing again and exits, stranding the tail. That
        # state is reproduced here by stopping the writer with rows buffered.
        stats = self.get_stats(flush_interval=60)
        stats._stop.set()
        stats._wake.set()
        stats._writer.join(5)
        self.assertFalse(stats._writer.is_alive())

        for _ in range(3):
            self.huey._emit(S.SIGNAL_ENQUEUED, self.task_a.s())
        self.assertEqual(len(stats._buf), 3)
        self.assertEqual(HueyEvent.select().count(), 0)

        stats._stop.clear()          # close() is a no-op once stop is set
        stats.close()

        self.assertEqual(stats._buf, [])
        self.assertEqual(HueyEvent.select().count(), 3)

    def test_shutdown_hook_waits_for_writer(self):
        # A worker calls os._exit right after its shutdown hooks, so the hook
        # must not return while the writer is mid-flush.
        stats = self.get_stats(flush_interval=60)
        self.huey._emit(S.SIGNAL_ENQUEUED, self.task_a.s())
        hook = threading.Thread(target=self.huey._shutdown['huey_stats_flush'])
        with stats._flush_lock:  # Writer is mid-flush.
            hook.start()
            hook.join(0.1)
            self.assertTrue(hook.is_alive())
        hook.join()
        self.assertEqual(HueyEvent.select().count(), 1)


class TestStatsFlush(StatsTestCase):
    def test_inflight_collapse(self):
        stats = self.get_stats(flush_interval=60)
        t1, t2 = self.task_a.s(), self.task_a.s()
        self.huey._emit(S.SIGNAL_EXECUTING, t1)
        self.huey._emit(S.SIGNAL_EXECUTING, t2)
        self.huey._emit(S.SIGNAL_COMPLETE, t1)
        stats._flush()

        # All three events recorded, only the still-running task inflight.
        self.assertEqual(HueyEvent.select().count(), 3)
        self.assertEqual([r.task_id for r in HueyInflight.select()],
                         [str(t2.id)])

    def test_flush_large_batch(self):
        # flush_max above the batch size, so the writer thread never wakes
        # to race this thread's flush.
        stats = self.get_stats(flush_interval=60, flush_max=1000)
        for i in range(250):
            self.huey._emit(S.SIGNAL_ENQUEUED, self.task_a.s())
        stats._flush()
        self.assertEqual(HueyEvent.select().count(), 250)

    def test_attempt_enders_clear_inflight(self):
        stats = self.get_stats(flush_interval=60)
        signals = (S.SIGNAL_TIMEOUT, S.SIGNAL_LOCKED, S.SIGNAL_RATE_LIMITED,
                   S.SIGNAL_RETRYING)
        for signal in signals:
            t = self.task_a.s()
            self.huey._emit(S.SIGNAL_EXECUTING, t)
            self.huey._emit(signal, t)
        stats._flush()

        self.assertEqual(HueyInflight.select().count(), 0)
        rows = dict((e.signal, e.duration) for e in HueyEvent.select()
                    .where(HueyEvent.signal != S.SIGNAL_EXECUTING))
        self.assertEqual(sorted(rows), sorted(signals))
        self.assertTrue(all(d is not None for d in rows.values()))

    def test_recorder_failure_logged_not_raised(self):
        stats = self.get_stats(flush_interval=60)
        with self.assertLogs('huey.stats', 'ERROR'):
            stats._on_signal(S.SIGNAL_EXECUTING, None)
        self.assertEqual(stats._buf, [])

    def test_unrepresentable_args_still_record_the_event(self):
        stats = self.get_stats(flush_interval=60, capture_args=True)

        class Weird(object):
            def __repr__(self):
                raise RuntimeError('repr exploded')

        @self.huey.task()
        def takes_arg(x):
            pass

        self.huey._emit(S.SIGNAL_EXECUTING, takes_arg.s(Weird()))
        self.huey._emit(S.SIGNAL_COMPLETE, takes_arg.s(1))
        stats._flush()

        rows = {e.signal: e.args for e in HueyEvent.select()}
        self.assertEqual(sorted(rows), [S.SIGNAL_COMPLETE, S.SIGNAL_EXECUTING])
        self.assertEqual(rows[S.SIGNAL_EXECUTING], '<unrepresentable>')
        self.assertEqual(rows[S.SIGNAL_COMPLETE], '(1,) {}')

    def test_error_then_retry_duration_attributed_once(self):
        stats = self.get_stats(flush_interval=60)
        t = self.task_a.s()
        self.huey._emit(S.SIGNAL_EXECUTING, t)
        self.huey._emit(S.SIGNAL_ERROR, t)
        self.huey._emit(S.SIGNAL_RETRYING, t)
        stats._flush()

        self.assertEqual(HueyInflight.select().count(), 0)
        rows = dict((e.signal, e.duration) for e in HueyEvent.select())
        self.assertTrue(rows[S.SIGNAL_ERROR] is not None)
        self.assertTrue(rows[S.SIGNAL_RETRYING] is None)


class TestStatsPrune(StatsTestCase):
    def record(self, queue, prefix, n):
        now = time.time()
        HueyEvent.insert_many([
            {'ts': now, 'queue': queue, 'task_id': '%s%s' % (prefix, i),
             'task': 'tests.task_a', 'signal': S.SIGNAL_COMPLETE}
            for i in range(n)]).execute()

    def prune(self, stats):
        stats._prune_at = 0
        stats._maybe_prune()

    def test_max_events_scoped_per_queue(self):
        # Event ids autoincrement across queues, so a prune based on an id
        # window would retain far fewer than max_events per queue.
        stats = self.get_stats(flush_interval=60, max_events=5)
        self.record(self.huey.name, 'a', 3)
        self.record('other', 'x', 10)
        self.record(self.huey.name, 'b', 4)
        self.prune(stats)

        query = (HueyEvent.select()
                 .where(HueyEvent.queue == self.huey.name)
                 .order_by(HueyEvent.id))
        self.assertEqual([e.task_id for e in query],
                         ['a2', 'b0', 'b1', 'b2', 'b3'])
        self.assertEqual(HueyEvent.select()
                         .where(HueyEvent.queue == 'other').count(), 10)

    def test_inflight_hours(self):
        stats = self.get_stats(flush_interval=60, inflight_hours=1)
        now = time.time()
        HueyInflight.insert_many([
            {'task_id': 'told', 'queue': self.huey.name, 'task': 't',
             'started': now - 3700},
            {'task_id': 'tnew', 'queue': self.huey.name, 'task': 't',
             'started': now - 60}]).execute()
        self.prune(stats)
        self.assertEqual([r.task_id for r in HueyInflight.select()], ['tnew'])


class TestDashboardContext(StatsTestCase):
    def test_unregistered_tasks_still_listed(self):
        # A web process does not import the consumer's tasks module, so the
        # table must fall back to whatever the recorder has actually seen.
        stats = self.get_stats(flush_interval=60)
        t = self.task_a.s()
        self.huey._emit(S.SIGNAL_EXECUTING, t)
        self.huey._emit(S.SIGNAL_COMPLETE, t)
        stats._flush()

        full = stats_mod.known_tasks(self.huey)[0]['full']
        self.task_a.unregister()
        self.assertEqual(stats_mod.known_tasks(self.huey), [])

        rows = stats_mod.dashboard_context(self.huey, stats)['known']
        self.assertEqual([r['full'] for r in rows], [full])
        self.assertFalse(rows[0]['registered'])
        self.assertEqual(rows[0]['stats']['completed'], 1)

    def test_registered_tasks_are_marked(self):
        stats = self.get_stats(flush_interval=60)
        rows = stats_mod.dashboard_context(self.huey, stats)['known']
        self.assertTrue(rows[0]['registered'])
        self.assertTrue(rows[0]['stats'] is None)


class TestDashboardDLQ(StatsTestCase):
    def test_unsupported_storage(self):
        context = stats_mod.dashboard_context(self.huey, self.get_stats())
        self.assertEqual(context['live']['dlq'], 0)
        self.assertEqual(context['dlq'], [])


@unittest.skipIf(REDIS_VERSION < 5, 'Requires Redis >= 5.0')
class TestDashboardDLQRedis(StatsTestCase):
    def get_huey(self):
        return RedisHuey(utc=False, acks=True, lease_timeout=0.01)

    def setUp(self):
        super(TestDashboardDLQRedis, self).setUp()
        self.s.flush_all()

    def tearDown(self):
        self.s.flush_all()
        super(TestDashboardDLQRedis, self).tearDown()

    def kill(self, n):
        ids = [self.task_a().id for _ in range(n)]
        for _ in range(n):
            self.s.reserve()
        time.sleep(0.02)
        return ids

    def run_action(self, op, **form):
        stats_mod.run_action(self.huey, op, form)

    def dlq_ids(self):
        return [row['id'] for row in stats_mod.dlq_tasks(self.huey)]

    def test_actions(self):
        t1, t2, t3, t4 = self.kill(4)
        self.assertEqual(stats_mod.live_counts(self.huey)['dlq'], 4)
        self.assertEqual(self.dlq_ids(), [t1, t2, t3, t4])
        r1, r2, _, _ = [r['receipt'] for r in stats_mod.dlq_tasks(self.huey)]

        self.run_action('dlq_requeue', receipt=r1)
        self.assertEqual([t.id for t in self.huey.pending()], [t1])
        self.run_action('dlq_discard', receipt=r2)
        self.assertEqual(self.dlq_ids(), [t3, t4])
        self.run_action('dlq_requeue')
        self.assertEqual([t.id for t in self.huey.pending()], [t1, t3, t4])
        self.assertEqual(self.dlq_ids(), [])

        self.kill(1)
        self.run_action('flush_dlq')
        self.assertEqual(self.dlq_ids(), [])

    def test_unregistered_and_unreadable(self):
        t1, = self.kill(1)
        self.s.enqueue(b'garbage')
        self.s.reserve()
        time.sleep(0.02)
        self.task_a.unregister()  # Not imported by the web process.
        rows = stats_mod.dlq_tasks(self.huey)
        self.assertEqual([(r['task'], r['id']) for r in rows],
                         [('task_a', t1), ('(unreadable)', None)])
        self.assertTrue(all(r['receipt'] for r in rows))


class SearchEventsTests(object):
    def emit(self, task, signal, error=None):
        self.huey._emit(signal, task, error)

    def setup_events(self):
        stats = self.get_stats(flush_interval=60)

        @self.huey.task()
        def task_b():
            pass

        a, b = self.task_a.s(), task_b.s()
        self.emit(a, S.SIGNAL_EXECUTING)
        self.emit(a, S.SIGNAL_COMPLETE)
        self.emit(b, S.SIGNAL_EXECUTING)
        self.emit(b, S.SIGNAL_ERROR, ValueError('kapow'))
        stats._flush()
        return stats

    def test_no_filters_returns_everything_newest_first(self):
        stats = self.setup_events()
        total, rows = stats.search_events()
        self.assertEqual(total, 4)
        self.assertEqual([r['signal'] for r in rows],
                         [S.SIGNAL_ERROR, S.SIGNAL_EXECUTING,
                          S.SIGNAL_COMPLETE, S.SIGNAL_EXECUTING])

    def test_filter_by_signal(self):
        stats = self.setup_events()
        total, rows = stats.search_events(signal=S.SIGNAL_EXECUTING)
        self.assertEqual(total, 2)
        self.assertTrue(all(r['signal'] == S.SIGNAL_EXECUTING for r in rows))

    def test_filter_by_task(self):
        stats = self.setup_events()
        name = stats.event_tasks()[0]
        total, rows = stats.search_events(task=name)
        self.assertEqual(total, 2)
        self.assertTrue(all(r['task_full'] == name for r in rows))

    def test_search_matches_error_task_and_id(self):
        stats = self.setup_events()
        total, rows = stats.search_events(q='kapow')
        self.assertEqual(total, 1)
        self.assertTrue('kapow' in rows[0]['error'])

        total, _ = stats.search_events(q='task_b')
        self.assertEqual(total, 2)

        task_id = stats.search_events()[1][0]['task_id']
        total, rows = stats.search_events(q=task_id)
        self.assertEqual(total, 2)  # executing + error for that task

        self.assertEqual(stats.search_events(q='nope')[0], 0)

    def test_filters_combine(self):
        stats = self.setup_events()
        total, _ = stats.search_events(signal=S.SIGNAL_EXECUTING, q='kapow')
        self.assertEqual(total, 0)

    def test_pagination(self):
        stats = self.setup_events()
        total, page1 = stats.search_events(limit=3, offset=0)
        self.assertEqual((total, len(page1)), (4, 3))

        total, page2 = stats.search_events(limit=3, offset=3)
        self.assertEqual((total, len(page2)), (4, 1))

        ids = [r['ts'] for r in page1] + [r['ts'] for r in page2]
        self.assertEqual(len(set(ids)), len(ids))  # no overlap

    def test_ordered_by_event_time_not_insert_order(self):
        # The producer records "enqueued" and the consumer records the rest,
        # each with its own flush buffer, so insert order is a race. Ordering
        # by row id put "enqueued" above the "complete" that followed it.
        stats = self.get_stats(flush_interval=60)
        now = time.time()
        rows = [{'ts': now + offset, 'queue': self.huey.name, 'task_id': 'abc',
                 'task': 'x.y', 'signal': signal, 'duration': None,
                 'error': None, 'args': None}
                for offset, signal in ((0.2, S.SIGNAL_EXECUTING),
                                       (0.4, S.SIGNAL_COMPLETE),
                                       (0.0, S.SIGNAL_ENQUEUED))]
        stats.backend.write(rows)

        expected = [S.SIGNAL_COMPLETE, S.SIGNAL_EXECUTING, S.SIGNAL_ENQUEUED]
        self.assertEqual([r['signal'] for r in stats.search_events()[1]],
                         expected)
        self.assertEqual([r['signal'] for r in stats.recent_events()],
                         expected)

    def test_search_treats_wildcards_literally(self):
        # A user typing "%" or "a_b" into the search box means those
        # characters, not LIKE wildcards.
        stats = self.get_stats(flush_interval=60)
        now = time.time()
        rows = [{'ts': now + i, 'queue': self.huey.name, 'task_id': 'id%s' % i,
                 'task': task, 'signal': S.SIGNAL_ERROR, 'duration': None,
                 'error': error, 'args': None}
                for i, (task, error) in enumerate((
                    ('app.alpha', None),
                    ('app.pct', 'failed at 100% cpu'),
                    ('app.under', 'a_b mismatch')))]
        stats.backend.write(rows)

        self.assertEqual(stats.search_events(q='%')[0], 1)
        self.assertEqual(stats.search_events(q='_')[0], 1)
        self.assertEqual(stats.search_events(q='100%')[0], 1)
        self.assertEqual(stats.search_events(q='a_b')[0], 1)
        self.assertEqual(stats.search_events(q='a_pha')[0], 0)
        self.assertEqual(stats.search_events(q='alpha')[0], 1)
        self.assertEqual(stats.search_events(q='ALPHA')[0], 1)
        self.assertEqual(stats.search_events(q='\\')[0], 0)
        self.assertEqual(stats.search_events(q="';drop table huey_event;--")[0], 0)
        self.assertEqual(stats.search_events()[0], 3)   # table intact

    def test_filter_options(self):
        stats = self.setup_events()
        self.assertEqual(stats.event_signals(),
                         sorted([S.SIGNAL_COMPLETE, S.SIGNAL_ERROR,
                                 S.SIGNAL_EXECUTING]))
        self.assertEqual(len(stats.event_tasks()), 2)


class TestSearchEvents(SearchEventsTests, StatsTestCase):
    def test_scoped_to_this_queue(self):
        stats = self.setup_events()
        stats.backend.name = 'other-queue'
        self.assertEqual(stats.search_events()[0], 0)
        self.assertEqual(stats.event_signals(), [])


class TestSearchEventsMemory(SearchEventsTests, MemoryStatsTestCase):
    pass


class TestSearchEventsHueyStore(SearchEventsTests, HueyStoreStatsTestCase):
    pass


class QueryTests(object):
    now = 1700000000.0

    def at(self, seconds_ago):
        return self.now - seconds_ago

    def setUp(self):
        super(QueryTests, self).setUp()
        patch = mock.patch('time.time', return_value=self.now)
        patch.start()
        self.addCleanup(patch.stop)

    def test_window_counts(self):
        stats = self.get_stats(flush_interval=60)
        stats.backend.write([
            event(self.at(10), 'app.a', S.SIGNAL_COMPLETE),
            event(self.at(20), 'app.a', S.SIGNAL_COMPLETE),
            event(self.at(30), 'app.a', S.SIGNAL_ERROR),
            event(self.at(90000), 'app.a', S.SIGNAL_COMPLETE)])
        self.assertEqual(stats.window_counts(),
                         {S.SIGNAL_COMPLETE: 2, S.SIGNAL_ERROR: 1})
        self.assertEqual(stats.window_counts(15), {S.SIGNAL_COMPLETE: 1})
        self.assertEqual(stats.window_counts(5), {})

    def test_overview(self):
        stats = self.get_stats(flush_interval=60)
        self.assertEqual(stats.overview(), {
            'completed': 0, 'errors': 0, 'retries': 0, 'error_rate': 0,
            'inflight': 0})

        stats.backend.write([
            event(self.at(40), 'app.a', S.SIGNAL_EXECUTING, 't1'),
            event(self.at(30), 'app.a', S.SIGNAL_ERROR, 't1'),
            event(self.at(30), 'app.a', S.SIGNAL_RETRYING, 't1'),
            event(self.at(20), 'app.a', S.SIGNAL_COMPLETE, 't2'),
            event(self.at(15), 'app.a', S.SIGNAL_COMPLETE, 't3'),
            event(self.at(10), 'app.a', S.SIGNAL_COMPLETE, 't4'),
            event(self.at(5), 'app.a', S.SIGNAL_EXECUTING, 't5')])
        self.assertEqual(stats.overview(), {
            'completed': 3, 'errors': 1, 'retries': 1, 'error_rate': 0.25,
            'inflight': 1})

    def test_recent_events(self):
        stats = self.get_stats(flush_interval=60)
        stats.backend.write([
            event(self.at(n), 'app.a', S.SIGNAL_ENQUEUED, 't%s' % n)
            for n in (30, 10, 50, 20, 40)])
        self.assertEqual([r['task_id'] for r in stats.recent_events()],
                         ['t10', 't20', 't30', 't40', 't50'])

        newest, = stats.recent_events(1)
        newest.pop('time')  # Formatted in the local timezone.
        self.assertEqual(newest, {
            'ts': self.at(10), 'task': 'a', 'task_full': 'app.a',
            'task_id': 't10', 'signal': S.SIGNAL_ENQUEUED, 'duration': None,
            'error': None, 'args': None})

    def test_inflight(self):
        stats = self.get_stats(flush_interval=60)
        stats.backend.write([
            event(self.at(30), 'app.a', S.SIGNAL_EXECUTING, 't1'),
            event(self.at(20), 'app.b', S.SIGNAL_EXECUTING, 't2'),
            event(self.at(50), 'app.a', S.SIGNAL_EXECUTING, 't3')])
        stats.backend.write([
            event(self.at(10), 'app.a', S.SIGNAL_COMPLETE, 't1')])

        # Longest-running first.
        self.assertEqual(stats.inflight(), [
            {'task': 'a', 'id': 't3', 'started': self.at(50), 'elapsed': 50},
            {'task': 'b', 'id': 't2', 'started': self.at(20), 'elapsed': 20}])

    def test_task_breakdown(self):
        stats = self.get_stats(flush_interval=60)
        self.assertEqual(stats.task_breakdown(), [])

        rows = [event(self.at(9), 'app.a', S.SIGNAL_EXECUTING)] * 3
        rows += [event(self.at(8), 'app.a', S.SIGNAL_COMPLETE, duration=1.0),
                 event(self.at(7), 'app.a', S.SIGNAL_COMPLETE, duration=3.0),
                 event(self.at(6), 'app.a', S.SIGNAL_ERROR, duration=9.0),
                 event(self.at(6), 'app.a', S.SIGNAL_RETRYING),
                 event(self.at(5), 'app.b', S.SIGNAL_EXECUTING),
                 event(self.at(4), 'app.b', S.SIGNAL_COMPLETE, duration=0.5),
                 # Never completed, so no average. Ties sort by name.
                 event(self.at(3), 'app.d', S.SIGNAL_EXECUTING),
                 event(self.at(2), 'app.c', S.SIGNAL_EXECUTING)]
        stats.backend.write(rows)

        def row(task, executed, completed, errors, retries, avg):
            return {'task': task, 'full': 'app.%s' % task,
                    'executed': executed, 'completed': completed,
                    'errors': errors, 'retries': retries, 'avg': avg}
        self.assertEqual(stats.task_breakdown(), [
            row('a', 3, 2, 1, 1, 2.0),
            row('b', 1, 1, 0, 0, 0.5),
            row('c', 1, 0, 0, 0, None),
            row('d', 1, 0, 0, 0, None)])

    def test_throughput(self):
        stats = self.get_stats(flush_interval=60)
        self.assertEqual(stats.throughput(2), {
            S.SIGNAL_COMPLETE: [0, 0], S.SIGNAL_ERROR: [0, 0]})

        stats.backend.write([
            event(self.at(30), 'app.a', S.SIGNAL_COMPLETE),
            event(self.at(90), 'app.a', S.SIGNAL_COMPLETE),
            event(self.at(100), 'app.a', S.SIGNAL_EXECUTING),
            event(self.at(150), 'app.a', S.SIGNAL_ERROR),
            event(self.at(170), 'app.a', S.SIGNAL_ERROR),
            event(self.at(200), 'app.a', S.SIGNAL_COMPLETE)])

        # One bucket per minute, oldest first.
        self.assertEqual(stats.throughput(3), {
            S.SIGNAL_COMPLETE: [0, 1, 1], S.SIGNAL_ERROR: [2, 0, 0]})
        self.assertEqual(stats.throughput(1), {
            S.SIGNAL_COMPLETE: [1], S.SIGNAL_ERROR: [0]})

    def test_recorded_signals(self):
        # The same answers when the events arrive through the recorder.
        stats = self.get_stats(flush_interval=60)
        t1, t2 = self.task_a.s(), self.task_a.s()
        self.huey._emit(S.SIGNAL_EXECUTING, t1)
        self.huey._emit(S.SIGNAL_EXECUTING, t2)
        self.huey._emit(S.SIGNAL_COMPLETE, t1)
        stats._flush()

        self.assertEqual([r['id'] for r in stats.inflight()], [t2.id])
        self.assertEqual(stats.overview()['completed'], 1)
        breakdown, = stats.task_breakdown()
        self.assertEqual((breakdown['executed'], breakdown['completed']),
                         (2, 1))

    def test_prune_max_events(self):
        stats = self.get_stats(flush_interval=60, max_events=5)
        stats.backend.write([
            event(self.at(100 - n), 'app.a', S.SIGNAL_ENQUEUED, 't%s' % n)
            for n in range(8)])
        stats.backend.prune(self.now)
        self.assertEqual([r['task_id'] for r in stats.recent_events()],
                         ['t7', 't6', 't5', 't4', 't3'])

    def test_prune_retention(self):
        stats = self.get_stats(flush_interval=60, retention_hours=1,
                               inflight_hours=2)
        stats.backend.write([
            event(self.at(7300), 'app.a', S.SIGNAL_EXECUTING, 'told'),
            event(self.at(3700), 'app.a', S.SIGNAL_EXECUTING, 'tmid'),
            event(self.at(60), 'app.a', S.SIGNAL_EXECUTING, 'tnew')])
        stats.backend.prune(self.now)

        # Events are kept for an hour, in-flight tasks for two.
        self.assertEqual([r['task_id'] for r in stats.recent_events()],
                         ['tnew'])
        self.assertEqual([r['id'] for r in stats.inflight()],
                         ['tmid', 'tnew'])


class TestQueries(QueryTests, StatsTestCase):
    pass


class TestQueriesMemory(QueryTests, MemoryStatsTestCase):
    pass


class TestQueriesHueyStore(QueryTests, HueyStoreStatsTestCase):
    def test_prune_retention(self):
        # Nothing prunes the server. Old events are left out when read.
        stats = self.get_stats(flush_interval=60, retention_hours=1)
        stats.backend.write([
            event(self.at(3700), 'app.a', S.SIGNAL_ENQUEUED, 'told'),
            event(self.at(60), 'app.a', S.SIGNAL_ENQUEUED, 'tnew')])
        self.assertEqual([r['task_id'] for r in stats.recent_events()],
                         ['tnew'])

    def test_inflight_expires(self):
        stats = self.get_stats(flush_interval=60, inflight_hours=0.05 / 3600)
        stats.backend.write([
            event(self.at(1), 'app.a', S.SIGNAL_EXECUTING, 't1')])
        self.assertEqual([r['id'] for r in stats.inflight()], ['t1'])
        time.sleep(0.1)
        self.assertEqual(stats.inflight(), [])

    def test_shared(self):
        # The consumer writes and a web process reads.
        stats = self.get_stats(flush_interval=60)
        reader = HueyStats(self.huey, self.get_backend())
        for i in range(1, 4):
            stats.backend.write([
                event(self.at(9 - i), 'app.a', S.SIGNAL_ENQUEUED, 't%s' % i)])
            self.assertEqual([r['task_id'] for r in reader.recent_events()],
                             ['t%s' % n for n in range(i, 0, -1)])

        self.s.flush_all()
        self.assertEqual(reader.recent_events(), [])

    def test_large_batch(self):
        stats = self.get_stats(flush_interval=60)
        stats.backend.write([
            event(self.at(1), 'app.a', S.SIGNAL_ENQUEUED, 't%s' % i)
            for i in range(2500)])
        self.assertEqual(len(stats.backend.read_events()), 2500)


class FakeEventLog(object):
    """
    Replies to EREAD as hueystore does.
    """
    name = 'q1'

    def __init__(self):
        self.replies = []  # Number of events in each reply.
        self.restart()

    def restart(self):
        self.data = []
        self.dropped = 0

    def add(self, *task_ids):
        for task_id in task_ids:
            row = event(1700000000.0, 'app.a', S.SIGNAL_ENQUEUED, task_id)
            data = json.dumps([row[field] for field in FIELDS])
            self.data.append(data.encode('utf8'))

    def drop(self, n):
        self.data = self.data[n:]
        self.dropped += n

    def cmd(self, command, name, after):
        assert (command, name) == ('EREAD', self.name)
        data = self.data[max(0, after - self.dropped):]
        self.replies.append(len(data))
        return [self.dropped + len(self.data)] + data


class TestHueyStoreReadEvents(unittest.TestCase):
    def setUp(self):
        self.log = FakeEventLog()
        self.backend = HueyStoreBackend(self.log)
        patch = mock.patch('time.time', return_value=1700000000.0)
        patch.start()
        self.addCleanup(patch.stop)

    def assertEvents(self, expected, replies):
        self.log.replies = []
        events = self.backend.read_events()
        # All the timestamps are equal, so this is newest-written first.
        self.assertEqual([row['task_id'] for row in reversed(events)],
                         expected)
        self.assertEqual(self.log.replies, replies)

    def test_reads_only_what_is_new(self):
        self.assertEvents([], [0])
        self.log.add('a', 'b', 'c')
        self.assertEvents(['a', 'b', 'c'], [3])

        # The last event comes back each time, to check that it is the same.
        self.assertEvents(['a', 'b', 'c'], [1])
        self.log.add('d', 'e')
        self.assertEvents(['a', 'b', 'c', 'd', 'e'], [3])

    def test_restart(self):
        self.log.add('a', 'b', 'c')
        self.assertEvents(['a', 'b', 'c'], [3])

        # Fewer events than before the restart.
        self.log.restart()
        self.log.add('d')
        self.assertEvents(['d'], [0, 1])

        # More events than before. The numbers never went backwards.
        self.log.add('e')
        self.assertEvents(['d', 'e'], [2])
        self.log.restart()
        self.log.add('f', 'g', 'h', 'i')
        self.assertEvents(['f', 'g', 'h', 'i'], [3, 4])

    def test_flushed(self):
        self.log.add('a', 'b', 'c')
        self.assertEvents(['a', 'b', 'c'], [3])
        self.log.drop(3)
        self.assertEvents([], [0, 0])
        self.log.add('d')
        self.assertEvents(['d'], [1, 1])

    def test_fell_behind(self):
        self.log.add('a', 'b', 'c')
        self.assertEvents(['a', 'b', 'c'], [3])
        self.log.add('d', 'e', 'f')
        self.log.drop(4)
        self.assertEvents(['e', 'f'], [2, 2])

    def test_max_events(self):
        self.backend = HueyStoreBackend(self.log, max_events=2)
        self.log.add('a', 'b', 'c')
        self.assertEvents(['b', 'c'], [3])
        self.log.add('d')
        self.assertEvents(['c', 'd'], [2])


class TestBackendsAgree(StatsTestCase):
    now = 1700000000.0

    def events(self, n):
        rnd = random.Random(1234)
        tasks = ['app.%s' % name for name in ('alpha', 'beta', 'Gamma', 'pi')]
        signals = [S.SIGNAL_ENQUEUED, S.SIGNAL_EXECUTING, S.SIGNAL_COMPLETE,
                   S.SIGNAL_COMPLETE, S.SIGNAL_ERROR, S.SIGNAL_RETRYING]
        rows = []
        for i in range(n):
            signal = rnd.choice(signals)
            timed = signal in (S.SIGNAL_COMPLETE, S.SIGNAL_ERROR)
            rows.append(event(
                # Whole seconds, so that some events share a timestamp.
                self.now - rnd.randrange(3 * 3600),
                rnd.choice(tasks), signal, 'ID-%s' % rnd.randrange(n // 3),
                rnd.random() * 5 if timed else None,
                'Boom(%s)' % i if signal == S.SIGNAL_ERROR else None))
        return rows

    def test_same_answers(self):
        rows = self.events(600)
        sql = PeeweeBackend(self.db, 'q1')
        mem = MemoryBackend()
        self.write(rows, sql, mem)
        self.assertSameAnswers(mem, sql)
        self.assertEqual(mem.read_events(), [
            dict((key, row[key]) for key in rows[0])
            for row in sql.read_events()])
        self.assertEqual(mem.read_inflight(), [
            dict((key, row[key]) for key in ('task_id', 'task', 'started'))
            for row in sql.read_inflight()])

    @unittest.skipIf(not hueystore_has_events(),
                     'requires hueystore with EADD')
    def test_same_answers_hueystore(self):
        storage = HueyStoreHuey('huey-stats-test').storage
        storage.flush_all()
        self.addCleanup(storage.flush_all)
        rows = self.events(600)
        mem = MemoryBackend()
        store = HueyStoreBackend(storage)
        self.write(rows, mem, store)
        self.assertSameAnswers(store, mem)
        with mock.patch('time.time', return_value=self.now):
            self.assertEqual(store.read_events(), mem.read_events())
        self.assertEqual(store.read_inflight(), mem.read_inflight())

    def write(self, rows, *backends):
        for backend in backends:
            for i in range(0, len(rows), 150):
                batch = rows[i:i + 150]
                backend.write(batch)

    def assertSameAnswers(self, a_backend, b_backend):
        queries = [
            ('window_counts', ()), ('window_counts', (900,)),
            ('overview', ()), ('recent_events', ()), ('recent_events', (7,)),
            ('event_signals', ()), ('event_tasks', ()), ('inflight', ()),
            ('throughput', ()), ('throughput', (5,)),
            ('search_events', ()),
            ('search_events', (S.SIGNAL_ERROR,)),
            ('search_events', (None, 'app.beta')),
            ('search_events', (None, None, 'BOOM(1')),
            ('search_events', (None, None, 'id-7', 10, 5)),
            ('search_events', (None, None, 'gamma')),
            ('search_events', (S.SIGNAL_COMPLETE, 'app.pi', 'p', 20, 20))]
        a_stats = HueyStats(self.huey, a_backend)
        b_stats = HueyStats(self.huey, b_backend)
        with mock.patch('time.time', return_value=self.now):
            for name, args in queries:
                self.assertEqual(getattr(a_stats, name)(*args),
                                 getattr(b_stats, name)(*args), (name, args))

            # Durations are summed in a different order.
            breakdown = a_stats.task_breakdown()
            self.assertEqual(len(breakdown), 4)
            for a, b in zip(breakdown, b_stats.task_breakdown()):
                self.assertAlmostEqual(a.pop('avg'), b.pop('avg'))
                self.assertEqual(a, b)


@unittest.skipIf(not hasattr(os, 'register_at_fork'), 'requires fork()')
class TestStatsFork(StatsTestCase):
    def fork_child(self, child_fn):
        with warnings.catch_warnings():
            # Forking with the writer thread running is the scenario under
            # test. Silence the 3.12+ fork-in-threaded-process warning.
            warnings.simplefilter('ignore', DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            # The child must exit here. Returning would resume the test
            # runner inside the fork. Exit code 3 means child_fn raised.
            try:
                code = child_fn()
            except BaseException:
                code = 3
            os._exit(code)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        return os.WEXITSTATUS(status)

    def test_writer_restarted_in_child(self):
        stats = self.get_stats(flush_interval=0.05)
        parent_writer = stats._writer
        task = self.task_a.s()

        def child():
            if stats._writer is parent_writer or not stats._writer.is_alive():
                return 1
            self.huey._emit(S.SIGNAL_EXECUTING, task)
            self.huey._emit(S.SIGNAL_COMPLETE, task)
            deadline = time.time() + 5
            while time.time() < deadline:
                query = HueyEvent.select().where(
                    HueyEvent.signal == S.SIGNAL_COMPLETE)
                if query.count() == 1:
                    return 0
                time.sleep(0.02)
            return 2

        self.assertEqual(self.fork_child(child), 0)
        self.assertTrue(parent_writer.is_alive())
        self.assertEqual(
            sorted(e.signal for e in HueyEvent.select()),
            [S.SIGNAL_COMPLETE, S.SIGNAL_EXECUTING])

    def test_buffered_rows_written_by_parent_alone(self):
        stats = self.get_stats(flush_interval=60)
        self.huey._emit(S.SIGNAL_ENQUEUED, self.task_a.s())
        self.assertEqual(len(stats._buf), 1)

        def child():
            if stats._buf:
                return 1
            return 0

        self.assertEqual(self.fork_child(child), 0)

        stats._flush()
        query = HueyEvent.select().where(HueyEvent.signal == S.SIGNAL_ENQUEUED)
        self.assertEqual(query.count(), 1)

    def test_shutdown_hook_flushes_in_child(self):
        # flush_interval=60 so only the shutdown hook can have written it.
        self.get_stats(flush_interval=60)

        def child():
            self.huey._emit(S.SIGNAL_EXECUTING, self.task_a.s())
            for hook in self.huey._shutdown.values():
                hook()
            return 0 if HueyEvent.select().count() == 1 else 1

        self.assertEqual(self.fork_child(child), 0)

    def test_closed_recorder_not_revived(self):
        stats = self.get_stats()
        stats.close()
        parent_writer = stats._writer
        def child():
            if stats._writer is parent_writer:
                return 0
            return 1

        self.assertEqual(self.fork_child(child), 0)
