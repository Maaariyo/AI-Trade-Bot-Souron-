"""How a council call reaches the API: the standard Messages API, or a Message Batch.

The agent loop (agent.py) builds one request at a time and calls `transport.send`.
`StandardTransport` sends it straight away. The nightly run uses `batch.BatchGateway`,
which gathers the calls of many concurrent runs into Message Batches at half the token
price; the loop is the same either way, so tool use, paused turns and retries work in
batch mode too.

A batch request can't carry `fallbacks` (the server-side refusal fallback), so the
agent leaves it out when `accepts_batch()` is true. When a batched call can't be served
by the batch (the 06:00 IST deadline passed, it expired, or the batch API failed), the
gateway raises `ResendStandard` and the agent sends it again on the standard API, with a
fresh budget check at standard prices.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol, runtime_checkable

STANDARD_HOLD = timedelta(hours=1)  # no standard call runs anywhere near this long
BATCH_HOLD = timedelta(hours=25)  # batches end within 24 hours


class MessagesAPI(Protocol):
    """`anthropic.Anthropic().beta.messages`, or a fake in tests."""

    def create(self, **kwargs: Any) -> Any: ...


@dataclass(frozen=True)
class Served:
    message: Any
    batch: bool
    batch_id: str | None = None
    custom_id: str | None = None


class ResendStandard(Exception):
    """The batch did not serve this call; send it on the standard API instead."""

    def __init__(self, reason: str, batch_id: str | None = None, custom_id: str | None = None):
        super().__init__(reason)
        self.batch_id = batch_id
        self.custom_id = custom_id


class BatchRequestError(Exception):
    """The batch returned an error for this request. `invalid`: the API refused the
    request itself (as a standard call would with a 400)."""

    def __init__(self, message: str, *, invalid: bool, batch_id: str | None, custom_id: str | None):
        super().__init__(message)
        self.invalid = invalid
        self.batch_id = batch_id
        self.custom_id = custom_id


@runtime_checkable
class Transport(Protocol):
    def accepts_batch(self) -> bool: ...

    def hold_ttl(self, batch: bool) -> timedelta: ...

    def send(self, params: dict[str, Any], *, batch: bool, ref: str) -> Served: ...


class StandardTransport:
    """Every call on the standard Messages API, at once."""

    def __init__(self, api: MessagesAPI) -> None:
        self.api = api

    def accepts_batch(self) -> bool:
        return False

    def hold_ttl(self, batch: bool) -> timedelta:
        return STANDARD_HOLD

    def send(self, params: dict[str, Any], *, batch: bool, ref: str) -> Served:
        return Served(self.api.create(**params), batch=False)


def as_transport(api: "MessagesAPI | Transport") -> Transport:
    return api if isinstance(api, Transport) else StandardTransport(api)
