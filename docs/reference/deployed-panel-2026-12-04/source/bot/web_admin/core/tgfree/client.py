"""gRPC-клиент прокси-ноды MPX (proxy-node 1.3.0): mTLS по ключу подключения."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from google.protobuf import descriptor_pb2, descriptor_pool, json_format, message_factory
from google.protobuf.descriptor import FieldDescriptor

from web_admin.core.tgfree._descriptor import NODE_PROTO_B64

SERVICE = 'node.NodeService'
DEFAULT_TIMEOUT = 15
LONG_TIMEOUTS = {'ApplyConfig': 120, 'SyncUsers': 120, 'UpdateCore': 300, 'RollbackCore': 300, 'UpdateGeoFiles': 300}
MAX_RECV = 64 * 1024 * 1024
MAX_SEND = 16 * 1024 * 1024


class NodeError(Exception):
    """Ошибка связи с нодой или отказ ноды. Текст — для показа в админке."""

    def __init__(self, message: str, code: str = ''):
        super().__init__(message)
        self.code = code


def _build_service():
    fd = descriptor_pb2.FileDescriptorProto.FromString(base64.b64decode(NODE_PROTO_B64))
    pool = descriptor_pool.DescriptorPool()
    pool.Add(fd)
    service = pool.FindServiceByName(SERVICE)
    methods = {}
    for m in service.methods:
        if m.client_streaming or m.server_streaming:
            continue
        methods[m.name] = (
            message_factory.GetMessageClass(m.input_type),
            message_factory.GetMessageClass(m.output_type),
        )
    return methods


_METHODS = _build_service()


def _is_repeated(f) -> bool:
    rep = getattr(f, 'is_repeated', None)  # protobuf 7+: FieldDescriptor.label удалён
    if rep is not None:
        return bool(rep() if callable(rep) else rep)
    return f.label == FieldDescriptor.LABEL_REPEATED


def _to_dict(msg) -> dict[str, Any]:
    """Сообщение → dict с именами полей из .proto; int64 остаются числами, пустые поля — значениями по умолчанию."""
    out: dict[str, Any] = {}
    for f in msg.DESCRIPTOR.fields:
        value = getattr(msg, f.name)
        if f.message_type and f.message_type.GetOptions().map_entry:
            vf = f.message_type.fields_by_name['value']
            out[f.name] = {k: (_to_dict(v) if vf.type == FieldDescriptor.TYPE_MESSAGE else v) for k, v in value.items()}
        elif _is_repeated(f):
            out[f.name] = [_to_dict(v) if f.type == FieldDescriptor.TYPE_MESSAGE else v for v in value]
        elif f.type == FieldDescriptor.TYPE_MESSAGE:
            out[f.name] = _to_dict(value) if msg.HasField(f.name) else None
        elif f.type == FieldDescriptor.TYPE_BYTES:
            out[f.name] = base64.b64encode(value).decode()
        else:
            out[f.name] = value
    return out


@dataclass(frozen=True)
class ConnKey:
    host: str
    port: int
    sni: str
    ca: str
    cert: str
    key: str
    node_version: str = ''

    @property
    def target(self) -> str:
        host = f'[{self.host}]' if ':' in self.host and not self.host.startswith('[') else self.host
        return f'{host}:{self.port}'

    @property
    def fingerprint(self) -> str:
        raw = '\n'.join((self.host, str(self.port), self.sni, self.ca, self.cert, self.key))
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def to_json(self) -> dict[str, Any]:
        return {
            'host': self.host, 'port': self.port, 'sni': self.sni, 'ca': self.ca,
            'cert': self.cert, 'key': self.key, 'node_version': self.node_version,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> 'ConnKey':
        return cls(
            host=str(data.get('host') or ''), port=int(data.get('port') or 0), sni=str(data.get('sni') or 'proxy-node-api'),
            ca=str(data.get('ca') or ''), cert=str(data.get('cert') or ''), key=str(data.get('key') or ''),
            node_version=str(data.get('node_version') or ''),
        )


def parse_conn_key(text: str) -> ConnKey:
    """Ключ подключения из установщика (base64 от JSON) → ConnKey."""
    raw = ''.join((text or '').split())
    if not raw:
        raise NodeError('Вставьте ключ подключения')
    try:
        data = json.loads(base64.b64decode(raw + '=' * (-len(raw) % 4)))
    except Exception:
        raise NodeError('Ключ не разобран: ожидается base64 из строки «КЛЮЧ ПОДКЛЮЧЕНИЯ ДЛЯ ПАНЕЛИ»') from None
    if not isinstance(data, dict) or data.get('v') != 1:
        raise NodeError('Неизвестный формат ключа подключения')
    if not data.get('cert') or not data.get('key'):
        raise NodeError('Ключ в режиме panel-ca (без клиентского сертификата) не поддерживается')
    key = ConnKey.from_json(data)
    if not key.host or not (0 < key.port < 65536):
        raise NodeError('В ключе нет адреса или порта ноды')
    for name, pem in (('ca', key.ca), ('cert', key.cert), ('key', key.key)):
        if '-----BEGIN' not in pem:
            raise NodeError(f'В ключе повреждено поле {name}')
    return key


def _explain(method: str, exc) -> NodeError:
    import grpc

    code = exc.code()
    details = (exc.details() or '').strip()
    if code == grpc.StatusCode.UNAVAILABLE:
        low = details.lower()
        if 'certificate' in low or 'handshake' in low or 'ssl' in low:
            msg = f'Нода отвергла TLS: сертификаты из ключа не подходят ({details})'
        else:
            msg = f'Нода недоступна: {details or "нет соединения"}'
    elif code == grpc.StatusCode.DEADLINE_EXCEEDED:
        msg = f'Нода не ответила вовремя ({method})'
    elif code == grpc.StatusCode.UNIMPLEMENTED:
        msg = f'Метод {method} не поддерживается этой версией ноды'
    elif code == grpc.StatusCode.INVALID_ARGUMENT:
        msg = f'Нода отклонила запрос: {details}'
    elif code == grpc.StatusCode.FAILED_PRECONDITION:
        msg = f'Нода не может выполнить {method}: {details}'
    else:
        msg = f'{method}: {code.name} {details}'.strip()
    return NodeError(msg, code.name)


class NodeClient:
    """Один канал на ключ; переиспользуется всеми вызовами в процессе."""

    def __init__(self, key: ConnKey):
        self.key = key
        self._channel = None

    def _get_channel(self):
        import grpc

        if self._channel is None:
            creds = grpc.ssl_channel_credentials(
                root_certificates=self.key.ca.encode(),
                private_key=self.key.key.encode(),
                certificate_chain=self.key.cert.encode(),
            )
            self._channel = grpc.aio.secure_channel(self.key.target, creds, options=[
                ('grpc.ssl_target_name_override', self.key.sni),
                ('grpc.default_authority', self.key.sni),
                ('grpc.max_receive_message_length', MAX_RECV),
                ('grpc.max_send_message_length', MAX_SEND),
                ('grpc.keepalive_time_ms', 30000),
                ('grpc.initial_reconnect_backoff_ms', 1000),
                ('grpc.max_reconnect_backoff_ms', 5000),
            ])
        return self._channel

    async def call(self, method: str, payload: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        import grpc

        if method not in _METHODS:
            raise NodeError(f'Неизвестный метод ноды: {method}')
        req_cls, resp_cls = _METHODS[method]
        try:
            req = json_format.ParseDict(payload or {}, req_cls())
        except json_format.ParseError as e:
            raise NodeError(f'Неверные параметры {method}: {e}') from None
        rpc = self._get_channel().unary_unary(
            f'/{SERVICE}/{method}',
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        try:
            resp = await rpc(req, timeout=timeout or LONG_TIMEOUTS.get(method, DEFAULT_TIMEOUT))
        except grpc.aio.AioRpcError as e:
            raise _explain(method, e) from None
        return _to_dict(resp)

    async def close(self) -> None:
        if self._channel is not None:
            ch, self._channel = self._channel, None
            try:
                await ch.close()
            except Exception:
                pass


_clients: dict[str, NodeClient] = {}
_locks: dict[str, asyncio.Lock] = {}


def get_client(key: ConnKey) -> NodeClient:
    client = _clients.get(key.fingerprint)
    if client is None:
        for fp in list(_clients):
            asyncio.ensure_future(_clients.pop(fp).close())
        client = _clients[key.fingerprint] = NodeClient(key)
    return client


def node_lock(key: ConnKey) -> asyncio.Lock:
    """Две операции, меняющие ноду, одновременно не идут."""
    return _locks.setdefault(key.fingerprint, asyncio.Lock())
