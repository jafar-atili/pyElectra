"""What the cloud made of a write."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .const import STATUS_SUCCESS, Attributes


def _is_status_code(value: Any) -> bool:
    """Return whether a value is a status code, not a bool shaped like one.

    ``bool`` is an ``int`` in Python, so a code that arrived as ``true`` would
    otherwise read as a success or, the other way round, as a refusal.
    """
    return isinstance(value, int) and not isinstance(value, bool)


class WriteOutcome(StrEnum):
    """What a write's answer says the cloud did with it."""

    ACCEPTED = "accepted"
    """The cloud answered with a success, so it took the write."""

    REFUSED = "refused"
    """The cloud answered with a code that turns the write down."""

    UNREADABLE = "unreadable"
    """The answer carries no code this contract defines, or never arrived."""


@dataclass(frozen=True)
class WriteResult:
    """The outcome of a write, with the answer it was read from."""

    outcome: WriteOutcome
    """What the cloud made of the write."""

    response: Any = None
    """The answer it was read from, as it arrived, for the caller's log."""

    @classmethod
    def from_response(cls, response: Any) -> WriteResult:
        """Read the outcome of a write out of the answer the cloud gave.

        The cloud turns a call down at the top level as well as per request, so
        a readable code that is not a success is a refusal wherever it sits;
        only a code this contract does not define - or a body that is not a
        mapping at all - is an unreadable answer. An unreadable answer is not a
        refusal: nothing in it says the cloud turned the write down.
        """
        if not isinstance(response, dict):
            return cls(WriteOutcome.UNREADABLE, response)

        status = response.get(Attributes.STATUS)
        if not _is_status_code(status):
            return cls(WriteOutcome.UNREADABLE, response)

        if status != STATUS_SUCCESS:
            return cls(WriteOutcome.REFUSED, response)

        data = response.get(Attributes.DATA)
        result = data.get(Attributes.RES) if isinstance(data, dict) else None
        if not _is_status_code(result):
            return cls(WriteOutcome.UNREADABLE, response)

        if result != STATUS_SUCCESS:
            return cls(WriteOutcome.REFUSED, response)

        return cls(WriteOutcome.ACCEPTED, response)
