"""Bank statement imports and standardised transactions (contracts/openapi.yaml tags: bank).

Writes are owned by the vault service; the gateway only reads projections (A6) and forwards confirmation.
Account numbers are never returned in full: only the stored last four characters.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import BankAccount, BankImport, BankStatementMapping, BankTransaction, Document
from nexus_contracts.generated.api import (
    BankColumnMapping,
    BankImportConfirm,
    BankImportPage,
    BankImportStatus,
    BankTransactionPage,
    EntityKind,
    EntityRef,
)
from nexus_contracts.generated.api import BankImport as BankImportOut
from nexus_contracts.generated.api import BankTransaction as BankTransactionOut
from nexus_gateway.deps import (
    RequestIdJSONResponse,
    gateway_principal,
    require_project_member,
    validate_request_id,
)
from nexus_gateway.middleware import (
    call_internal,
    load_project_checked,
    rate_limit,
    write_audit,
)

router = APIRouter(
    tags=["bank"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)

_FINAL_STATUSES = frozenset({"imported", "failed"})
BankImportStatusName = Literal["proposed", "confirmed", "imported", "failed"]


def _status(value: str) -> BankImportStatus:
    return BankImportStatus(root=cast(BankImportStatusName, value))


def _import_model(session: Any, row: BankImport) -> BankImportOut:
    document = session.get(Document, row.document_id)
    mapping = session.get(BankStatementMapping, row.mapping_id) if row.mapping_id else None
    account = session.get(BankAccount, row.account_id) if row.account_id else None
    proposed = None
    if row.proposed_mapping:
        try:
            proposed = BankColumnMapping.model_validate(row.proposed_mapping)
        except ValueError:  # pragma: no cover - malformed row written by an older build
            proposed = None
    return BankImportOut(
        id=row.id,
        project_id=row.project_id,
        document_id=row.document_id,
        document_title=document.title if document is not None else None,
        status=_status(row.status),
        mapping_id=row.mapping_id,
        mapping_bank_code=mapping.bank_code if mapping is not None else None,
        proposed_mapping=proposed,
        account_id=row.account_id,
        account_last4=account.account_last4 if account is not None else None,
        row_count=int(row.row_count),
        balance_breaks=int(row.balance_breaks),
        error=row.error,
        confirmed_at=row.confirmed_at,
        created_at=row.created_at,
    )


def _load_import(session: Any, project_id: uuid.UUID, org_id: uuid.UUID, import_id: uuid.UUID) -> BankImport:
    row = session.execute(
        select(BankImport).where(
            BankImport.id == import_id,
            BankImport.project_id == project_id,
            BankImport.org_id == org_id,
            BankImport.is_deleted == 0,
        )
    ).scalar_one_or_none()
    if row is None:
        raise NexusError("BANK_IMPORT_NOT_FOUND", "bank import not found")
    return row


def _txn_model(session: Any, row: BankTransaction) -> BankTransactionOut:
    account = session.get(BankAccount, row.account_id)
    counterparty: EntityRef | None = None
    if row.counterparty_entity_id is not None:
        from nexus_common.models import Entity

        entity = session.get(Entity, row.counterparty_entity_id)
        if entity is not None and entity.is_deleted == 0:
            counterparty = EntityRef(
                id=entity.id,
                kind=EntityKind(root=entity.kind),  # type: ignore[arg-type]
                name=entity.name,
                uscc=entity.uscc,
            )
    return BankTransactionOut(
        id=row.id,
        import_id=row.import_id,
        account_id=row.account_id,
        account_last4=account.account_last4 if account is not None else "",
        txn_at=row.txn_at,
        amount=str(row.amount),
        direction=row.direction,  # type: ignore[arg-type]
        balance=str(row.balance) if row.balance is not None else None,
        currency=row.currency.strip(),
        counterparty_name=row.counterparty_name,
        counterparty_last4=row.counterparty_last4,
        counterparty_entity=counterparty,
        summary=row.summary,
        source_row=int(row.source_row),
        balance_ok=bool(row.balance_ok),
        paired_txn_id=row.paired_txn_id,
    )


@router.get(
    "/projects/{project_id}/bank/imports",
    response_model=BankImportPage,
    response_class=RequestIdJSONResponse,
    operation_id="listBankImports",
)
def list_bank_imports(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> BankImportPage:
    project = load_project_checked(project_id, current, "read")
    require_project_member(project, current)
    with session_scope(current.org_id) as session:
        rows = list(
            session.execute(
                select(BankImport)
                .where(
                    BankImport.project_id == project.id,
                    BankImport.org_id == current.org_id,
                    BankImport.is_deleted == 0,
                )
                .order_by(BankImport.created_at.desc(), BankImport.id)
            )
            .scalars()
            .all()
        )
        items = [_import_model(session, row) for row in rows]
    return BankImportPage(items=items, page=1, size=len(items) or 20, total=len(items))


@router.get(
    "/projects/{project_id}/bank/imports/{import_id}",
    response_model=BankImportOut,
    response_class=RequestIdJSONResponse,
    operation_id="getBankImport",
)
def get_bank_import(
    project_id: uuid.UUID,
    import_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> BankImportOut:
    project = load_project_checked(project_id, current, "read")
    require_project_member(project, current)
    with session_scope(current.org_id) as session:
        row = _load_import(session, project.id, current.org_id, import_id)
        return _import_model(session, row)


@router.post(
    "/projects/{project_id}/bank/imports/{import_id}:confirm",
    response_model=BankImportOut,
    response_class=RequestIdJSONResponse,
    operation_id="confirmBankImport",
)
def confirm_bank_import(
    project_id: uuid.UUID,
    import_id: uuid.UUID,
    body: BankImportConfirm,
    current: Annotated[Principal, Depends(gateway_principal)],
) -> BankImportOut:
    project = load_project_checked(project_id, current, "run")
    require_project_member(project, current)
    if body.mapping_id is None and body.proposed_mapping is None:
        raise NexusError("INVALID_BANK_MAPPING", "mapping_id or proposed_mapping is required")

    with session_scope(current.org_id) as session:
        row = _load_import(session, project.id, current.org_id, import_id)
        if row.status in _FINAL_STATUSES:
            raise NexusError("INVALID_BANK_IMPORT_STATE", f"import is already {row.status}")
        if body.mapping_id is not None:
            mapping = session.execute(
                select(BankStatementMapping.id).where(
                    BankStatementMapping.id == body.mapping_id,
                    BankStatementMapping.is_deleted == 0,
                    (BankStatementMapping.org_id.is_(None)) | (BankStatementMapping.org_id == current.org_id),
                )
            ).scalar_one_or_none()
            if mapping is None:
                raise NexusError("BANK_MAPPING_NOT_FOUND", "bank mapping not found")

    account = body.account.model_dump(mode="json", exclude_none=False)
    payload: dict[str, Any] = {
        "mapping_id": str(body.mapping_id) if body.mapping_id else None,
        "proposed_mapping": (
            body.proposed_mapping.model_dump(mode="json", exclude_none=True)
            if body.proposed_mapping
            else None
        ),
        "account": account,
    }
    call_internal(
        current,
        "vault",
        "POST",
        f"/internal/vault/bank/imports/{import_id}/confirm",
        payload=payload,
    )
    write_audit(
        current,
        "bank.import.confirm",
        "bank_import",
        import_id,
        mapping_id=str(body.mapping_id) if body.mapping_id else None,
    )

    with session_scope(current.org_id) as session:
        row = _load_import(session, project.id, current.org_id, import_id)
        return _import_model(session, row)


@router.get(
    "/projects/{project_id}/bank/transactions",
    response_model=BankTransactionPage,
    response_class=RequestIdJSONResponse,
    operation_id="listBankTransactions",
)
def list_bank_transactions(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    import_id: Annotated[uuid.UUID | None, Query()] = None,
    account_id: Annotated[uuid.UUID | None, Query()] = None,
    from_date: Annotated[date | None, Query()] = None,
    to_date: Annotated[date | None, Query()] = None,
    balance_ok: Annotated[bool | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> BankTransactionPage:
    project = load_project_checked(project_id, current, "read")
    require_project_member(project, current)
    clauses: list[Any] = [
        BankTransaction.project_id == project.id,
        BankTransaction.org_id == current.org_id,
        BankTransaction.is_deleted == 0,
    ]
    if import_id is not None:
        clauses.append(BankTransaction.import_id == import_id)
    if account_id is not None:
        clauses.append(BankTransaction.account_id == account_id)
    if from_date is not None:
        clauses.append(BankTransaction.txn_at >= datetime.combine(from_date, time.min, tzinfo=UTC))
    if to_date is not None:
        clauses.append(BankTransaction.txn_at < datetime.combine(to_date, time.max, tzinfo=UTC))
    if balance_ok is not None:
        clauses.append(BankTransaction.balance_ok.is_(balance_ok))

    with session_scope(current.org_id) as session:
        total = int(
            session.execute(select(func.count()).select_from(BankTransaction).where(*clauses)).scalar_one()
        )
        rows = list(
            session.execute(
                select(BankTransaction)
                .where(*clauses)
                .order_by(BankTransaction.txn_at, BankTransaction.source_row, BankTransaction.id)
                .offset((page - 1) * size)
                .limit(size)
            )
            .scalars()
            .all()
        )
        items = [_txn_model(session, row) for row in rows]
    return BankTransactionPage(items=items, page=page, size=size, total=total)


__all__ = ["router"]
