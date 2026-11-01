"""mineru.net precise-parse API (``NEXUS_MINERU_PROTOCOL=cloud``).

Flow (https://mineru.net/apiManage/docs): request upload URLs (POST /api/v4/file-urls/batch),
PUT each file, poll GET /api/v4/extract-results/batch/{batch_id} until every file is ``done``,
then read ``*_content_list.json`` from each result zip.

The API accepts at most 200 pages per file, so longer PDFs are split and the parts' ``page_idx``
are shifted back to document page numbers. Only public documents may be sent here; callers gate
private documents (parse_worker.tasks).
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from typing import Any

import httpx
import pymupdf

from nexus_common.config import get_settings

_MAX_FILES_PER_REQUEST = 50
_RUNNING_STATES = {"waiting-file", "pending", "running", "converting"}


class MinerUCloudError(RuntimeError):
    """The cloud API rejected the request or a part failed to parse."""


def split_pdf(data: bytes, max_pages: int) -> list[tuple[int, bytes]]:
    """Return ``(first_page_index, pdf_bytes)`` parts of at most ``max_pages`` pages each."""
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if doc.page_count <= max_pages:
            return [(0, data)]
        parts: list[tuple[int, bytes]] = []
        for start in range(0, doc.page_count, max_pages):
            end = min(start + max_pages, doc.page_count) - 1
            with pymupdf.open() as part:
                part.insert_pdf(doc, from_page=start, to_page=end)
                parts.append((start, part.tobytes()))
        return parts


def parse_content_list(data: bytes, *, ocr: bool = False) -> list[dict[str, Any]]:
    """Parse one PDF on mineru.net and return its content list with document-level ``page_idx``."""
    settings = get_settings()
    token = settings.mineru_api_key.get_secret_value()
    if not token:
        raise MinerUCloudError("NEXUS_MINERU_API_KEY is not set")
    base = settings.mineru_cloud_url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}"}
    parts = split_pdf(data, settings.mineru_cloud_max_pages)
    timeout = httpx.Timeout(settings.http_read_timeout_s, connect=settings.http_connect_timeout_s)

    items: list[dict[str, Any]] = []
    with httpx.Client(timeout=timeout) as client:
        for offset in range(0, len(parts), _MAX_FILES_PER_REQUEST):
            group = parts[offset : offset + _MAX_FILES_PER_REQUEST]
            names = [f"part-{offset + index:03d}.pdf" for index in range(len(group))]
            batch_id = _upload(client, base, headers, names, [body for _, body in group], ocr=ocr)
            zips = _wait(
                client,
                base,
                headers,
                batch_id,
                names,
                settings.mineru_cloud_timeout_s,
                settings.mineru_cloud_poll_s,
            )
            for name, (first_page, _) in zip(names, group, strict=True):
                for item in _content_list(client.get(zips[name]).raise_for_status().content):
                    if isinstance(item, dict):
                        item = dict(item)
                        item["page_idx"] = int(item.get("page_idx", 0) or 0) + first_page
                        items.append(item)
    return items


def _upload(
    client: httpx.Client,
    base: str,
    headers: dict[str, str],
    names: list[str],
    bodies: list[bytes],
    *,
    ocr: bool,
) -> str:
    settings = get_settings()
    request: dict[str, Any] = {
        "files": [{"name": name, "data_id": name.removesuffix(".pdf")} for name in names],
        "model_version": settings.mineru_cloud_model,
        "enable_table": True,
        "enable_formula": False,
        "language": "ch",
    }
    if ocr:
        request["files"] = [{**entry, "is_ocr": True} for entry in request["files"]]
    payload = _ok(client.post(f"{base}/api/v4/file-urls/batch", headers=headers, json=request))
    urls = list(payload.get("file_urls") or [])
    if len(urls) != len(bodies):
        raise MinerUCloudError(f"expected {len(bodies)} upload URLs, got {len(urls)}")
    for url, body in zip(urls, bodies, strict=True):
        # Signed OSS URL: no Authorization and no Content-Type header (the signature covers them).
        client.put(url, content=body).raise_for_status()
    return str(payload["batch_id"])


def _wait(
    client: httpx.Client,
    base: str,
    headers: dict[str, str],
    batch_id: str,
    names: list[str],
    timeout_s: float,
    poll_s: float,
) -> dict[str, str]:
    deadline = time.monotonic() + timeout_s
    while True:
        payload = _ok(client.get(f"{base}/api/v4/extract-results/batch/{batch_id}", headers=headers))
        results = {str(row.get("file_name")): row for row in payload.get("extract_result") or []}
        failed = [
            f"{name}: {row.get('err_msg')}" for name, row in results.items() if row.get("state") == "failed"
        ]
        if failed:
            raise MinerUCloudError("MinerU parse failed: " + "; ".join(failed))
        done = {
            name: str(results[name]["full_zip_url"])
            for name in names
            if name in results and results[name].get("state") == "done" and results[name].get("full_zip_url")
        }
        if len(done) == len(names):
            return done
        unknown = {str(row.get("state")) for row in results.values()} - _RUNNING_STATES - {"done"}
        if unknown:
            raise MinerUCloudError(f"unexpected MinerU states: {sorted(unknown)}")
        if time.monotonic() > deadline:
            raise TimeoutError(f"MinerU batch {batch_id} not done after {timeout_s:.0f}s")
        time.sleep(poll_s)


def _ok(response: httpx.Response) -> dict[str, Any]:
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or body.get("code") != 0:
        code = body.get("code") if isinstance(body, dict) else None
        message = body.get("msg") if isinstance(body, dict) else None
        raise MinerUCloudError(f"MinerU API error {code}: {message}")
    data = body.get("data")
    return data if isinstance(data, dict) else {}


def _content_list(zip_bytes: bytes) -> list[Any]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        names = [name for name in archive.namelist() if name.endswith("_content_list.json")]
        if not names:
            raise MinerUCloudError("result zip has no *_content_list.json")
        # vlm results may also ship a *_content_list_v2.json; the plain one keeps the classic shape.
        names.sort(key=len)
        loaded = json.loads(archive.read(names[0]).decode("utf-8"))
    return loaded if isinstance(loaded, list) else []
