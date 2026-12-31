import collections
import json
import threading
import time

from huey.contrib.stats import Backend


# An event is stored as a JSON array of these.
FIELDS = ('ts', 'task_id', 'task', 'signal', 'duration', 'error', 'args')


class HueyStoreBackend(Backend):
    """
    Keeps events and in-flight tasks in hueystore.
    """
    def __init__(self, storage, retention_hours=48, max_events=10000,
                 inflight_hours=6):
        super(HueyStoreBackend, self).__init__(retention_hours, max_events,
                                               inflight_hours)
        self.storage = storage
        self._lock = threading.Lock()

        # Events read so far, oldest write first, then the number of the last
        # one and its data.
        self._events = collections.deque(maxlen=max_events)
        self._last = 0
        self._last_data = None

    def write(self, events):
        name = self.storage.name
        pipe = self.storage.conn.pipeline(transaction=False)

        data = [json.dumps([row[field] for field in FIELDS])
                for row in events]
        for i in range(0, len(data), 1000):
            pipe.execute_command('EADD', name, *data[i:i + 1000])

        ttl = int(self.inflight_retention * 1000)
        for task_id, row in self._inflight_changes(events).items():
            if row is None:
                pipe.execute_command('UNMARK', name, task_id)
            else:
                value = json.dumps([row['task'], row['ts']])
                pipe.execute_command('MARK', name, task_id, value, ttl)
        pipe.execute()

    def _read(self, after):
        last, *data = self.storage.cmd('EREAD', self.storage.name, after)
        return last, data

    def _read_new(self):
        # Ask for the last event again, along with anything newer. If it is
        # not the same event, then the server restarted, was flushed, or has
        # dropped it, so start over.
        after = max(0, self._last - 1)
        last, data = self._read(after)
        if data and data[0] == self._last_data:
            data = data[1:]
        else:
            self._events.clear()
            self._last_data = None
            if after:
                last, data = self._read(0)

        for item in data:
            self._events.append(dict(zip(FIELDS, json.loads(item))))
            self._last_data = item
        self._last = last

    def read_events(self):
        cutoff = time.time() - self.retention
        with self._lock:
            self._read_new()
            events = [row for row in self._events if row['ts'] >= cutoff]
        # Events with the same ts come out last-written first.
        return sorted(reversed(events), key=lambda row: row['ts'],
                      reverse=True)

    def read_inflight(self):
        items = self.storage.cmd('MARKS', self.storage.name)
        rows = []
        for task_id, value in zip(items[::2], items[1::2]):
            task, started = json.loads(value)
            rows.append({
                'task_id': task_id.decode('utf8'),
                'task': task,
                'started': started,
            })
        return sorted(rows, key=lambda row: row['started'])

    def after_fork(self):
        self._lock = threading.Lock()
