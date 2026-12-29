import datetime
import decimal
try:
    import gzip
except ImportError:
    gzip = None
import unittest
try:
    import zlib
except ImportError:
    zlib = None

from huey.api import MemoryHuey
from huey.api import chord
from huey.exceptions import TaskException
from huey.serializer import JSONSerializer
from huey.serializer import Serializer
from huey.serializer import SignedJSONSerializer
from huey.tests.base import BaseTestCase
from huey.utils import Error
from huey.utils import SKIPPED


class TestSerializer(BaseTestCase):
    data = [
        None,
        0, 1,
        b'a' * 1024,
        ['k1', 'k2', 'k3'],
        {'k1': 'v1', 'k2': 'v2', 'k3': 'v3'}]

    def _test_serializer(self, s):
        for item in self.data:
            self.assertEqual(s.deserialize(s.serialize(item)), item)

    def test_serializer(self):
        self._test_serializer(Serializer())

    @unittest.skipIf(gzip is None, 'gzip module not installed')
    def test_serializer_gzip(self):
        self._test_serializer(Serializer(compression=True))

    @unittest.skipIf(zlib is None, 'zlib module not installed')
    def test_serializer_zlib(self):
        self._test_serializer(Serializer(compression=True, use_zlib=True))

    @unittest.skipIf(zlib is None, 'zlib module not installed')
    @unittest.skipIf(gzip is None, 'gzip module not installed')
    def test_mismatched_compression(self):
        for use_zlib in (False, True):
            s = Serializer()
            scomp = Serializer(compression=True, use_zlib=use_zlib)
            for item in self.data:
                self.assertEqual(scomp.deserialize(s.serialize(item)), item)


class TestJSONSerializer(BaseTestCase):
    def get_huey(self):
        return MemoryHuey(utc=False, serializer=JSONSerializer())

    def test_types(self):
        dt = datetime.datetime(2026, 1, 2, 3, 4, 5, 6)
        data = [
            None, True, 1, 1.5, 'k\u00e9y', [1, [2]], {'k1': {'k2': [3]}},
            dt, dt.replace(tzinfo=datetime.timezone.utc),
            [datetime.timedelta(days=1, microseconds=2)],
            Error({'error': 'e1', 'retries': 0}),
            {'__huey__': 'error', 'value': [dt]}]  # Not decoded as an Error.

        for s in (JSONSerializer(), JSONSerializer(compression=True),
                  SignedJSONSerializer(secret='s1')):
            for item in data:
                res = s.deserialize(s.serialize(item))
                self.assertEqual(res, item)
                self.assertTrue(type(res) is type(item))
            self.assertTrue(s.deserialize(s.serialize(SKIPPED)) is SKIPPED)
            self.assertEqual(s.deserialize(s.serialize((1, 2))), [1, 2])
            self.assertEqual(s.deserialize(s.serialize({1: 2})), {'1': 2})
            for item in (b'b1', {1}, decimal.Decimal('1'), ValueError('x')):
                self.assertRaises(TypeError, s.serialize, [item])

    def test_signed(self):
        s = SignedJSONSerializer(secret='s1')
        data = s.serialize(['k1'])
        self.assertTrue(data.startswith(b'["k1"]:'))
        for bad in (data.replace(b'k1', b'k2'), JSONSerializer().serialize(1),
                    SignedJSONSerializer(secret='s2').serialize(['k1'])):
            self.assertRaises(ValueError, s.deserialize, bad)

    def test_task(self):
        @self.huey.task()
        def task_a(*args, **kwargs): pass

        eta = datetime.datetime(2026, 1, 2, 3, 4, 5, 6)
        task = task_a.s(1, k='v', eta=eta, retries=2, priority=3,
                        expires=datetime.timedelta(seconds=60))
        task.resolve_expires(False)
        task.then(task_a, 2).error(task_a, 3)

        res = self.huey.deserialize_task(self.huey.serialize_task(task))
        self.assertEqual(res, task)
        for attr in ('args', 'kwargs', 'retries', 'priority', 'expires',
                     'expires_resolved', 'on_complete', 'on_error'):
            self.assertEqual(getattr(res, attr), getattr(task, attr))
        self.assertEqual(res.on_complete.args, (2,))
        self.assertEqual(res.on_error.args, (3,))

    def test_minimal_message(self):
        # Written by some other client.
        @self.huey.task(retries=1)
        def add(a, b): return a + b

        self.s.enqueue(b'{"__huey__": "message", "value": '
                       b'{"name": "huey.tests.test_serializer.add", '
                       b'"args": [1], "kwargs": {"b": 2}}}')
        task, = self.huey.pending()
        self.assertEqual(task.retries, 1)
        self.assertEqual(self.execute_next(), 3)

    def test_chord_pipeline(self):
        @self.huey.task()
        def div(a, b): return a / b

        @self.huey.task()
        def pair(n): return n, n + 1

        @self.huey.task()
        def agg(results): return results

        members = [pair.s(1).then(div), div.s(1, 0), pair.s(3)]
        r = self.huey.enqueue(chord(members, agg))
        self.huey.revoke(members[2])
        while len(self.huey):
            self.execute_next()

        value, error, skipped = r()
        self.assertEqual(value, 0.5)
        self.assertIn('ZeroDivisionError', error.metadata['error'])
        self.assertTrue(skipped is SKIPPED)

    def test_on_error(self):
        state = []
        @self.huey.task()
        def fail(): raise ValueError('uh-oh')

        @self.huey.task()
        def on_err(exc): state.append(exc)

        def assertHandled():
            r = self.huey.enqueue(fail.s().error(on_err))
            while len(self.huey):
                self.execute_next()
            exc = state.pop()
            self.assertTrue(isinstance(exc, TaskException))
            self.assertEqual(str(exc), "ValueError('uh-oh')")
            self.assertEqual(exc.metadata['task_id'], r.id)
            self.assertIn('Traceback', exc.metadata['traceback'])

        assertHandled()
        self.huey.immediate = True
        assertHandled()
