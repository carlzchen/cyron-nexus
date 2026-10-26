"""T98 / real-data F6: built-in working-paper templates are seeded into ``dd_templates``.

AC1: seeding an empty database twice leaves exactly one platform row per built-in template.
AC2: after seeding, ``GET /templates?kind=sac_ipo`` has a validated built-in ``sac_ipo`` row.
Edge case: bumping a template file's version inserts the new version once and keeps the old row
(``planning/data-model.md``: a new version is a new row, exports reference immutable versions).
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import SecretStr
from sqlalchemy import delete, select

from nexus_agent.templates import BUILTIN_CODES, TEMPLATES_DIR
from nexus_agent.templates.seed import packed_version, seed_builtin_templates
from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.models import DdTemplate

pytestmark = pytest.mark.integration

CURRENT_VERSION = "1.0.0"


def _platform_rows(code: str | None = None) -> list[DdTemplate]:
    with session_scope(None) as session:
        stmt = (
            select(DdTemplate)
            .where(DdTemplate.org_id.is_(None), DdTemplate.is_deleted == 0)
            .order_by(DdTemplate.code, DdTemplate.version)
        )
        if code is not None:
            stmt = stmt.where(DdTemplate.code == code)
        return list(session.execute(stmt).scalars().all())


def _empty_builtin_templates() -> None:
    """Start from an empty platform template table (the fixture DB is shared across the session)."""
    with session_scope(None) as session:
        session.execute(
            delete(DdTemplate).where(
                DdTemplate.org_id.is_(None),
                DdTemplate.code.in_(BUILTIN_CODES),
            )
        )


def _bump_sac_ipo_version(tmp_path: Path, version: str) -> Path:
    """Copy the assets and rewrite only the sac_ipo mapping version (no docx/mapping drift)."""
    root = tmp_path / "templates"
    for code in BUILTIN_CODES:
        shutil.copytree(TEMPLATES_DIR / code, root / code)
    mapping_path = root / "sac_ipo" / "mapping.yaml"
    raw = yaml.safe_load(mapping_path.read_text(encoding="utf-8"))
    raw["version"] = version
    mapping_path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return root


def test_seed_twice_creates_one_row_per_builtin(pg_urls: dict[str, str]) -> None:
    """AC1: empty database + seed twice -> one platform row per built-in, no duplicates."""
    _empty_builtin_templates()

    first = seed_builtin_templates()
    second = seed_builtin_templates()

    expected = {f"{code}@{packed_version(CURRENT_VERSION)}" for code in BUILTIN_CODES}
    assert set(first) == expected
    assert second == first

    rows = _platform_rows()
    assert len(rows) == len(BUILTIN_CODES)
    assert {row.code for row in rows} == set(BUILTIN_CODES)
    for row in rows:
        assert row.org_id is None  # GET /templates maps this to is_builtin=true
        assert row.status == "validated"
        assert row.version == packed_version(CURRENT_VERSION)
        assert row.is_deleted == 0


def test_get_templates_returns_validated_builtin_sac_ipo(pg_urls: dict[str, str]) -> None:
    """AC2: GET /templates?kind=sac_ipo returns at least one validated built-in."""
    from nexus_gateway.routers.templates import list_templates

    _empty_builtin_templates()
    seed_builtin_templates()

    principal = Principal(
        user_id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        org_code="template-seed-test",
        roles=frozenset({"analyst"}),
        actor="user:template-seed-test",
    )
    page = list_templates(principal, kind="sac_ipo")

    sac_ipo = [template for template in page.items if template.code == "sac_ipo"]
    assert sac_ipo, "the seeded sac_ipo template is visible to an organisation session"
    assert any(template.is_builtin and template.status == "validated" for template in sac_ipo)


def test_version_bump_adds_new_version_once(pg_urls: dict[str, str], tmp_path: Path) -> None:
    """Edge case: a bumped template version becomes a new row; re-seeding does not duplicate it."""
    _empty_builtin_templates()
    seed_builtin_templates()

    root = _bump_sac_ipo_version(tmp_path, "1.1.0")
    seed_builtin_templates(root=root)

    rows = _platform_rows("sac_ipo")
    assert [row.version for row in rows] == [packed_version("1.0.0"), packed_version("1.1.0")]
    assert all(row.status == "validated" for row in rows)
    assert len(_platform_rows()) == len(BUILTIN_CODES) + 1  # only sac_ipo has a second version

    seed_builtin_templates(root=root)
    assert [row.version for row in _platform_rows("sac_ipo")] == [
        packed_version("1.0.0"),
        packed_version("1.1.0"),
    ]


def test_bootstrap_main_seeds_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one-shot bootstrap calls the seed (it runs in the compose ``migrate`` container)."""
    from nexus_agent.templates import seed as seed_module
    from nexus_common import bootstrap

    calls: list[str] = []

    def fake_seed(root: Path | None = None) -> list[str]:
        del root
        calls.append("seeded")
        return ["sac_ipo@10000"]

    monkeypatch.setattr(seed_module, "seed_builtin_templates", fake_seed)
    monkeypatch.setattr(
        bootstrap,
        "get_settings",
        lambda: SimpleNamespace(
            database_superuser_url="postgresql+psycopg://postgres@localhost/postgres",
            owner_db_password=SecretStr("owner"),
            langfuse_db_password=SecretStr(""),
            database_owner_url="postgresql+psycopg://nexus_owner@localhost/nexus",
            app_db_password=SecretStr("app"),
        ),
    )
    monkeypatch.setattr(bootstrap, "bootstrap_cluster", lambda *args, **kwargs: None)
    monkeypatch.setattr(bootstrap, "apply_all", lambda *args, **kwargs: [])
    monkeypatch.setattr(bootstrap, "setup_langgraph", lambda url: True)
    monkeypatch.setattr(bootstrap, "load_rulesets", lambda url: [])
    monkeypatch.setattr(bootstrap, "neo4j_constraints", lambda: 0)
    monkeypatch.setattr(bootstrap, "minio_buckets", lambda: None)

    bootstrap.main()

    assert calls == ["seeded"]
