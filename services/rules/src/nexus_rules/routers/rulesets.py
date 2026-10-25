"""/internal/rules/rulesets. Contract: contracts/internal.yaml."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_common.auth import Principal, internal_principal
from nexus_common.db import session_scope
from nexus_contracts.generated.internal import RulesetSummary, RuleSummary
from nexus_rules.repo import RuleSetRepo
from nexus_rules.service import load_ruleset

router = APIRouter(tags=["rules"])


@router.get("/internal/rules/rulesets", response_model=list[RulesetSummary])
def list_rulesets(principal: Annotated[Principal, Depends(internal_principal)]) -> list[RulesetSummary]:
    """Active rule sets (`cn_ipo` etc.) with their rule id / title / severity / sac_refs."""
    with session_scope(principal.org_id) as session:
        rows = RuleSetRepo(session).active()

    summaries: list[RulesetSummary] = []
    for row in rows:
        rule_set = load_ruleset(row.definition)
        summaries.append(
            RulesetSummary.model_validate(
                {
                    "code": row.code,
                    "version": row.version,
                    "sha256": row.sha256,
                    "rules": [
                        RuleSummary.model_validate(
                            {
                                "id": rule.id,
                                "title": rule.title,
                                "severity": rule.severity,
                                "sac_refs": list(rule.sac_refs),
                            }
                        )
                        for rule in rule_set.rules
                    ],
                }
            )
        )
    return summaries


__all__ = ["router"]
