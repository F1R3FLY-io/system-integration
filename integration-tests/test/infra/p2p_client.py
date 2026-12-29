"""Raw P2P client that takes part in a node's TLS transport as a peer.

Tests use it to fetch a block's exact protobuf from a node and to inject
crafted blocks, which the gRPC and HTTP APIs cannot do. The client runs a
small transport server of its own, because a node answers a peer by
dialing it back at the address the peer advertises.
"""

from __future__ import annotations

import hashlib
import os
import socket
import sys
import threading
import time
from concurrent import futures
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Generator, Iterator, List, Tuple

import grpc
import lz4.block
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from eth_hash.auto import keccak
from f1r3fly import crypto
from f1r3fly.pb import CasperMessage_pb2
from f1r3fly.pb.CasperMessage_pb2 import BlockMessageProto as BlockMessage
from f1r3fly.pb.CasperMessage_pb2 import BlockRequestProto as BlockRequest
from f1r3fly.pb.routing_pb2 import (
    Ack,
    Chunk,
    Header,
    InternalServerError,
    Packet,
    Protocol,
    ProtocolHandshake,
    TLRequest,
    TLResponse,
)
from f1r3fly.pb.routing_pb2 import Node as NodeProto
from f1r3fly.pb.routing_pb2_grpc import (
    TransportLayerServicer,
    TransportLayerStub,
    add_TransportLayerServicer_to_server,
)

from .node import Node

_HANDSHAKE_RESPONSE = "ProtocolHandshakeResponse"

# Ports the client's transport server binds, so a host firewall can admit the
# nodes' dial-back to these ports only (ci/oci-runners/cloud-init-runner.yml.tmpl).
# The span is inside the range reserve-shard-ports.sh keeps from the kernel's
# ephemeral pool, and no shard binds it (compose publishes 40400-40455 and
# PortAllocator starts at 41000).
REPLY_PORTS = range(40900, 41000)


class P2PTimeoutError(Exception):
    """A node did not deliver the expected message in time."""

    def __init__(self, expected: str, node: Node):
        super().__init__(f"{node.name} did not deliver {expected}")
        self.node = node


class P2PRejectedError(Exception):
    """A node answered a message with an error instead of an acknowledgment."""

    def __init__(self, kind: str, node: Node, error: str):
        super().__init__(f"{node.name} refused {kind}: {error}")
        self.node = node
        self.error = error


def _node_id(public_key: ec.EllipticCurvePublicKey) -> bytes:
    """The node ID a TLS key stands for: the last 20 bytes of
    ``keccak(x || y)`` of its secp256r1 public key."""
    numbers = public_key.public_numbers()
    return keccak(numbers.x.to_bytes(32, "big") + numbers.y.to_bytes(32, "big"))[12:]


def _generate_credentials() -> Tuple[bytes, bytes]:
    """A fresh self-signed secp256r1 certificate and PKCS#8 key whose CN is
    the node ID of the key, as the node's TLS verification requires."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, _node_id(private_key.public_key()).hex())]
    )
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .sign(private_key, hashes.SHA256())
    )
    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return certificate.public_bytes(serialization.Encoding.PEM), key_pem


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _bind_reply_port(server: grpc.Server, host: str, credentials) -> int:
    """Bind ``server`` to the first free port of ``REPLY_PORTS`` on ``host``."""
    for port in REPLY_PORTS:
        try:
            bound = server.add_secure_port(f"{host}:{port}", credentials)
        except RuntimeError:
            continue
        if bound:
            return bound
    raise RuntimeError(
        f"no free P2P reply port on {host} in {REPLY_PORTS.start}-{REPLY_PORTS.stop - 1}"
    )


def _decompress(content: bytes, length: int) -> bytes:
    """Undo the node's chunk compression: an LZ4 block behind a varint of
    its uncompressed length."""
    encoded, shift, offset = 0, 0, 0
    while True:
        if offset >= len(content) or shift > 28:
            raise ValueError("compressed content has no valid length prefix")
        byte = content[offset]
        offset += 1
        encoded |= (byte & 0x7F) << shift
        if not byte & 0x80:
            break
        shift += 7
    if encoded != length:
        raise ValueError(f"compressed content claims {encoded} bytes, header says {length}")
    return lz4.block.decompress(content[offset:], uncompressed_size=length)


def _decode(type_id: str, content: bytes) -> object:
    """Parse a packet by its type id. A type without a CasperMessage proto
    (none is expected from a node) is kept as its raw bytes."""
    message_cls = getattr(CasperMessage_pb2, f"{type_id}Proto", None)
    if message_cls is None:
        return content
    message = message_cls()
    message.ParseFromString(content)
    return message


class _Inbox:
    """Messages received from nodes, each with its sender's node ID, taken by
    the first waiter they match."""

    def __init__(self) -> None:
        self._items: List[Tuple[str, bytes, object]] = []
        self._condition = threading.Condition()

    def put(self, type_id: str, sender: bytes, message: object) -> None:
        with self._condition:
            self._items.append((type_id, sender, message))
            self._condition.notify_all()

    def take(self, matches: Callable[[str, bytes, object], bool], timeout: float) -> object:
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                for index, (type_id, sender, message) in enumerate(self._items):
                    if matches(type_id, sender, message):
                        del self._items[index]
                        return message
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self._condition.wait(remaining)


class _TransportServer(TransportLayerServicer):
    def __init__(self, header: Header, inbox: _Inbox) -> None:
        super().__init__()
        self._header = header
        self._inbox = inbox

    def Send(self, request: TLRequest, context: grpc.ServicerContext) -> TLResponse:  # noqa: N802
        protocol = request.protocol
        kind = protocol.WhichOneof("message")
        sender = protocol.header.sender.id
        if kind == "packet":
            packet = protocol.packet
            self._inbox.put(packet.typeId, sender, _decode(packet.typeId, packet.content))
        elif kind == "protocol_handshake_response":
            self._inbox.put(_HANDSHAKE_RESPONSE, sender, protocol.header)
        return TLResponse(ack=Ack(header=self._header))

    def Stream(  # noqa: N802
        self, request_iterator: Iterator[Chunk], context: grpc.ServicerContext
    ) -> TLResponse:
        header = None
        data = bytearray()
        for chunk in request_iterator:
            kind = chunk.WhichOneof("content")
            if kind == "header":
                header = chunk.header
            elif kind == "data":
                data += chunk.data.contentData
        if header is None:
            return TLResponse(
                internalServerError=InternalServerError(error=b"stream carried no header")
            )
        content = bytes(data)
        if header.compressed:
            content = _decompress(content, header.contentLength)
        elif len(content) != header.contentLength:
            return TLResponse(
                internalServerError=InternalServerError(
                    error=f"stream carried {len(content)} bytes, "
                    f"header says {header.contentLength}".encode()
                )
            )
        self._inbox.put(header.typeId, header.sender.id, _decode(header.typeId, content))
        return TLResponse(ack=Ack(header=self._header))


class NodeClient:
    """A peer on nodes' P2P transport, with its own TLS identity.

    A node accepts only messages naming its network, and pushed blocks only
    from a peer naming its chain. Before its first packet to a node, the
    client reads the node's network from its status and handshakes, then
    names the network and chain the node answers with.
    """

    def __init__(self, reply_host: str, receive_timeout: float) -> None:
        self._certificate_pem, self._key_pem = _generate_credentials()
        private_key = serialization.load_pem_private_key(self._key_pem, password=None)
        assert isinstance(private_key, ec.EllipticCurvePrivateKey)
        self._receive_timeout = receive_timeout
        self._inbox = _Inbox()
        self._identities: Dict[Tuple[str, int], Header] = {}
        self._channels: Dict[Tuple[str, int], grpc.Channel] = {}
        # gRPC sets SO_REUSEPORT by default on Linux. Two clients could then
        # bind one port and receive each other's replies, so turn it off and
        # let a bind to a used port fail.
        self._server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=4), options=(("grpc.so_reuseport", 0),)
        )
        port = _bind_reply_port(
            self._server,
            reply_host,
            grpc.ssl_server_credentials([(self._key_pem, self._certificate_pem)]),
        )
        self._sender = NodeProto(
            id=_node_id(private_key.public_key()),
            host=reply_host.encode(),
            tcp_port=port,
            udp_port=_free_port(),
        )
        add_TransportLayerServicer_to_server(
            _TransportServer(Header(sender=self._sender), self._inbox), self._server
        )
        self._server.start()

    def send_block(self, block: BlockMessage, peer: Node) -> None:
        """Push ``block`` to ``peer``."""
        self._send_packet(Packet(typeId="BlockMessage", content=block.SerializeToString()), peer)

    def block_request(self, block_hash: str, peer: Node) -> BlockMessage:
        """Fetch the block ``block_hash`` (hex) from ``peer``."""
        wanted = bytes.fromhex(block_hash)
        request = BlockRequest(hash=wanted)
        self._send_packet(Packet(typeId="BlockRequest", content=request.SerializeToString()), peer)
        try:
            block = self._inbox.take(
                lambda type_id, _, message: (
                    type_id == "BlockMessage" and message.blockHash == wanted
                ),
                self._receive_timeout,
            )
        except TimeoutError as e:
            raise P2PTimeoutError(f"block {block_hash}", peer) from e
        assert isinstance(block, BlockMessage)
        return block

    def await_block_request(self, block_hash: bytes, peer: Node, timeout: float) -> None:
        """Wait until ``peer`` asks this client for ``block_hash``. A node
        asks its peers for a block it lacks, either directly
        (``BlockRequest``) or by broadcast (``HasBlockRequest``)."""
        peer_id = self._peer_node_id(peer)
        try:
            self._inbox.take(
                lambda type_id, sender, message: (
                    type_id in ("BlockRequest", "HasBlockRequest")
                    and sender == peer_id
                    and message.hash == block_hash
                ),
                timeout,
            )
        except TimeoutError as e:
            raise P2PTimeoutError(f"a request for block {block_hash.hex()[:10]}", peer) from e

    def stop(self) -> None:
        for channel in self._channels.values():
            channel.close()
        self._channels.clear()
        self._server.stop(0)

    def _send_packet(self, packet: Packet, peer: Node) -> None:
        identity = self._identity_of(peer)
        header = Header(sender=self._sender, networkId=identity.networkId, chainId=identity.chainId)
        self._send(Protocol(header=header, packet=packet), peer)

    def _identity_of(self, peer: Node) -> Header:
        address = peer.p2p_address()
        if address not in self._identities:
            peer_id = self._peer_node_id(peer)
            header = Header(sender=self._sender, networkId=peer.grpc_status().networkId)
            handshake = ProtocolHandshake(nonce=os.urandom(16))
            self._send(Protocol(header=header, protocol_handshake=handshake), peer)
            try:
                response = self._inbox.take(
                    lambda type_id, sender, _: type_id == _HANDSHAKE_RESPONSE and sender == peer_id,
                    self._receive_timeout,
                )
            except TimeoutError as e:
                # The node answers by dialing this client back. A host
                # firewall that rejects input from the node's network (for
                # example, a Docker bridge) blocks that dial silently.
                reply = f"{self._sender.host.decode()}:{self._sender.tcp_port}"
                raise P2PTimeoutError(
                    f"a handshake response (the node dials it back to {reply}; check "
                    f"that the host accepts input from the node's network)",
                    peer,
                ) from e
            assert isinstance(response, Header)
            self._identities[address] = response
        return self._identities[address]

    def _send(self, protocol: Protocol, peer: Node) -> None:
        """Send ``protocol`` to ``peer`` and require an acknowledgment. A node
        refuses a message (for example, when its inbound queue is full) with
        an error inside a successful gRPC reply."""
        response = TransportLayerStub(self._channel_to(peer)).Send(
            TLRequest(protocol=protocol), timeout=self._receive_timeout
        )
        if response.WhichOneof("payload") != "ack":
            error = response.internalServerError.error.decode(errors="replace")
            raise P2PRejectedError(protocol.WhichOneof("message"), peer, error or "no reply")

    def _channel_to(self, peer: Node) -> grpc.Channel:
        """One TLS channel per peer address, reused for every message to it."""
        address = peer.p2p_address()
        if address not in self._channels:
            host, port = address
            credentials = grpc.ssl_channel_credentials(
                root_certificates=peer.tls_certificate(),
                private_key=self._key_pem,
                certificate_chain=self._certificate_pem,
            )
            self._channels[address] = grpc.secure_channel(
                f"{host}:{port}",
                credentials,
                options=(("grpc.ssl_target_name_override", self._peer_node_id(peer).hex()),),
            )
        return self._channels[address]

    @staticmethod
    def _peer_node_id(peer: Node) -> bytes:
        public_key = x509.load_pem_x509_certificate(peer.tls_certificate()).public_key()
        assert isinstance(public_key, ec.EllipticCurvePublicKey)
        return _node_id(public_key)


@contextmanager
def p2p_protocol_client(
    reply_host: str, receive_timeout: float
) -> Generator[NodeClient, None, None]:
    """Yield a ``NodeClient`` whose transport server listens on
    ``reply_host``, an address the target nodes can dial."""
    client = NodeClient(reply_host, receive_timeout)
    try:
        yield client
    finally:
        client.stop()


def require_p2p_reply_path(provider) -> None:
    """Skip the test where nodes cannot dial a ``NodeClient`` back: Docker
    containers reach the test process only with native Linux networking."""
    from .providers.docker import DockerProvider

    if isinstance(provider, DockerProvider) and sys.platform != "linux":
        pytest.skip("Docker containers reach the test process only with native Linux networking")


def generate_block_hash() -> bytes:
    """A fixed digest no valid block carries, for tampering a block's hash."""
    return hashlib.blake2b(b"evil", digest_size=32).digest()


def slash_evidence(block: BlockMessage) -> List[Tuple[bytes, ...]]:
    """For each slash in ``block``: the hashes of the two blocks it proves
    were signed at one sequence number, in the order the slash carries them,
    or the hash of the one block whose recovery commitment it proves false."""

    def hashes(slash) -> Tuple[bytes, ...]:
        if slash.HasField("lie"):
            return (crypto.commitment_hash(slash.lie.block.block),)
        return (crypto.commitment_hash(slash.first), crypto.commitment_hash(slash.second))

    return [
        hashes(deploy.systemDeploy.slashSystemDeploy)
        for deploy in block.body.systemDeploys
        if deploy.systemDeploy.WhichOneof("systemDeploy") == "slashSystemDeploy"
    ]
