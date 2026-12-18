---
title: OpenID Connect (OIDC) Authentication Guide
---

This guide walks you through configuring and using OpenRag's OIDC authentication mode.

## Table of Contents

1. [Overview](#overview)
2. [Architecture](#architecture)
3. [Configuration](#configuration)
4. [User Pre-provisioning](#user-pre-provisioning)
5. [Claim Mapping (optional)](#claim-mapping-optional)
6. [Auto-provisioning (optional)](#auto-provisioning-optional)
7. [Group → Partition Mapping (optional)](#group--partition-mapping-optional)
8. [Keycloak Setup](#keycloak-setup)
9. [LemonLDAP::NG Setup](#lemonldapng-setup)
10. [Programmatic Access](#programmatic-access)
11. [Back-Channel Logout](#back-channel-logout)
12. [Troubleshooting](#troubleshooting)
13. [Security Considerations](#security-considerations)

---

## Overview

OpenRag supports two authentication modes:

- **Token Mode** (`AUTH_MODE=token`, default): Traditional Bearer token authentication. Suitable for development and programmatic access.
- **OIDC Mode** (`AUTH_MODE=oidc`): OpenID Connect Authorization Code + PKCE flow. Users authenticate via an external identity provider (IdP), and the UI receives a browser-managed session cookie.

### When to Use OIDC

Use OIDC when:
- Your organization uses a centralized identity provider (Keycloak, Azure AD, Okta, LemonLDAP::NG, etc.)
- You want users to authenticate through a familiar corporate login
- You need federated identity and single sign-on (SSO) across multiple systems
- You want to leverage existing user directories (LDAP, Active Directory, SAML)

Use Token Mode when:
- Running in development or testing
- Your application is purely backend/programmatic
- You prefer simplicity without external dependencies
- You're integrating with headless tools (CI/CD, SDKs, etc.)

---

## Architecture

### Authentication Flow Diagram

```
Browser              OpenRag           IdP (Keycloak)
   |                   |                    |
   |-- GET /chainlit -->|                   |
   |<- 302 /auth/login  |                   |
   |-- GET /auth/login->|                   |
   |                    | [gen state/nonce/PKCE,
   |                    |  pose cookie (5 min)]
   |<-302 authorize-----|                   |
   |----------- authorize?client_id=&state=&code_challenge=-------->|
   |<------ login form --------------------------------|
   |------- username/password ----------------------->|
   |<------ 302 /auth/callback?code=&state=----------|
   |-- GET /auth/callback->|                   |
   |                    |---token exchange --->|
   |                    |<-- id_token, access_token, refresh_token --|
   |                    | [verify signature, nonce, iss, aud;
   |                    |  match user by external_user_id=sub;
   |                    |  (optional) apply OIDC_CLAIM_MAPPING;
   |                    |  create oidc_sessions row;
   |                    |  set openrag_session cookie]
   |<--302 next_url-----|                   |
   |-- GET /chainlit --->|                   |
   |                    | [session OK]
   |<-- 200 Chainlit UI--|                   |
```

### Key Components

**`openrag/components/auth/` package:**
- `oidc_client.py` — Authlib-based OIDC client (discovery, JWKS, token exchange, verification)
- `session_tokens.py` — Session token generation and Fernet encryption/decryption
- `state_cookie.py` — Temporary cookie (5 min TTL) for transporting `state`, `nonce`, `code_verifier`
- `middleware.py` — Modified `AuthMiddleware` supporting cookie + bearer + lazy refresh
- `refresh.py` — Lazy access token refresh logic

**`openrag/routers/auth.py`:**
- `/auth/login` — Start Authorization Code + PKCE flow
- `/auth/callback` — Handle IdP redirect, create session
- `/auth/backchannel-logout` — IdP-driven revocation (OIDC spec)
- `/auth/logout` — RP-initiated logout (local + IdP). The admin UI's logout goes here, and so does
  Chat's: logging out of Chat clears the session cookie and tries to revoke the session at once,
  then the page reload that follows is sent to `/auth/logout`, which tries again if that failed and
  ends the IdP session. A revocation that fails both times is logged, and the session stays valid
  until it expires, though the browser no longer holds its cookie. Chat logout does this only for a
  request from Chat's own page (`Sec-Fetch-Site: same-origin`, or no Fetch Metadata); from any other
  origin it clears the browser's cookies and nothing else.
- `/auth/me` — Debug endpoint (returns current user + session expiry)

**Database:**
- New `oidc_sessions` table: stores encrypted IdP tokens, session metadata, revocation status
- `email` column on `users` table: optional metadata, NOT used for matching (matching is exclusively by `external_user_id == sub`)

---

## Configuration

### Environment Variables

All variables must be set when `AUTH_MODE=oidc`. If any required variable is missing, the application refuses to start.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `AUTH_MODE` | No | `token` | Set to `oidc` to enable OIDC authentication |
| `OIDC_ENDPOINT` | Yes* | — | Issuer URL (auto-discovery via `/.well-known/openid-configuration`) |
| `OIDC_CLIENT_ID` | Yes* | — | Client ID registered at the IdP |
| `OIDC_CLIENT_SECRET` | Yes* | — | Client secret (confidential clients only) |
| `OIDC_REDIRECT_URI` | Yes* | — | Public URL of the **front door** that serves your UI *and* reaches the backend's `/auth/callback` — the reverse-proxy / admin-ui port, **not necessarily** the bare `APP_PORT`. Must match the IdP config byte-for-byte. See [Choosing `OIDC_REDIRECT_URI`](#choosing-oidc_redirect_uri). |
| `OIDC_TOKEN_ENCRYPTION_KEY` | Yes* | — | Fernet key for encrypting tokens at rest (see [Generating the Fernet Key](#generating-the-fernet-key)) |
| `OIDC_CLAIM_SOURCE` | No | `id_token` | Where to read claims for [Claim Mapping](#claim-mapping-optional): `id_token` (verified JWT) or `userinfo` (`/userinfo` endpoint) |
| `OIDC_CLAIM_MAPPING` | No | — | Optional CSV of `db_field:claim` pairs to copy claims into user fields on every login (e.g., `display_name:name,email:email`). See [Claim Mapping](#claim-mapping-optional). |
| `OIDC_AUTO_PROVISION_LOGIN` | No | `false` | When `true`, an unknown `sub` triggers creation of a non-admin user from the ID-token claims instead of returning `403 User not registered`. Also keeps the user's `display_name` and `email` in sync with the claims on every subsequent login. See [Auto-provisioning](#auto-provisioning-optional). |
| `OIDC_SCOPES` | No | `openid email profile offline_access` | Space-separated OIDC scopes; include `offline_access` for refresh tokens |
| `OIDC_POST_LOGOUT_REDIRECT_URI` | No | — | URL the IdP sends the user to after RP-initiated logout. **No default**: if unset AND the IdP doesn't have an `end_session_endpoint`, `/auth/logout` returns a plain 200 confirming the logout. Avoid pointing this to an OpenRag URL (triggers re-auth — silent SSO loop). |
| `SSL_NO_VERIFY` | No | `false` | **Development only — never enable in production.** Skips TLS certificate verification on requests to the IdP. Disabling it allows man-in-the-middle attacks and forged IdP responses/tokens. For a self-signed IdP (e.g. dev Keycloak), install/trust its CA instead of disabling verification. |


\* Required when `AUTH_MODE=oidc`

### Choosing `OIDC_REDIRECT_URI`

`OIDC_REDIRECT_URI` is the URL the IdP sends the browser back to after login. It must point at the **origin that serves your UI _and_ can reach the backend's `/auth/callback` route**, registered verbatim in the IdP client configuration. Two things must be true of that origin, and both are easy to get subtly wrong:

1. **It must host a working `/auth/callback`.** That route exists **only** on the backend (`openrag/api`). An origin satisfies this either by *being* the backend, or by *reverse-proxying* `/auth/*` to it.
2. **It must also serve the UI you land on after login.** After the callback, the backend issues a **relative** redirect (e.g. `/app/` or `/chainlit/`). The browser resolves it against whichever origin handled the callback — so if that origin doesn't serve the UI path, login *succeeds* but you land on a blank/404/JSON page. **No error is shown — this is the silent failure.**

Pick the value by deployment shape:

- **Bundled admin-ui (nginx) is the front door** — it serves the React SPA at `/app/` and proxies `/auth`, `/v1`, … to the backend. Use the **admin-ui port** (`ADMIN_UI_PORT`), **not** `APP_PORT`. Both ports host a working `/auth/callback`, but only the admin-ui port *also* serves `/app/`, so only it lands you back on the UI:

  ```bash
  OIDC_REDIRECT_URI=http://<ip_addr>:<ADMIN_UI_PORT>/auth/callback
  ```

- **Backend is the front door** — it serves the Chainlit UI itself on `APP_PORT`. Address the backend directly:

  ```bash
  OIDC_REDIRECT_URI=http://<ip_addr>:<APP_PORT>/auth/callback
  ```

- **Reverse proxy / single public hostname** (production, TLS terminated): the proxy serves the UI and forwards `/auth/*` to the backend, so use the public hostname. This includes the opt-in Compose proxy overlay ([Reverse proxy (TLS)](/openrag/installation/docker/#reverse-proxy-tls)), which binds `ADMIN_UI_PORT` and `APP_PORT` to loopback, so the two URLs above stop working from outside the host:

  ```bash
  OIDC_REDIRECT_URI=https://openrag.example.com/auth/callback
  ```

> ⚠ **Never point this at a _static_ UI front that has no `/auth/callback`** (a bare SPA with no reverse proxy). The callback 404s, the browser reads that as "not authenticated", and you get an **infinite login loop**. The bundled admin-ui does **not** have this problem — its nginx proxies `/auth/callback` to the backend, which is exactly why it is a valid (and recommended) redirect target.

For direct (no-proxy) values, `<ip_addr>` must be reachable from the **end user's** browser — not `localhost` / `127.0.0.1` unless the browser runs on the OpenRag host.

Whichever form you use, the string must match the IdP's **Valid redirect URIs** list byte-for-byte (scheme, host, port, path, trailing slash).

### Generating the Fernet Key

Generate a cryptographically secure key for token encryption:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Output example:
```
XFlT-ZfXkdqf0v-5Z8kVt9xhU6c7Z4z0ZY8Z4Z4Z4=
```

Store this key securely (e.g., in a secrets manager). Never commit it to version control.

### Example Configuration

Create a `.env` file (or set these environment variables):

```bash
# Token mode (default)
AUTH_MODE=token
AUTH_TOKEN=sk-or-change-me

# OR, OIDC mode
AUTH_MODE=oidc

# OIDC configuration (Keycloak example)
OIDC_ENDPOINT=https://idp.example.com/realms/openrag
OIDC_CLIENT_ID=openrag
OIDC_CLIENT_SECRET=xxxxxxxxxxxxxxxxxxxxxxxx
OIDC_REDIRECT_URI=https://openrag.example.com/auth/callback
OIDC_TOKEN_ENCRYPTION_KEY=XFlT-ZfXkdqf0v-5Z8kVt9xhU6c7Z4z0ZY8Z4Z4Z4=
OIDC_SCOPES=openid email profile offline_access
OIDC_POST_LOGOUT_REDIRECT_URI=/
# Optional — sync display name and email from IdP on every login:
# OIDC_CLAIM_SOURCE=id_token      # or 'userinfo'
# OIDC_CLAIM_MAPPING=display_name:name,email:email
# SSL_NO_VERIFY=false  # dev only — never true in production, skips IdP TLS cert verification
```

---

## User Pre-provisioning

By default, OIDC requires users to be pre-provisioned in OpenRag's database — there is **no automatic user creation** on login. User matching is performed **exclusively** by `external_user_id == sub`: the admin MUST set each user's `external_user_id` to the exact OIDC `sub` claim the IdP will emit for that user.

If pre-provisioning every user is impractical at your scale, see [Auto-provisioning](#auto-provisioning-optional) for an opt-in flag that lets the callback create users on the fly from ID-token claims.

### Admin Pre-provisioning

**Create a user with `external_user_id`:**

```bash
curl -X POST http://localhost:8080/users/ \
  -H "Authorization: Bearer ${AUTH_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "display_name": "Alice Cooper",
    "external_user_id": "550e8400-e29b-41d4-a716-446655440000",
    "is_admin": false
  }'
```

**Response** (returns the API token once):
```json
{
  "id": 42,
  "display_name": "Alice Cooper",
  "external_user_id": "550e8400-e29b-41d4-a716-446655440000",
  "email": null,
  "is_admin": false,
  "token": "or-xxxxxxxxxxxxxxxxxxxxxxxx"
}
```

**Where does `external_user_id` come from?** It is whatever string the IdP puts in the `sub` claim for that user — an opaque stable identifier. Look it up in the IdP admin console (Keycloak: **Users** → open a user → copy the `ID` field) or via the IdP's own API.

**`email` is OPTIONAL metadata.** It is not used for matching. You may set it at creation time for human-readable admin listings, or let it be populated automatically via [Claim Mapping](#claim-mapping-optional).

### Bulk User Provisioning

For bulk imports, write a script that calls `/users/` with the users' `external_user_id` values from your IdP export:

```python
import requests

auth_token = "sk-your-token"
headers = {
    "Authorization": f"Bearer {auth_token}",
    "Content-Type": "application/json",
}

users = [
    {"display_name": "Alice", "external_user_id": "kc-uuid-alice"},
    {"display_name": "Bob", "external_user_id": "kc-uuid-bob"},
    {"display_name": "Charlie", "external_user_id": "kc-uuid-charlie"},
]

base_url = "http://localhost:8080"

for user in users:
    response = requests.post(f"{base_url}/users/", headers=headers, json=user)
    print(f"Created {user['display_name']}: {response.json()}")
```

---

## Claim Mapping (optional)

By default, the callback only verifies the user's `sub` claim and issues a session — nothing else is read from the IdP. If you want OpenRag to keep selected columns on the `users` table in sync with IdP claims (display name, email, …) **on every login**, set `OIDC_CLAIM_MAPPING`.

### When to Use It

- You want `users.display_name` to reflect the IdP's current value (e.g., user renamed themselves).
- You're migrating from an email-based matching scheme and want to populate `users.email` automatically without a manual script.
- Your LDAP directory is the source of truth for user attributes.

### Configuration

Format: comma-separated pairs `db_field:claim`.

```bash
OIDC_CLAIM_MAPPING=display_name:name,email:email
```

Each pair means *"copy the value of the OIDC claim `claim` into `users.db_field`".* Spaces around the separator are tolerated.

**Where the claim is read from** is controlled by `OIDC_CLAIM_SOURCE`:

| Value | Source |
|-------|--------|
| `id_token` (default) | Verified ID-token claims |
| `userinfo` | `/userinfo` endpoint fetched with the user's access token |

### Writable Fields Whitelist

Only these columns may appear on the left-hand side of a mapping:

| DB field | Purpose |
|----------|---------|
| `display_name` | Human-readable name |
| `email` | Email metadata (NOT used for matching) |

Any other field (`is_admin`, `external_user_id`, `file_quota`, `token`, …) is rejected at startup — this is a hard security boundary, preventing an IdP that returns an `is_admin: true` claim from privilege-escalating existing users.

### Behavior

- If `OIDC_CLAIM_MAPPING` is empty or unset: no user field is updated on login.
- If a mapped claim is missing from the source, that field is skipped (but the login still succeeds).
- If the claim value matches what's already stored, no DB write happens (no-op).
- If `OIDC_CLAIM_SOURCE=userinfo` and the `/userinfo` fetch fails, the login fails with `400 "Failed to fetch userinfo from IdP"`.
- Email values are normalized (trimmed + lowercased) before being written.

### Example

With `OIDC_CLAIM_MAPPING=display_name:name,email:email` and `OIDC_CLAIM_SOURCE=id_token`:

| ID token claim | `users` column updated to |
|----------------|---------------------------|
| `name: "Alice Cooper"` | `display_name = "Alice Cooper"` |
| `email: "alice@example.com"` | `email = "alice@example.com"` |
| `sub: "kc-alice-uuid"` | (used for matching only, never written) |
| `is_admin: true` | ignored (not in whitelist) |

---

## Auto-provisioning (optional)

By default, an unknown `sub` is rejected with `403 User not registered` and the admin must pre-create the user via `POST /users/`. For deployments where every IdP user should be allowed in without manual provisioning, set `OIDC_AUTO_PROVISION_LOGIN=true`.

### When to Use It

- Your IdP already gates who can issue valid tokens, so its user list is the source of truth.
- Manual pre-provisioning at corporate scale is impractical.
- You want a user renamed in the IdP to be reflected in OpenRag automatically.

### Behavior

When `OIDC_AUTO_PROVISION_LOGIN=true`:

- **Unknown `sub`**: a non-admin user is created from the ID-token claims.

  | User column | Source |
  |-------------|--------|
  | `external_user_id` | `sub` (always) |
  | `display_name` | `name` then `preferred_username` then `<given_name> <family_name>` then `oidc-<8-char-sub-prefix>` |
  | `email` | `email` claim if present, else `null` |
  | `is_admin` | always `false` (operators promote afterwards via `/users/`) |
  | `file_quota` | server default (`DEFAULT_FILE_QUOTA`) |

- **Known `sub`**: `display_name` and `email` are kept in sync with the ID-token claims on every login. A field is only written when the IdP value differs from the stored one (no DB churn on identical values).

`is_admin`, `external_user_id`, `file_quota`, and `token` are never written via this path — same security boundary as [Claim Mapping](#claim-mapping-optional).

### Interaction with Claim Mapping

The two flags are independent and compose cleanly:

- `OIDC_AUTO_PROVISION_LOGIN=true` alone is enough to keep `display_name` + `email` synced. No `OIDC_CLAIM_MAPPING` needed.
- If both are set, `OIDC_CLAIM_MAPPING` runs after the auto-provision sync and can override it (useful when the operator wants `display_name` to come from a non-default claim).

### Threat Model

Enabling auto-provisioning shifts the trust boundary: the IdP's user list becomes the source of truth for OpenRag accounts. Strict-whitelist deployments leave the flag unset and keep the historical `403`. There is no path to grant `is_admin=true` via OIDC claims; promotion remains an explicit admin action.

---

## Group → Partition Mapping (optional)

By default, OIDC manages only *who* a user is; their **partition access** is still granted
manually through the `/partition/{partition}/users` admin API. If your IdP already models access as
**groups** (Keycloak groups, LLNG/Azure roles, …), OpenRag can read those groups from the login
token and reconcile the user's partition memberships automatically on every login.

This feature is **off** unless `OIDC_CLAIM_GROUPS` is set — existing deployments are unaffected.

### How It Works

Each group in the configured claim is matched as:

```
<OIDC_GROUP_PREFIX><partition>/<role>
        e.g.  /openrag/project-alpha/editor   ->   partition "project-alpha", role "editor"
```

1. The claim named by `OIDC_CLAIM_GROUPS` is read from the **verified ID token** (no extra HTTP call).
2. `OIDC_GROUP_PREFIX` is stripped from each group; groups without the prefix are ignored (they
   belong to other apps).
3. The remainder is matched against `OIDC_GROUP_PATTERN`, whose two capture groups are
   `(partition, role)`. Roles are the usual `viewer` / `editor` / `owner`.
4. When several groups grant the same partition, the **highest** role wins.
5. The user's memberships are reconciled: missing ones are **added**, changed roles **updated**.
6. If `OIDC_GROUP_SYNC_PRUNE=true`, memberships **absent** from the token are **removed** (the IdP
   becomes the sole source of truth). Default (`false`) leaves manually-granted memberships intact.
   **Mass-revocation guard:** prune runs only when the token actually carries the groups claim. If
   the claim is *missing* (mapper disabled, wrong `OIDC_CLAIM_GROUPS`, scope not granted), prune is
   skipped and a warning is logged — a misconfiguration cannot silently wipe everyone's access. An
   explicit empty list (`groups: []`, the user is genuinely in no groups) **does** prune.

A group that names a partition which does not exist yet is **skipped with a warning** — it never
blocks the login. Create the partition first (any indexing call auto-creates it), then the next
login will attach the membership.

A sync step that would *take access away* — lowering a role, removing a membership (with
`OIDC_GROUP_SYNC_PRUNE=true`), or the read needed to know whether to — must succeed: if it fails, the
login is refused with a 503 (`OIDC group sync failed`, cause in the server log) rather than opening a
session with rights the token has withdrawn. The user can retry once the database is reachable. A
token with no usable groups claim withdraws nothing (see above), so its login goes on.

Memberships are synced at login only. A role lowered in the IdP takes effect at the user's next
successful login, and so does a group removed in the IdP when `OIDC_GROUP_SYNC_PRUNE=true`; without
it, a removed group leaves the membership in place. Until that login, the user's open sessions and
API token keep the previous access. To take access away at once, remove the membership through the
API, or regenerate the user's token (`POST /users/{user_id}/regenerate_token`), which also ends their
OIDC sessions.

Sync follows the IdP even when that takes a partition's **last owner** away (a role lowered, or the
membership pruned), unlike the membership API, which refuses that with a 409. The partition keeps its
documents, editors and viewers, but nobody can manage its members, change its presets or delete it
until it has an owner again; a warning naming the partition is logged (`partition has no owner left`). To restore
one, give a user the partition's owner group in the IdP: their next login makes them owner. A
super-admin (`SUPER_ADMIN_MODE=true`) can also add an owner through the API meanwhile. When ownership
moves from one user to another in the IdP, the partition is ownerless only until the new owner logs in.

> **`is_admin` is never derived from groups.** Admin remains an explicit operator action
> (`POST /users/` or `PATCH /users/{id}`), the same hard boundary as [Claim Mapping](#claim-mapping-optional).
> The role vocabulary here is strictly the partition roles `viewer`/`editor`/`owner`.

### Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `OIDC_CLAIM_GROUPS` | — (feature off) | Name of the token claim holding the group list (Keycloak: `groups`). |
| `OIDC_GROUP_PREFIX` | `/openrag/` | Prefix stripped from each group before matching; non-matching groups are ignored. |
| `OIDC_GROUP_PATTERN` | `(.+)/(owner\|editor\|viewer)$` | Regex with two capture groups: 1 = partition, 2 = role. Validated at startup. |
| `OIDC_GROUP_SYNC_PRUNE` | `false` | `true` removes memberships not present in the token (IdP = source of truth). |

```bash
OIDC_CLAIM_GROUPS=groups
OIDC_GROUP_PREFIX=/openrag/
OIDC_GROUP_PATTERN=(.+)/(owner|editor|viewer)$
OIDC_GROUP_SYNC_PRUNE=false
```

### Keycloak Setup for Groups

1. **Realm** → **Groups**: create a group tree mirroring your partitions, e.g.
   `/openrag/project-alpha/editor`, `/openrag/project-alpha/viewer`, `/openrag/project-beta/owner`.
2. Assign users to the appropriate leaf groups (**Users** → user → **Groups** → **Join**).
3. Add a **Group Membership** mapper so the groups land in the token:
   **Clients** → `openrag` → **Client scopes** → `openrag-dedicated` → **Add mapper** →
   **Group Membership**. Set **Token Claim Name** = `groups`, **Full group path** = ON, and ensure
   **Add to ID token** = ON (OpenRag reads the ID token by default).
4. Set `OIDC_CLAIM_GROUPS=groups` in OpenRag's `.env` and restart.

---

## Keycloak Setup

[Keycloak](https://www.keycloak.org/) is a popular open-source identity provider. This section walks through a typical Keycloak configuration.

### Prerequisites

- Keycloak 20+ (or latest)
- Network connectivity between OpenRag and Keycloak
- Admin access to Keycloak

### Step 1: Create a Realm

1. Log into Keycloak Admin Console (e.g., `http://localhost:8081/admin`)
2. Click **Create Realm** (top left)
3. Enter realm name: `openrag`
4. Click **Create**

### Step 2: Create a Client (Confidential)

1. In the realm `openrag`, navigate to **Clients** (left sidebar)
2. Click **Create client**
3. Set **Client ID**: `openrag`
4. Leave **Client Type**: `OpenID Connect`
5. Click **Next**
6. Enable:
   - **Client authentication**: ON (confidential client)
   - **Authorization**: ON
7. Click **Next**
8. **Valid redirect URIs**: Add `https://openrag.example.com/auth/callback` (replace with your actual URL)
9. **Valid post logout redirect URIs**: Add `https://openrag.example.com/` (or your home page)
10. **Backchannel logout URL**: Add `https://openrag.example.com/auth/backchannel-logout`
11. **Backchannel logout session required**: ON
12. Click **Save**

### Step 3: Configure Scopes

1. Navigate to **Clients** → `openrag` → **Client scopes**
2. Ensure these default scopes are assigned:
   - `email` — includes email claim
   - `profile` — includes name claims
   - `offline_access` — allows refresh tokens
3. Click **Save**

### Step 4: Get Client Credentials

1. Navigate to **Clients** → `openrag` → **Credentials** tab
2. Copy **Client secret**
3. Use this in `OIDC_CLIENT_SECRET` env var

### Step 5: Configure OpenRag

In `.env`:

```bash
AUTH_MODE=oidc
OIDC_ENDPOINT=http://keycloak.example.com/realms/openrag
OIDC_CLIENT_ID=openrag
OIDC_CLIENT_SECRET=<paste-secret-from-step-4>
OIDC_REDIRECT_URI=https://openrag.example.com/auth/callback
OIDC_TOKEN_ENCRYPTION_KEY=<generate-via-python-script>
OIDC_SCOPES=openid email profile offline_access
```

### Step 6: Create Test User in Keycloak

1. Navigate to **Users** (left sidebar)
2. Click **Create new user**
3. **Username**: `testuser`
4. **Email**: `testuser@example.com`
5. **First name**: `Test`
6. **Last name**: `User`
7. Click **Create**
8. Copy the user's `ID` from the detail view — this is the `sub` claim the IdP will emit
9. Go to **Credentials** tab, set a password for testing
10. Ensure **Temporary** is OFF (so user can log in immediately)

### Step 7: Pre-provision User in OpenRag

Use the Keycloak user ID from the previous step as `external_user_id`:

```bash
curl -X POST http://localhost:8080/users/ \
  -H "Authorization: Bearer ${AUTH_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "display_name": "Test User",
    "external_user_id": "<paste-keycloak-user-id>",
    "is_admin": false
  }'
```

### Step 8: Test the Flow

1. Navigate to `http://localhost:8080/chainlit` (or your app URL)
2. Expect: 302 redirect to `/auth/login`
3. Expect: 302 redirect to Keycloak (`http://keycloak.example.com/realms/openrag/protocol/openid-connect/auth?...`)
4. Log in with `testuser` / `<password>`
5. Expect: 302 redirect back to `/auth/callback?code=...`
6. Expect: 302 redirect to `/chainlit` or `next_url`
7. Should be authenticated

**Troubleshooting Keycloak**:

- **"Invalid redirect URI"**: Ensure `OIDC_REDIRECT_URI` exactly matches what's configured in Keycloak **Clients** → **Valid redirect URIs**.
- **"Client secret mismatch"**: Copy the secret again from **Credentials** tab.
- **"Invalid scope"**: Ensure `email` and `offline_access` are in the client's scope mappings.

---

## LemonLDAP::NG Setup

[LemonLDAP::NG](https://www.lemonldap-ng.org/) is another OIDC provider, often used in enterprise environments with LDAP/AD integration.

### Configuration Mapping

LemonLDAP::NG uses different terminology. Map these OpenRag variables to LLNG config:

| OpenRag Variable | LLNG Parameter | Example |
|---|---|---|
| `OIDC_ENDPOINT` | `OIDCServiceMetaDataIssuer` | `https://llng.example.com` |
| `OIDC_CLIENT_ID` | `OIDCServiceMetaDataClientID` | `openrag` |
| `OIDC_CLIENT_SECRET` | `OIDCServiceMetaDataClientSecret` | (from LLNG admin) |
| `OIDC_REDIRECT_URI` | `OIDCServiceMetaDataRedirectUris` | `https://openrag.example.com/auth/callback` |

### Steps

1. **Create an OIDC relying party in LLNG admin**:
   - Go to LLNG admin console
   - Navigate to **Applications** → **OpenID Connect Relying Parties**
   - Create a new relying party named `openrag`
   - Set **Client ID**: `openrag`
   - Set **Redirect URI**: `https://openrag.example.com/auth/callback`
   - Set **Post-logout URI**: `https://openrag.example.com/`
   - Generate/retrieve the client secret

2. **Configure OpenRag .env**:

```bash
AUTH_MODE=oidc
OIDC_ENDPOINT=https://llng.example.com
OIDC_CLIENT_ID=openrag
OIDC_CLIENT_SECRET=<secret-from-llng>
OIDC_REDIRECT_URI=https://openrag.example.com/auth/callback
OIDC_TOKEN_ENCRYPTION_KEY=<generate-via-python>
OIDC_SCOPES=openid email profile offline_access
```

3. **Pre-provision users** via `/users/` API, same as Keycloak — set `external_user_id` to whatever value LLNG emits as the `sub` claim (typically the uid).

4. **Test**: Navigate to OpenRag, should redirect to LLNG login

For LLNG-specific questions, consult the [LLNG documentation](https://www.lemonldap-ng.org/documentation).

---

## Programmatic Access

Even in OIDC mode, **Bearer token authentication is still supported** for programmatic access (CI/CD, SDKs, scripts, tests).

### Using `users.token` in OIDC Mode

Each user has a `users.token` column (same as token mode). Clients can use this for programmatic access:

```bash
curl -H "Authorization: Bearer or-xxxxxxxxxxxxxxxxxxxxxxxx" \
  http://openrag.example.com/v1/models
```

This bypasses the OIDC/session cookie flow entirely, suitable for:
- CI/CD pipelines uploading documents
- Python/JavaScript SDK clients
- Test automation
- Headless microservices

### Getting a User's API Token

Admin retrieves a user's token:

```bash
curl -X GET http://localhost:8080/users/42 \
  -H "Authorization: Bearer ${AUTH_TOKEN}"
```

**Note**: The token is hidden in normal responses (security). To get it, use:

```bash
curl -X POST http://localhost:8080/users/42/regenerate_token \
  -H "Authorization: Bearer ${AUTH_TOKEN}"
```

This returns a fresh token (old one invalidated).

### Example: Upload Documents via CI/CD

```bash
#!/bin/bash
OPENRAG_URL="https://openrag.example.com"
API_TOKEN="or-xxxxxxxxxxxxxxxxxxxxxxxx"
PARTITION_NAME="documents"

curl -X POST "${OPENRAG_URL}/indexer/add_file" \
  -H "Authorization: Bearer ${API_TOKEN}" \
  -F "file=@document.pdf" \
  -F "partition=${PARTITION_NAME}"
```

---

## Back-Channel Logout

Back-channel logout is part of the OIDC standard. When a user logs out from the IdP or an admin terminates their session, the IdP can notify OpenRag to revoke the session.

### How It Works

1. User logs out from Keycloak (or is logged out by admin)
2. Keycloak sends a `POST` request to `https://openrag.example.com/auth/backchannel-logout` with a signed JWT `logout_token`
3. OpenRag verifies the JWT signature and extracts the `sid` claim
4. All `oidc_sessions` rows with matching `sid` are marked `revoked_at = now()`
5. OpenRag responds with `200 OK`
6. Next time the user tries to use an old session cookie, the middleware sees `revoked_at` is set and redirects to login

### IdP Configuration

**Keycloak:**

1. **Clients** → `openrag` → **Settings**
2. Enable **Backchannel logout session required**: ON
3. Set **Backchannel logout URL**: `https://openrag.example.com/auth/backchannel-logout`
4. Click **Save**

**LemonLDAP::NG:**

1. Set the backchannel logout URL in the relying party configuration
2. Consult LLNG docs for exact steps

### Request Format

The IdP sends:

```
POST /auth/backchannel-logout HTTP/1.1
Host: openrag.example.com
Content-Type: application/x-www-form-urlencoded

logout_token=eyJhbGc...
```

**`logout_token`** is a signed JWT with claims:
```json
{
  "iss": "https://idp.example.com/realms/openrag",
  "sub": "user-sub",
  "sid": "session-id",
  "aud": "openrag",
  "iat": 1234567890,
  "exp": 1234571490,
  "events": {
    "http://schemas.openid.net/event/backchannel-logout": {}
  }
}
```

OpenRag:
1. Fetches the IdP's JWKS (via auto-discovery)
2. Verifies the JWT signature, `iss`, `aud`, `exp`, `iat`
3. Checks the `events` claim contains the logout event
4. Extracts `sid` and revokes matching sessions
5. Returns `200 OK` or `400 Bad Request` if validation fails

### Testing Back-Channel Logout

Create a signed logout token manually (advanced):

```python
import jwt
import json
from datetime import datetime, timedelta

# Keycloak realm public key (from /.well-known/openid-configuration -> jwks_uri)
# For testing, sign with a private key

payload = {
    "iss": "https://idp.example.com/realms/openrag",
    "sub": "user-sub",
    "sid": "session-id-from-openrag",
    "aud": "openrag",
    "iat": int(datetime.utcnow().timestamp()),
    "exp": int((datetime.utcnow() + timedelta(minutes=5)).timestamp()),
    "events": {
        "http://schemas.openid.net/event/backchannel-logout": {}
    }
}

token = jwt.encode(payload, "your-private-key", algorithm="RS256")
print(token)
```

Then send:

```bash
curl -X POST http://localhost:8080/auth/backchannel-logout \
  -d "logout_token=${token}" \
  -H "Content-Type: application/x-www-form-urlencoded"
```

Expect `200 OK`.

---

## Troubleshooting

### 1. "OIDC_TOKEN_ENCRYPTION_KEY is not set"

**Error**: Application refuses to start when `AUTH_MODE=oidc`.

**Solution**: Generate and set the key:
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
export OIDC_TOKEN_ENCRYPTION_KEY=<paste-key>
```

### 2. "Issuer mismatch" at discovery

**Error**: Backend logs show `Issuer mismatch: configured '…', got '…'` and `/auth/login` returns 500 "OIDC discovery failed".

**Cause**: OpenRag enforces **byte-for-byte equality** between `OIDC_ENDPOINT`, the `issuer` field returned by the IdP's discovery document, and the `iss` claim in tokens — per OIDC Core §2. The most common culprit is a **trailing slash mismatch**:

| IdP | Typical issuer form |
|-----|---------------------|
| Keycloak | `https://kc.example.com/realms/myrealm` (no trailing slash) |
| LemonLDAP::NG | `https://llng.example.com/` (WITH trailing slash) |
| Auth0 | `https://tenant.auth0.com/` (WITH trailing slash) |
| Google | `https://accounts.google.com` (no trailing slash) |

**Solution**: Configure `OIDC_ENDPOINT` to match the IdP's advertised issuer **exactly**. To check what the IdP actually returns:

```bash
curl -s http://your-idp/.well-known/openid-configuration | jq -r .issuer
```

Copy that string verbatim (including or excluding the trailing `/`) into `.env`:

```
OIDC_ENDPOINT=<exact string from jq output>
```

OpenRag builds the discovery URL by stripping any trailing slash internally, so both forms work for discovery — but the subsequent token-claim validation is strict.

### 3. "Invalid redirect URI"

**Error**: IdP rejects the callback with "Invalid redirect URI" or similar.

**Solution**: 
- Ensure `OIDC_REDIRECT_URI` matches exactly what's configured in the IdP (case-sensitive, trailing slashes matter)
- Example: `https://openrag.example.com/auth/callback` (NOT `https://openrag.example.com/auth/callback/`)
- Keycloak: **Clients** → **Valid redirect URIs**

### 4. "User not registered" (403 at callback)

**Error**: After a successful IdP login, OpenRag responds with `403 {"detail": "User not registered"}` at `/auth/callback`.

**Cause**: User matching is performed **exclusively** by `users.external_user_id == sub`. There is no email fallback. The user either doesn't exist yet, or their `external_user_id` column is not set (or does not match the IdP's `sub`).

> If pre-provisioning every user is impractical, set `OIDC_AUTO_PROVISION_LOGIN=true` to let the callback create users on the fly from the ID-token claims. See [Auto-provisioning](#auto-provisioning-optional) for the trust-model implications.

**Solution**: The admin must pre-provision the user with the *exact* `sub` the IdP emits. Discover the IdP's `sub` for the user (e.g., Keycloak: **Users** → open the user → copy the `ID` field; or decode an ID token for that user with <https://jwt.io> and read the `sub` claim).

Create the user:
```bash
curl -X POST http://localhost:8080/users/ \
  -H "Authorization: Bearer ${AUTH_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "display_name": "Alice Cooper",
    "external_user_id": "<paste-the-sub-value-here>",
    "is_admin": false
  }'
```

Or, if the user already exists with a wrong `external_user_id`:
```bash
curl -X PATCH http://localhost:8080/users/42 \
  -H "Authorization: Bearer ${AUTH_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"external_user_id": "<new-sub-value>"}'
```

Server logs record a stable SHA-256 hash of the OIDC `sub` (`sub_hash`) instead of the raw subject value.

To identify the account associated with a log entry:

1. Retrieve the user's exact `sub` from your identity provider (for example, Keycloak: **Users** → open the user → copy the **ID** field).
2. Calculate its SHA-256 hash locally:
   ```bash
   printf '%s' "$OIDC_SUB" | sha256sum
   ```
   Set `OIDC_SUB` to the subject value retrieved from your identity provider. Do not share the raw subject or access token in logs or external services.
3. Compare the resulting hash with the `sub_hash` in the OpenRAG log entry.
4. Once you have identified the account, update its `external_user_id` using the admin-only `PATCH /users/{user_id}` endpoint shown above.

**Seed-managed accounts:** Accounts provisioned through `auth.seed_users` are for bearer-token use. If an OIDC `sub` matches one of these accounts, login is rejected with `403`; changing the seed entry does not make that account eligible for OIDC login. Do not use seed configuration to link an OIDC identity to a seed-managed account.

### 5. "session not found" or "session expired"

**Error**: User can log in once, but subsequent requests show "unauthenticated".

**Cause**: Session cookie was lost or expired.

**Solution**:
- Ensure cookies are enabled in browser
- Check `openrag_session` cookie exists and is not marked `revoked_at` in DB
- Increase `access_token_expires_at` via OIDC scopes (`offline_access` + longer TTL in IdP)

### 6. "clock skew" or "token not yet valid"

**Error**: "iat claim is in the future" or "exp claim is in the past".

**Solution**:
- Sync system clocks between OpenRag and IdP servers
- Check NTP is running: `ntpq -p`

### 7. "invalid scope: offline_access"

**Error**: OIDC client redirect fails with "Invalid scope requested: offline_access".

**Solution**:
- Keycloak: Ensure `offline_access` scope is mapped to the client
  - **Clients** → `openrag` → **Client scopes** → Verify `offline_access` is in the assigned scopes
- LemonLDAP::NG: Check the OIDC relying party configuration includes `offline_access`

### 8. Login succeeds but lands on a blank / 404 / JSON page

**Error**: The IdP login completes without error, but the browser ends up on an empty page, a 404, or raw JSON instead of the UI. No error is shown — this is a **silent** failure.

**Cause**: `OIDC_REDIRECT_URI` points at an origin that *can* reach `/auth/callback` but does **not** serve the UI. The classic case is pointing at the bare backend `APP_PORT` when a separate front door (the admin-ui nginx, or a reverse proxy) actually serves the UI. The callback runs, but the post-login redirect is **relative** (e.g. `/app/`), so the browser resolves it against the backend origin — which has no `/app/` — and lands nowhere useful.

**Solution**: Set `OIDC_REDIRECT_URI` to the origin that serves your UI *and* reaches `/auth/callback` (for the bundled admin-ui that's `http://<host>:<ADMIN_UI_PORT>/auth/callback`, **not** `APP_PORT`). See [Choosing `OIDC_REDIRECT_URI`](#choosing-oidc_redirect_uri).

---

## Security Considerations

### Cookie Security

- **httpOnly**: Cookies are marked `httpOnly`, preventing JavaScript access (XSS mitigation)
- **Secure**: In production (HTTPS), cookies are marked `Secure` (only sent over HTTPS)
- **SameSite=Lax**: CSRF protection; allows top-level navigation but not cross-site subresource requests
- **Path=/**: Cookies sent for all paths
- **No Domain**: Host-only (not shared with subdomains)
- **Logout from another site**: `/auth/logout` accepts a top-level navigation from any site (the IdP
  redirects there), but answers `403` to a request that isn't one, such as an `<img>` or a `fetch`,
  when it comes from another site, a sibling subdomain (`same-site`) included. Call it by navigating
  to it, as the admin UI does.

### Token Encryption at Rest

- Access tokens and refresh tokens are encrypted using **Fernet** (symmetric encryption) before storage in the database
- The key (`OIDC_TOKEN_ENCRYPTION_KEY`) must be kept secret
- If the key is compromised, regenerate it and re-encrypt all sessions (manual process in v1; planned for v2)

### Token Rotation

- Access tokens have a short expiry (typically 5-15 minutes)
- Refresh tokens have a longer expiry (typically hours or days, configured in IdP)
- Middleware automatically refreshes access tokens when <60 seconds remain before expiry (lazy refresh)
- No extra API calls for users; happens transparently

### CSRF Mitigation

- Authorization requests use a server-generated `state` parameter
- The `state` is stored in a temporary, itsdangerous-signed cookie (`openrag_oidc_state`, 10-minute TTL)
- The callback validates that the returned `state` matches the cookie
- Prevents CSRF attacks on the callback endpoint

### Replay Protection

- **PKCE** (Proof Key for Code Exchange):
  - Client generates a `code_verifier` (43-128 character random string)
  - Client computes `code_challenge = BASE64URL(SHA256(code_verifier))`
  - Client sends `code_challenge` in the authorization request
  - Callback sends `code_verifier` in the token exchange request
  - IdP verifies they match, preventing authorization code interception
- **Nonce**:
  - Client generates a random `nonce`
  - Included in the authorization request and returned in the ID token
  - Callback verifies the nonce matches, preventing token replay

### Breach Scenarios

| Breach | Impact | Mitigation |
|--------|--------|-----------|
| OIDC_TOKEN_ENCRYPTION_KEY leaked | All encrypted tokens (access, refresh) decryptable | Rotate key + re-encrypt sessions (v2 feature) |
| Authorization code intercepted | Code is single-use + PKCE prevents exchange without code_verifier | PKCE enforced |
| Session cookie stolen (XSS) | Attacker can impersonate user in browser | httpOnly prevents JavaScript access; SameSite limits scope; session revocation via back-channel logout |
| IdP tokens (access/refresh) leaked | Attacker can call IdP on behalf of user | Refresh tokens are short-lived; access tokens are encrypted at rest |
| `state` cookie stolen | Attacker can forge authorization requests | `state` is signed (itsdangerous); 5-minute TTL |

### Best Practices

1. **Use HTTPS in production** — Secure and httpOnly cookies require HTTPS
2. **Rotate encryption keys periodically** (v2 feature; manual rotation needed in v1)
3. **Monitor back-channel logout requests** — Ensure IdP is sending them
4. **Set reasonable token lifetimes** in the IdP (e.g., 15-minute access tokens, 7-day refresh tokens)
5. **Use strong OIDC scopes** — Request only what you need (e.g., `openid email` vs. `openid email profile`)
6. **Audit user access** — Log all authentication and authorization events
7. **Implement a password policy** in the IdP
8. **Enforce MFA** in the IdP for sensitive users

---

## Additional Resources

- [OpenID Connect Core 1.0 Specification](https://openid.net/specs/openid-connect-core-1_0.html)
- [OpenID Connect Back-Channel Logout 1.0](https://openid.net/specs/openid-connect-backchannel-1_0.html)
- [Keycloak Documentation](https://www.keycloak.org/documentation)
- [LemonLDAP::NG Documentation](https://www.lemonldap-ng.org/documentation)
- [Authlib Documentation](https://docs.authlib.org/)

---

**Last Updated**: 2026-04-17
