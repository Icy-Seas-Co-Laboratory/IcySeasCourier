library(courier)

local({
    root <- tempfile("courier-r-")
    dir.create(root)
    on.exit(unlink(root, recursive = TRUE))
    transport <- file.path(root, "transport")
    dir.create(transport)

    object_id <- "c5ad9c9a-85de-46cb-bdba-3a5d6a159c16"
    path <- "casts/d\u00e9ploiement.csv"
    payload <- charToRaw("12,34,56\n")
    manifest <- list(
        schema = "icy-seas-transfer-manifest",
        version = 3L,
        project = "P26014",
        transfer_id = "ISC-TR-R-SDK",
        source = list(name = "casts"),
        files = list(list(
            path = path,
            size = length(payload),
            mtime = "2026-12-15T12:34:56.123456Z",
            digest = list(
                algorithm = "sha256",
                value = "522d410b13d8efe05b39d46d30044a9189bf642feae93900f2f157f401c899f3"
            ),
            transport = list(object_id = object_id, member_index = 0L)
        ))
    )
    writeBin(payload, file.path(transport, paste0(object_id, ".payload")))
    writeLines(
        enc2utf8(as.character(jsonlite::toJSON(manifest, auto_unbox = TRUE))),
        file.path(transport, "manifest.json"),
        useBytes = TRUE
    )

    destination <- file.path(root, "restored")
    restored <- courier_restore(transport, destination)
    restored_file <- file.path(destination, "data", path)
    stopifnot(
        restored$file_count == 1,
        restored$inventory_sha256 == "8b2dd42fa69fff5256fcb568c228b285b64ebd1f53352c503d5f01ea73d5c5f3",
        restored$source_transfer_id == manifest$transfer_id,
        identical(readBin(restored_file, "raw", n = length(payload)), payload),
        identical(courier_inspect(destination), restored),
        identical(courier_verify(destination), restored),
        identical(courier_restore(transport, destination), restored)
    )

    writeBin(charToRaw("changed"), restored_file)
    mismatch <- tryCatch(courier_verify(destination), courier_error = identity)
    stopifnot(
        identical(courier_inspect(destination), restored),
        inherits(mismatch, "courier_error"),
        identical(mismatch$kind, "integrity")
    )
    missing <- tryCatch(courier_inspect(file.path(root, "missing")), courier_error = identity)
    stopifnot(inherits(missing, "courier_error"), identical(missing$kind, "not_found"))
})
