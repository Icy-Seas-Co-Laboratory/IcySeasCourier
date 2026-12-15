# Icy Seas Data Registry

## Operations console

Start the development stack and open `http://127.0.0.1:8020/admin/`. On first login, enter the configured `REGISTRY_ADMIN_API_KEY` (`development-only-change-me` for the default local stack), enroll the generated TOTP secret in an authenticator, and confirm its current code. Later console logins require both factors and receive a short-lived, memory-only session. The console provides health metrics, project and invitation administration, searchable transfer status, per-file verification evidence, controlled verification retry, and the Registry audit log.

Administrators can reopen invitation codes and edit their expiration, use/size
limits, project scope, purpose, and issuer. New codes are stored encrypted in
addition to their keyed authentication hashes. Keep the token pepper stable and
back it up securely; it also derives the encryption key. Legacy hash-only codes
cannot be recovered: issue a replacement when needed. Changing scope or purpose
revokes existing sessions; users must exchange the invitation again, which counts
as another use. Expiration is the deadline for new code exchanges; existing
sessions retain their session expiry/refresh policy. Revoke to end existing access.
Revoked invitations remain viewable but cannot be edited.

Open a project to inspect metrics and live transfer states, then **Browse project
files** to navigate manifest folders and select files or multiple folders for
direct download from S3. A completed transfer can also be downloaded from its
details or from the project browser after selecting that transfer. Folder and
transfer downloads require a browser with the File System Access directory
picker (Chrome or Edge on a secure origin); choose a destination folder and
Courier restores the manifest paths there. Entire transfers are placed in a
separate folder named for the source and transfer ID. Selections spanning
transfers place each transfer under its ID to avoid path collisions. If any
selected file is still uploading, the collection is held until all files are
available. Completed objects are available during an upload, including
individual members of packs. Availability is separate from independent
verification. The browser streams packs and checks each selected file's size
and recorded digest before publishing it. Browser pack decoding is limited to
a 32 MiB Zstd frame window; unusual compression settings may require Courier
retrieval. Individual large files use the Save File API where available;
other browsers buffer individual files with a 512 MiB limit. Packed previews
read/decompress the containing pack; selecting several members currently reads
that pack for each selection.

For direct retrieval onto a headless machine, a completed transfer's detail and
its project summary provide a copyable `courier retrieve` command. Build the CLI
from the repository and put the binary on the destination machine's PATH. The
command prompts for a read-only download invitation and restores the verified
logical files directly from S3 into a new destination directory.

The S3 bucket must permit cross-origin `GET` from the exact console origin (for
local development, typically `http://127.0.0.1:8020`; use the actual tailnet console origin for beta administration, or the HTTPS
origin for an HTTPS console). Merge this rule with any existing bucket CORS rules rather than replacing
them. Allow `GET`, origin-specific access, and any required request headers; no
wildcard origin or credentialed browser access is needed. The console's CSP allows
only the configured public S3 origin. Storage failures and CORS failures are
reported in the console; dataset bytes never pass through FastAPI.

Transfer details expose searchable, paginated logs and a full NDJSON export.
Registry lifecycle records are available for existing transfers. Updated desktop clients also
persist typed transfer diagnostics locally and synchronize them with idempotent
acknowledgements. Historical device logs and diagnostics not yet synchronized are
not available on the server. These are typed state, object, part, retry, and error
classification records; free-form device debug output, paths, tokens, and signed
URLs are excluded. The development direct-S3 CLI records local events but has no
Registry session and does not synchronize them. The admin view states its server
coverage explicitly.

See [storage operations review](../../docs/storage-operations-review.md) for
lakeFS publication preparation and the SSD temperature investigation.

## Digest policy

Set `REGISTRY_HASH_ALGORITHM` in the deployment `.env` file before starting the
stack. Supported values are `sha256` (default), `xxhash3` (128-bit XXH3), and
`blake3`. The Registry publishes the policy to Courier, which records the
algorithm in manifest v3. Changing the setting affects new transfers; existing
manifests retain their recorded algorithm.

The Data Registry is Courier's control plane. It manages projects, distinct upload and read-only download invitations, short-lived access sessions with rotating refresh credentials, transfers, provenance, and audit events. Download invitations dynamically list only completed, verified transfers in their authorized projects. Dataset bytes never pass through FastAPI: the API issues short-lived object URLs and Courier performs verified reconstruction locally.

The Registry has its own version in `pyproject.toml`. Increase it and refresh `uv.lock` whenever deployable Registry code changes; CI enforces this. Docker images automatically stamp a `src-...` fingerprint of the packaged source, and `REGISTRY_BUILD_ID` can override it with a commit ID. The landing page and `/api/v1/version` report both values.

## Project and account identity

Use the 16-character `project_id` when registering a new transfer, filtering
transfers, or issuing an invitation via `project_ids`. Projects have editable
full and short names. The Registry assigns new transfers a full UUIDv7. Its
v1 responses still expose the compatibility project code for immutable v3
manifests and older clients. Saved transfer IDs and manifest hashes continue to
resolve after the migration.

An administrator can provision a named account with
`POST /api/v1/admin/users` and bind a single-use invitation to its returned
`user_id`. The resulting session can read and update its own `display_name`
at `/api/v1/auth/profile`. Implicit guest sessions have no account UUID.
Named invitations use the same existing project and transfer permissions.

## Materialized datasets

The optional publication worker converts verified v3 transfers into
[portable dataset folders](../../schemas/portable-dataset-v1.md). It publishes
eligible completed transfers, including existing transfers, in verification order.
Incoming transport objects remain available to v3 clients.

Set `REGISTRY_PUBLICATION_BACKEND=disk` or `seaweedfs` in the Compose environment
and run `docker compose --profile publication up -d --build`. Disk generations
are under `REGISTRY_EXPORT_PATH/published` on the host. SeaweedFS generations
appear under `REGISTRY_PUBLICATION_S3_PREFIX` in the Registry bucket. Run Alembic
through the standard Registry startup before starting the publication worker.

The worker writes to a private generation and records its committed reference
after every file and its provenance are verified. Download sessions use
`GET /api/v1/downloads/{transfer_id}/publication` to discover committed
representations. For SeaweedFS, send a logical `path` to
`POST /api/v1/downloads/{transfer_id}/publication/authorize` for a short-lived
direct S3 URL. The `metadata/{artifact}` endpoint authorizes the corresponding
portable manifest, inventory, receipt, event log, or source manifest. Disk
representations are read from the host filesystem.

Operators can inspect each backend's state through
`GET /api/v1/admin/transfers/{transfer_id}/publication` and retry a failed job
with `POST /api/v1/admin/transfers/{transfer_id}/publication/{backend}/retry`.
Transfers with active or committed publications are protected from the existing
purge endpoint. A killed or fenced worker may leave an unreferenced generation.
Before reclaiming storage, stop publication workers and compare generations
against the Registry's committed references. Published copies need their own
backup and retention policy.

## Development

```bash
uv sync --dev
uv run alembic upgrade head
uv run uvicorn data_registry.main:app --reload
uv run pytest
uv run ruff check .
```

Outside development, administrative endpoints require a short-lived bearer session obtained with the admin key and a fresh TOTP code. Development retains `X-Admin-Key` compatibility for local scripts and automated tests. Courier invitation exchange returns a separate short-lived bearer token with access limited to the invitation's projects.

## Manifest and upload API

Courier registers a transfer, submits its v3 manifest once, and receives opaque server object keys for its declared transport-object IDs. It then initiates multipart uploads and requests short-lived presigned `PUT` URLs one part at a time. Completion records the accepted parts before the transfer moves to `finalizing`; that state still awaits independent scientific verification. Versions 1 and 2 are rejected.

From the repository root, the local vertical slice is:

```bash
./scripts/dev-up.sh
./scripts/dev-e2e.sh
```

The smoke test creates a project and single-use invitation, exchanges it for a scoped Courier session, submits an immutable manifest, uploads one real part directly to SeaweedFS, completes the multipart object, and finalizes the transfer. FastAPI handles only metadata and authorization. The host gateway defaults to `http://127.0.0.1:8020`; set `REGISTRY_PORT` to change it. Registry remains private on container port 8010.

The portable restore integration test exercises an accepted multipart part whose ETag was
never saved locally. It reopens SQLite, resumes through the Registry, waits for independent
verification, and restores packed and standalone files to a portable folder. On the
development stack, supply upload and download invitations for the same test project in
`COURIER_TEST_INVITATION` and `COURIER_TEST_DOWNLOAD_INVITATION`, then run from the
repository root:

```bash
cargo test -p courier-cli --test live_portable -- --ignored
```

Set `COURIER_REGISTRY_URL` if the development stack uses a different URL.

The desktop uses these Registry APIs and stores rotating credentials in the operating system vault while preserving non-secret recovery state in SQLite.

Production configuration refuses the documented development admin key, token pepper, and SeaweedFS credentials, and it requires HTTPS. Supply unique secrets through the deployment environment. Authentication, administration, and general client API routes use a bounded, process-local sliding-window rate limiter; this intentionally matches Courier's single-process deployment model. Configure its request rates and maximum tracked clients with `REGISTRY_AUTHENTICATION_REQUESTS_PER_MINUTE`, `REGISTRY_ADMIN_AUTHENTICATION_REQUESTS_PER_MINUTE`, `REGISTRY_ADMIN_REQUESTS_PER_MINUTE`, `REGISTRY_CLIENT_REQUESTS_PER_MINUTE`, and `REGISTRY_RATE_LIMIT_MAXIMUM_CLIENTS`.

## Network security

The admin console and `/api/v1/admin` routes accept direct clients only from loopback or the tailnet's `100.64.0.0/10` range by default. Forwarded client headers are ignored unless the immediate peer is explicitly listed in `REGISTRY_TRUSTED_PROXY_NETWORKS`. For a trusted Cloudflare peer, the Registry uses `CF-Connecting-IP`; other trusted proxies fall back to `X-Forwarded-For`. Keep the trusted-proxy list empty when Uvicorn is directly exposed. Production mode also requires HTTPS and non-development Registry and SeaweedFS credentials.

SeaweedFS is local and authenticated. The Compose stack passes its access and secret keys to `weed mini`; omitting credentials would put SeaweedFS into its development-only anonymous mode. Set `REGISTRY_S3_PUBLIC_ENDPOINT_URL` to the S3 URL reachable by Courier clients. A Cloudflare deployment uses a separate `https://s3.icyseascolab.io` tunnel route because dataset parts travel directly to SeaweedFS. PostgreSQL and the SeaweedFS master port are not published by Compose; Registry and S3 diagnostic ports bind to loopback by default.

See the repository's [closed-beta deployment runbook](../../docs/beta-deployment.md) for the TLS proxy, Compose environment, firewall, invitation, acceptance-test, backup, and rollback procedure.

## Icy Seas desktop SSO

Courier uses the Keycloak issuer `https://id.icyseascolab.io/realms/icyseas`.
`portal.icyseascolab.io` is the launcher. Its Courier tile can keep linking
to the Courier landing page, while the desktop app opens the system browser
against Keycloak for sign-in.

1. In Icy Seas Identity, provision or enable the existing public
   `courier-desktop` client template. Register the exact redirect
   `http://127.0.0.1:47822/callback` and require authorization code with PKCE
   S256. Use RS256 for ID token signing. Courier needs no client secret.
2. Apply the Registry migrations through revision `0015`, enable
   `REGISTRY_SSO_ENABLED=true`, and restart the Registry. Docker Compose
   forwards the SSO settings from the environment. The Registry needs
   HTTPS egress to the issuer for discovery, code exchange, and signing keys.
3. In Courier Desktop, choose **Icy Seas account** to sign in and see assigned
   servers. Choose a server and retrieval or upload access. On a first sign-in,
   each Registry provisions a local Courier UUID with an empty project list.
   The user can give the destination account UUID to its administrator and
   edit their display name from Courier Home.
4. Using the existing authenticated Operations Console API, send a
   `PUT /api/v1/admin/sso/users/{user_id}/projects/{upload|download}` request
   with `{"project_ids":["<16-character-project-id>"]}`. This replaces the
   user's project list for that direction. An empty list removes all access
   for that direction. Existing sessions see the updated grants on subsequent
   Registry requests. Previously issued S3 URLs retain their own short expiry.
   The console API's `GET /api/v1/admin/users` lists Courier accounts and UUIDs.

Courier links accounts by the provider's verified issuer and subject. An
existing invitation account stays separate, even if its display name or email
matches the provider account. Courier grants SSO users access only to their
own SSO transfers and to projects assigned by a Courier administrator. Repeated
sign-ins for the same account and direction can resume an existing SSO
transfer. Guest invitations and Operations Console authentication remain
available.

Registry SSO sessions require a fresh browser sign-in after their absolute
lifetime, twelve hours by default. Disabling SSO rejects its existing Registry
sessions. Keycloak logout alone does not end a Courier session before that
deadline. The Registry discards provider tokens after code exchange and ID token
validation.

### Choose a server profile and register it

From `apps/data-registry`, run `uv run python -m data_registry.setup`. The setup
command defaults to **Icy Seas** and prints the setting to add to your
deployment environment. Choose **Manual invitations** for an independent or
offline installation, or pass `--mode manual` for unattended setup. Configure
the database, object storage, admin account, and TLS as usual. For a manual
server, create project-scoped invitations in its Operations Console.

The Portal launcher provides a Courier app link. The Courier Registry at
`https://courier.icyseascolab.io` is the default desktop directory origin.
For an alternate directory, launch Courier Desktop with
`COURIER_DIRECTORY_URL` set to that Registry's origin. Enable Icy Seas SSO
and run the migrations on the directory and on each managed destination.

After users have signed in to the directory and received their directory
account UUIDs, run this command from a network allowed to reach the directory's
Operations Console. Replace the example hosts and account UUID with your own.

```sh
uv run python -m data_registry.setup --mode icy-seas \
  --directory https://courier-admin.example.org \
  --server-id plankline-7 --name "Plankline 7" \
  --url https://plankline-7.example.org \
  --user 9c851185-0af0-451b-a221-1f8443b928ab
```

The command prompts for the directory admin key and authenticator code. Repeat
`--user` for all accounts allowed to see the endpoint. Rerunning the command
replaces the visibility list. Omitting every `--user` removes the server from
everyone's dropdown. Destination admins independently assign project
permissions using their own Registry's account UUIDs. Desktop discovery uses
its own short-lived authorization, and the selected destination issues a
separate session through the browser's Icy Seas login.

### Desktop workspace

A manual connection accepts an address such as `192.168.0.7:100` and a
project-scoped invitation from that server. A bare address uses HTTPS, and its
certificate must be trusted by the client. Plain HTTP is available for
loopback development. Configure `REGISTRY_S3_PUBLIC_ENDPOINT_URL` to an address
the same clients can reach.

Download access lists verified transfers under the assigned projects. Upload
access lists transfers owned by the session or stable SSO upload grant, under
its current projects. Folder entries are derived from the logical manifest and
include recursive folder sizes and original file modification times. The
workspace metadata endpoints return neither dataset bytes nor storage URLs.

## Server working copies

The Operations Console at `/admin/` monitors transfers and browses their
project files. With server working copies enabled, open a verified transfer
and choose **Make server copy**. The copy worker reconstructs and verifies
the dataset into local storage. The **Server copies** section shows the job
status and lets you browse the resulting files and folders.

Set `REGISTRY_WORKING_COPIES_ENABLED=true`, apply the Registry migrations
through `0016`, and start the copy worker. With the Compose deployment, build
the Registry image and include the `copies` profile.

```sh
docker compose build data-registry
docker compose --profile copies up -d data-registry copy-worker
```

The Registry and copy worker share the service-owned
`REGISTRY_EXPORT_PATH/working-copies` directory on the Docker host. For a
non-Compose deployment, set `REGISTRY_WORKING_COPY_ROOT` to the same absolute
directory for both services and run `python -m data_registry.copy_worker`.
Each copy's UUID identifies its directory, which contains `data/` and
provenance. The Operations Console controls the display name independently.
The copy worker reads dataset bytes directly from object storage.

Use **Rename** and **Remove** within a working copy to edit files and folders.
Removed items move to that copy's `removed/` recovery directory. Audit entries
record their prior paths and recovery names. **Remove** on the copy itself
hides it from the default list. Enable **Show removed copies** to restore it.
These operations retain bytes on disk. Include the working-copy directory and
its database state in backups if you need to preserve edits.

Select two or more ready copies from the same project to merge them into a new
copy. Merges retain the input copies and fail on conflicting file paths,
file/folder conflicts, or case-colliding names. The original verified transfer
and its manifest stay available as provenance. A transfer referenced by a
working copy is protected against deletion.
