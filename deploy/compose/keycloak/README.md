# Keycloak (auth profile)

Dev-only OIDC provider for the `auth` profile. It is **not** a dependency of any other service: gateway uses a
lazy JWKS cache, so Keycloak being slow or down only affects login.

## Start

```bash
make up PROFILES="core auth"
open http://127.0.0.1:8080/admin/       # admin console
```

- Admin username: `admin`
- Admin password: the value of `NEXUS_DEV_JWT_SECRET` in the repo-root `.env` (`grep ^NEXUS_DEV_JWT_SECRET .env`).
- Realm: `nexus` (imported from `nexus-realm.json` with `start-dev --import-realm`).
- Realm roles: `platform_admin`, `org_admin`, `analyst`, `reviewer`.
- Clients (exactly four):
  | client | type | purpose |
  |---|---|---|
  | `nexus-web` | public | authorization code + PKCE S256, redirect `http://127.0.0.1:5173/*` |
  | `nexus-gateway` | confidential | service account / client credentials for gateway calls |
  | `nexus-cli` | public | direct grant, used only by the manual check below |
  | `nexus-internal` | confidential | service account / client credentials for internal services |

## AC1 manual check (broker-a token claims)

Test users (password `nexus-dev`):

| user | org_code | groups | realm roles |
|---|---|---|---|
| `analyst-broker-a` | `broker-a` | `g1` | `analyst`, `reviewer` |
| `admin-bank-b` | `bank-b` | `g2` | `org_admin`, `reviewer` |
| `platform-admin` | `platform` | — | `platform_admin` |

With the stack up:

```bash
TOKEN=$(curl -s -X POST \
  http://127.0.0.1:8080/realms/nexus/protocol/openid-connect/token \
  -d grant_type=password -d client_id=nexus-cli \
  -d username=analyst-broker-a -d password=nexus-dev | jq -r .access_token)

jq -R 'split(".")[1] | @base64d | fromjson
       | {sub, org_code, groups, aud, roles: .realm_access.roles}' <<<"$TOKEN"
```

Expected output (claim order may vary):

```json
{
  "sub": "<user id>",
  "org_code": "broker-a",
  "groups": ["g1"],
  "aud": ["nexus", "nexus-cli", "account"],
  "roles": ["analyst", "reviewer", "offline_access", "uma_authorization"]
}
```

The `org_code` claim comes from the user attribute mapper, `groups` from the group-membership mapper (full path
off, so the project-group code is `g1`), and `aud=nexus` from the audience mapper attached to `nexus-web` and
`nexus-cli`. The gateway consumes the same claims as the M1 dev token (`sub`, `org_code`, `realm_access.roles`,
`groups`, `aud=nexus`).

## Notes

- `deploy/compose/env/auth.env` holds the non-secret issuer/JWKS/client/OPA defaults used by app containers.
- OPA (`auth` profile) is internal-only; `127.0.0.1:8181` is published purely for debugging.
- To reset the imported realm, remove the Keycloak container and start again; the realm JSON is read-only mounted.
