"""FakeLLM for tests (architecture.md 4.7). Worker-owned (task common-llm)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass
class _Registration:
    """One canned answer; repeated calls walk registrations in insertion order."""

    purpose: str
    response: Any
    match: str | None = None
    used: int = 0


@dataclass
class FakeLLM:
    """Register canned JSON responses keyed by (purpose, sha256(messages json)) or by purpose only.

    with FakeLLM.installed() as fake:
        fake.add("extract", {"facts": [...]})            # default for purpose
        fake.add("extract", {...}, match="释义")          # when any message contains substring
    """

    _registrations: list[_Registration] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def add(self, purpose: str, response: dict[str, Any], match: str | None = None) -> None:
        """Register a response. Multiple registrations for the same key are served in order."""
        self._registrations.append(_Registration(purpose=purpose, response=response, match=match))

    def respond(self, purpose: str, messages: list[dict[str, str]], model: str) -> str:
        """Return the next matching canned response as a JSON string and record the call."""
        self.calls.append({"purpose": purpose, "model": model, "messages": [dict(m) for m in messages]})
        registration = self._select(purpose, messages)
        if isinstance(registration.response, BaseException):
            raise registration.response
        if isinstance(registration.response, str):
            return registration.response
        return json.dumps(registration.response, ensure_ascii=False)

    def _select(self, purpose: str, messages: list[dict[str, str]]) -> _Registration:
        haystack = "\n".join(str(message.get("content", "")) for message in messages)
        candidates = [
            registration
            for registration in self._registrations
            if registration.purpose == purpose
            and (registration.match is None or registration.match in haystack)
        ]
        specific = [registration for registration in candidates if registration.match is not None]
        pool = specific or candidates
        if not pool:
            raise RuntimeError(f"FakeLLM has no response registered for purpose {purpose!r}")
        for registration in pool:
            if registration.used == 0:
                registration.used += 1
                return registration
        # Out of fresh responses: repeat the last one (e.g. schema repair retry in tests).
        registration = pool[-1]
        registration.used += 1
        return registration

    @classmethod
    @contextmanager
    def installed(cls) -> Iterator[FakeLLM]:
        """Context manager that makes complete_json use this fake and records calls in .calls."""
        global _active_fake
        previous = _active_fake
        fake = cls()
        _active_fake = fake
        try:
            yield fake
        finally:
            _active_fake = previous


_active_fake: FakeLLM | None = None


def active_fake() -> FakeLLM | None:
    """The FakeLLM installed for the current context, if any."""
    return _active_fake
