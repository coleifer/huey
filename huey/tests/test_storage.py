import datetime
import hashlib
import itertools
import os
import random
import shutil
import sqlite3
import struct
import threading
import time
import unittest
import uuid
from queue import Queue
from unittest import mock

try:
    import cysqlite
except ImportError:
    cysqlite = None

try:
    from redis.connection import ConnectionPool
    from redis import Redis
    from redis.exceptions import ConnectionError as RedisConnectionError
except ImportError:
    ConnectionPool = Redis = RedisConnectionError = None

from huey.api import CySqliteHuey
from huey.api import Huey
from huey.api import MemoryHuey
from huey.api import PriorityRedisHuey
from huey.api import RedisExpireHuey
from huey.api import RedisHuey
from huey.api import SqliteHuey
from huey.api import chord
from huey.constants import EmptyData
from huey.exceptions import ConfigurationError
from huey.storage import FileStorage
from huey.tests.base import BaseTestCase
from huey.tests.base import CI
from huey.tests.base import SLOW_TESTS
from huey.tests.base import slow_test


def get_redis_version():
    # Major version of the locally-running redis server, or 0 if the redis
    # client library or server are not available.
    if Redis is None:
        return 0
    try:
        info = Redis().info()
    except Exception:
        return 0
    return int(info['redis_version'].split('.', 1)[0])

REDIS_VERSION = get_redis_version()
requires_redis = unittest.skipIf(REDIS_VERSION == 0, 'requires redis server')


class StorageTests(object):
    destructive_reads = True
    supports_ttl = True

    def setUp(self):
        super(StorageTests, self).setUp()
        self.s.flush_all()

    def test_peek_many(self):
        self.s.put_data('k1', b'v1')
        self.s.put_data('k2', b'v2')
        self.assertEqual(self.s.peek_many(['k1', 'kx', 'k2']),
                         {'k1': b'v1', 'k2': b'v2'})
        self.assertEqual(self.s.peek_many(['kx']), {})

    def test_result_items_str_keys(self):
        # Task ids are stored as str, and every backend returns them as str.
        self.s.put_data('k1', b'v1')
        self.s.put_data('k2', b'v2')
        self.assertEqual(self.s.result_items(), {'k1': b'v1', 'k2': b'v2'})

    @slow_test()
    def test_put_if_empty_ttl(self):
        if not self.supports_ttl:
            self.assertRaises(NotImplementedError, self.s.put_if_empty,
                              b'k1', b'v1', 1)
            return

        self.assertTrue(self.s.put_if_empty(b'k1', b'v1', ttl=1))
        self.assertFalse(self.s.put_if_empty(b'k1', b'v2', ttl=1))
        self.assertEqual(self.s.peek_data(b'k1'), b'v1')
        time.sleep(1.1)
        self.assertFalse(self.s.has_data_for_key(b'k1'))
        self.assertTrue(self.s.put_if_empty(b'k1', b'v3'))
        self.assertFalse(self.s.put_if_empty(b'k1', b'v4'))
        self.assertEqual(self.s.peek_data(b'k1'), b'v3')

    def tearDown(self):
        super(StorageTests, self).tearDown()
        self.s.flush_all()

    def test_queue_methods(self):
        for i in range(3):
            self.s.enqueue(b'item-%d' % i)

        # A limit returns exactly the next-N items to be dequeued.
        self.assertEqual(self.s.enqueued_items(2), [b'item-0', b'item-1'])

        # Remove two items (this API is not used, but we'll test it anyways).
        self.assertEqual(self.s.dequeue(), b'item-0')
        self.assertEqual(self.s.queue_size(), 2)
        self.assertEqual(self.s.enqueued_items(), [b'item-1', b'item-2'])
        self.assertEqual(self.s.dequeue(), b'item-1')
        self.assertEqual(self.s.dequeue(), b'item-2')
        self.assertTrue(self.s.dequeue() is None)

        self.assertEqual(self.s.queue_size(), 0)

        # Test flushing the queue.
        self.s.enqueue(b'item-3')
        self.assertEqual(self.s.queue_size(), 1)
        self.s.flush_queue()
        self.assertEqual(self.s.queue_size(), 0)

    def test_schedule_methods(self):
        timestamp = datetime.datetime(2000, 1, 2, 3, 4, 5)
        second = datetime.timedelta(seconds=1)

        items = ((b'p1', timestamp + second),
                 (b'p0', timestamp),
                 (b'n1', timestamp - second),
                 (b'p2', timestamp + second + second))
        for data, ts in items:
            self.s.add_to_schedule(data, ts)

        self.assertEqual(self.s.schedule_size(), 4)

        # A limit returns exactly limit items, soonest first.
        self.assertEqual(self.s.scheduled_items(2), [b'n1', b'p0'])

        # Read from the schedule up-to the "p0" timestamp.
        sched = self.s.read_schedule(timestamp)
        self.assertEqual(sched, [b'n1', b'p0'])

        self.assertEqual(self.s.scheduled_items(), [b'p1', b'p2'])
        self.assertEqual(self.s.schedule_size(), 2)
        sched = self.s.read_schedule(datetime.datetime.now())
        self.assertEqual(sched, [b'p1', b'p2'])
        self.assertEqual(self.s.schedule_size(), 0)
        self.assertEqual(self.s.read_schedule(datetime.datetime.now()), [])

    def test_result_store_methods(self):
        # Put and peek at data. Verify missing keys return EmptyData sentinel.
        self.s.put_data(b'k1', b'v1')
        self.s.put_data(b'k2', b'v2')
        self.assertEqual(self.s.peek_data(b'k2'), b'v2')
        self.assertEqual(self.s.peek_data(b'k1'), b'v1')
        self.assertTrue(self.s.peek_data(b'kx') is EmptyData)
        self.assertEqual(self.s.result_store_size(), 2)

        # Verify we can overwrite existing keys and that pop will remove the
        # key/value pair. Subsequent pop on missing key will return EmptyData.
        self.s.put_data(b'k1', b'v1-x')
        self.assertEqual(self.s.peek_data(b'k1'), b'v1-x')
        self.assertEqual(self.s.pop_data(b'k1'), b'v1-x')
        if self.destructive_reads:
            self.assertTrue(self.s.pop_data(b'k1') is EmptyData)
        else:
            self.assertEqual(self.s.pop_data(b'k1'), b'v1-x')
            self.assertTrue(self.s.delete_data(b'k1'))

        self.assertFalse(self.s.has_data_for_key(b'k1'))
        self.assertTrue(self.s.has_data_for_key(b'k2'))
        self.assertEqual(self.s.result_store_size(), 1)

        # Test put-if-empty.
        self.assertTrue(self.s.put_if_empty(b'k1', b'v1-y'))
        self.assertFalse(self.s.put_if_empty(b'k1', b'v1-z'))
        self.assertEqual(self.s.peek_data(b'k1'), b'v1-y')

        # Test deletion.
        self.assertTrue(self.s.put_if_empty(b'k3', b'v3'))
        self.assertTrue(self.s.delete_data(b'k3'))
        self.assertFalse(self.s.delete_data(b'k3'))

        # Test introspection.
        state = self.s.result_items()  # Normalize keys to unicode strings.
        clean = {k.decode('utf8') if isinstance(k, bytes) else k: v
                 for k, v in state.items()}
        self.assertEqual(clean, {'k1': b'v1-y', 'k2': b'v2'})
        self.s.flush_results()
        self.assertEqual(self.s.result_store_size(), 0)
        self.assertEqual(self.s.result_items(), {})

    def test_wait_result(self):
        key = str(uuid.uuid4())
        self.assertFalse(self.s.wait_result(key, timeout=0.1))
        self.s.put_data(key, b'v1', is_result=True)
        self.assertTrue(self.s.wait_result(key, timeout=1))

    def test_priority(self):
        if not self.s.priority:
            raise unittest.SkipTest('priority support required')

        priorities = (1, None, 5, None, 3, None, 9, None, 7, 0)
        for i, priority in enumerate(priorities):
            item = 'i%s-%s' % (i, priority)
            self.s.enqueue(item.encode('utf8'), priority)

        expected = [b'i6-9', b'i8-7', b'i2-5', b'i4-3', b'i0-1',
                    b'i1-None', b'i3-None', b'i5-None', b'i7-None', b'i9-0']
        self.assertEqual([self.s.dequeue() for _ in range(10)], expected)

    def test_counter(self):
        self.assertEqual(self.s.incr('k1'), 1)
        self.assertEqual(self.s.incr('k1'), 2)
        self.assertEqual(self.s.incr('k2', amount=10), 10)
        self.assertEqual(self.s.incr('k2', amount=-5), 5)
        self.assertEqual(self.s.incr('k2', amount=0), 5)
        self.assertEqual(self.s.incr('k3', 0), 0)

        self.s.delete_counter('k1')
        self.s.delete_counter('kx')
        self.assertEqual(self.s.incr('k1'), 1)
        self.assertEqual(self.s.incr('k2', amount=2), 7)

        self.s.flush_counters()
        self.assertEqual(self.s.incr('k1'), 1)
        self.assertEqual(self.s.incr('k2'), 1)

        # Ensure we don't collide w/result store.
        self.assertEqual(self.s.incr('k1'), 2)
        self.assertFalse(self.s.has_data_for_key('k1'))
        self.s.put_data('k1', b'test')
        self.assertEqual(self.s.incr('k1'), 3)
        self.assertEqual(self.s.pop_data('k1'), b'test')
        self.assertEqual(self.s.incr('k1'), 4)

    @slow_test()
    def test_consumer_integration(self):
        @self.huey.task()
        def task_a(n):
            return n + 1

        @self.huey.task()
        def total(ns):
            return sum(ns)

        with self.consumer_context():
            r1 = task_a(1)
            r2 = task_a(2)
            r3 = task_a(3)

            c = chord([task_a.s(1), task_a.s(2)], total)
            cr = self.huey.enqueue(c)

            self.assertEqual(r1.get(blocking=True, timeout=5), 2)
            self.assertEqual(r2.get(blocking=True, timeout=5), 3)
            self.assertEqual(r3.get(blocking=True, timeout=5), 4)
            self.assertEqual(cr.get(blocking=True, timeout=5), 5)
            self.assertEqual(cr.results(), [2, 3])

            task_a.revoke()
            self.assertTrue(task_a.is_revoked())
            self.assertTrue(task_a.restore())


class AckTests(object):
    def setUp(self):
        super(AckTests, self).setUp()
        self.s.flush_all()

    def tearDown(self):
        super(AckTests, self).tearDown()
        self.s.flush_all()

    def short_lease(self):
        return self.get_huey(lease_timeout=0.05).storage

    def expire_leases(self):
        time.sleep(0.06)

    def test_reserve_ack(self):
        self.s.enqueue(b't1')
        data, receipt = self.s.reserve()
        self.assertEqual(data, b't1')
        self.assertTrue(receipt is not None)
        self.assertEqual(self.s.queue_size(), 0)
        self.assertTrue(self.s.ack(receipt))
        self.assertFalse(self.s.ack(receipt))

    def test_reserve_empty(self):
        self.s.read_timeout = 0.01
        self.assertEqual(self.s.reserve(), (None, None))

    def test_acks_off(self):
        self.s.acks = False
        self.s.enqueue(b't1')
        self.assertEqual(self.s.reserve(), (b't1', None))

    def test_expired_lease_dlq(self):
        s = self.short_lease()
        s.enqueue(b't1')
        data, receipt = s.reserve()
        self.expire_leases()
        self.assertEqual(self.s.dlq_size(), 1)
        self.assertTrue(s.ack(receipt))
        self.assertEqual(self.s.dlq_size(), 0)

    def test_interrupted_task_no_ack(self):
        @self.huey.task()
        def fails():
            raise KeyboardInterrupt
        fails()
        task = self.huey.dequeue()
        self.assertTrue(task.receipt is not None)
        self.huey.execute(task)
        self.assertIsNone(task.receipt)

    def test_lost_lease_warning(self):
        @self.huey.task()
        def task_a(lose_lease):
            if lose_lease:
                self.s.flush_all()

        worker, _ = self.consumer(workers=1).worker_threads[0]
        with mock.patch.object(worker, '_logger') as logger:
            task_a(False)
            worker.loop()
            self.assertEqual(logger.warning.call_count, 0)
            task_a(True)
            worker.loop()
            self.assertEqual(logger.warning.call_count, 1)

    def test_dlq(self):
        s = self.short_lease()
        for data in (b't1', b't2', b't3'):
            s.enqueue(data)
        r1, r2, r3 = [s.reserve()[1] for _ in range(3)]

        self.expire_leases()
        self.assertEqual(self.s.dlq_size(), 3)
        self.assertEqual(self.s.dlq_items(), [b't1', b't2', b't3'])
        self.assertEqual(self.s.dlq_items(2), [b't1', b't2'])

        self.assertEqual(self.s.dlq_requeue(2), 2)
        self.assertEqual(self.s.queue_size(), 2)
        self.assertEqual(self.s.dlq_items(), [b't3'])
        self.assertFalse(self.s.ack(r1))  # Requeued, no longer ours.
        for expected in (b't1', b't2'):
            data, receipt = self.s.reserve()
            self.assertEqual(data, expected)
            self.assertTrue(self.s.ack(receipt))

        self.assertTrue(self.s.ack(r3))
        self.assertEqual(self.s.dlq_items(), [])
        self.assertEqual(self.s.dlq_requeue(), 0)
        self.assertEqual(self.s.queue_size(), 0)

    def test_dlq_receipt(self):
        s = self.short_lease()
        for data in (b't1', b't2', b't3'):
            s.enqueue(data)
        r1, r2, r3 = [s.reserve()[1] for _ in range(3)]
        self.expire_leases()
        self.assertEqual(self.s.dlq_items(receipts=True),
                         [(b't1', r1), (b't2', r2), (b't3', r3)])

        self.assertEqual(self.s.dlq_requeue(receipt=r2), 1)
        self.assertEqual(self.s.dlq_requeue(receipt=r2), 0)
        self.assertTrue(self.s.ack(r1))
        self.assertEqual(self.s.dlq_requeue(receipt=r1), 0)
        self.assertEqual(self.s.dlq_items(), [b't3'])

        # Outstanding leases cannot be requeued.
        data, r4 = self.s.reserve()
        self.assertEqual(data, b't2')
        self.assertEqual(self.s.dlq_requeue(receipt=r4), 0)
        self.assertTrue(self.s.ack(r4))
        self.assertEqual(self.s.queue_size(), 0)

    def test_dlq_priority(self):
        if not self.s.priority:
            self.skipTest('priority support required')

        s = self.short_lease()
        s.enqueue(b't1')
        s.enqueue(b't2', 10)
        s.enqueue(b't3', 10)
        for _ in range(3):
            s.reserve()

        self.expire_leases()
        self.assertEqual(self.s.dlq_items(), [b't2', b't3', b't1'])
        self.assertEqual(self.s.dlq_requeue(), 3)
        self.s.enqueue(b't4', 5)  # Requeued tasks keep their priority.
        self.assertEqual([self.s.reserve()[0] for _ in range(4)],
                         [b't2', b't3', b't4', b't1'])

    def test_flush_dlq(self):
        s = self.short_lease()
        s.enqueue(b't1')
        s.enqueue(b't2')
        _, r1 = s.reserve()
        self.expire_leases()
        _, r2 = self.s.reserve()  # Outstanding lease is not affected.
        self.assertEqual(self.s.dlq_size(), 1)
        self.s.flush_dlq()
        self.assertEqual(self.s.dlq_size(), 0)
        self.assertFalse(self.s.ack(r1))
        self.assertTrue(self.s.ack(r2))

    def test_touch(self):
        s = self.short_lease()
        s.enqueue(b't1')
        d, r = s.reserve()
        self.assertTrue(s.touch(r, 60))

        self.expire_leases()
        self.assertEqual(s.dlq_size(), 0)
        self.assertTrue(s.touch(r))
        self.assertTrue(s.ack(r))

        self.assertFalse(s.touch(9999))


class TestMemoryStorage(StorageTests, BaseTestCase):
    def get_huey(self):
        return MemoryHuey(utc=False)

    def test_put_if_empty_ttl(self):
        self.assertTrue(self.s.put_if_empty(b'k1', b'v1', ttl=1))
        self.assertFalse(self.s.put_if_empty(b'k1', b'v2', ttl=1))

    def test_wait_result_caps_sleep(self):
        with mock.patch('time.sleep', wraps=time.sleep) as sleep:
            self.assertFalse(self.s.wait_result('missing', timeout=0.15))

        # Uncapped, the first three sleeps would total 0.174s.
        self.assertTrue(sum(c.args[0] for c in sleep.mock_calls) < 0.16)

    def test_wait_result_zero_timeout(self):
        # Zero means no timeout. The result is stored during the first sleep.
        store = lambda _: self.s.put_data('k1', b'v1')
        with mock.patch('time.sleep', side_effect=store):
            self.assertTrue(self.s.wait_result('k1', timeout=0))

    def test_put_if_empty_concurrent(self):
        nthreads, nkeys = 8, 20
        barrier = threading.Barrier(nthreads)
        winners = []

        def run(n):
            barrier.wait()
            for i in range(nkeys):
                if self.s.put_if_empty(b'k-%d' % i, b'%d' % n):
                    winners.append(i)

        threads = [threading.Thread(target=run, args=(n,))
                   for n in range(nthreads)]
        for t in threads: t.start()
        for t in threads: t.join()

        # Each key was acquired by exactly one thread.
        self.assertEqual(sorted(winners), list(range(nkeys)))


@requires_redis
class TestRedisStorage(StorageTests, BaseTestCase):
    def get_huey(self):
        return RedisHuey(utc=False)

    @property
    def supports_ttl(self):
        return self.s.supports_hash_ttl

    def test_put_if_empty_ttl_unsupported(self):
        self.s.supports_hash_ttl = False
        self.assertRaises(NotImplementedError, self.s.put_if_empty,
                          b'k1', b'v1', 1)
        self.assertFalse(self.s.has_data_for_key(b'k1'))
        self.assertTrue(self.s.put_if_empty(b'k1', b'v1'))
        self.assertEqual(self.s.peek_data(b'k1'), b'v1')

    def test_conflicting_init_args(self):
        options = {'host': 'localhost', 'url': 'redis://localhost',
                   'connection_pool': ConnectionPool()}
        combinations = itertools.combinations(options.items(), 2)
        for kwargs in (dict(item) for item in combinations):
            self.assertRaises(ConfigurationError, lambda: RedisHuey(**kwargs))

        # None values are fine, however.
        RedisHuey(host=None, port=None, db=None, url='redis://localhost')

    def test_name_not_mangled(self):
        s3 = RedisHuey('app-v1', utc=False).storage
        self.assertEqual(s3.name, 'appv1')
        s1 = RedisHuey('app-v1', utc=False, clean_name=False).storage
        s2 = RedisHuey('appv1', utc=False).storage
        self.assertEqual(s1.name, 'app-v1')
        self.assertNotEqual(s1.queue_key, s2.queue_key)
        s1.flush_all()
        s2.flush_all()
        s1.enqueue(b'i1')
        self.assertEqual(s2.queue_size(), 0)
        self.assertEqual(s1.dequeue(), b'i1')
        s1.flush_all()

    def test_empty_value(self):
        self.s.put_data(b'k1', b'')
        self.assertEqual(self.s.peek_data(b'k1'), b'')
        self.assertEqual(self.s.pop_data(b'k1'), b'')


class TestRedisStorageWaitResult(TestRedisStorage):
    def get_huey(self):
        return RedisHuey(utc=False, notify_result=True, notify_result_ttl=30)

    def test_notify_ttl(self):
        key = str(uuid.uuid4())
        self.s.put_data(key, b'v1', is_result=True)
        ttl = self.s.conn.ttl(self.s.notify_prefix + key)
        self.assertTrue(0 < ttl <= 30)
        self.s.pop_data(key)
        self.assertTrue(self.s.wait_result(key, timeout=1))
        self.assertFalse(self.s.conn.exists(self.s.notify_prefix + key))

    def test_wait_result_multiple_waiters(self):
        key = str(uuid.uuid4())
        q = Queue()
        def waiter():
            q.put(self.s.wait_result(key, timeout=2))
        threads = [threading.Thread(target=waiter) for _ in range(2)]
        for t in threads: t.start()
        time.sleep(0.2)
        self.s.put_data(key, b'v1', is_result=True)
        for t in threads: t.join()
        self.assertEqual([q.get(), q.get()], [True, True])

    def test_wait_result_socket_timeout(self):
        # The wait outlasts a socket timeout shorter than read_timeout.
        s = RedisHuey(utc=False, notify_result=True,
                      socket_timeout=0.1).storage
        key = str(uuid.uuid4())
        timer = threading.Timer(0.3, self.s.put_data, (key, b'v1', True))
        timer.start()
        self.assertTrue(s.wait_result(key, timeout=5))
        timer.join()

    def test_wait_result_read_timeout(self):
        # BLPOP blocks for read_timeout at most. A result whose notification
        # went to another waiter is found on the next pass.
        for timeout in (None, 0, 30):
            key = str(uuid.uuid4())
            store = lambda *a, **kw: self.s.put_data(key, b'v1')
            with mock.patch.object(self.s.conn, 'blpop',
                                   side_effect=store) as blpop:
                self.assertTrue(self.s.wait_result(key, timeout))
            blpop.assert_called_once_with(self.s.notify_prefix + key,
                                          timeout=1)

    def test_wait_result_connection_error(self):
        # A dropped connection is not reported as a timeout.
        with mock.patch.object(self.s.conn, 'blpop',
                               side_effect=RedisConnectionError):
            self.assertRaises(RedisConnectionError, self.s.wait_result, 'k1')


@requires_redis
class TestRedisExpireStorage(StorageTests, BaseTestCase):
    # Note that this does not subclass the StorageTests. This is partly because
    # the functionality should already be covered by the TestRedisStorage, as
    # the RedisExpireStorage is a subclass of RedisStorage -- but also because
    # the way the result store functions is fundamentally different, relying on
    # the database to handle result removal via expiration.
    destructive_reads = False

    def get_huey(self):
        return RedisExpireHuey(expire_time=3600, utc=False, blocking=False)

    def test_expire_results(self):
        self.s.put_data(b'k1', b'v1')
        self.s.put_data(b'k2', b'v2', is_result=True)

        conn = self.s.conn  # Underlying Redis client.

        # By default the put_data() API treats keys as being persistent. If we
        # specifically included the "is_result=True" flag, then the key will be
        # given a TTL.
        self.assertEqual(conn.ttl(self.s.result_key(b'k1')), -1)
        self.assertTrue(3580 <= conn.ttl(self.s.result_key(b'k2')) <= 3600)

        # Non-existent keys return -2. See redis docs for TTL command.
        self.assertEqual(conn.ttl(self.s.result_key(b'k3')), -2)

        # Non-expired keys return -1.
        conn.set(self.s.result_key(b'k3'), b'v3')
        self.assertEqual(conn.ttl(self.s.result_key(b'k3')), -1)

        # Verify behavior of put_if_empty and has_data_for_key.
        self.assertTrue(self.s.has_data_for_key(b'k2'))
        self.assertFalse(self.s.put_if_empty(b'k2', b'v2-x'))
        self.assertFalse(self.s.has_data_for_key(b'k4'))
        self.assertTrue(self.s.put_if_empty(b'k4', b'v4'))

        # Verify behavior of delete.
        self.assertTrue(self.s.delete_data(b'k2'))
        self.assertFalse(self.s.delete_data(b'k2'))

        # Counters expire.
        self.assertEqual(self.s.incr(b'c1'), 1)
        self.assertTrue(3580 <= conn.ttl(self.s.counter_key(b'c1')) <= 3600)

        # Check the result items.
        self.assertEqual(self.s.result_items(), {
            'k1': b'v1',
            'k3': b'v3',
            'k4': b'v4'})
        self.assertEqual(self.s.result_store_size(), 3)

    def test_integration_2(self):
        @self.huey.task()
        def task_a(n):
            return n + 1

        r1, r2, r3 = [task_a(i) for i in (1, 2, 3)]
        r2.revoke()
        self.assertTrue(r2.is_revoked())
        self.assertEqual(self.huey.result_count(), 1)  # Revoke key.

        self.assertEqual(self.execute_next(), 2)
        self.assertEqual(self.huey.result_count(), 2)  # Revoke key and r1.

        self.assertTrue(self.execute_next() is None)
        self.assertEqual(self.huey.result_count(), 1)  # Just r1 now.
        self.assertFalse(r2.is_revoked())

        self.assertEqual(self.execute_next(), 4)
        self.assertEqual(self.huey.result_count(), 2)  # r1 and r3.

        for _ in range(3):
            self.assertEqual(r1(), 2)
            self.assertEqual(r3(), 4)
            r1.reset()
            r3.reset()
        self.assertEqual(self.huey.result_count(), 2)  # r1 and r3 still there.


@unittest.skipIf(REDIS_VERSION < 5, 'Requires Redis >= 5.0')
class TestPriorityRedisStorage(TestRedisStorage):
    def get_huey(self):
        return PriorityRedisHuey(utc=False)


@unittest.skipIf(REDIS_VERSION < 5, 'Requires Redis >= 5.0')
class TestPriorityRedisStorageNotBlocking(TestRedisStorage):
    def get_huey(self):
        return PriorityRedisHuey(utc=False, blocking=False)


@unittest.skipIf(REDIS_VERSION < 5, 'Requires Redis >= 5.0')
class TestRedisStorageAcks(AckTests, BaseTestCase):
    huey_class = RedisHuey

    def get_huey(self, **kwargs):
        return self.huey_class(utc=False, acks=True, **kwargs)

    def test_reserve_wakes_each_worker(self):
        # The wake key has a single member, so each reserve must pass it on.
        results = Queue()
        def reserve():
            s = self.get_huey(read_timeout=10).storage
            data = None
            while data is None:  # Another worker may have beaten us to it.
                data, _ = s.reserve()
            results.put(data)
        threads = [threading.Thread(target=reserve) for _ in range(4)]
        for t in threads: t.start()
        while self.s.conn.info('clients')['blocked_clients'] < 4:
            time.sleep(0.01)

        start = time.monotonic()
        for i in range(4):
            self.s.enqueue(b't%d' % i)
        for t in threads: t.join()
        self.assertTrue(time.monotonic() - start < 5)
        self.assertEqual(sorted(results.get() for _ in threads),
                         [b't0', b't1', b't2', b't3'])

    def test_reserve_enqueued_without_acks(self):
        # Producer does not set the wake key, tasks are found by polling.
        self.huey_class(utc=False).storage.enqueue(b't1')
        self.assertEqual(self.s.reserve()[0], b't1')

    def test_lease_timeout_none(self):
        # Hueystore configs pass None for the default.
        s = self.get_huey(lease_timeout=None).storage
        s.enqueue(b't1')
        data, receipt = s.reserve()
        self.assertEqual(data, b't1')
        self.assertTrue(s.touch(receipt))
        self.assertTrue(s.ack(receipt))

    def test_reserve_retried(self):
        # The client may resend the script if the connection drops before it
        # reads the reply. This must not take a second task.
        self.s.enqueue(b't1')
        self.s.enqueue(b't2')
        with mock.patch('huey.storage.uuid.uuid4') as uuid4:
            uuid4.return_value.hex = 'r1'
            self.assertEqual(self.s.reserve(), (b't1', 'r1'))
            self.assertEqual(self.s.reserve(), (b't1', 'r1'))
        self.assertEqual(self.s.queue_size(), 1)

    def test_no_keys_left(self):
        s = self.short_lease()
        for i in range(3):
            s.enqueue(b't%d' % i)
        s.ack(s.reserve()[1])
        s.reserve()
        self.expire_leases()
        s.dlq_requeue()
        for i in range(2):
            s.ack(s.reserve()[1])
        self.assertEqual(self.s.conn.exists(*self.s.lease_keys), 0)

    def test_consumer_integration(self):
        @self.huey.task(retries=1)
        def task_a(n):
            if n < 0:
                raise ValueError(n)
            return n + 1

        with self.consumer_context():
            r1, r2 = task_a(1), task_a(-1)
            self.assertEqual(r1.get(blocking=True, timeout=5), 2)
            self.trap_exception(lambda: r2.get(blocking=True, timeout=5))

        self.assertEqual(self.s.conn.hlen(self.s.lease_item_key), 0)
        self.assertEqual(self.s.dlq_size(), 0)


class TestPriorityRedisStorageAcks(TestRedisStorageAcks):
    huey_class = PriorityRedisHuey


class TestRedisExpireStorageAcks(TestRedisStorageAcks):
    huey_class = RedisExpireHuey


class TestRedisStorageAcksNotBlocking(TestRedisStorageAcks):
    test_reserve_wakes_each_worker = None

    def get_huey(self, **kwargs):
        kwargs['blocking'] = False
        return super(TestRedisStorageAcksNotBlocking, self).get_huey(**kwargs)


@unittest.skipIf(Redis is None, 'requires redis python module')
class TestRedisStorageOffline(BaseTestCase):
    # Verify client-side behavior using a stub client -- these tests do not
    # require a live redis server.
    def get_huey(self):
        return RedisHuey(utc=False)

    def test_dequeue_error_handling(self):
        s = self.huey.storage

        class StubConnErr(object):
            def brpop(self, key, timeout=None):
                raise RedisConnectionError('cannot connect')
        s.conn = StubConnErr()

        # Connection errors propagate, so the worker logs the error and
        # applies backoff rather than treating it as an empty queue.
        self.assertRaises(RedisConnectionError, s.dequeue)

        class StubEmpty(object):
            def brpop(self, key, timeout=None):
                return None  # BRPOP timed out, queue is empty.
        s.conn = StubEmpty()
        self.assertTrue(s.dequeue() is None)

    def test_enqueued_items_limit(self):
        s = self.huey.storage
        calls = []

        class StubConn(object):
            def lrange(self, key, start, stop):
                calls.append((start, stop))
                # Head of the redis list is the most-recently enqueued item.
                return [b'i2', b'i1', b'i0']
        s.conn = StubConn()

        self.assertEqual(s.enqueued_items(), [b'i0', b'i1', b'i2'])
        self.assertEqual(s.enqueued_items(3), [b'i0', b'i1', b'i2'])

        # With a limit, items are read from the consumption end of the list,
        # e.g. the next-N items to be dequeued.
        self.assertEqual(calls, [(0, -1), (-3, -1)])


class TestSqliteStorage(StorageTests, BaseTestCase):
    supports_ttl = False

    def tearDown(self):
        super(TestSqliteStorage, self).tearDown()
        self.huey.storage.conn.close()
        if os.path.exists('huey_storage.db'):
            os.unlink('huey_storage.db')

    def get_huey(self):
        return SqliteHuey(filename='huey_storage.db', timeout=3)

    def test_create_tables(self):
        huey = SqliteHuey(filename='huey_ct.db', create_tables=False)
        try:
            self.assertRaises(sqlite3.OperationalError, huey.pending_count)
            huey.storage.initialize_schema()
            self.assertEqual(huey.pending_count(), 0)
        finally:
            huey.storage.close()
            if os.path.exists('huey_ct.db'):
                os.unlink('huey_ct.db')

    def test_first_open_waits_for_write_lock(self):
        # Switching a new database to WAL must wait out another connection's
        # write lock rather than fail.
        conn = sqlite3.connect('huey_first.db', isolation_level=None,
                               check_same_thread=False)
        conn.execute('begin immediate')
        t = threading.Timer(0.1, conn.execute, ('commit',))
        t.start()
        try:
            huey = SqliteHuey(filename='huey_first.db')
            self.assertEqual(huey.pending_count(), 0)
            huey.storage.close()
        finally:
            t.join()
            conn.close()
            for suffix in ('', '-wal', '-shm'):
                if os.path.exists('huey_first.db' + suffix):
                    os.unlink('huey_first.db' + suffix)

    def test_timeout(self):
        self.assertEqual(self.s._timeout, 3)
        curs = self.s.conn.execute('pragma busy_timeout')
        self.assertEqual(curs.fetchone(), (3000,))

    def test_read_schedule_large(self):
        n = 5000
        base = datetime.datetime(2000, 1, 1)
        order = list(range(n))
        random.Random(1).shuffle(order)
        for i in order:
            self.s.add_to_schedule(b'%d' % i,
                                   base + datetime.timedelta(seconds=i))
        self.assertEqual(self.s.schedule_size(), n)
        sched = self.s.read_schedule(base + datetime.timedelta(seconds=n))
        self.assertEqual(sched, [b'%d' % i for i in range(n)])
        self.assertEqual(self.s.schedule_size(), 0)

    def test_shared_file_queues(self):
        other = SqliteHuey(name='other', filename='huey_storage.db',
                           timeout=3).storage
        try:
            self.s.enqueue(b'a1')
            other.enqueue(b'b1', priority=5)
            self.s.enqueue(b'a2', priority=3)
            other.enqueue(b'b2')
            self.assertEqual(self.s.queue_size(), 2)
            self.assertEqual(other.queue_size(), 2)
            self.assertEqual(self.s.enqueued_items(), [b'a2', b'a1'])
            self.assertEqual(other.enqueued_items(), [b'b1', b'b2'])
            self.assertEqual(self.s.dequeue(), b'a2')
            self.assertEqual(other.dequeue(), b'b1')
            self.assertEqual(self.s.dequeue(), b'a1')
            self.assertTrue(self.s.dequeue() is None)
            self.assertEqual(other.queue_size(), 1)
            other.flush_queue()
            self.assertTrue(other.dequeue() is None)
        finally:
            other.close()

    def test_dequeue_multithreaded(self):
        nthreads, ntasks = 8, 50
        for i in range(nthreads * ntasks):
            self.s.enqueue(b'%d' % i)

        out_q = Queue()

        def dequeue_tasks():
            while True:
                data = self.s.dequeue()
                if data is None:
                    break
                out_q.put(int(data))

        threads = [threading.Thread(target=dequeue_tasks)
                   for _ in range(nthreads)]
        for t in threads: t.start()
        for t in threads: t.join(timeout=10.)

        self.assertEqual(self.s.queue_size(), 0)
        seen = sorted(out_q.get() for _ in range(out_q.qsize()))
        self.assertEqual(seen, list(range(nthreads * ntasks)))

    def test_task_index(self):
        curs = self.s.conn.execute('select name from sqlite_master where '
                                   'type = ? and tbl_name = ?',
                                   ('index', 'task'))
        self.assertEqual([r[0] for r in curs.fetchall()],
                         ['task_queue_priority_id'])


@unittest.skipIf(cysqlite is None, 'requires cysqlite')
class TestCySqliteStorage(StorageTests, BaseTestCase):
    supports_ttl = False

    def tearDown(self):
        super(TestCySqliteStorage, self).tearDown()
        if os.path.exists('huey_storage.db'):
            os.unlink('huey_storage.db')

    def get_huey(self):
        return CySqliteHuey(filename='huey_storage.db', timeout=3, pragmas={
            'mmap_size': 1024 * 1024 * 32,
            'synchronous': 1,
        })

    def test_pragmas_preserved(self):
        conn = self.s.conn
        self.assertEqual(conn.pragma('mmap_size'), 1024 * 1024 * 32)
        self.assertEqual(conn.pragma('synchronous'), 1)
        self.assertEqual(conn.pragma('journal_mode'), 'wal')

    def test_sqlite_params_normalized(self):
        pragmas = {'mmap_size': 4096}
        huey = CySqliteHuey(filename='huey_np.db', pragmas=pragmas,
                            cache_mb=4, fsync=True, journal_mode='truncate')
        try:
            conn = huey.storage.conn
            self.assertEqual(conn.pragma('mmap_size'), 4096)
            self.assertEqual(conn.pragma('cache_size'), -4000)
            self.assertEqual(conn.pragma('synchronous'), 2)
            self.assertEqual(conn.pragma('journal_mode'), 'truncate')
            self.assertEqual(pragmas, {'mmap_size': 4096})
        finally:
            huey.storage.close()
            if os.path.exists('huey_np.db'):
                os.unlink('huey_np.db')

    def test_create_tables(self):
        huey = CySqliteHuey(filename='huey_ct.db', create_tables=False)
        try:
            self.assertRaises(cysqlite.OperationalError, huey.pending_count)
            huey.storage.initialize_schema()
            self.assertEqual(huey.pending_count(), 0)
        finally:
            huey.storage.close()
            if os.path.exists('huey_ct.db'):
                os.unlink('huey_ct.db')

    def test_timeout(self):
        self.assertEqual(self.s._timeout, 3)
        self.assertEqual(self.s.conn.pragma('busy_timeout'), 3000)


class TestFileStorageMethods(StorageTests, BaseTestCase):
    path = '/tmp/test-huey-storage'
    result_path = '/tmp/test-huey-storage/results'
    queue_path = '/tmp/test-huey-storage/queue'
    supports_ttl = False

    def tearDown(self):
        super(TestFileStorageMethods, self).tearDown()
        for path in (self.path, self.path + '-other'):
            if os.path.exists(path):
                shutil.rmtree(path)

    def test_readers_acquire_lock(self):
        # Files may be removed at any time by a process holding the lock.
        for fn in (lambda: self.s.peek_data('k'), self.s.enqueued_items,
                   self.s.scheduled_items, self.s.result_items,
                   self.s.flush_queue):
            with self.s.lock:
                t = threading.Thread(target=fn, daemon=True)
                t.start()
                t.join(0.02)
                self.assertTrue(t.is_alive())
            t.join(5)
            self.assertFalse(t.is_alive())

    def test_float_priority(self):
        # Fractional priorities are truncated rather than raising.
        self.s.enqueue(b'low', priority=1.5)
        self.s.enqueue(b'high', priority=2.5)
        self.assertEqual(self.s.dequeue(), b'high')
        self.assertEqual(self.s.dequeue(), b'low')

    def get_huey(self):
        return Huey('test-file-storage', storage_class=FileStorage,
                    path=self.path, levels=2, use_thread_lock=True)

    def test_filesystem_result_store(self):
        s = self.huey.storage
        self.assertEqual(s.result_items(), {})

        keys = (b'k1', b'k2', b'kx')
        for key in keys:
            checksum = hashlib.md5(key).hexdigest()
            b0, b1 = checksum[0], checksum[1]
            # Default is to use two levels.
            key_path = os.path.join(self.result_path, b0, b1)
            key_filename = os.path.join(key_path, checksum)

            self.assertFalse(os.path.exists(key_filename))
            self.assertFalse(os.path.exists(key_path))

            s.put_data(key, b'test-%s' % key)
            self.assertTrue(os.path.exists(key_path))
            self.assertTrue(os.path.exists(key_filename))

            self.assertEqual(s.pop_data(key), b'test-%s' % key)
            self.assertTrue(os.path.exists(key_path))
            self.assertFalse(os.path.exists(key_filename))

        # Flushing the results blows away everything.
        s.flush_results()
        self.assertTrue(os.path.exists(self.result_path))
        self.assertEqual(os.listdir(self.result_path), [])

    def test_filesystem_result_items_truncated(self):
        s = self.huey.storage
        s.put_data(b'k1', b'v1')

        filename = s.path_for_key(b'k2')
        os.makedirs(os.path.dirname(filename), exist_ok=True)
        with open(filename, 'wb') as fh:
            fh.write(struct.pack('>I', 8) + b'k2')

        self.assertEqual(s.result_items(), {'k1': b'v1'})

    def test_filesystem_put_data_atomic(self):
        s = self.huey.storage
        s.put_data(b'k1', b'v1')
        self.assertRaises(TypeError, s.put_data, b'k1', object())
        self.assertEqual(s.peek_data(b'k1'), b'v1')
        self.assertEqual(s.result_items(), {'k1': b'v1'})
        self.assertEqual(s.result_store_size(), 1)

    def test_fs_multithreaded(self):
        l = threading.Lock()

        def create_tasks(t, n, q):
            for i in range(n):
                with l:
                    message = str((t * n) + i)
                    self.huey.storage.enqueue(message.encode('utf8'))
                    q.put(message)

        def dequeue_tasks(q):
            while True:
                with l:
                    data = self.huey.storage.dequeue()
                    if data is None:
                        break
                    q.put(data.decode('utf8'))

        nthreads = 10
        ntasks = 50
        in_q = Queue()
        threads = []
        for i in range(nthreads):
            t = threading.Thread(target=create_tasks, args=(i, ntasks, in_q))
            t.daemon = True
            threads.append(t)

        for t in threads: t.start()
        for t in threads: t.join(timeout=10.)

        self.assertEqual(self.huey.pending_count(), nthreads * ntasks)

        out_q = Queue()
        threads = []
        for i in range(nthreads):
            t = threading.Thread(target=dequeue_tasks, args=(out_q,))
            t.daemon = True
            threads.append(t)

        for t in threads: t.start()
        for t in threads: t.join(timeout=10.)

        self.assertEqual(out_q.qsize(), nthreads * ntasks)
        self.assertEqual(self.huey.pending_count(), 0)

        # Ensure that the order in which tasks were enqueued is the order in
        # which they are dequeued.
        for i in range(nthreads * ntasks):
            self.assertEqual(in_q.get(), out_q.get())

    def test_fs_threaded_file_lock(self):
        # Regression: FileLock shared one fd across threads. Contention
        # clobbered it, leaking a held flock and wedging every process.
        storage = FileStorage('lock-test', path=self.path)
        done = []

        def spin(n):
            for i in range(n):
                storage.enqueue(b'x')
                storage.dequeue()
            done.append(n)

        threads = []
        for i in range(4):
            t = threading.Thread(target=spin, args=(100,))
            t.daemon = True
            threads.append(t)

        for t in threads: t.start()
        for t in threads: t.join(timeout=15.)
        self.assertEqual(done, [100, 100, 100, 100])

    @unittest.skipIf(CI, 'skipping test that is flaky on CI')
    def test_consumer_integration(self):
        return super(TestFileStorageMethods, self).test_consumer_integration()


try:
    from huey.contrib.valkey_glide import ValkeyGlideHuey
except ImportError:
    ValkeyGlideHuey = None


@unittest.skipIf(ValkeyGlideHuey is None, 'valkey-glide-sync not installed')
class TestValkeyGlideStorage(StorageTests, BaseTestCase):
    supports_ttl = False

    def get_huey(self):
        return ValkeyGlideHuey(utc=False)


from huey.contrib.hueystore import HueyStoreHuey

def hueystore_running():
    try:
        return HueyStoreHuey().storage.conn.ping()
    except Exception:
        return False

@unittest.skipIf(Redis is None, 'requires redis python module')
class TestHueyStoreStorageOffline(BaseTestCase):
    def get_huey(self):
        return HueyStoreHuey(utc=False)

    def test_wait_result_error_handling(self):
        # Connection errors propagate, rather than look like a timeout.
        exc = RedisConnectionError('cannot connect')
        with mock.patch.object(self.s, 'cmd', side_effect=exc):
            self.assertRaises(RedisConnectionError, self.s.wait_result, 'k1')

@unittest.skipIf(not hueystore_running(), 'hueystore server not running')
class TestHueyStoreStorage(StorageTests, BaseTestCase):
    supports_ttl = True

    def get_huey(self):
        return HueyStoreHuey(utc=False)

    def test_enqueue_scheduled(self):
        timestamp = datetime.datetime(2000, 1, 2, 3, 4, 5)
        second = datetime.timedelta(seconds=1)
        self.s.add_to_schedule(b'n1', timestamp - second, 1)
        self.s.add_to_schedule(b'p0', timestamp, 5)
        self.s.add_to_schedule(b'x0', timestamp)
        self.s.add_to_schedule(b'p1', timestamp + second, 9)

        # Due tasks come back in schedule order and are queued by priority.
        self.assertEqual(self.s.enqueue_scheduled(timestamp),
                         [b'n1', b'p0', b'x0'])
        self.assertEqual(self.s.enqueued_items(), [b'p0', b'n1', b'x0'])
        self.assertEqual(self.s.scheduled_items(), [b'p1'])

        self.assertEqual(self.s.enqueue_scheduled(timestamp), [])
        self.assertEqual(self.s.queue_size(), 3)

    def test_schedule_task(self):
        @self.huey.task()
        def task_a(n):
            return n + 1

        now = datetime.datetime.now()
        seconds = lambda s: now + datetime.timedelta(seconds=s)

        r1 = task_a.schedule((1,), eta=seconds(59), expires=5)
        r2 = task_a.schedule((2,), eta=seconds(60), priority=5)
        for _ in range(2):
            self.assertTrue(self.execute_next() is None)
        self.assertEqual(self.huey.scheduled_count(), 2)

        tasks = self.huey.enqueue_scheduled(seconds(60))
        self.assertEqual([t.id for t in tasks], [r1.id, r2.id])
        self.assertEqual(self.huey.scheduled_count(), 0)
        self.assertEqual(len(self.huey), 2)

        # The priority went to the server, and the expiration counts from
        # the eta.
        t2 = self.huey.dequeue()
        t1 = self.huey.dequeue()
        self.assertEqual((t2.id, t1.id), (r2.id, r1.id))
        self.assertEqual(self.huey.execute(t1, seconds(63)), 2)

@unittest.skipIf(not hueystore_running(), 'hueystore server not running')
class TestHueyStoreStorageAcks(AckTests, BaseTestCase):
    def get_huey(self, **kwargs):
        return HueyStoreHuey(utc=False, acks=True, **kwargs)

    def expire_leases(self):
        if not SLOW_TESTS:
            self.skipTest('skipping slow test')
        time.sleep(1.2)  # Sweep runs 1/s.
