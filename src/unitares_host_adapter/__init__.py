"""UNITARES host adapter — mount governance into any MCP-capable agent host."""

from unitares_host_adapter.core import OwnershipRequired, UnitaresAdapter
from unitares_host_adapter.transport import StreamableHTTPTransport, TransportError
from unitares_host_adapter.types import (
    AnnotatedResult,
    BlockDirective,
    CheckpointRecorded,
    LocalConfigError,
    MissingServerURLError,
    ServerRejectedHostError,
    Verdict,
)

__version__ = "0.4.0"

__all__ = [
    "UnitaresAdapter",
    "OwnershipRequired",
    "StreamableHTTPTransport",
    "TransportError",
    "LocalConfigError",
    "MissingServerURLError",
    "ServerRejectedHostError",
    "Verdict",
    "BlockDirective",
    "CheckpointRecorded",
    "AnnotatedResult",
    "__version__",
]
