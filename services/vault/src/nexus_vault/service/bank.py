"""Bank statement import: propose a column mapping, then import rows in one transaction (US-24)."""

from __future__ import annotations

import datetime
import re
import uuid
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import select, update

from nexus_common.context import actor_var
from nexus_common.crypto import encrypt, hmac_hash
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.llm import complete_json
from nexus_common.models import BankAccount, BankImport, BankTransaction, Document, Project, ProjectDocument
from nexus_common.ubo_status import PENDING_PRIVATE_REVIEW
from nexus_contracts.generated.internal import (
    BankColumnMappingIn,
    BankImportConfirmRequest,
    BankImportRequest,
    BankImportResult,
)
from nexus_vault.repo import (
    BankAccountRepo,
    BankImportRepo,
    BankStatementMappingRepo,
    BankTransactionRepo,
    DocumentRepo,
    ProjectRepo,
)
from nexus_vault.service.mappings import (
    detect_template,
    ensure_builtin_mappings,
    normalised_mapping,
)
from nexus_vault.service.normalize import (
    MappingError,
    TxnDraft,
    build_mapping,
    check_balance_continuity,
    standardize,
)
from nexus_vault.service.sheet import read_sheet

PROMPT_VERSION = "map_columns.v1"
PAIR_WINDOW = datetime.timedelta(days=5)
_ALNUM_RE = re.compile(r"[0-9A-Za-z]")

_MAP_COLUMNS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["columns"],
    "properties": {
        "header_row": {"type": "integer", "minimum": 1},
        "columns": {
            "type": "object",
            "required": ["txn_at", "counterparty_name"],
            "additionalProperties": {"type": "string"},
        },
        "debit_credit": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"debit": {"type": "string"}, "credit": {"type": "string"}},
        },
        "date_formats": {"type": "array", "items": {"type": "string"}},
        "amount_sign": {"type": "string", "enum": ["as_is", "invert"]},
    },
}


# --- shared helpers ------------------------------------------------------------------------------


def last4(value: str) -> str | None:
    chars = "".join(_ALNUM_RE.findall(value))
    return chars[-4:] if len(chars) >= 4 else None


def _row_error_detail(exc: MappingError) -> str:
    if not exc.errors:
        return str(exc.detail)
    return "; ".join(exc.errors)[:1000]


def _read_rows(document: Document, org_id: uuid.UUID) -> list[list[Any]]:
    from nexus_vault.service import objects

    data = objects.read_object(org_id, document.object_key)
    return read_sheet(data, mime_type=document.mime_type, filename=document.title).rows


def _project_document(session: Any, project_id: uuid.UUID, document_id: uuid.UUID) -> None:
    exists = session.execute(
        select(ProjectDocument.id).where(
            ProjectDocument.project_id == project_id,
            ProjectDocument.document_id == document_id,
            ProjectDocument.is_deleted == 0,
        )
    ).first()
    if exists is None:
        raise NexusError("DOCUMENT_NOT_FOUND", f"document {document_id} is not part of project {project_id}")


def _discard_previous_import(session: Any, document_id: uuid.UUID) -> None:
    """Re-importing one document soft-deletes the old import and its transactions (data-model.md)."""
    repo = BankImportRepo(session)
    previous = repo.list(BankImport.document_id == document_id)
    for old in previous:
        session.execute(
            update(BankTransaction)
            .where(BankTransaction.import_id == old.id, BankTransaction.is_deleted == 0)
            .values(is_deleted=1, updated_by=actor_var.get())
        )
        repo.soft_delete(old.id)


def _load_mapping_row(session: Any, mapping_id: uuid.UUID) -> dict[str, Any]:
    row = BankStatementMappingRepo(session).get(mapping_id)
    if row is None:
        raise NexusError("BANK_MAPPING_NOT_FOUND", f"bank mapping {mapping_id} not found")
    mapping = row.mapping if isinstance(row.mapping, dict) else {}
    return normalised_mapping(mapping)


def suggest_mapping(rows: list[list[Any]], *, document: Document, org_id: uuid.UUID) -> dict[str, Any]:
    """Ask the local model (purpose=map_columns, data_class=private) for a column mapping."""
    prompt = (Path(__file__).resolve().parents[1] / "prompts" / "map_columns.v1.md").read_text(
        encoding="utf-8"
    )
    sample = "\n".join("\t".join("" if cell is None else str(cell) for cell in row) for row in rows[:15])
    proposed = complete_json(
        "map_columns",
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content": f"银行流水前 15 行（制表符分隔）：\n{sample}"},
        ],
        _MAP_COLUMNS_SCHEMA,
        source_document_ids=[document.id],
        org_id=org_id,
        prompt_version=PROMPT_VERSION,
    )
    mapping = normalised_mapping(proposed)
    build_mapping(mapping)  # incomplete proposal is a validation error, not a silent bad import
    return mapping


def _result(imp: BankImport) -> BankImportResult:
    proposed = imp.proposed_mapping if isinstance(imp.proposed_mapping, dict) else None
    return BankImportResult(
        import_id=imp.id,
        project_id=imp.project_id,
        document_id=imp.document_id,
        status=imp.status,  # type: ignore[arg-type]
        mapping_id=imp.mapping_id,
        proposed_mapping=BankColumnMappingIn(**proposed) if proposed else None,
        account_id=imp.account_id,
        row_count=imp.row_count,
        balance_breaks=imp.balance_breaks,
        error=imp.error,
    )


def _mark_failed(org_id: uuid.UUID, import_id: uuid.UUID, error: str) -> None:
    """Persist status=failed in its own transaction (the import transaction has been rolled back)."""
    try:
        with session_scope(org_id) as session:
            row = BankImportRepo(session).get(import_id)
            if row is None:
                return
            row.status = "failed"
            row.error = error[:1000]
            row.updated_by = "svc:vault"
    except Exception:  # pragma: no cover - best effort; the original error is what the caller needs
        logger.warning("vault: could not mark bank import {import_id} failed", import_id=str(import_id))


# --- propose -------------------------------------------------------------------------------------


def propose_bank_import(req: BankImportRequest, *, org_id: uuid.UUID, actor: str) -> BankImportResult:
    """Create (or replace) the ``bank_imports`` row for one statement document.

    Known bank templates get ``mapping_id`` immediately; unknown formats get an LLM suggestion in
    ``proposed_mapping``. Both stay ``status=proposed``: no transaction is written before the user
    confirms the mapping (US-24 AC2).
    """
    builtin_ids = ensure_builtin_mappings()
    with session_scope(org_id) as session:
        project = ProjectRepo(session).get(req.project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {req.project_id} not found")
        document = DocumentRepo(session).get(req.document_id)
        if document is None:
            raise NexusError("DOCUMENT_NOT_FOUND", f"document {req.document_id} not found")
        _project_document(session, project.id, document.id)
        rows = _read_rows(document, org_id)

        _discard_previous_import(session, document.id)

        mapping_id: uuid.UUID | None = None
        proposed: dict[str, Any] | None = None
        if req.mapping_id is not None:
            mapping = _load_mapping_row(session, req.mapping_id)
            mapping_id = req.mapping_id
        else:
            detected = detect_template(rows)
            if detected is not None:
                template, _ = detected
                mapping = normalised_mapping(template.mapping)
                mapping_id = builtin_ids.get(template.bank_code)
            elif req.propose_with_llm is False:
                raise NexusError(
                    "INVALID_BANK_MAPPING",
                    "unknown statement format and propose_with_llm is disabled",
                )
            else:
                proposed = suggest_mapping(rows, document=document, org_id=org_id)
                mapping = proposed
        build_mapping(mapping)

        row = BankImportRepo(session).add(
            org_id=org_id,
            project_id=project.id,
            document_id=document.id,
            status="proposed",
            mapping_id=mapping_id,
            proposed_mapping=proposed,
            row_count=0,
            balance_breaks=0,
        )
        return _result(row)


# --- confirm / import ----------------------------------------------------------------------------


def _resolve_mapping(
    session: Any, imp: BankImport, req: BankImportConfirmRequest
) -> tuple[dict[str, Any], uuid.UUID | None]:
    if req.mapping_id is not None:
        return _load_mapping_row(session, req.mapping_id), req.mapping_id
    if req.proposed_mapping is not None:
        mapping = req.proposed_mapping.model_dump(exclude_none=True)
        build_mapping(mapping)
        return mapping, None
    if imp.mapping_id is not None:
        return _load_mapping_row(session, imp.mapping_id), imp.mapping_id
    if isinstance(imp.proposed_mapping, dict) and imp.proposed_mapping:
        mapping = normalised_mapping(imp.proposed_mapping)
        build_mapping(mapping)
        return mapping, None
    raise NexusError("INVALID_BANK_MAPPING", "no column mapping on this import; confirm a proposed mapping")


def _upsert_account(
    session: Any, *, imp: BankImport, org_id: uuid.UUID, req: BankImportConfirmRequest
) -> BankAccount:
    account_in = req.account
    plain = "".join(account_in.account_no.split())
    last = last4(plain)
    if last is None:
        raise NexusError("VALIDATION_ERROR", "account_no must contain at least 4 alphanumeric characters")
    digest = hmac_hash(plain)
    repo = BankAccountRepo(session)
    existing = session.execute(
        select(BankAccount).where(
            BankAccount.project_id == imp.project_id,
            BankAccount.account_no_hash == digest,
            BankAccount.is_deleted == 0,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    return repo.add(
        org_id=org_id,
        project_id=imp.project_id,
        holder_name=account_in.holder_name,
        account_type=account_in.account_type or "corporate",
        bank_name=account_in.bank_name,
        account_no_enc=encrypt(plain),
        account_no_hash=digest,
        account_last4=last,
        currency=account_in.currency or "CNY",
        holder_entity_id=account_in.holder_entity_id,
    )


def _insert_transactions(
    session: Any, *, imp: BankImport, org_id: uuid.UUID, account: BankAccount, drafts: list[TxnDraft]
) -> list[uuid.UUID]:
    repo = BankTransactionRepo(session)
    ids: list[uuid.UUID] = []
    for draft in drafts:
        account_text = draft.counterparty_account or ""
        counterparty_last = last4(account_text) if account_text else None
        row = repo.add(
            org_id=org_id,
            project_id=imp.project_id,
            account_id=account.id,
            import_id=imp.id,
            txn_at=draft.txn_at,
            amount=draft.amount,
            direction=draft.direction,
            balance=draft.balance,
            currency=draft.currency,
            counterparty_name=draft.counterparty_name,
            counterparty_acct_enc=encrypt(account_text) if account_text else None,
            counterparty_acct_hash=hmac_hash(account_text) if account_text else None,
            counterparty_last4=counterparty_last,
            summary=draft.summary,
            source_row=draft.source_row,
            balance_ok=draft.balance_ok,
            raw=draft.raw,
        )
        ids.append(row.id)
    return ids


@dataclass(frozen=True, slots=True)
class TxnView:
    """Pairing-relevant fields of one transaction (pure, so the matching rule is unit testable)."""

    id: uuid.UUID
    account_id: uuid.UUID
    account_no_hash: str
    direction: str
    amount: Decimal
    txn_at: datetime.datetime
    paired_txn_id: uuid.UUID | None = None
    counterparty_acct_hash: str | None = None


def is_internal_transfer_pair(
    left: TxnView, right: TxnView, window: datetime.timedelta = PAIR_WINDOW
) -> bool:
    """Boundary condition 19: equal amount, opposite direction, close in time, cross-matching accounts."""
    if left.id == right.id or left.account_id == right.account_id:
        return False
    if left.paired_txn_id is not None or right.paired_txn_id is not None:
        return False
    if left.direction == right.direction or left.amount != right.amount:
        return False
    if abs(left.txn_at - right.txn_at) > window:
        return False
    if left.counterparty_acct_hash and left.counterparty_acct_hash != right.account_no_hash:
        return False
    return not (right.counterparty_acct_hash and right.counterparty_acct_hash != left.account_no_hash)


def _view(row: BankTransaction, hashes: dict[uuid.UUID, str]) -> TxnView:
    return TxnView(
        id=row.id,
        account_id=row.account_id,
        account_no_hash=hashes.get(row.account_id, ""),
        direction=row.direction,
        amount=row.amount,
        txn_at=row.txn_at,
        paired_txn_id=row.paired_txn_id,
        counterparty_acct_hash=row.counterparty_acct_hash,
    )


def pair_internal_transfers(
    session: Any,
    *,
    project_id: uuid.UUID,
    new_txn_ids: list[uuid.UUID],
    window: datetime.timedelta = PAIR_WINDOW,
) -> int:
    """Pair a transfer that appears in both accounts (spec boundary condition 19).

    Match on equal amount, opposite direction, ``|Δt| <= window`` and cross-matching counterparty
    account hashes *and* two different accounts of the project. ``paired_txn_id`` is written in both
    directions so rule PV-01 can count the pair once.
    """
    if not new_txn_ids:
        return 0
    stats = (
        session.execute(
            select(BankTransaction).where(
                BankTransaction.project_id == project_id,
                BankTransaction.is_deleted == 0,
            )
        )
        .scalars()
        .all()
    )
    hashes = {
        row.id: row.account_no_hash
        for row in session.execute(
            select(BankAccount).where(BankAccount.project_id == project_id, BankAccount.is_deleted == 0)
        ).scalars()
    }
    wanted = set(new_txn_ids)
    fresh = [row for row in stats if row.id in wanted]
    paired = 0
    for txn in sorted(fresh, key=lambda row: (row.txn_at, row.source_row)):
        if txn.paired_txn_id is not None:
            continue
        candidates = [
            other
            for other in stats
            if is_internal_transfer_pair(_view(txn, hashes), _view(other, hashes), window)
        ]
        if not candidates:
            continue
        other = min(candidates, key=lambda row: abs(row.txn_at - txn.txn_at))
        txn.paired_txn_id = other.id
        other.paired_txn_id = txn.id
        paired += 1
    session.flush()
    return paired


def confirm_bank_import(
    import_id: uuid.UUID,
    req: BankImportConfirmRequest,
    *,
    org_id: uuid.UUID,
    actor: str,
    user_id: uuid.UUID | None,
) -> BankImportResult:
    """Confirm the mapping and import every row in one transaction (all-or-nothing)."""
    if user_id is None:
        raise NexusError("FORBIDDEN", "confirming a bank import requires a user identity")
    # Phase 1: read + standardise (no writes yet, so a bad row cannot leave half a batch behind).
    with session_scope(org_id) as session:
        imp = BankImportRepo(session).get(import_id)
        if imp is None:
            raise NexusError("BANK_IMPORT_NOT_FOUND", f"bank import {import_id} not found")
        if imp.status != "proposed":
            raise NexusError("INVALID_BANK_IMPORT_STATE", f"import is {imp.status}, expected proposed")
        mapping, mapping_id = _resolve_mapping(session, imp, req)
        document = DocumentRepo(session).get(imp.document_id)
        if document is None:
            raise NexusError("DOCUMENT_NOT_FOUND", f"document {imp.document_id} not found")
        rows = _read_rows(document, org_id)
        project_id = imp.project_id

    try:
        drafts = standardize(rows, mapping)
    except MappingError as exc:
        _mark_failed(org_id, import_id, _row_error_detail(exc))
        raise NexusError(
            "INVALID_BANK_MAPPING", f"cannot import the statement: {exc.detail}", errors=exc.errors
        ) from exc

    breaks = check_balance_continuity(drafts)
    if len({draft.currency for draft in drafts}) > 1:
        currencies = ", ".join(sorted({draft.currency for draft in drafts}))
        _mark_failed(org_id, import_id, f"mixed currencies in one statement: {currencies}")
        raise NexusError("INVALID_BANK_MAPPING", f"mixed currencies in one statement: {currencies}")

    # Phase 2: one transaction for account + transactions + pairing + import status.
    try:
        with session_scope(org_id) as session:
            imp = BankImportRepo(session).get(import_id)
            if imp is None:
                raise NexusError("BANK_IMPORT_NOT_FOUND", f"bank import {import_id} not found")
            if imp.status != "proposed":
                raise NexusError("INVALID_BANK_IMPORT_STATE", f"import is {imp.status}, expected proposed")
            account = _upsert_account(session, imp=imp, org_id=org_id, req=req)
            new_ids = _insert_transactions(session, imp=imp, org_id=org_id, account=account, drafts=drafts)
            pair_internal_transfers(session, project_id=imp.project_id, new_txn_ids=new_ids)
            imp.status = "imported"
            imp.account_id = account.id
            imp.mapping_id = mapping_id or imp.mapping_id
            imp.confirmed_by = user_id
            imp.confirmed_at = datetime.datetime.now(datetime.UTC)
            imp.row_count = len(drafts)
            imp.balance_breaks = breaks
            imp.error = None
            imp.updated_by = actor_var.get()
            project = session.execute(
                select(Project).where(Project.id == imp.project_id, Project.is_deleted == 0).with_for_update()
            ).scalar_one()
            if project.scenario == "kyb":
                project.completeness = "incomplete"
                reason = project.status_reason or ""
                if PENDING_PRIVATE_REVIEW not in reason:
                    project.status_reason = f"{reason}\n{PENDING_PRIVATE_REVIEW}".strip()[-2000:]
                project.updated_by = actor_var.get()
            session.flush()
            result = _result(imp)
    except Exception as exc:
        if isinstance(exc, NexusError) and exc.code in ("BANK_IMPORT_NOT_FOUND", "INVALID_BANK_IMPORT_STATE"):
            raise
        _mark_failed(org_id, import_id, f"{type(exc).__name__}: {exc}")
        raise

    logger.info(
        "vault: imported bank statement project={project_id} rows={rows} balance_breaks={breaks}",
        project_id=str(project_id),
        rows=len(drafts),
        breaks=breaks,
    )
    return result


def propose_for_document(
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    actor: str,
    propose_with_llm: bool = True,
) -> BankImportResult:
    """``vault.import_document`` entry point for a bank statement (same logic as the HTTP route)."""
    return propose_bank_import(
        BankImportRequest(
            project_id=project_id,
            document_id=document_id,
            mapping_id=None,
            propose_with_llm=propose_with_llm,
        ),
        org_id=org_id,
        actor=actor,
    )


__all__ = [
    "PAIR_WINDOW",
    "PROMPT_VERSION",
    "TxnView",
    "confirm_bank_import",
    "is_internal_transfer_pair",
    "last4",
    "pair_internal_transfers",
    "propose_bank_import",
    "propose_for_document",
    "suggest_mapping",
]
