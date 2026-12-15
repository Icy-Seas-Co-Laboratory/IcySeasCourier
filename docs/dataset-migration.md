# Migrating v3 transfers to portable dataset storage

A published dataset is a verified reconstruction of a completed transfer.
The Registry keeps the transfer's original v3 manifest, digest, incoming objects,
and download plan available during migration. Publication has its own state and
receipt. [Portable dataset folder format](../schemas/portable-dataset-v1.md)

## Prepare the upgrade

1. Record the current Registry image version and back up PostgreSQL plus the
   incoming SeaweedFS namespace. Rehearse restoring both together.
2. Stop the old verification and publication workers before applying migrations
   0011 through 0013. Start the upgraded Registry first so its startup runs Alembic,
   then start the upgraded verification worker. An old worker cannot participate
   in the new lease protocol. The new worker can recover old in-progress attempts
   after their configured lease window.
3. Leave publication disabled until a supported client has resumed an existing
   transfer and restored a completed one. Check that old Registry transfer IDs,
   project codes, and invitations still resolve. Record the immutable manifest
   digest before and after the change for a representative transfer.

New clients use 64-bit public project IDs and full UUIDv7 transfer IDs. Existing
v3 clients continue to use project codes and existing transfers retain their
original identifiers. New portable catalogs preserve the v3 source snapshot and
its Registry digest.

## Publish and verify a pilot

Choose a disk root or an unused SeaweedFS prefix, and plan enough capacity to
keep both incoming and reconstructed data through the pilot. Check a packed
collection with many small files and a dataset with large standalone files.
Publication is opt-in and processes eligible completed transfers. To limit a
pilot to approved datasets, use a restored and scoped test stack before enabling
the worker for an existing instance.

Start the optional worker using the documented Compose profile. Monitor
publication separately from verification. A published disk generation can be
checked using `courier dataset verify <folder>`. For SeaweedFS, authorize the
logical files and metadata via the Registry, reconstruct the portable layout
from those responses, and run the same verification command. Compare the
inventory digest and per-file bytes across both storage backends.
[Registry materialized dataset setup](../apps/data-registry/README.md#materialized-datasets)

## Resume, recovery, and rollback

Use the same headless workspace to resume after a process exit. Retain its
protected credentials with the workspace's SQLite transfer state. Restoring one
without the other can prevent access to the originating Registry session.
A transfer reaches `complete` after independent Registry verification.
Publication is confirmed when its backend status is `published`.

If publication fails, fix the backend and retry the job. To back out of a pilot,
stop the publication worker and keep serving downloads through the original v3
plans. Retain committed generations through the agreed retention window. Before
removing unreferenced data, stop publication workers and compare disk folders or
S3 prefixes against committed publication references. Restoring an older
database snapshot discards new Registry state, so coordinate recovery against the
corresponding storage snapshot and record which transfers arrived afterwards.

## Compatibility checks

- Supported v3 storage inputs include standalone logical files and Courier packs.
  Clients can restore an existing v3 export without a publication worker.
- The native SDK smoke tests exercise the same portable verification fixture in
  Python and R. The SDK workflow builds and installs packages on Linux, macOS,
  and Windows. The live PostgreSQL and SeaweedFS round trip is separate from
  these package checks.
- An isolated native stack can run the ignored
  `live_portable` CLI integration with synthetic upload and download
  invitations. The R SDK also includes an opt-in multi-process resume test.
  [Registry test setup](../apps/data-registry/README.md) · [R SDK test setup](../sdk/r/README.md)
