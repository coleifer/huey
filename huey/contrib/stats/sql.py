import collections

import peewee

from huey import signals as S
from huey.contrib.stats import Backend


database = peewee.DatabaseProxy()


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


class PeeweeBackend(Backend):
    """
    Keeps events in the huey_event table and in-flight tasks in
    huey_inflight. Safe to use across multiple queues.
    """
    def __init__(self, db, name, create_tables=True, **kwargs):
        super(PeeweeBackend, self).__init__(**kwargs)
        self.db = _resolve_db(db)
        self.name = name
        if database.obj is None:
            database.initialize(self.db)
        if create_tables:
            # Don't leave a live socket for forked children to inherit.
            was_closed = self.db.is_closed()
            self.db.create_tables(MODELS, safe=True)
            if was_closed:
                self.db.close()

    def _event_query(self):
        return HueyEvent.select().where(HueyEvent.queue == self.name)

    def _newest_first(self, query):
        return query.order_by(HueyEvent.ts.desc(), HueyEvent.id.desc())

    def _inflight_query(self):
        return HueyInflight.select().where(HueyInflight.queue == self.name)

    def write(self, events):
        inflight = self._inflight_changes(events)
        with self.db.atomic():
            rows = [dict(row, queue=self.name) for row in events]
            for chunk in peewee.chunked(rows, 100):
                HueyEvent.insert_many(chunk).execute()
            # Applied in task_id order so concurrent writers can't deadlock.
            for task_id in sorted(inflight):
                row = inflight[task_id]
                HueyInflight.delete().where(
                    HueyInflight.task_id == task_id).execute()
                if row is not None:
                    HueyInflight.insert(
                        task_id=task_id, queue=self.name, task=row['task'],
                        started=row['ts']).execute()

    def read_events(self):
        return list(self._newest_first(self._event_query()).dicts())

    def read_inflight(self):
        query = self._inflight_query().order_by(HueyInflight.started)
        return list(query.dicts())

    def prune(self, now):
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

    def after_fork(self):
        # Inherited conns share the parent's socket, so discard, don't close.
        if hasattr(self.db, 'dispose'):
            self.db.dispose()
        else:
            self.db._state.reset()  # peewee < 4.5, no pool support.

    def disconnect(self):
        if not self.db.is_closed():
            self.db.close()

    def counts(self, since):
        return dict(self._event_query()
                    .where(HueyEvent.ts > since)
                    .select(HueyEvent.signal, peewee.fn.COUNT(HueyEvent.id))
                    .group_by(HueyEvent.signal).tuples())

    def recent(self, limit):
        query = self._newest_first(self._event_query()).limit(limit)
        return list(query.dicts())

    def search(self, signal, task, q, limit, offset):
        query = self._event_query()
        if signal:
            query = query.where(HueyEvent.signal == signal)
        if task:
            query = query.where(HueyEvent.task == task)
        if q:
            query = query.where(HueyEvent.task_id.contains(q) |
                                HueyEvent.task.contains(q) |
                                HueyEvent.error.contains(q))
        rows = self._newest_first(query).limit(limit).offset(offset).dicts()
        return query.count(), list(rows)

    def distinct(self, field):
        column = getattr(HueyEvent, field)
        rows = (self._event_query()
                .select(column)
                .distinct()
                .order_by(column)
                .tuples())
        return [value for value, in rows]

    def totals(self):
        query = (self._event_query()
                 .select(HueyEvent.task, HueyEvent.signal,
                         peewee.fn.COUNT(HueyEvent.id),
                         peewee.fn.SUM(HueyEvent.duration))
                 .group_by(HueyEvent.task, HueyEvent.signal)
                 .tuples())
        counts, durations = collections.Counter(), collections.Counter()
        for task, signal, n, duration in query:
            counts[task, signal] = n
            durations[task, signal] = duration or 0.0
        return counts, durations

    def finished(self, since):
        return (self._event_query()
                .select(HueyEvent.ts, HueyEvent.signal)
                .where(HueyEvent.ts > since, HueyEvent.signal.in_(S.FINISHED))
                .tuples())
