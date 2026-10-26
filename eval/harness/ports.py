"""Injectable ports for the evaluation suites.

Production and tests both provide the same callables; the harness never imports a client
library itself. A suite runner calls :meth:`EvalPorts.require` so a missing port fails loudly
instead of silently scoring zero.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any

PortFn = Callable[..., dict[str, Any]]


class MissingPort(RuntimeError):
    """Raised when a suite needs a port that the caller did not inject."""


@dataclass
class EvalPorts:
    """Callables the suite runners may use.

    All functions receive the :class:`~eval.harness.types.EvalCase` and return a JSON-like
    ``actual`` object. The only exception is ``model_compare`` (E4), which also receives the
    model code from the dataset's ``meta.config.models``.
    """

    #: E1: related-party identification from an inquiry question + reply excerpt.
    related_party: PortFn | None = None
    #: E2/E4: field extraction (``{"value": ..., "quote": ..., "quote_verified": bool}``).
    extract: PortFn | None = None
    #: E3: pairwise entity resolution (``{"same_entity": bool}``).
    resolve: PortFn | None = None
    #: E4: extraction with one model from ``meta.config.models``.
    model_compare: PortFn | None = None
    #: E5: HK cornerstone investor list extraction.
    hk_cornerstone: PortFn | None = None
    #: E6: UBO computation for synthetic structures.
    ubo: PortFn | None = None
    #: E6: GLEIF registry lookup for the real samples.
    registry: PortFn | None = None
    #: E7: run one fault-injection scenario and report degradation.
    fault_inject: PortFn | None = None
    #: E8: rate-limit probe/JMeter summary (``{"org_a_429": bool, ...}``).
    rate_limit: PortFn | None = None
    #: E9: private-material rule matching (``{"hit": bool, "rule_id": ...}``).
    rules: PortFn | None = None
    #: E10: OCR of one page (text, table shapes, confidence).
    ocr: PortFn | None = None
    #: Optional question-answering port kept for E1/E9 extensions and the eval panel.
    qa: PortFn | None = None

    def require(self, name: str) -> PortFn:
        """Return a port or raise :class:`MissingPort` with an actionable message."""
        known = {field.name for field in fields(self)}
        if name not in known:
            raise AttributeError(f"EvalPorts has no port {name!r}")
        function = getattr(self, name)
        if function is None:
            raise MissingPort(
                f"suite requires the {name!r} port; inject EvalPorts({name}=...) "
                "or configure a ports module for eval/scripts/run_eval.py"
            )
        return function

    def has(self, name: str) -> bool:
        return getattr(self, name, None) is not None
