"""Repositories for the vault service (thin wrappers over nexus_common.db.Repository)."""

from __future__ import annotations

from nexus_common.db import Repository
from nexus_common.models import (
    AuditLog,
    BankAccount,
    BankImport,
    BankStatementMapping,
    BankTransaction,
    Chunk,
    DocTable,
    Document,
    ExtractionRun,
    Fact,
    OcrRun,
    OrgSetting,
    Page,
    Project,
    ProjectDocument,
    Section,
    UploadBatch,
)


class DocumentRepo(Repository[Document]):
    model = Document


class UploadBatchRepo(Repository[UploadBatch]):
    model = UploadBatch


class ProjectRepo(Repository[Project]):
    model = Project


class ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument


class OrgSettingRepo(Repository[OrgSetting]):
    model = OrgSetting


class BankStatementMappingRepo(Repository[BankStatementMapping]):
    model = BankStatementMapping


class BankImportRepo(Repository[BankImport]):
    model = BankImport


class BankAccountRepo(Repository[BankAccount]):
    model = BankAccount


class BankTransactionRepo(Repository[BankTransaction]):
    model = BankTransaction


class AuditLogRepo(Repository[AuditLog]):
    model = AuditLog


class PageRepo(Repository[Page]):
    model = Page


class SectionRepo(Repository[Section]):
    model = Section


class DocTableRepo(Repository[DocTable]):
    model = DocTable


class ChunkRepo(Repository[Chunk]):
    model = Chunk


class FactRepo(Repository[Fact]):
    model = Fact


class ExtractionRunRepo(Repository[ExtractionRun]):
    model = ExtractionRun


class OcrRunRepo(Repository[OcrRun]):
    model = OcrRun


__all__ = [
    "AuditLogRepo",
    "BankAccountRepo",
    "BankImportRepo",
    "BankStatementMappingRepo",
    "BankTransactionRepo",
    "ChunkRepo",
    "DocTableRepo",
    "DocumentRepo",
    "ExtractionRunRepo",
    "FactRepo",
    "OcrRunRepo",
    "OrgSettingRepo",
    "PageRepo",
    "ProjectDocumentRepo",
    "ProjectRepo",
    "SectionRepo",
    "UploadBatchRepo",
]
