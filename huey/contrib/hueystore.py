import calendar

try:
    from redis import ConnectionPool
    from redis import Redis
    from redis.exceptions import TimeoutError
except ImportError:
    ConnectionPool = Redis = TimeoutError = None

from huey.api import Huey
from huey.constants import EmptyData
from huey.exceptions import ConfigurationError
from huey.storage import BaseStorage


def ttl_to_ms(ttl):
    return max(1, int(ttl * 1000)) if ttl else 0


class HueyStoreStorage(BaseStorage):
    redis_client = Redis

    def __init__(self, name='huey', blocking=True, acks=False, result_ttl=None,
                 read_timeout=1, lease_timeout=None, connection_pool=None,
                 url=None, **connection_params):
        self.name = name
        self.blocking = blocking
        self.acks = acks
        self.result_ttl = result_ttl
        self.read_timeout = read_timeout
        self.lease_timeout = lease_timeout

        if self.acks and not self.blocking:
            raise ConfigurationError('blocking must be enabled when acks=True')

        if Redis is None:
            raise ConfigurationError('"redis" python module not found, cannot '
                                     'use Redis storage backend. Run "pip '
                                     'install redis" to install.')

        # Drop common empty values from the connection_params.
        for p in ('host', 'port', 'db'):
            if p in connection_params and connection_params[p] is None:
                del connection_params[p]

        if sum(1 for p in (url, connection_pool, connection_params) if p) > 1:
            raise ConfigurationError(
                'The connection configuration is over-determined. '
                'Please specify only one of the following: '
                '"url", "connection_pool", or "connection_params"')

        if url:
            connection_pool = ConnectionPool.from_url(url, protocol=2,
                                                      socket_timeout=None)
        elif connection_pool is None:
            connection_params.setdefault('port', 6377)
            connection_params.setdefault('protocol', 2)
            connection_params.setdefault('socket_timeout', None)
            connection_pool = ConnectionPool(**connection_params)

        self.pool = connection_pool
        self.conn = self.redis_client(connection_pool=connection_pool)
        self.connection_params = connection_params

    def convert_ts(self, ts):
        return calendar.timegm(ts.utctimetuple()) * 1000000 + ts.microsecond

    def cmd(self, *args):
        return self.conn.execute_command(*args)

    def enqueue(self, data, priority=None):
        self.cmd('ENQ', self.name, priority or 0, data)

    def dequeue(self):
        if self.blocking:
            try:
                return self.cmd('BDEQ', self.name,
                                ttl_to_ms(self.read_timeout))
            except TimeoutError:
                # Empty or timed out. ConnectionError propagates for backoff.
                return None
        else:
            return self.cmd('DEQ', self.name)

    def reserve(self):
        if not self.acks:
            return super(HueyStoreStorage, self).reserve()
        try:
            result = self.cmd('BLEASE', self.name,
                              ttl_to_ms(self.read_timeout),
                              ttl_to_ms(self.lease_timeout))
        except TimeoutError:
            result = None
        if result is None:
            return (None, None)
        receipt, data = result
        return (data, receipt)

    def ack(self, receipt):
        return self.cmd('ACK', self.name, receipt)

    def touch(self, receipt, timeout=None):
        timeout = ttl_to_ms(timeout or self.lease_timeout)
        return self.cmd('TOUCH', self.name, receipt, timeout) != 0

    def queue_size(self):
        return self.cmd('QLEN', self.name)

    def enqueued_items(self, limit=None):
        if limit is not None and limit <= 0:
            return []
        return self.cmd('QITEMS', self.name, limit or 0)

    def flush_queue(self):
        self.cmd('QFLUSH', self.name)

    def add_to_schedule(self, data, ts):
        self.cmd('SADD', self.name, self.convert_ts(ts), data)

    def read_schedule(self, ts):
        return self.cmd('SREAD', self.name, self.convert_ts(ts))

    def schedule_size(self):
        return self.cmd('SLEN', self.name)

    def scheduled_items(self, limit=None):
        if limit is not None and limit <= 0:
            return []
        return self.cmd('SITEMS', self.name, limit or 0)

    def flush_schedule(self):
        self.cmd('SFLUSH', self.name)

    def put_data(self, key, value, is_result=False):
        ttl = ttl_to_ms(self.result_ttl) if is_result else 0
        self.cmd('PUT', self.name, key, value, ttl)

    def peek_data(self, key):
        val = self.cmd('PEEK', self.name, key)
        return EmptyData if val is None else val

    def peek_many(self, keys):
        values = self.cmd('MPEEK', self.name, *keys)
        return {k: v for k, v in zip(keys, values) if v is not None}

    def pop_data(self, key):
        val = self.cmd('POP', self.name, key)
        return EmptyData if val is None else val

    def delete_data(self, key):
        return self.cmd('DEL', self.name, key) != 0

    def wait_result(self, key, timeout=None, backoff=1.15, max_delay=1.0):
        timeout = ttl_to_ms(timeout)
        try:
            return self.cmd('WAIT', self.name, key, timeout) != 0
        except TimeoutError:
            return False

    def has_data_for_key(self, key):
        return self.cmd('HAS', self.name, key) != 0

    def put_if_empty(self, key, value, ttl=None):
        ttl = ttl_to_ms(ttl)
        return self.cmd('PUTNX', self.name, key, value, ttl) != 0

    def incr(self, key, amount=1):
        return self.cmd('INCR', self.name, key, amount)

    def delete_counter(self, key):
        self.cmd('CDEL', self.name, key)

    def result_store_size(self):
        return self.cmd('RLEN', self.name)

    def result_items(self):
        items = self.cmd('RITEMS', self.name)
        return {k.decode('utf8'): v for k, v in zip(items[::2], items[1::2])}

    def flush_results(self):
        self.cmd('RFLUSH', self.name)

    def flush_counters(self):
        self.cmd('CFLUSH', self.name)

    def flush_all(self):
        self.cmd('FLUSHALL', self.name)

    def dlq_size(self):
        return self.cmd('DLQLEN', self.name)

    def dlq_items(self, limit=None, receipts=False):
        if limit is not None and limit <= 0:
            return []
        if not receipts:
            return self.cmd('DLQITEMS', self.name, limit or 0)
        items = self.cmd('DLQITEMS', self.name, limit or 0, 1)
        return list(zip(items[1::2], items[::2]))

    def dlq_requeue(self, count=None, receipt=None):
        args = () if receipt is None else (receipt,)
        return self.cmd('DLQREQUEUE', self.name, count or 0, *args)

    def flush_dlq(self):
        self.cmd('DLQFLUSH', self.name)


class HueyStoreHuey(Huey):
    storage_class = HueyStoreStorage
