# Courier closed-beta setup and deployment

This runbook describes a small, controlled Courier beta using one Registry process, one verification worker, PostgreSQL, local SeaweedFS, and a Cloudflare Tunnel. It is not a high-availability design.

## Deployment topology

Use one maintained Linux host with persistent local storage. It may run other Compose projects because Courier does not publish PostgreSQL or the SeaweedFS master port and uses project-scoped volumes and networks:

```text
Courier Desktop
  ├─ https://courier.icyseascolab.io ─┐
  └─ https://s3.icyseascolab.io ──────┤ Cloudflare edge
                                      │
                  host-managed Cloudflare Tunnel
                                      │
                loopback ports 8020, 8021, and 8333
                                      │
                ┌─────────────────────┴─────────────────────┐
                │ dedicated courier-edge Docker network     │
                │ gateway → Registry               SeaweedFS │
                └──────────────┬──────────────────────┬─────┘
                               │ courier-backend       │
                         PostgreSQL             verification worker
```

The tunnel makes outbound connections, so the host needs no public inbound port. A small Courier gateway owns loopback port 8020 for Cloudflare and loopback port 8021 for Headscale, forwarding both to Registry's private container port 8010. The S3 API owns loopback port 8333. PostgreSQL and the SeaweedFS master port exist only on the internal `courier-backend` network. Courier's admin console and admin API enforce the configured client networks even when traffic arrived through a proxy. The beta example permits public access to the admin login, which requires the admin key and TOTP.

## Prerequisites

- A maintained Linux host with Docker Engine and Compose.
- A remotely managed Cloudflare Tunnel with routes for `courier.icyseascolab.io` and `s3.icyseascolab.io`.
- Enough local space for incoming datasets, multipart staging, PostgreSQL, and operational headroom.
- A second storage location for backups. A backup on the Courier host is not sufficient.
- A signed and notarized Courier beta build for each supported desktop platform. See [Courier Desktop releases](desktop-releases.md) for the build and Apple-signing workflow.

## Configure the host

Copy `.env.beta.example` to `.env`, restrict it to the deployment account, and replace every `CHANGE_ME` value. Generate URL-safe secrets rather than passwords requiring database-URL escaping.

```bash
cp .env.beta.example .env
chmod 600 .env
# Edit .env and replace every CHANGE_ME value before continuing.
```

For public admin login, set `REGISTRY_ADMIN_ALLOWED_NETWORKS=0.0.0.0/0,::/0` in the host `.env`, including on existing deployments. The console requires the admin key and TOTP; enroll the authenticator promptly. To limit access to known client networks instead, replace these ranges with their CIDRs.

Keep the default single-process rate limits initially. They can be adjusted in `.env` without introducing a shared rate-limit service.

The default Compose project name is `icy-seas-courier`, so its networks, containers, and named volumes do not collide with unrelated Compose projects. PostgreSQL has no host port. If ports 8020, 8021, or 8333 are already occupied on loopback, change `REGISTRY_PORT`, `REGISTRY_VPN_PORT`, or `SEAWEEDFS_S3_PORT` and update the corresponding host-managed proxy origin. Container ports do not change.

The edge network defaults to `172.30.50.0/24`, with the Courier gateway at `172.30.50.10`. If that subnet overlaps another Docker or host network, choose an unused private `/24`, update `COURIER_GATEWAY_IPV4_ADDRESS`, and update both proxy allowlists to the new gateway address.

## Configure the Cloudflare Tunnel

In your host-managed Cloudflare Tunnel, configure two published application routes. These are host loopback origins, not Docker service names:

```text
courier.icyseascolab.io  ->  http://localhost:8020
s3.icyseascolab.io       ->  http://localhost:8333
```

The S3 hostname is required. The Registry returns presigned URLs built from `REGISTRY_S3_PUBLIC_ENDPOINT_URL`, and Courier uploads dataset parts directly to those URLs; the Registry never proxies dataset bytes. Keep path-style S3 routing and preserve the public hostname. Do not put an interactive Cloudflare Access login in front of either Courier route because the desktop client and presigned S3 `PUT` requests do not implement that login flow.

Cloudflare supplies the original scheme and client address headers. The loopback gateway preserves those headers and has a fixed Docker address; Registry trusts only that address to supply them. Registry prefers `CF-Connecting-IP` over `X-Forwarded-For` for Cloudflare traffic. This is what allows `REGISTRY_REQUIRE_HTTPS=true` while the local tunnel origin remains HTTP.

Cloudflare Free and Pro plans limit request bodies to 100 MB, and proxied requests can time out before a slow upload finishes. Courier uses 16 MiB multipart parts by default and can split the unfinished tail of an older 64 MiB plan after reconciling accepted S3 parts. S3 requires each nonfinal part to be at least 5 MiB. A cache-bypass rule for `s3.icyseascolab.io` is recommended; S3 upload requests must not be transformed. Confirm that zone settings do not reduce the maximum upload size below 64 MiB, which the planner can require for objects near S3's 10,000-part limit.

## Start and validate services

Back up existing state before upgrading. Build the shared Registry image first, then start the isolated stack. The manually managed tunnel runs separately on the host:

```bash
# The image automatically reports a fingerprint of its Registry source.
docker compose build data-registry
# Optional: REGISTRY_BUILD_ID=$(git rev-parse --short HEAD) docker compose build data-registry
docker compose up -d postgres seaweedfs data-registry courier-gateway ingest-worker
docker compose ps
docker compose logs --tail=100 courier-gateway data-registry ingest-worker
```

The Registry version comes from `apps/data-registry/pyproject.toml`; bump it and refresh `uv.lock` for each deployable backend change. CI checks the bump. If no build ID is supplied, the image reports a deterministic `src-...` fingerprint of its packaged source. An explicit `REGISTRY_BUILD_ID` can show the Git commit instead.

The Registry container applies Alembic migrations before starting. Validate through the public HTTPS endpoint:

```bash
curl --fail https://courier.icyseascolab.io/
curl --fail https://courier.icyseascolab.io/health
curl --fail https://courier.icyseascolab.io/api/v1/version
curl --fail https://courier.icyseascolab.io/ready
```

Complete the beta acceptance transfer from a separate client to prove that a presigned multipart upload traverses the S3 tunnel and reaches independent verification. Confirm that `https://courier.icyseascolab.io/admin/` opens and that `/api/v1/admin/overview` rejects an unauthenticated request. If the allowed networks are restricted, also confirm that clients outside those networks receive `403`. Also confirm that ports 8020, 8021, and 8333 are loopback-only and that ports 8010, 5432, and 9333 are not published on the host.

## Admin access over Headscale

Being connected to the tailnet does not make a request to the public Cloudflare hostname originate from a tailnet address; Cloudflare sees the client's public egress address. Headscale does not currently support the certificate provisioning required by Tailscale Serve HTTPS, so Courier provides a separate loopback-only origin for HTTP Serve:

```bash
sudo tailscale serve --bg --http=80 http://127.0.0.1:8021
tailscale serve status
```

The browser URL is HTTP, but its packets remain end-to-end encrypted by the tailnet. Port 8021 is bound only to host loopback and its gateway marks only that dedicated proxy path as transport-secure; Courier's public port does not receive this exception. Restrict port 80 on this tailnet node to approved administrators with Headscale policy. The Registry also requires the admin key and a TOTP code before issuing a 30-minute, memory-only console session.

When using the repository startup helper, `./scripts/dev-up.sh --tailscale` performs the same setup without attempting privilege escalation. If the local Tailscale installation requires elevated access, the helper prints the exact `sudo tailscale serve` command instead.

Alternatively, open the `http://<courier-host>.<headscale-base-domain>/admin/` URL printed by Serve. The application default admin range covers the tailnet's `100.64.0.0/10` IPv4 allocation; the beta example also allows public access. Do not change `REGISTRY_BIND_ADDRESS` to `0.0.0.0`.

### First administrator setup

On the first visit, enter the configured `REGISTRY_ADMIN_API_KEY` and select **Open console**. Courier generates a TOTP secret and displays it once. Add the secret to an authenticator application, enter the current six-digit code, and select **Verify and finish setup**. The confirmed secret is encrypted in PostgreSQL using a key derived from `REGISTRY_TOKEN_PEPPER`; do not change the pepper without a coordinated credential recovery.

Subsequent logins require both the admin key and a fresh authenticator code. Each code can be used only once, and the resulting console session expires after `REGISTRY_ADMIN_SESSION_LIFETIME_SECONDS` (30 minutes by default). The browser keeps the session only in memory and renews it while the administrator remains active; 30 minutes without activity locks the console.

If the authenticator is lost, a server operator with database access can reset enrollment. Back up the database first, then delete only the singleton enrollment row and repeat first setup:

```bash
docker compose exec postgres psql -U registry -d registry \
  -c 'DELETE FROM admin_security WHERE id = 1;'
```

## Create beta access

Open `https://courier.icyseascolab.io/admin/` and complete TOTP authentication:

1. Create an active project with its stable project code.
2. Choose the invitation access type. Use **Upload datasets** for contributors, or **Download verified datasets** for a read-only client delivery. Select the authorized project(s), expiry, and use limit; upload invitations may also set a maximum transfer size.
3. Send the tester the Registry HTTPS address and invitation code through an approved channel.
4. Never send the admin key to a beta tester.

In Courier, the tester enters the Registry address and invitation code. Courier requires HTTPS for non-loopback Registry addresses, saves the selected endpoint, and stores credentials in the operating-system vault. Upload invitations open the source workflow. Download invitations show only completed, independently verified datasets belonging to the authorized projects.

Ask testers to leave source files in place and unchanged until the transfer reaches **Complete**. `Finalizing` and `Verifying` do not mean that scientific integrity has been confirmed.

## Beta acceptance test

Before inviting external testers, complete this sequence from a separate beta client computer:

1. Install the signed beta package on a clean user account.
2. Enter `https://courier.icyseascolab.io` and a single-use invitation.
3. Upload nested, Unicode, empty, and small files that produce at least one transport pack.
4. Upload a file larger than the 8 MiB pack-member threshold.
5. Pause during upload, quit Courier, reopen it, and resume.
6. Restart the Registry and verification worker during a separate transfer and confirm recovery.
7. Confirm that an expired access token renews without re-entering the invitation.
8. Confirm that every successful transfer progresses through `Finalizing` and `Verifying` before `Complete`.
9. Corrupt a test object and confirm that verification fails with evidence in the admin console.
10. Confirm that completed pack caches disappear from the client after status refresh.

Record the Courier version, Registry image/version, operating system, dataset shape, transfer ID, and outcome for every acceptance run.

## Retrieve a verified dataset

For client delivery, issue a **Download verified datasets** invitation for the
project. The client enters it in Courier, selects an available dataset and a local
destination, and Courier downloads the transport objects directly from S3. It
rejects unsafe or colliding manifest paths, reconstructs `ISCPACK1` packs, checks
every original size and digest, preserves file modification times, and atomically
publishes the destination only after all checks succeed. A failed attempt removes
its private partial directory. The invitation is project-scoped, so other projects
and incomplete or failed transfers are never listed.

For a headless destination, build and install the `courier` CLI on that machine.
In the admin console, open a completed transfer and choose **Retrieve on another
machine**, or open its project and use **Copy retrieval command** beside the
verified transfer. Enter the Registry HTTPS address and a new destination path,
then copy and run the Bash command on the destination machine. It prompts without
echoing for a read-only download invitation; the invitation is not embedded in
the copied command. The destination machine needs network access to both the
Registry and its public S3 endpoint. The CLI verifies the reconstructed files
before publishing the destination directory.

The administrator-only server retrieval command remains available for operational
recovery and managed-storage workflows:

The supported retrieval path reconstructs logical files from their S3 transport
objects, validates every file against the immutable manifest, and publishes the
result only after the complete transfer succeeds. Configure
`REGISTRY_EXPORT_PATH` as an absolute host directory with enough space for the
uncompressed dataset, then run the command offered by the transfer detail in the
admin console. Its form is:

```bash
docker compose exec data-registry python -m data_registry.retrieve \
  ISC-TR-EXAMPLE /exports/ISC-TR-EXAMPLE
```

The corresponding host directory contains:

```text
ISC-TR-EXAMPLE/
  data/                 # reconstructed original directory tree
  courier-metadata/
    manifest.json       # immutable transfer manifest
    retrieval.json      # retrieval receipt and byte totals
```

The destination must not already exist. A failed reconstruction removes its
partial directory. Successful retrieval is written to the Registry audit log.
Move or copy the completed directory to its managed working-storage destination
over SSH/rsync or another authenticated operator channel; do not treat the export
directory as archive or backup storage.

For diagnostics, the admin console can also issue 15-minute presigned S3 GET
commands for the raw transport objects. Those commands do not restore original
paths, and `.iscpack.zst` objects require Courier-aware unpacking, so they are not
the normal dataset retrieval workflow.

## Backup and restore

Back up PostgreSQL and the SeaweedFS volume together. For a consistent maintenance backup:

1. Stop the Registry and verification worker so transfer state cannot change.
2. Create a PostgreSQL `pg_dump` archive.
3. Snapshot or archive the SeaweedFS data volume while SeaweedFS is stopped.
4. Copy both artifacts and the deployment configuration to separate storage.
5. Restart the services and confirm `/ready`.

Example database dump:

```bash
docker compose stop data-registry ingest-worker
docker compose exec -T postgres pg_dump -U registry -Fc registry > registry.dump
docker compose stop seaweedfs
# Snapshot or archive the volume reported by: docker volume inspect <seaweedfs-volume>
docker compose start seaweedfs data-registry ingest-worker
```

Test restoration into an isolated Compose project before the beta begins and periodically thereafter. A backup is not considered valid until a restored Registry can locate and verify its corresponding SeaweedFS objects.

## Operations during beta

- Review failed and long-running transfers in the admin console each day the beta is active.
- Watch host disk space, container restarts, PostgreSQL health, and worker logs.
- Retain the immutable manifest digest and file-level verification evidence when investigating a transfer.
- Revoke unused or compromised invitations immediately.
- Use the controlled admin retry only after identifying the reason verification failed.
- Keep one Registry process and one verification worker. The current in-process rate limiter is designed for this topology.
- Schedule cleanup of abandoned multipart uploads until automatic abort and retention handling are implemented.

## Rollback

Do not downgrade a live v3 database in place. If an upgrade must be rolled back:

1. Stop Courier intake, the Registry, and the worker.
2. Preserve logs and the failed deployment state for diagnosis.
3. Restore the coordinated pre-upgrade PostgreSQL and SeaweedFS backups.
4. Deploy the previously tested application version.
5. Run readiness and a disposable transfer test before reopening invitations.

Local desktop migration 009 is additive: it records the active Registry and the Registry assigned to each transfer. Preserve the user's Courier application-data directory when replacing the desktop build.

## Beta exit criteria

The closed beta is successful when representative transfers repeatedly survive interruption, independently verify, and can be diagnosed by an operator; backup restoration is demonstrated; no admin route is reachable outside the approved networks; and testers can configure the Registry without terminal commands.

## Admin observability update rollout

Deploy the updated Registry and ingest worker together. Apply Alembic migrations
through `0010` before serving the new API (the Registry container startup already
runs `alembic upgrade head`). Deploy the updated desktop to synchronize durable
client diagnostics; its SQLite event migration runs on startup. Back up PostgreSQL
and preserve the token pepper, which now also decrypts stored invitation codes.
Existing hash-only codes continue authenticating but cannot be redisplayed.

Before browser file downloads, inspect the bucket's existing CORS configuration
and merge a rule for the **exact admin page origin**, including scheme and port.
For example, a local-development rule is:

```json
{
  "AllowedOrigins": ["http://127.0.0.1:8020"],
  "AllowedMethods": ["GET"],
  "AllowedHeaders": ["*"],
  "MaxAgeSeconds": 300
}
```

Use the tailnet URL's origin for the beta console, rather than this development
example. Apply the merged rules using your S3 administration tool against the
internal SeaweedFS endpoint with credentials from secure environment/credential
storage. Do not replace unrelated rules or use a wildcard origin. Browser reads
use presigned URLs without cookies or an Authorization header. The Registry CSP
allows the configured public S3 endpoint origin.

Acceptance checks: reopen/edit a new invitation, open a project summary, browse a
nested packed file after its object uploads while another object is still
uploading, download it and check its digest, search/export logs, interrupt/restart
a desktop transfer and confirm queued events eventually appear once connectivity
returns. Historical device diagnostics cannot be reconstructed by this upgrade.
No production deployment or bucket change is performed by the source patch.
