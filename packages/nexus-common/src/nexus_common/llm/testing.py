"""FakeLLM for tests (architecture.md 4.7). Worker-owned (task common-llm)."""

from __future__ import annotations

from typing import Any


class FakeLLM:
    """Register canned JSON responses keyed by (purpose, sha256(messages json)) or by purpose only.

    with FakeLLM.installed() as fake:
        fake.add("extract", {"facts": [...]})            # default for purpose
        fake.add("extract", {...}, match="释义")          # when any message contains substring
    """

    def add(self, purpose: str, response: dict[str, Any], match: str | None = None) -> None:
        raise NotImplementedError("task common-llm")

    @classmethod
    def installed(cls) -> Any:
        """Context manager that makes complete_json use this fake and records calls in .calls."""
        raise NotImplementedError("task common-llm")
