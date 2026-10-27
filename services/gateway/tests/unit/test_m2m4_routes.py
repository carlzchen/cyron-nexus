"""Unit tests for the T59 M2–M4 gateway routes, limiter and edge cases (no containers)."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

import pytest
import yaml
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from nexus_common.auth import Principal
from nexus_common.errors import NexusError
from nexus_gateway import deps, middleware
from nexus_gateway.app import create_app
from nexus_gateway.authz import authorize
from nexus_gateway.deps import gateway_principal
from nexus_gateway.routers import exports, system, uploads

ROOT = Path(__file__).resolve().parents[4]
METHODS = {"get", "post", "put", "patch", "delete"}
ORG_A = uuid.uuid4()
ORG_B = uuid.uuid4()
USER_A = uuid.uuid4()
PROJECT_ID = uuid.uuid4()


def principal(
    *roles: str,
    org_id: uuid.UUID = ORG_A,
    user_id: uuid.UUID | None = USER_A,
    groups: tuple[str, ...] = ("g1",),
) -> Principal:
    return Principal(
        user_id=user_id,
        org_id=org_id,
        org_code="broker-a",
        roles=frozenset(roles),  # type: ignore[arg-type]
        group_codes=frozenset(groups),
        actor=f"user:{user_id}" if user_id else "svc:test",
    )


def project(
    *,
    org_id: uuid.UUID = ORG_A,
    created_by: str = "user:someone-else",
    reviewers: tuple[uuid.UUID, ...] = (USER_A,),
) -> SimpleNamespace:
    members = [
        SimpleNamespace(user_id=reviewer, member_role="reviewer", is_deleted=0) for reviewer in reviewers
    ]
    return SimpleNamespace(
        id=PROJECT_ID,
        org_id=org_id,
        group_id=uuid.uuid4(),
        group=SimpleNamespace(code="g1"),
        created_by=created_by,
        is_deleted=0,
        project_members=members,
    )


def _override(app: FastAPI, principals: dict[str, Principal]) -> None:
    def resolve(request: Request) -> Principal:
        return principals[request.headers.get("X-Test-Org", "a")]

    app.dependency_overrides[gateway_principal] = resolve


def multipart(
    fields: dict[str, str],
    files: list[tuple[str, str, bytes, str]] | None = None,
) -> tuple[bytes, str]:
    boundary = f"----nexus{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + value.encode()
            + b"\r\n"
        )
    for name, filename, content, content_type in files or []:
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
            ).encode()
            + content
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# --------------------------------------------------------------------------- AC1


def test_every_contract_operation_id_mounted() -> None:
    contract = yaml.safe_load((ROOT / "contracts/openapi.yaml").read_text(encoding="utf-8"))
    wanted = {
        (path, method): op["operationId"]
        for path, operations in contract["paths"].items()
        for method, op in operations.items()
        if method in METHODS and isinstance(op, dict)
    }
    # M2-M4 done: x-milestone tags were removed in the final review, so every contract operation must be mounted.
    assert len(wanted) >= 39

    served = {
        (path.removeprefix("/api/v1"), method): op.get("operationId")
        for path, operations in create_app().openapi()["paths"].items()
        for method, op in operations.items()
        if method in METHODS
    }
    missing = {key: value for key, value in wanted.items() if served.get(key) != value}
    assert missing == {}


# --------------------------------------------------------------------------- AC2


def test_cross_org_project_is_not_found_and_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    audited: list[tuple[Any, ...]] = []

    def deny(*args: Any, **kwargs: Any) -> Any:
        raise NexusError("PROJECT_NOT_FOUND", "project not found")

    monkeypatch.setattr(deps, "load_project", deny)
    monkeypatch.setattr(
        middleware,
        "write_audit",
        lambda *args, **kwargs: audited.append((args, kwargs)),
    )

    with pytest.raises(NexusError) as exc:
        middleware.load_project_checked(PROJECT_ID, principal("analyst"), "read")
    assert exc.value.code == "PROJECT_NOT_FOUND"
    assert audited, "a denied cross-org lookup must be written to audit_logs"
    assert audited[0][1]["result"] == "denied"


# --------------------------------------------------------------------------- AC3


def test_upload_too_large_413_leaves_no_object(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    _override(app, {"a": principal("analyst")})
    monkeypatch.setattr(
        uploads,
        "load_project_checked",
        lambda *args, **kwargs: SimpleNamespace(
            id=PROJECT_ID, org_id=ORG_A, project_members=[SimpleNamespace(user_id=USER_A, is_deleted=0)]
        ),
    )
    monkeypatch.setattr(
        uploads,
        "get_settings",
        lambda: SimpleNamespace(private_max_upload_bytes=100, upload_max_files=20),
    )
    written: list[tuple[Any, ...]] = []
    monkeypatch.setattr(uploads.storage, "put_object", lambda *args, **kwargs: written.append(args))

    body, content_type = multipart(
        {"doc_type": "bank_statement"},
        [("files", "statement.pdf", b"x" * 120, "application/pdf")],
    )
    response = TestClient(app).post(
        f"/api/v1/projects/{PROJECT_ID}/uploads",
        content=body,
        headers={"Content-Type": content_type},
    )

    assert response.status_code == 413
    assert response.json()["code"] == "FILE_TOO_LARGE"
    assert written == []


# --------------------------------------------------------------------------- AC4


def test_rate_limited_per_org_with_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    middleware.install_rate_limit_handler(app)
    _override(app, {"a": principal("analyst", org_id=ORG_A), "b": principal("analyst", org_id=ORG_B)})

    @app.get("/api/v1/ping")
    def ping(
        _: Annotated[middleware.LimitState, Depends(middleware.rate_limit("GET:/ping"))],
    ) -> dict[str, str]:
        return {"ok": "1"}

    seen: dict[str, int] = {}

    def take(key: str, rate: float, burst: int) -> int | None:
        if key == f"org:{ORG_A}":
            seen[key] = seen.get(key, 0) + 1
            return 2 if seen[key] > 1 else None
        return None

    monkeypatch.setattr(middleware, "_take", take)
    client = TestClient(app)

    first = client.get("/api/v1/ping", headers={"X-Test-Org": "a"})
    limited = client.get("/api/v1/ping", headers={"X-Test-Org": "a"})
    other_org = client.get("/api/v1/ping", headers={"X-Test-Org": "b"})

    assert first.status_code == 200
    assert limited.status_code == 429
    assert limited.json()["code"] == "RATE_LIMITED"
    assert int(limited.headers["Retry-After"]) >= 1
    assert other_org.status_code == 200


def test_rate_limit_middleware_blocks_only_the_exhausted_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nexus_common.auth as auth_module

    app = FastAPI()
    app.add_middleware(middleware.RateLimitMiddleware, enabled=True)

    @app.get("/api/v1/ping")
    def ping() -> dict[str, str]:
        return {"ok": "1"}

    monkeypatch.setattr(
        auth_module,
        "verify_token",
        lambda token: {"org_code": token, "sub": f"user-{token}"},
    )
    seen: dict[str, int] = {}

    def take(key: str, rate: float, burst: int) -> int | None:
        if key == "org:a":
            seen[key] = seen.get(key, 0) + 1
            return 2 if seen[key] > 1 else None
        return None

    monkeypatch.setattr(middleware, "_take", take)
    client = TestClient(app)
    headers_a = {"Authorization": "Bearer a"}
    headers_b = {"Authorization": "Bearer b"}

    assert client.get("/api/v1/ping", headers=headers_a).status_code == 200
    limited = client.get("/api/v1/ping", headers=headers_a)
    assert limited.status_code == 429
    assert limited.json()["code"] == "RATE_LIMITED"
    assert int(limited.headers["Retry-After"]) >= 1
    assert client.get("/api/v1/ping", headers=headers_b).status_code == 200


# --------------------------------------------------------------------------- AC5


def test_approve_requires_reviewer_and_blocks_self_review(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(middleware, "write_audit", lambda *args, **kwargs: None)

    with pytest.raises(NexusError) as analyst:
        exports._assert_export_approver(principal("analyst"), project(), is_analyst_member=False)
    assert analyst.value.code == "FORBIDDEN"

    exports._assert_export_approver(principal("reviewer"), project(), is_analyst_member=False)

    with pytest.raises(NexusError) as creator:
        exports._assert_export_approver(
            principal("reviewer"),
            project(created_by=f"user:{USER_A}"),
            is_analyst_member=False,
        )
    assert creator.value.code == "SELF_REVIEW_FORBIDDEN"

    with pytest.raises(NexusError) as double_role:
        exports._assert_export_approver(principal("reviewer"), project(), is_analyst_member=True)
    assert double_role.value.code == "SELF_REVIEW_FORBIDDEN"


# --------------------------------------------------------------------------- edge cases


def test_multipart_without_file_is_validation_error() -> None:
    app = create_app()
    _override(app, {"a": principal("analyst")})
    body, content_type = multipart({"doc_type": "bank_statement"})

    response = TestClient(app).post(
        f"/api/v1/projects/{PROJECT_ID}/uploads",
        content=body,
        headers={"Content-Type": content_type},
    )

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_upload_filename_keeps_basename_and_truncates() -> None:
    assert middleware.safe_filename("../../etc/passwd") == "passwd"
    assert middleware.safe_filename(r"C:\Users\alice\contract.pdf") == "contract.pdf"
    long_name = "a" * 400 + ".pdf"
    assert len(middleware.safe_filename(long_name)) == 200


def test_unsupported_upload_type_is_415() -> None:
    with pytest.raises(NexusError) as exc:
        uploads._mime("payload.exe", "application/octet-stream")
    assert exc.value.code == "UNSUPPORTED_FILE_TYPE"


def test_eval_routes_are_platform_admin_only() -> None:
    app = create_app()
    _override(app, {"a": principal("org_admin")})

    response = TestClient(app).get("/api/v1/eval/runs", headers={"X-Test-Org": "a"})

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


def test_fault_injection_is_platform_admin_only() -> None:
    app = create_app()
    _override(app, {"a": principal("org_admin")})
    body = {"component": "vllm", "mode": "timeout", "duration_s": 10}

    response = TestClient(app).post(
        "/api/v1/system/fault-injections",
        json=body,
        headers={"X-Test-Org": "a"},
    )

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


class _FakeSession:
    def __init__(self, row: Any = None) -> None:
        self.row = row

    def get(self, model: Any, key: Any) -> Any:
        return self.row


class _Scope:
    def __init__(self, session: Any) -> None:
        self.session = session

    def __enter__(self) -> Any:
        return self.session

    def __exit__(self, *exc_info: object) -> None:
        return None


def test_set_model_route_unknown_model_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    _override(app, {"a": principal("platform_admin")})
    monkeypatch.setattr(system, "session_scope", lambda org_id: _Scope(_FakeSession(None)))
    body = {
        "purpose": "extract",
        "data_class": "public",
        "primary_model_id": str(uuid.uuid4()),
    }

    response = TestClient(app).put(
        "/api/v1/system/model-routes",
        json=body,
        headers={"X-Test-Org": "a"},
    )

    assert response.status_code == 404
    assert response.json()["code"] == "MODEL_VERSION_NOT_FOUND"


def test_private_route_rejects_cloud_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    _override(app, {"a": principal("org_admin")})
    cloud = SimpleNamespace(is_deleted=0, provider="deepseek")
    monkeypatch.setattr(system, "session_scope", lambda org_id: _Scope(_FakeSession(cloud)))
    body = {
        "purpose": "qa",
        "data_class": "private",
        "primary_model_id": str(uuid.uuid4()),
    }

    response = TestClient(app).put(
        "/api/v1/system/model-routes",
        json=body,
        headers={"X-Test-Org": "a"},
    )

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_opa_failure_is_fail_closed() -> None:
    def unavailable() -> bool:
        raise TimeoutError("opa timed out")

    assert middleware.opa_allowed(unavailable) is False
    assert middleware.opa_allowed(lambda: True) is True


def test_authorize_still_available_for_local_off_mode() -> None:
    """The M1 local rules remain the off-mode decision point used by the new routes."""
    authorize(principal("reviewer"), "review", project())
