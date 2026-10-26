"""T31: ORM mapping for every table/column/partial index in ``db/migrations/0002_m2m4.up.sql``.

Unit assertions read ``Base.metadata`` only (no Docker). The integration test compares that metadata
with the live catalog after the shared ``pg_urls`` fixture has applied all migrations.
"""

from __future__ import annotations

import re

import psycopg
import pytest
from sqlalchemy import CheckConstraint

from nexus_common.models import (
    BankImport,
    BankTransaction,
    Base,
    ConfigChange,
    DdTemplate,
    DegradeEvent,
    Document,
    EvalDataset,
    EvalRun,
    Export,
    ExportItem,
    ExtractionRun,
    FinetuneRun,
    ModelRoute,
    ModelVersion,
    OcrRun,
    OrgSsoConfig,
    Page,
    Project,
    ProviderQuotaDay,
    UboResult,
    UploadBatch,
    User,
)

NEW_TABLES = {
    "org_sso_configs",
    "model_versions",
    "model_routes",
    "degrade_events",
    "fault_injections",
    "config_changes",
    "provider_quota_days",
    "export_items",
    "upload_batches",
    "ocr_runs",
    "ubo_results",
    "eval_datasets",
    "finetune_runs",
}

ALTERED_TABLES = {
    "users",
    "projects",
    "documents",
    "pages",
    "facts",
    "dd_templates",
    "exports",
    "bank_imports",
    "bank_transactions",
    "eval_runs",
    "extraction_runs",
}

# 0002_m2m4.up.sql 里 facts.kind 的取值（顺序与迁移一致）
FACT_KINDS = [
    "shareholder",
    "officer",
    "subsidiary",
    "disclosed_related_party",
    "top_customer",
    "top_supplier",
    "related_transaction",
    "concert_party",
    "voting_proxy",
    "trust_or_platform",
    "cornerstone_investor",
    "inquiry_verification",
    "alias",
    "contract_term",
    "visit_record",
    "confirmation",
    "connected_transaction",
    "control_arrangement",
    "underwriter",
]

ZERO_UUID = "00000000-0000-0000-0000-000000000000"

# table -> {column: (nullable, server_default)}
EXPECTED_COLUMNS: dict[str, dict[str, tuple[bool, str | None]]] = {
    "org_sso_configs": {
        "org_id": (False, None),
        "issuer": (False, None),
        "client_id": (False, None),
        "realm": (False, None),
        "jwks_uri": (False, "''::text"),
        "redirect_uris": (False, "'{}'::text[]"),
        "enabled": (False, "true"),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "model_versions": {
        "id": (False, "gen_random_uuid()"),
        "code": (False, None),
        "kind": (False, None),
        "provider": (False, None),
        "model_name": (False, None),
        "base_model_code": (True, None),
        "adapter_object_key": (True, None),
        "quantization": (True, None),
        "context_budget_tokens": (False, "12000"),
        "status": (False, "'available'::text"),
        "metrics": (False, "'{}'::jsonb"),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "model_routes": {
        "id": (False, "gen_random_uuid()"),
        "purpose": (False, None),
        "data_class": (False, None),
        "primary_model_id": (False, None),
        "fallback_model_id": (True, None),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "degrade_events": {
        "id": (False, "gen_random_uuid()"),
        "org_id": (True, None),
        "project_id": (True, None),
        "level": (False, None),
        "component": (False, None),
        "reason": (False, None),
        "trigger": (False, None),
        "created_by": (False, None),
        "created_at": (False, "now()"),
    },
    "fault_injections": {
        "id": (False, "gen_random_uuid()"),
        "org_id": (True, None),
        "component": (False, None),
        "mode": (False, None),
        "params": (False, "'{}'::jsonb"),
        "active_until": (False, None),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "config_changes": {
        "id": (False, "gen_random_uuid()"),
        "org_id": (True, None),
        "key": (False, None),
        "old_value": (False, "'null'::jsonb"),
        "new_value": (False, "'null'::jsonb"),
        "source": (False, None),
        "actor": (False, None),
        "created_by": (False, None),
        "created_at": (False, "now()"),
    },
    "provider_quota_days": {
        "id": (False, "gen_random_uuid()"),
        "org_id": (True, None),
        "provider": (False, None),
        "day": (False, None),
        "used": (False, "0"),
        "quota": (False, None),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "export_items": {
        "id": (False, "gen_random_uuid()"),
        "org_id": (False, None),
        "export_id": (False, None),
        "code": (False, None),
        "title": (False, None),
        "status": (False, None),
        "reason": (True, None),
        "object_key": (True, None),
        "sha256": (True, None),
        "sort_order": (False, "0"),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "upload_batches": {
        "id": (False, "gen_random_uuid()"),
        "org_id": (False, None),
        "project_id": (False, None),
        "note": (True, None),
        "status": (False, "'open'::text"),
        "file_count": (False, "0"),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "ocr_runs": {
        "id": (False, "gen_random_uuid()"),
        "org_id": (True, None),
        "document_id": (False, None),
        "page_no": (False, None),
        "engine": (False, None),
        "status": (False, None),
        "confidence": (True, None),
        "duration_ms": (True, None),
        "table_structure_ok": (True, None),
        "error": (True, None),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "ubo_results": {
        "id": (False, "gen_random_uuid()"),
        "org_id": (False, None),
        "project_id": (False, None),
        "entity_id": (False, None),
        "person_entity_id": (True, None),
        "person_name": (False, None),
        "ratio": (False, "0"),
        "control_type": (False, None),
        "path": (False, "'[]'::jsonb"),
        "incomplete": (False, "false"),
        "missing_note": (True, None),
        "rule_run_id": (True, None),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "eval_datasets": {
        "id": (False, "gen_random_uuid()"),
        "suite": (False, None),
        "version": (False, None),
        "path": (False, None),
        "case_count": (False, "0"),
        "sha256": (False, None),
        "note": (True, None),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
    "finetune_runs": {
        "id": (False, "gen_random_uuid()"),
        "code": (False, None),
        "base_model": (False, None),
        "dataset_version": (False, None),
        "adapter_object_key": (True, None),
        "params": (False, "'{}'::jsonb"),
        "metrics": (False, "'{}'::jsonb"),
        "status": (False, "'queued'::text"),
        "started_at": (True, None),
        "finished_at": (True, None),
        "created_by": (False, None),
        "updated_by": (False, None),
        "created_at": (False, "now()"),
        "updated_at": (False, "now()"),
        "is_deleted": (False, "0"),
    },
}

EXPECTED_CHECKS: dict[str, set[str]] = {
    "org_sso_configs": {
        "org_sso_configs_client_id_check",
        "org_sso_configs_is_deleted_check",
        "org_sso_configs_issuer_check",
        "org_sso_configs_realm_check",
    },
    "model_versions": {
        "model_versions_check",
        "model_versions_code_check",
        "model_versions_context_budget_tokens_check",
        "model_versions_is_deleted_check",
        "model_versions_kind_check",
        "model_versions_provider_check",
        "model_versions_status_check",
    },
    "model_routes": {
        "model_routes_check",
        "model_routes_data_class_check",
        "model_routes_is_deleted_check",
        "model_routes_purpose_check",
    },
    "degrade_events": {"degrade_events_level_check", "degrade_events_trigger_check"},
    "fault_injections": {
        "fault_injections_component_check",
        "fault_injections_is_deleted_check",
        "fault_injections_mode_check",
    },
    "config_changes": {"config_changes_source_check"},
    "provider_quota_days": {
        "provider_quota_days_is_deleted_check",
        "provider_quota_days_provider_check",
        "provider_quota_days_quota_check",
        "provider_quota_days_used_check",
    },
    "export_items": {
        "export_items_check",
        "export_items_check1",
        "export_items_code_check",
        "export_items_is_deleted_check",
        "export_items_sha256_check",
        "export_items_status_check",
    },
    "upload_batches": {
        "upload_batches_file_count_check",
        "upload_batches_is_deleted_check",
        "upload_batches_status_check",
    },
    "ocr_runs": {
        "ocr_runs_check",
        "ocr_runs_confidence_check",
        "ocr_runs_duration_ms_check",
        "ocr_runs_engine_check",
        "ocr_runs_is_deleted_check",
        "ocr_runs_page_no_check",
        "ocr_runs_status_check",
    },
    "ubo_results": {
        "ubo_results_check",
        "ubo_results_control_type_check",
        "ubo_results_is_deleted_check",
        "ubo_results_ratio_check",
    },
    "eval_datasets": {
        "eval_datasets_case_count_check",
        "eval_datasets_is_deleted_check",
        "eval_datasets_sha256_check",
        "eval_datasets_suite_check",
    },
    "finetune_runs": {"finetune_runs_is_deleted_check", "finetune_runs_status_check"},
}

# index -> (table, unique, postgresql_where)
EXPECTED_INDEXES: dict[str, tuple[str, bool, str | None]] = {
    "model_versions_code_uq": ("model_versions", True, "(is_deleted = 0)"),
    "model_versions_name_uq": ("model_versions", True, "(is_deleted = 0)"),
    "model_routes_uq": ("model_routes", True, "(is_deleted = 0)"),
    "degrade_events_org_idx": ("degrade_events", False, None),
    "degrade_events_project_idx": ("degrade_events", False, None),
    "fault_injections_component_idx": ("fault_injections", False, None),
    "config_changes_key_idx": ("config_changes", False, None),
    "provider_quota_days_uq": ("provider_quota_days", True, "(is_deleted = 0)"),
    "export_items_uq": ("export_items", True, "(is_deleted = 0)"),
    "export_items_org_idx": ("export_items", False, None),
    "upload_batches_project_idx": ("upload_batches", False, "(is_deleted = 0)"),
    "ocr_runs_uq": ("ocr_runs", True, "(is_deleted = 0)"),
    "ubo_results_uq": ("ubo_results", True, "(is_deleted = 0)"),
    "ubo_results_project_idx": ("ubo_results", False, "(is_deleted = 0)"),
    "eval_datasets_uq": ("eval_datasets", True, "(is_deleted = 0)"),
    "finetune_runs_code_uq": ("finetune_runs", True, "(is_deleted = 0)"),
}


def _table(name: str):
    return Base.metadata.tables[f"public.{name}"]


def _index(table: str, name: str):
    return next(idx for idx in _table(table).indexes if idx.name == name)


def _checks(table: str) -> dict[str, str]:
    return {
        constraint.name: str(constraint.sqltext)
        for constraint in _table(table).constraints
        if isinstance(constraint, CheckConstraint)
    }


def test_all_0002_tables_are_mapped() -> None:
    mapped = {name.split(".", 1)[1] for name in Base.metadata.tables}
    assert NEW_TABLES <= mapped
    for model in (
        OrgSsoConfig,
        ModelVersion,
        ModelRoute,
        DegradeEvent,
        ExportItem,
        UploadBatch,
        OcrRun,
        UboResult,
        EvalDataset,
        FinetuneRun,
        ProviderQuotaDay,
        ConfigChange,
    ):
        assert model.__table__.schema == "public"


def test_every_0002_column_nullability_and_default_matches_migration() -> None:
    for table_name, columns in EXPECTED_COLUMNS.items():
        actual = {
            column.name: (
                column.nullable,
                None if column.server_default is None else str(column.server_default.arg),
            )
            for column in _table(table_name).columns
        }
        assert actual == columns, table_name


def test_altered_columns_from_0002_are_mapped() -> None:
    added = {
        "users": {"is_active", "last_login_at"},
        "projects": {"template_id"},
        "documents": {"upload_batch_id", "source_note", "physical_deleted_at"},
        "pages": {"ocr_chain"},
        "dd_templates": {"source_filename", "placeholders", "status"},
        "exports": {"template_version", "item_counts", "approved_by", "approved_at"},
        "bank_imports": {"confirmed_at"},
        "bank_transactions": {"raw"},
        "eval_runs": {"model_version_id", "dataset_id", "notes"},
        "extraction_runs": {"model_version_id"},
    }
    for table_name, columns in added.items():
        assert columns <= {column.name for column in _table(table_name).columns}, table_name

    assert User.is_active.property.columns[0].nullable is False
    assert str(User.is_active.property.columns[0].server_default.arg) == "true"
    assert Project.template_id.property.columns[0].nullable is True
    assert Document.upload_batch_id.property.columns[0].nullable is True
    assert str(Page.ocr_chain.property.columns[0].server_default.arg) == "'[]'::jsonb"
    assert str(BankTransaction.raw.property.columns[0].server_default.arg) == "'{}'::jsonb"
    assert str(Export.item_counts.property.columns[0].server_default.arg) == "'{}'::jsonb"
    assert DdTemplate.status.property.columns[0].nullable is False
    assert str(DdTemplate.status.property.columns[0].server_default.arg) == "'validated'::text"
    assert BankImport.confirmed_at.property.columns[0].nullable is True
    assert EvalRun.model_version_id.property.columns[0].nullable is True
    assert EvalRun.dataset_id.property.columns[0].nullable is True
    assert ExtractionRun.model_version_id.property.columns[0].nullable is True


def test_check_constraint_names_match_migration() -> None:
    for table_name, expected in EXPECTED_CHECKS.items():
        assert set(_checks(table_name)) == expected, table_name


def test_facts_kind_check_adds_m2m4_values() -> None:
    sql = _checks("facts")["facts_kind_check"]
    assert re.findall(r"'([a-z_]+)'::text", sql) == FACT_KINDS


def test_partial_unique_index_predicates_are_literal() -> None:
    for index_name, (table_name, unique, where) in EXPECTED_INDEXES.items():
        index = _index(table_name, index_name)
        assert index.unique is unique, index_name
        actual_where = index.dialect_options["postgresql"]["where"]
        assert (None if actual_where is None else str(actual_where)) == where, index_name


def test_provider_quota_days_index_uses_coalesce_expression() -> None:
    expressions = [
        str(expression) for expression in _index("provider_quota_days", "provider_quota_days_uq").expressions
    ]
    assert expressions == [
        "provider_quota_days.provider",
        "provider_quota_days.day",
        f"COALESCE(org_id, '{ZERO_UUID}'::uuid)",
    ]


def test_ubo_results_index_uses_coalesce_expression() -> None:
    expressions = [str(expression) for expression in _index("ubo_results", "ubo_results_uq").expressions]
    assert expressions == [
        "ubo_results.project_id",
        "ubo_results.entity_id",
        f"COALESCE(person_entity_id, '{ZERO_UUID}'::uuid)",
        "ubo_results.control_type",
    ]


def test_append_only_tables_have_no_updated_at() -> None:
    for model in (DegradeEvent, ConfigChange):
        columns = {column.name for column in model.__table__.columns}
        assert "updated_at" not in columns, model.__tablename__
    # degrade_events / config_changes are append-only: created_by + created_at only (no soft delete).
    assert "is_deleted" not in {column.name for column in DegradeEvent.__table__.columns}
    assert "is_deleted" not in {column.name for column in ConfigChange.__table__.columns}


def test_append_only_tables_have_no_audit_update_columns() -> None:
    assert "updated_by" not in {column.name for column in DegradeEvent.__table__.columns}
    assert "updated_by" not in {column.name for column in ConfigChange.__table__.columns}


def test_ocr_runs_and_export_items_checks_are_verbatim() -> None:
    export_checks = _checks("export_items")
    assert export_checks["export_items_check"] == "status = 'generated'::text OR reason IS NOT NULL"
    assert export_checks["export_items_check1"] == (
        "status <> 'generated'::text OR object_key IS NOT NULL AND sha256 IS NOT NULL"
    )
    assert _checks("ocr_runs")["ocr_runs_check"] == "status <> 'ok'::text OR confidence IS NOT NULL"
    assert _checks("ubo_results")["ubo_results_check"] == (
        "person_entity_id IS NOT NULL OR control_type = 'senior_management_fallback'::text"
    )
    assert _checks("model_versions")["model_versions_check"] == (
        "kind <> 'lora_adapter'::text OR base_model_code IS NOT NULL AND adapter_object_key IS NOT NULL"
    )
    assert _checks("model_routes")["model_routes_check"] == (
        "fallback_model_id IS NULL OR fallback_model_id <> primary_model_id"
    )


@pytest.mark.integration
def test_orm_matches_live_schema(pg_urls: dict[str, str]) -> None:
    """AC1: every 0002 table/column/partial index exists in the migrated container database.

    The shared ``pg_urls`` fixture already ran ``apply_all``; ``owner`` is subject to FORCE RLS but
    catalog queries are not row-filtered (pg_catalog is a system schema).
    """
    dsn = pg_urls["owner"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(dsn) as conn:
        db_tables = {
            name
            for (name,) in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert NEW_TABLES <= db_tables

        db_columns: dict[str, dict[str, str]] = {name: {} for name in NEW_TABLES | ALTERED_TABLES}
        for table_name, column_name, is_nullable in conn.execute(
            "SELECT table_name, column_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = 'public'"
        ).fetchall():
            if table_name in db_columns:
                db_columns[table_name][column_name] = is_nullable

        for table_name in NEW_TABLES | ALTERED_TABLES:
            orm_columns = {
                column.name: "YES" if column.nullable else "NO" for column in _table(table_name).columns
            }
            assert db_columns[table_name] == orm_columns, table_name

        db_indexes: dict[str, set[str]] = {name: set() for name in NEW_TABLES}
        for table_name, index_name in conn.execute(
            "SELECT tablename, indexname FROM pg_indexes WHERE schemaname = 'public'"
        ).fetchall():
            if table_name in db_indexes:
                db_indexes[table_name].add(index_name)

        for table_name in NEW_TABLES:
            orm_indexes = {index.name for index in _table(table_name).indexes}
            live_indexes = db_indexes[table_name] - {f"{table_name}_pkey"}
            assert orm_indexes == live_indexes, table_name

        for index_name, (_index_table, _unique, where) in EXPECTED_INDEXES.items():
            row = conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = %s",
                (index_name,),
            ).fetchone()
            assert row is not None, index_name
            definition = " ".join(row[0].split())
            if where is not None:
                assert f"WHERE {where}" in definition, index_name
        for index_name in ("provider_quota_days_uq", "ubo_results_uq"):
            definition = conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = %s",
                (index_name,),
            ).fetchone()[0]
            assert "COALESCE(" in definition
            assert ZERO_UUID in definition

        facts_sql = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'facts_kind_check'"
        ).fetchone()[0]
        assert re.findall(r"'([a-z_]+)'::text", facts_sql) == FACT_KINDS

        for table_name, expected in EXPECTED_CHECKS.items():
            live_checks = {
                name
                for (name,) in conn.execute(
                    "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'c'",
                    (f"public.{table_name}",),
                ).fetchall()
            }
            assert live_checks == expected, table_name
