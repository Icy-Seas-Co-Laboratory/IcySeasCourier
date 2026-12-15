# Courier portable dataset folder v1

A portable folder contains independently verified logical files and the metadata needed to verify them again. The same folder can be represented by native directories or by objects keyed by relative path.

```text
manifest.json
files.jsonl
data/<original relative paths>
provenance/source-manifest-v3.json
provenance/receipt.json
provenance/events.jsonl
```

## Manifest and inventory

`manifest.json` has `schema` equal to `icy-seas-courier-dataset` and `version` equal to `1`. It records `project`, `source_name`, and `source_transfer_id` from the v3 input, plus `file_count` and `original_bytes`. It carries the SHA-256 of the inventory as `inventory_sha256`. In v1, `dataset_id` is the same lowercase hexadecimal value.

`files.jsonl` is UTF-8 with one compact JSON object per file and a single LF after every row. Rows are ordered by their relative path in ascending lexicographic order by UTF-8 bytes. The object keys appear in the order `digest`, `mtime`, `path`, `size`. Within `digest`, the keys appear in the order `algorithm`, `value`. JSON uses no insignificant whitespace or escapes for ordinary non-ASCII characters. The size is a nonnegative integer byte count. Record the source manifest's RFC 3339 timestamp spelling exactly, including time zone offset and fractional seconds. The inventory performs no timezone normalization. Equivalent timestamps spelled differently can therefore have different inventory digests.

```json
{"digest":{"algorithm":"sha256","value":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"},"mtime":"2026-12-15T12:34:56.123456Z","path":"casts/empty.csv","size":0}
```

Paths are relative to `data/` and use forward slashes. Reject empty components, `.`, `..`, backslashes, colons, NUL, and duplicate paths. Retain the v3 algorithm and digest value for each file. Transfer IDs, transport objects, and pack membership are outside the inventory, so a new transfer or packing plan preserves the inventory hash when the logical rows match.

## Provenance

`source-manifest-v3.json` stores the v3 input as compact JSON. The folder manifest's `source_manifest_sha256` hashes the exact bytes of that local snapshot. When available, `registry_manifest_sha256` separately records the digest reported by the Registry.

`receipt.json` records the dataset ID, inventory digest, source snapshot digest, verification time, and file and byte totals. `events.jsonl` records the local restoration event with its time, source transfer ID, and file count. Both belong to the committed snapshot. The receipt's `events_sha256` hashes the exact event file bytes including the final LF.

## Verification

Check the manifest version, recorded digests and totals, exact inventory encoding, archived source manifest, receipt, and event file. Verify the size and recorded digest of every listed file under `data/`, and reject unlisted files and symbolic links. Publish the folder after verification succeeds and the staging data is ready to commit.
