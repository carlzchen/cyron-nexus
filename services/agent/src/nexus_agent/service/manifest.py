"""Bottom-working-paper ``manifest.json`` construction and verification (US-10 AC3, SC-7).

The manifest is the only machine-readable index of an export package: ``files[]`` carries the
relative path, SHA-256 and byte length of every file in the zip, ``items[]`` mirrors the
``export_items`` rows of the catalogue.

``verify_manifest`` is the function behind the ``nexus verify-exports`` command: it re-hashes the
zip contents and returns the paths that do not match the manifest (``[]`` means intact).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from zipfile import BadZipFile, ZipFile

MANIFEST_NAME = "manifest.json"
"""Name of the manifest file inside the export zip."""

#: Keys of the manifest dict that are not part of the hashed payload (self-reference).
_UNHASHED_KEYS = frozenset({"manifest_sha256"})


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    """Deterministic bytes of the manifest, excluding the self-referencing ``manifest_sha256``.

    The same bytes are written to ``manifest.json`` inside the zip and hashed into
    ``exports.manifest_sha256``, so verification does not depend on JSON formatting.
    """
    payload = {key: value for key, value in manifest.items() if key not in _UNHASHED_KEYS}
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")


def hash_manifest(manifest: Mapping[str, Any]) -> str:
    """SHA-256 of the manifest payload (without ``manifest_sha256``)."""
    return sha256_bytes(canonical_manifest_bytes(manifest))


def build_manifest(
    *,
    files: Iterable[Mapping[str, Any]],
    items: Iterable[Mapping[str, Any]],
    template_code: str,
    template_version: int,
    rule_set_versions: Mapping[str, str],
    degraded_level: int,
    generated_at: datetime | None = None,
    dropped_sentences: int = 0,
) -> dict[str, Any]:
    """Build the manifest dict (without ``manifest_sha256``; add it after hashing)."""
    stamp = generated_at or datetime.now(UTC)
    return {
        "generated_at": stamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "template_code": template_code,
        "template_version": int(template_version),
        "rule_set_versions": {str(key): str(value) for key, value in sorted(rule_set_versions.items())},
        "degraded_level": int(degraded_level),
        "items": [dict(item) for item in items],
        "files": [
            {
                "path": str(entry["path"]),
                "sha256": str(entry["sha256"]),
                "bytes": int(entry["bytes"]),
            }
            for entry in files
        ],
        # Not part of the openapi ExportManifest schema (additionalProperties allowed) but useful in
        # the archive: US-10 AC2 requires the dropped-sentence count to be recorded.
        "dropped_sentences": int(dropped_sentences),
    }


def file_entry(path: str, data: bytes) -> dict[str, Any]:
    """Manifest ``files[]`` entry for one zip member."""
    return {"path": path, "sha256": sha256_bytes(data), "bytes": len(data)}


def verify_manifest(zip_bytes: bytes, manifest: Mapping[str, Any]) -> list[str]:
    """Return the paths whose content or presence does not match ``manifest``.

    An intact package yields ``[]``.  Missing files, byte/size mismatches, tampering with
    ``manifest.json`` itself and unlisted files are all reported by their package path.
    """
    try:
        archive = ZipFile(BytesIO(zip_bytes))
    except BadZipFile:
        return ["<zip>"]
    with archive:
        names = {name for name in archive.namelist() if not name.endswith("/")}
        problems: list[str] = []
        listed: set[str] = set()

        for entry in manifest.get("files") or []:
            path = str(entry.get("path", ""))
            listed.add(path)
            if path not in names:
                problems.append(path)
                continue
            try:
                data = archive.read(path)
            except (KeyError, OSError):
                problems.append(path)
                continue
            if sha256_bytes(data) != str(entry.get("sha256", "")) or len(data) != int(entry.get("bytes", -1)):
                problems.append(path)

        # manifest.json is not listed in files[] (it cannot contain its own hash), so verify it
        # against the canonical payload of the supplied manifest instead.
        if MANIFEST_NAME not in names:
            problems.append(MANIFEST_NAME)
        else:
            expected = canonical_manifest_bytes(manifest)
            if archive.read(MANIFEST_NAME) != expected:
                problems.append(MANIFEST_NAME)
            claimed = manifest.get("manifest_sha256")
            if claimed is not None and str(claimed) != sha256_bytes(expected):
                problems.append(MANIFEST_NAME)

        for name in sorted(names - listed - {MANIFEST_NAME}):
            problems.append(name)

    # Stable order, no duplicates, so the caller can print/diff the list.
    return list(dict.fromkeys(problems))


__all__ = [
    "MANIFEST_NAME",
    "build_manifest",
    "canonical_manifest_bytes",
    "file_entry",
    "hash_manifest",
    "sha256_bytes",
    "verify_manifest",
]
