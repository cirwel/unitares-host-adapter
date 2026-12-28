"""Shared types for the UNITARES host adapter surface."""

from dataclasses import dataclass, field
from typing import Any, Literal, Optional

Action = Literal["proceed", "guide", "pause", "reject"]
ResponseMode = Literal["minimal", "compact", "standard", "full", "auto", "lite", "receipt"]


@dataclass(frozen=True)
class Verdict:
    """A governance verdict returned from an explicit check-in."""

    action: Action
    message: str = ""
    margin: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def blocks(self) -> bool:
        return self.action in ("pause", "reject")


@dataclass(frozen=True)
class CheckpointRecorded:
    """A check-in the server accepted without returning a new assessment.

    Returned when the server runs without an assessor (``assessor: "none"``) or
    acknowledges an idempotent replay (``checkpoint.idempotent_replay: True``).
    The recording succeeded and no new policy decision exists, so there is no
    ``action`` and no ``blocks``: reading either as "proceed" would report an
    approval nobody gave.
    """

    checkpoint: dict[str, Any]
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_replay(self) -> bool:
        return self.checkpoint.get("idempotent_replay") is True and self.raw.get("assessor") != "none"


@dataclass(frozen=True)
class BlockDirective:
    """A block directive returned from the gated delivery mode.

    Shape matches the Hermes pre_tool_call contract:
        {"action": "block", "message": "<reason>"}
    """

    message: str

    def as_dict(self) -> dict[str, str]:
        return {"action": "block", "message": self.message}


@dataclass(frozen=True)
class AnnotatedResult:
    """A tool result annotated with UNITARES proprioceptive state (ambient mode)."""

    result: Any
    annotation: str

    def render(self) -> str:
        """Render the annotated result for injection back into the agent's tool-result stream."""
        if not self.annotation:
            return str(self.result)
        return f"{self.result}\n\n---\n[UNITARES] {self.annotation}"


class LocalConfigError(RuntimeError):
    """A configuration problem the operator can fix on their side.

    The message is built locally from local configuration and never carries
    server text, so bindings may log it verbatim.
    """


class MissingServerURLError(LocalConfigError):
    """Raised when no UNITARES server URL is configured.

    Its message names only the environment variable.
    """


class ServerRejectedHostError(LocalConfigError):
    """Raised when the server refuses the Host this client connects as (HTTP 421).

    UNITARES validates the Host header on ``/mcp`` against
    ``UNITARES_MCP_ALLOWED_HOSTS``. The message names the host taken from the
    configured URL and the server setting that admits it.
    """
