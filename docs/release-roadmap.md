# Courier release roadmap

Draft for discussion, December 15, 2026. Baseline is Courier 0.4.1 at `2bbf888`. Version numbers are proposed milestones.

## Transfer engine first

Courier is a data transfer engine. Its core workflow inventories a source folder, transfers its contents, resumes after interruption, and restores independently verified files with their paths, metadata, digests, and transfer evidence.

Make the committed dataset a portable folder. Store it as native directories on disk or as individual logical objects in SeaweedFS. Keep S3 multipart and bounded packs available for transport. When intake arrives as a pack, reconstruct it into individual files before publishing the new representation.

Give the CLI, Tauri desktop, Python, and R one Rust engine API for the transfer lifecycle. The Registry owns server-side authorization, transfer records, and independent verification. Each client uses the same transfer state, recovery rules, and integrity checks through that API.

## Starting point

| Area | Courier 0.4.1 | Architecture work |
| --- | --- | --- |
| Dataset format | Manifest v3 preserves paths, sizes, timestamps, digests, and transport membership together. Registry-side export already writes reconstructed files, the manifest, and a retrieval receipt. | Specify a versioned folder and logical inventory. Preserve original v3 evidence on import. |
| Storage | SeaweedFS stores standalone transport objects and compressed packs. The Registry can reconstruct both, and its browser can open files inside packs. | Make reconstructed files the durable published representation. Implement a raw-disk adapter and a SeaweedFS adapter against the same contract. |
| Engine and applications | Shared Rust crates handle inventory, packing, Registry access, and multipart. The CLI and Tauri each implement parts of the restore workflow. The Registry has a separate server-side verifier. | Move shared client orchestration into a reusable Rust API. Keep independent server verification and prove interoperability with the same fixtures. |
| Verification | The Registry verifies logical bytes after upload. Its worker can strand an exhausted retry or an abandoned final claim, and a stale worker can still write a result. | Fix recovery and claim ownership as part of the publication work so an interrupted materialization cannot publish inconsistent state. |

Sources for the baseline include the [architecture](architecture.md), [v3 schema rules](../schemas/README.md), [Registry export](../apps/data-registry/data_registry/retrieve.py), [storage adapter](../apps/data-registry/data_registry/storage.py), [verification](../apps/data-registry/data_registry/verification.py), [CLI restore](../apps/courier-cli/src/retrieve.rs), and [desktop commands](../apps/courier-desktop/src-tauri/src/lib.rs).

## Project, transfer, and user identity

| Entity | Proposed identity | Display and use |
| --- | --- | --- |
| Project | Stable 64-bit `project_id` derived from UUIDv4 random bits and encoded as 16 lowercase hexadecimal characters. Keep the full UUID as the Registry's relational key. | Store a full project name and a short project name. Both are editable labels. Use the 64-bit ID in new API requests and portable folders. Retire project codes such as `P26014` from new records. |
| Transfer | Full UUIDv7 assigned when the Registry accepts a new transfer. Use the canonical UUID in the API, manifests, logs, and resume state. | Show a short suffix in dense views and offer the full value for copying or sharing. Match IDs using the full value. |
| User | Full UUIDv4 assigned to the Courier account. Use it for project membership, ownership, and audit attribution. | Show the user-selected display name and expose the UUID in account and identity details. The user can change their display name independently of their UUID. |

Prefer 64 random bits over 48 for project IDs. Enforce uniqueness when allocating them, including when importing into another Registry. Report a conflict if the same public ID refers to two different project UUIDs. Serialize short project IDs as strings across Rust, Python, R, and JSON so leading zeros and all 64 bits survive a round trip. UUIDv7 starts with a 48-bit timestamp, so truncating its leading characters would discard much of the uniqueness available in the full identifier. [RFC 9562](https://www.rfc-editor.org/rfc/rfc9562.html#section-5.7)

A transfer ID identifies one registered transfer. The folder contract can carry a separate dataset ID and logical digest for a dataset that moves through multiple transfers or storage representations.

Assign short project IDs to existing project UUIDs through an additive migration. Keep existing project codes and transfer IDs resolvable as compatibility references for v3 clients, invitations, and saved client state. Use a versioned API and manifest for the new IDs and preserve original v3 manifests and digests. Once clients have migrated, require project IDs for new writes. Keep historical guest activity linked to its invitation or session, and link authenticated accounts to their identity provider separately from display names.

## Dataset folder contract

Proposed layout for a committed dataset. The directory names identify the project and dataset, while the transfer ID and originating endpoint are recorded in provenance.

```text
<project-id>/<dataset-id>/
├── manifest.json
├── files.jsonl
├── data/
│   └── <original relative paths>
└── provenance/
    ├── receipt.json
    ├── events.jsonl
    └── source-manifest-v3.json
```

- `manifest.json` carries the folder format version, dataset identity, inventory digest, and optional namespaced scientific and source metadata. User-supplied metadata files keep their original paths under `data/` like any other input file.
- `files.jsonl` records each path, byte length, original modification time, and algorithm-tagged digest. It is the authoritative per-file record. Store timestamps in the inventory even when the backend provides its own write timestamp. Specify canonical ordering and encoding, timestamp precision, portable path and collision rules, and which fields contribute to the logical digest before freezing the format.
- `receipt.json` binds the committed inventory to the verification result and records who or what verified it and when. `events.jsonl` is a portable snapshot of provenance through publication. Later delivery and audit events remain independently recorded and can be exported with their own receipts. Restrict exported events to explicitly selected fields. Keep credentials, signed URLs, local absolute paths, and raw diagnostic logs out of the portable folder.
- Include `source-manifest-v3.json` for v3 imports and record its Registry digest. A transport manifest, pack membership, object keys, and adapter indexes belong to transfer or storage records. The logical digest stays stable when the same inventory moves between backends or is repacked. Preserve historical digest algorithms and calculate any new digest from verified logical bytes.

## Publication and storage adapters

The publication workflow reads v3 standalone objects or pack members, validates paths, and checks logical size and digest while writing to private staging. Verify the completed inventory and publish a receipt only when every file is durable. Retrying the same dataset and inventory is idempotent. An existing dataset with a different inventory is a conflict. Record storage and delivery status independently from the existing transfer verification status so upgraded clients can distinguish a verified transfer from a published folder.

| Adapter | Physical representation | Commit and read behavior |
| --- | --- | --- |
| **Raw disk** | Native folders and files beneath a configured root. | Stage on the same filesystem outside the published tree. Durably write the files and commit with an atomic, no-clobber publication step. Apply the destination's path rules before writing. |
| **SeaweedFS** | An S3 object per logical file and per manifest or evidence file under a dedicated storage prefix. | Write to a private, immutable generation prefix. Publish it through a durable Registry reference that readers resolve before issuing per-file URLs. Retain the old reference through migration and reconcile abandoned staging and successful commits after a restart. |

Keep the adapter interface limited to the operations publication and reading need, including staged writes, file reads, commit, and recovery. The raw-disk adapter describes storage on the receiving host. The existing upload protocol can feed either storage adapter through the receiving service. Support downloads through the matching representation plan during the transition. Measure SeaweedFS capacity and request volume with a representative small-file collection before changing retention defaults.

## Engine, API, and bindings

- **Shared Rust API.** Extract the shared restore workflow from the CLI and desktop first, then bring upload orchestration behind the same library boundary. Expose inventory, upload, resume, verify, restore, and status with typed requests, results, progress, and errors. Keep SQLite, multipart, pack encoding, and retry mechanics behind the API. Give the applications ownership of presentation, native dialogs, and credential integration.
- **Python and R libraries.** Deliver both as release milestones. Start each binding with the shared inspect, verify, and restore operations on folders, then add authorized upload and resume against the same endpoint API. Build actual library bindings around Rust and keep the public Python and R methods idiomatic. Test installed artifacts on the supported platform matrix and run the same conformance fixtures in each language.
- **Endpoint API.** Version the contract separately from the folder format. Cover capabilities, project-scoped dataset inventory, verified file reads, and transfer status. The Registry authorizes I/O and verifies independently of client reports. Existing v3 clients keep their current entry points throughout the rollout.

## Release sequence

| Milestone | Ship | Release gate |
| --- | --- | --- |
| **0.5 · Shared restore and disk** | Draft the folder specification and fixtures. Refactor the existing v3 restore flow into the shared Rust API, add the disk writer, and export a versioned folder with inventory, metadata, events, and receipt. Preserve the current CLI path through a compatibility option or entry point. | Run an existing S3 multipart upload, interrupt and resume it, then verify and restore it to disk through the shared Rust restore API. CLI and desktop produce equivalent folders from the same v3 fixtures. A changed source or corrupt payload fails verification or recovery, and a crash or disk-full error during restore leaves the final folder unpublished. |
| **0.6 · Materialized server storage** | Add SeaweedFS publication and verified file reads. Wire both storage adapters into the receiving pipeline. Add renewable verification claims, stale-worker fencing, and recovery after attempt exhaustion. Begin by materializing a representative v3 dataset on both backends. | Both adapters produce identical logical inventories and file digests. PostgreSQL tests exercise worker reassignment and crash recovery around commit. Readers see a complete generation, and older clients can still retrieve the original v3 representation. |
| **0.7 · Engine API and Python/R preview** | Ship installable Python and R bindings for inspect, verify, and restore. Move shared application workflows onto the Rust API and document the endpoint API and error model. | Test fresh Python and R installs and a common fixture suite alongside CLI and desktop. Verify identical integrity failures, cancellation, and restore results. |
| **0.8 · Headless transfer parity** | Add upload, resume, status, and progress in both libraries through the same Rust engine. Publish supported versions and a v3 migration runbook. | An interrupted upload can resume through the same library with preserved state. Cross-client results agree, and upgraded endpoints still serve retained v3 datasets. |

The first implementation slice is a v3 pack plus one standalone object restored through the shared Rust API into the proposed folder on disk. Use the same dataset to test the first round trip from source inventory through an interrupted upload to verified restoration. Then run it through SeaweedFS publication and both SDKs. Start the API design and Python/R packaging prototypes during 0.5 so future callers can exercise the interfaces early.

Before freezing the new ID fields, test project and user renames, duplicate display names, short-ID collisions, leading-zero round trips, and UUIDv7 creation. Verify that an older client can resume a transfer and use a saved invitation after the Registry adds the new project IDs.

## Migration and later releases

Roll out publication alongside the existing incoming namespace. Compare reconstructed inventories, byte counts, and digests with the original verification evidence. Retain v3 packages and their download plans during migration. Switch readers by project after a restore rehearsal and capacity check, and remove redundant intake copies only under an explicit retention policy.

Use the [v3 dataset migration runbook](dataset-migration.md) for the deployment order, verification checks, and rollback procedure.

Follow with project-scoped delivery to plankline-7 and read-only shares over published folders. Schedule OIDC, Gateway discovery, and independently managed endpoints after the storage and engine contracts have stabilized. The actual plankline-7 storage capacity, SeaweedFS behavior under the expected file count, and multi-worker PostgreSQL recovery still need live validation.
