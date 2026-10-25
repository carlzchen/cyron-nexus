"""Deterministic rule engine core (plan.md T12)."""

from nexus_rules.service.engine import EngineResult, Insufficient, run_ruleset
from nexus_rules.service.executors import Hit
from nexus_rules.service.loader import Rule, RuleSet, load_ruleset
from nexus_rules.service.sets import (
    DATA_REL_TYPES,
    WEAK_REL_TYPES,
    EntitySets,
    FactIndex,
    FactsPort,
    FactView,
    GraphPort,
    build_entity_sets,
    compute_entity_sets,
)

__all__ = [
    "DATA_REL_TYPES",
    "WEAK_REL_TYPES",
    "EngineResult",
    "EntitySets",
    "FactIndex",
    "FactView",
    "FactsPort",
    "GraphPort",
    "Hit",
    "Insufficient",
    "Rule",
    "RuleSet",
    "build_entity_sets",
    "compute_entity_sets",
    "load_ruleset",
    "run_ruleset",
]
