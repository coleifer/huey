import itertools
import logging


logger = logging.getLogger('huey')

SIGNAL_CANCELED = 'canceled'
SIGNAL_COMPLETE = 'complete'
SIGNAL_ERROR = 'error'
SIGNAL_EXECUTING = 'executing'
SIGNAL_EXPIRED = 'expired'
SIGNAL_LOCKED = 'locked'
SIGNAL_RETRYING = 'retrying'
SIGNAL_REVOKED = 'revoked'
SIGNAL_SCHEDULED = 'scheduled'
SIGNAL_INTERRUPTED = 'interrupted'
SIGNAL_ENQUEUED = 'enqueued'
SIGNAL_TIMEOUT = 'timeout'
SIGNAL_RATE_LIMITED = 'rate-limited'

# Signals for when a task stops running. Task itself may be retried.
TERMINAL = frozenset((
    SIGNAL_COMPLETE,
    SIGNAL_ERROR,
    SIGNAL_CANCELED,
    SIGNAL_INTERRUPTED,
    SIGNAL_EXPIRED,
    SIGNAL_REVOKED,
    SIGNAL_TIMEOUT,
    SIGNAL_LOCKED,
    SIGNAL_RATE_LIMITED,
    SIGNAL_RETRYING))

# Task finished executing.
FINISHED = frozenset((
    SIGNAL_COMPLETE,
    SIGNAL_ERROR))


class Signal(object):
    __slots__ = ('receivers',)

    def __init__(self):
        self.receivers = {'any': []}

    def connect(self, receiver, *signals):
        if not signals:
            signals = ('any',)
        for signal in signals:
            self.receivers.setdefault(signal, [])
            self.receivers[signal].append(receiver)

    def disconnect(self, receiver, *signals):
        if not signals:
            signals = list(self.receivers)
        for signal in signals:
            try:
                self.receivers[signal].remove(receiver)
            except ValueError:
                pass

    def send(self, signal, task, *args, **kwargs):
        receivers = itertools.chain(self.receivers.get(signal, ()),
                                    self.receivers['any'])
        for receiver in receivers:
            try:
                receiver(signal, task, *args, **kwargs)
            except Exception:
                logger.exception('Error occurred in receiver "%s" for signal '
                                 '"%s"', getattr(receiver, '__name__',
                                                 repr(receiver)), signal)
