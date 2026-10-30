#!/usr/bin/env python
"""Run the review → working-paper flow for one project and verify the package.

This is the operator path behind the UI buttons, made repeatable for demos and UAT:

1. sign in as an analyst and a reviewer (Keycloak password grant, dev realm);
2. confirm every open ``hit`` flag and acknowledge every ``data_insufficient`` one;
3. confirm pending duplicate-entity candidates;
4. complete the review;
5. create the export from a template and wait for ``awaiting_approval``;
6. approve it as the reviewer (four-eyes: a different user from the creator/analyst);
7. fetch the manifest, download the ZIP and re-verify every SHA-256.

The reviewer must already exist and be on the project's reviewer list; the UI can add an existing
user, and ``scripts/demo/seed.py``/Keycloak provisioning creates the dev users. Example:

    uv run python scripts/demo/report_flow.py --project-id <uuid> --template sac_ipo

Use ``--export-id`` to only verify an already approved package.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import sys
import time
import zipfile

import httpx

DEFAULT_KEYCLOAK = "http://127.0.0.1:8080"
DEFAULT_GATEWAY = "http://127.0.0.1:8000"
CLIENT_ID = "nexus-cli"


def token(keycloak: str, username: str, password: str) -> str:
    response = httpx.post(
        f"{keycloak}/realms/nexus/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": CLIENT_ID,
            "username": username,
            "password": password,
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["access_token"]


class Api:
    def __init__(self, base: str, access_token: str) -> None:
        self._client = httpx.Client(
            base_url=f"{base}/api/v1",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=httpx.Timeout(3600, connect=10),
        )

    def close(self) -> None:
        self._client.close()

    def get(self, path: str, **kwargs):  # type: ignore[no-untyped-def]
        response = self._client.get(path, **kwargs)
        if response.status_code >= 400:
            raise SystemExit(f"GET {path} failed: {response.status_code} {response.text[:300]}")
        return response.json()

    def post(self, path: str, **kwargs):  # type: ignore[no-untyped-def]
        response = self._client.post(path, **kwargs)
        if response.status_code >= 400:
            raise SystemExit(f"POST {path} failed: {response.status_code} {response.text[:300]}")
        return response.json()


def review_flags(api: Api, project_id: str) -> None:
    page = api.get(f"/projects/{project_id}/flags", params={"page": 1, "size": 100})
    open_flags = [flag for flag in page["items"] if flag["review_status"] == "open"]
    print(f"flags: {len(page['items'])} total, {len(open_flags)} open")
    for flag in open_flags:
        decision = "confirm" if flag["outcome"] == "hit" else "acknowledge"
        reason = "端到端流程：确认保留" if decision == "confirm" else "端到端流程：确认数据不足"
        for attempt in range(5):
            try:
                api.post(
                    f"/projects/{project_id}/flags/{flag['id']}/reviews",
                    json={"decision": decision, "reason": reason},
                )
                break
            except SystemExit as exc:  # gateway rate limit
                if "429" not in str(exc) or attempt == 4:
                    raise
                time.sleep(2 * (attempt + 1))


def confirm_candidates(api: Api, project_id: str) -> None:
    page = api.get(f"/projects/{project_id}/candidates", params={"page": 1, "size": 100})
    pending = [item for item in page["items"] if item.get("status") == "pending"]
    print(f"candidates: {len(page['items'])} total, {len(pending)} pending")
    for candidate in pending:
        api.post(
            f"/projects/{project_id}/candidates/{candidate['id']}/reviews",
            json={"decision": "confirm", "reason": "端到端流程：同一主体"},
        )


def complete_review(api: Api, project_id: str) -> None:
    project = api.get(f"/projects/{project_id}")
    if project["status"] == "done":
        print("review: already complete")
        return
    api.post(f"/projects/{project_id}/review:complete")
    for _ in range(60):
        project = api.get(f"/projects/{project_id}")
        print(f"review: status={project['status']}")
        if project["status"] in {"done", "partial", "failed"}:
            break
        time.sleep(2)


def template_id(api: Api, code: str) -> str:
    page = api.get("/templates", params={"page": 1, "size": 100})
    for item in page["items"]:
        if item["code"] == code:
            return str(item["id"])
    raise SystemExit(f"template {code!r} not found")


def create_export(api: Api, project_id: str, template_code: str) -> str:
    created = api.post(
        f"/projects/{project_id}/exports",
        json={"template_id": template_id(api, template_code), "note": "end-to-end report flow"},
    )
    export_id = str(created["id"])
    print(f"export: {created['status']} (building in the background)")
    # The build runs as a Celery task; poll until it is ready for approval (or failed).
    for _ in range(360):
        current = api.get(f"/projects/{project_id}/exports/{export_id}")
        if current["status"] == "awaiting_approval":
            print(f"export: awaiting approval ({current.get('item_counts')})")
            return export_id
        if current["status"] == "failed":
            raise SystemExit(f"export failed: {current.get('error')}")
        time.sleep(5)
    raise SystemExit("export did not finish within 30 minutes")


def approve(api: Api, project_id: str, export_id: str) -> None:
    export = api.post(
        f"/projects/{project_id}/exports/{export_id}:approve",
        json={"reason": "端到端流程：复核通过"},
    )
    print(f"approve: {export['status']}")


def verify(api: Api, project_id: str, export_id: str, out: str) -> None:
    manifest = api.get(f"/projects/{project_id}/exports/{export_id}/manifest")
    url = manifest.get("download_url")
    if not url:
        raise SystemExit("no download_url (approved export + project reviewer required)")
    package = httpx.get(url, timeout=60)
    package.raise_for_status()
    archive = zipfile.ZipFile(io.BytesIO(package.content))
    bad = [
        entry["path"]
        for entry in manifest["files"]
        if hashlib.sha256(archive.read(entry["path"])).hexdigest() != entry["sha256"]
    ]
    if bad:
        raise SystemExit(f"sha256 mismatch: {bad}")
    with open(out, "wb") as handle:
        handle.write(package.content)
    print(f"verified: {len(manifest['files'])} files, manifest {manifest['manifest_sha256'][:12]}… → {out}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--template", default="sac_ipo")
    parser.add_argument("--keycloak", default=DEFAULT_KEYCLOAK)
    parser.add_argument("--gateway", default=DEFAULT_GATEWAY)
    parser.add_argument("--analyst", default="analyst-broker-a")
    parser.add_argument("--reviewer", default="reviewer-broker-a")
    parser.add_argument("--password", default="nexus-dev")
    parser.add_argument("--export-id", help="verify this export instead of creating one")
    parser.add_argument("--out", default="export-package.zip")
    args = parser.parse_args()

    analyst = Api(args.gateway, token(args.keycloak, args.analyst, args.password))
    reviewer = Api(args.gateway, token(args.keycloak, args.reviewer, args.password))
    try:
        if args.export_id:
            verify(reviewer, args.project_id, args.export_id, args.out)
            return 0
        review_flags(reviewer, args.project_id)
        confirm_candidates(reviewer, args.project_id)
        complete_review(reviewer, args.project_id)
        export_id = create_export(analyst, args.project_id, args.template)
        approve(reviewer, args.project_id, export_id)
        verify(reviewer, args.project_id, export_id, args.out)
    finally:
        analyst.close()
        reviewer.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
