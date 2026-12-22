import asyncio
from unittest import mock

from huey.api import Result
from huey.api import Task
from huey.contrib.asyncio import aget_result
from huey.contrib.asyncio import aget_result_group
from huey.exceptions import ResultTimeout
from huey.exceptions import TaskException
from huey.tests.base import BaseTestCase


class TestAsyncioHelpers(BaseTestCase):
    def setUp(self):
        super(TestAsyncioHelpers, self).setUp()
        self.huey.immediate = True

    def test_aget_result(self):
        @self.huey.task()
        def task_a(n):
            return n + 1

        async def main():
            return await aget_result(task_a(1))
        self.assertEqual(asyncio.run(main()), 2)

    def test_aget_result_error(self):
        @self.huey.task()
        def task_e():
            raise ValueError('uh-oh')

        async def main():
            return await aget_result(task_e())
        self.assertRaises(TaskException, asyncio.run, main())

    def test_aget_result_timeout(self):
        res = Result(self.huey, Task(id='missing'))

        async def main():
            return await aget_result(res, timeout=0.05)
        self.assertRaises(ResultTimeout, asyncio.run, main())

    def test_aget_result_timeout_caps_sleep(self):
        res = Result(self.huey, Task(id='missing'))
        with mock.patch('asyncio.sleep', wraps=asyncio.sleep) as sleep:
            with self.assertRaises(ResultTimeout):
                asyncio.run(aget_result(res, timeout=0.15))

        # Uncapped, the first two sleeps would total 0.215s.
        self.assertTrue(sum(c.args[0] for c in sleep.mock_calls) < 0.16)

    def test_aget_result_zero_timeout(self):
        # Zero means no timeout. The result is stored during the first sleep.
        res = Result(self.huey, Task(id='t1'))

        async def store(_):
            self.huey.put_result('t1', 3)
        with mock.patch('asyncio.sleep', side_effect=store):
            self.assertEqual(asyncio.run(aget_result(res, timeout=0)), 3)

    def test_aget_result_group(self):
        @self.huey.task()
        def task_a(n):
            return n + 1

        async def main():
            return await aget_result_group(task_a.map([1, 2, 3]))
        self.assertEqual(asyncio.run(main()), [2, 3, 4])
