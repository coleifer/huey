import logging
import os

from django.apps import AppConfig
from django.conf import settings

from huey.exceptions import ConfigurationError


logger = logging.getLogger('huey')


def stats_database():
    """
    Stats are recorded to huey's own sqlite database. Point
    HUEY_STATS['database'] at a peewee Database or db-url to store them
    elsewhere, e.g. the database Django uses.
    """
    import peewee

    options = getattr(settings, 'HUEY_STATS', None) or {}
    db = options.get('database')
    if isinstance(db, peewee.Database):
        return db
    elif isinstance(db, str):
        from playhouse.db_url import connect
        return connect(db)

    filename = options.get('filename') or 'huey-stats.db'
    base = getattr(settings, 'BASE_DIR', None)
    if base and not os.path.isabs(filename):
        filename = os.path.join(str(base), filename)
    # The consumer and every web process write to this file.
    return peewee.SqliteDatabase(filename, timeout=5, pragmas={
        'journal_mode': 'wal', 'synchronous': 1})


def stats_options():
    options = dict(getattr(settings, 'HUEY_STATS', None) or {})
    options.pop('backend', None)
    options.pop('database', None)
    options.pop('filename', None)
    return options


def hueystore_backend(huey, options):
    """
    Keep stats in hueystore. Takes the backend's settings out of options.
    """
    from huey.contrib.hueystore import HueyStoreStorage
    from huey.contrib.stats import MemoryBackend
    from huey.contrib.stats.hueystore import HueyStoreBackend

    limits = {}
    for key in ('retention_hours', 'max_events', 'inflight_hours'):
        if key in options:
            limits[key] = options.pop(key)

    if isinstance(huey.storage, HueyStoreStorage):
        return HueyStoreBackend(huey.storage, **limits)
    elif huey.immediate:
        # Immediate mode replaces the storage with an in-memory one.
        return MemoryBackend(**limits)
    raise ConfigurationError('HUEY_STATS["backend"] is "hueystore", but huey '
                             'does not use hueystore.')


def start_stats(huey):
    from huey.contrib.stats import enable_stats

    config = getattr(settings, 'HUEY_STATS', None) or {}
    name = config.get('backend')
    options = stats_options()
    if name is None:
        return enable_stats(huey, stats_database(), **options)
    elif name == 'hueystore':
        backend = hueystore_backend(huey, options)
        return enable_stats(huey, backend=backend, **options)
    raise ConfigurationError('Unknown HUEY_STATS["backend"]: %r' % (name,))


class HueyStatsConfig(AppConfig):
    name = 'huey.contrib.djhuey.stats'
    label = 'hueystats'
    verbose_name = 'Huey'
    default_auto_field = 'django.db.models.AutoField'

    def ready(self):
        from huey.contrib.djhuey import HUEY
        try:
            start_stats(HUEY)
        except Exception:
            logger.exception('huey stats recorder failed to start.')
