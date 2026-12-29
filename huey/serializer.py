import datetime
import gzip
import hashlib
import hmac
import json
import logging
import pickle
import zlib

from huey.exceptions import ConfigurationError
from huey.exceptions import TaskException
from huey.registry import Message
from huey.utils import Error
from huey.utils import SKIPPED
from huey.utils import encode


logger = logging.getLogger('huey.serializer')


def is_compressed(data):
    return data and (data[0] == 0x1f or data[0] == 0x78)


class Serializer(object):
    exceptions = True  # Can exceptions be serialized?

    def __init__(self, compression=False, compression_level=6, use_zlib=False,
                 pickle_protocol=pickle.HIGHEST_PROTOCOL):
        self.comp = compression
        self.comp_level = compression_level
        self.use_zlib = use_zlib
        self.pickle_protocol = pickle_protocol or pickle.HIGHEST_PROTOCOL

    def _serialize(self, data):
        return pickle.dumps(data, self.pickle_protocol)

    def _deserialize(self, data):
        return pickle.loads(data)

    def serialize(self, data):
        data = self._serialize(data)
        if self.comp:
            if self.use_zlib:
                data = zlib.compress(data, self.comp_level)
            else:
                data = gzip.compress(data, self.comp_level)
        return data

    def deserialize(self, data):
        if self.comp:
            if not is_compressed(data):
                logger.warning('compression enabled but message data does not '
                               'appear to be compressed.')
            elif self.use_zlib:
                data = zlib.decompress(data)
            else:
                data = gzip.decompress(data)
        return self._deserialize(data)


class JSONSerializer(Serializer):
    """
    Supports JSON types, datetime and timedelta. Anything else is a TypeError.
    Types JSON cannot represent are stored as {"__huey__": kind, "value": ...}.
    """
    exceptions = False  # Error handlers receive a TaskException.
    tag = '__huey__'
    decoders = {
        'datetime': datetime.datetime.fromisoformat,
        'dict': dict,
        'error': Error,
        'exception': TaskException,
        'message': lambda m: Message(**dict(m, args=tuple(m.get('args', ())))),
        'skipped': lambda _: SKIPPED,
        'timedelta': lambda n: datetime.timedelta(seconds=n)}

    def _serialize(self, data):
        return json.dumps(self._encode(data)).encode('utf8')

    def _deserialize(self, data):
        return json.loads(data, object_hook=self._decode)

    def _encode(self, obj):
        if isinstance(obj, Message):
            fields = {k: self._encode(v) for k, v in zip(obj._fields, obj)
                      if v is not None}
            return self._tagged('message', fields)
        elif isinstance(obj, Error):
            return self._tagged('error', self._encode(obj.metadata))
        elif isinstance(obj, TaskException):
            return self._tagged('exception', self._encode(obj.metadata))
        elif isinstance(obj, datetime.datetime):
            return self._tagged('datetime', obj.isoformat())
        elif isinstance(obj, datetime.timedelta):
            return self._tagged('timedelta', obj.total_seconds())
        elif obj is SKIPPED:
            return self._tagged('skipped', None)
        elif isinstance(obj, (list, tuple)):
            return [self._encode(item) for item in obj]
        elif isinstance(obj, dict):
            accum = {k: self._encode(v) for k, v in obj.items()}
            if self.tag in accum:
                return self._tagged('dict', list(accum.items()))
            return accum
        return obj

    def _tagged(self, kind, value):
        return {self.tag: kind, 'value': value}

    def _decode(self, obj):
        if self.tag in obj:
            return self.decoders[obj[self.tag]](obj['value'])
        return obj


def constant_time_compare(s1, s2):
    return hmac.compare_digest(s1, s2)


class SignedSerializer(Serializer):
    def __init__(self, secret=None, salt='huey', **kwargs):
        super(SignedSerializer, self).__init__(**kwargs)
        if not secret or not salt:
            raise ConfigurationError('The secret and salt parameters are '
                                     'required by %r' % type(self))
        self.secret = encode(secret)
        self.salt = encode(salt)
        self.separator = b':'
        self._key = hashlib.sha1(self.salt + self.secret).digest()

    def _signature(self, message):
        signature = hmac.new(self._key, msg=message, digestmod=hashlib.sha1)
        return signature.hexdigest().encode('utf8')

    def _sign(self, message):
        return message + self.separator + self._signature(message)

    def _unsign(self, signed):
        if self.separator not in signed:
            raise ValueError('Separator "%s" not found' % self.separator)

        msg, sig = signed.rsplit(self.separator, 1)
        if constant_time_compare(sig, self._signature(msg)):
            return msg

        raise ValueError('Signature "%s" mismatch!' % sig)

    def _serialize(self, message):
        data = super(SignedSerializer, self)._serialize(message)
        return self._sign(data)

    def _deserialize(self, data):
        return super(SignedSerializer, self)._deserialize(self._unsign(data))


class SignedJSONSerializer(SignedSerializer, JSONSerializer):
    pass
