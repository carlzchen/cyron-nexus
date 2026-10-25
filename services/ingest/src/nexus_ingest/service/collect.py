"""`ingest.collect_project` use-case: list exchange files, download the new ones, persist them.

Behaviour is fixed by contracts/tasks.yaml#ingest.collect_project:
- every run re-lists the exchange, so a new inquiry round (or a file that failed last time)
  is picked up;
- a file already linked to this project (same source URL, or same file signature) is not
  downloaded again;
- public document rows are shared across organisations through their sha256;
- one failed download is reported in `missing`, only a run where every file failed raises
  `TransientError` (so Celery can retry it).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Literal, TypedDict

import httpx
import redis
from loguru import logger

from nexus_common.config import get_settings
from nexus_common.db import session_scope
from nexus_common.errors import NexusError, TransientError
from nexus_common.resilience import call_with_breaker
from nexus_ingest.adapters import Collector, RemoteFile, get_collector
from nexus_ingest.repo.documents import ensure_public_document
from nexus_ingest.repo.project_documents import existing_documents, link_documents
from nexus_ingest.repo.projects import ProjectRepo

MissingReason = Literal["http_error", "timeout", "circuit_open", "unsupported_type", "too_large"]


class MissingFile(TypedDict):
    title: str
    url: str | None
    reason: str


class CollectResult(TypedDict):
    document_ids: list[str]
    missing: list[MissingFile]


_Download = tuple[bytes | None, Exception | None]


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def missing_reason(exc: Exception) -> MissingReason:
    """Map an adapter/storage failure onto contracts/tasks.yaml's `missing[].reason` enum."""
    if any(isinstance(item, httpx.TimeoutException) for item in _causes(exc)):
        return "timeout"
    if isinstance(exc, NexusError):
        detail = exc.detail.lower()
        if exc.code == "NOT_IMPLEMENTED":
            return "unsupported_type"
        if exc.code == "UPSTREAM_UNAVAILABLE" and "circuit" in detail:
            return "circuit_open"
        return "http_error"
    if isinstance(exc, TransientError):
        return "http_error"
    return "unsupported_type"


def _call_with_breaker[T](name: str, fn: Callable[..., T], *args: object) -> T:
    """Run through the exchange breaker; if Redis is unavailable, run without it (never lose a file over it)."""
    try:
        return call_with_breaker(name, fn, *args)
    except redis.RedisError:
        logger.warning("ingest: redis unavailable, calling {} without a breaker", name)
        return fn(*args)


def _download(collector: Collector, exchange: str, remote: RemoteFile) -> bytes:
    return _call_with_breaker(exchange, collector.download, remote)


def _download_all(collector: Collector, exchange: str, files: Sequence[RemoteFile]) -> dict[str, _Download]:
    """Download distinct URLs with at most `settings.exchange_concurrency` workers."""
    unique: dict[str, RemoteFile] = {}
    for remote in files:
        unique.setdefault(remote.url, remote)
    if not unique:
        return {}

    workers = min(get_settings().exchange_concurrency, len(unique))
    results: dict[str, _Download] = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ingest") as pool:
        futures = {pool.submit(_download, collector, exchange, remote): url for url, remote in unique.items()}
        for future, url in futures.items():
            try:
                results[url] = (future.result(), None)
            except Exception as exc:  # one bad file must not abort the others
                results[url] = (None, exc)
    return results


def _project_source(org_id: uuid.UUID, project_id: uuid.UUID) -> tuple[str, str]:
    with session_scope(org_id) as session:
        project = ProjectRepo(session).get_or_404(project_id)
        if project.exchange is None or project.external_ref is None:
            raise NexusError(
                "VALIDATION_ERROR",
                f"project {project_id} is not an exchange project (exchange/external_ref missing)",
            )
        return project.exchange, project.external_ref


def collect_project_files(
    *, org_id: uuid.UUID, project_id: uuid.UUID, run_no: int, trace_id: str
) -> CollectResult:
    """Collect every exchange file for one project run. `run_no`/`trace_id` belong to the task context."""
    exchange, external_ref = _project_source(org_id, project_id)
    collector = get_collector(exchange)

    existing = existing_documents(org_id, project_id)
    existing_by_url = {
        document.source_url: document.id for document in existing if document.source_url is not None
    }
    # A public document reused from another organisation keeps that organisation's source URL,
    # so this project's own URL is not always present. Fall back to the stable file signature
    # (doc_type, title, published_at) so a rerun still only downloads genuinely new files.
    existing_by_signature = {
        (document.doc_type, document.title, document.published_at): document.id for document in existing
    }
    remote_files = _call_with_breaker(exchange, collector.list_files, external_ref)

    def linked_document(remote: RemoteFile) -> uuid.UUID | None:
        direct = existing_by_url.get(remote.url)
        if direct is not None:
            return direct
        return existing_by_signature.get((remote.doc_type, remote.title[:500], remote.published_at))

    pending = [remote for remote in remote_files if linked_document(remote) is None]
    downloads = _download_all(collector, exchange, pending)

    document_ids: list[uuid.UUID] = []
    links: list[tuple[uuid.UUID, int | None]] = []
    missing: list[MissingFile] = []
    by_sha: dict[str, uuid.UUID] = {}

    for remote in remote_files:
        linked = linked_document(remote)
        if linked is not None:
            document_ids.append(linked)
            continue

        data, error = downloads.get(remote.url, (None, RuntimeError("download result missing")))
        if data is None:
            failure = error or RuntimeError("download failed without an exception")
            logger.warning(
                "ingest: file failed title={!r} url={} reason={}",
                remote.title,
                remote.url,
                missing_reason(failure),
            )
            missing.append(
                {
                    "title": remote.title,
                    "url": remote.url,
                    "reason": missing_reason(failure),
                }
            )
            continue

        sha256 = hashlib.sha256(data).hexdigest()
        document_id = by_sha.get(sha256)
        if document_id is None:
            document_id = ensure_public_document(source=exchange, remote=remote, data=data, sha256=sha256)
            by_sha[sha256] = document_id
        document_ids.append(document_id)
        links.append((document_id, remote.inquiry_round))

    link_documents(org_id, project_id, links)

    if missing:
        with session_scope(org_id) as session:
            ProjectRepo(session).mark_incomplete(project_id)

    if remote_files and len(missing) == len(remote_files):
        raise TransientError(
            f"ingest: all {len(remote_files)} files failed for project {project_id} (run {run_no})"
        )

    unique_ids = list(dict.fromkeys(document_ids))
    return {"document_ids": [str(document_id) for document_id in unique_ids], "missing": missing}


__all__ = ["CollectResult", "MissingFile", "collect_project_files", "missing_reason"]
