.courier_state <- new.env(parent = emptyenv())

courier_library <- function() {
    if (is.null(.courier_state$handle)) {
        name <- if (.Platform$OS.type == "windows") {
            "courier_ffi.dll"
        } else if (Sys.info()[["sysname"]] == "Darwin") {
            "libcourier_ffi.dylib"
        } else {
            "libcourier_ffi.so"
        }
        path <- system.file("ffi", name, package = "courier", mustWork = TRUE)
        .courier_state$handle <- .Call(courier_ffi_open, enc2utf8(path))
    }
    .courier_state$handle
}

courier_string <- function(value, name, type = "string", allow_empty = FALSE) {
    if (!is.character(value) || length(value) != 1L || is.na(value) ||
        (!allow_empty && !nzchar(value))) {
        expected <- if (allow_empty) paste("a", type) else paste("a non-empty", type)
        stop(sprintf("%s must be %s", name, expected), call. = FALSE)
    }
    enc2utf8(value)
}

courier_path <- function(path, name) {
    enc2utf8(path.expand(courier_string(path, name, "path")))
}

courier_request <- function(...) {
    request <- as.character(jsonlite::toJSON(list(...), auto_unbox = TRUE, null = "null"))
    response <- .Call(courier_ffi_request, courier_library(), enc2utf8(request))
    parsed <- jsonlite::fromJSON(response, simplifyVector = FALSE, bigint_as_char = TRUE)
    if (isTRUE(parsed$ok)) {
        return(parsed$value)
    }
    stop(structure(
        list(message = parsed$error$message, call = NULL, kind = parsed$error$kind),
        class = c("courier_error", "error", "condition")
    ))
}

courier_inspect <- function(path) {
    courier_request(operation = "inspect", path = courier_path(path, "path"))
}

courier_verify <- function(path) {
    courier_request(operation = "verify", path = courier_path(path, "path"))
}

courier_restore <- function(transport, destination) {
    courier_request(
        operation = "restore",
        transport = courier_path(transport, "transport"),
        destination = courier_path(destination, "destination")
    )
}

courier_connect <- function(workspace, registry, invitation) {
    courier_request(
        operation = "connect",
        workspace = courier_path(workspace, "workspace"),
        registry = courier_string(registry, "registry"),
        invitation = courier_string(invitation, "invitation", allow_empty = TRUE)
    )
}

courier_prepare <- function(workspace, source, project) {
    courier_request(
        operation = "prepare",
        workspace = courier_path(workspace, "workspace"),
        source = courier_path(source, "source"),
        project = courier_string(project, "project")
    )
}

courier_resume <- function(workspace, transfer_id, stop_after_parts = NULL) {
    if (!is.null(stop_after_parts)) {
        if (!is.numeric(stop_after_parts) || is.complex(stop_after_parts) ||
            length(stop_after_parts) != 1L || !is.finite(stop_after_parts) ||
            stop_after_parts < 1 || stop_after_parts > .Machine$integer.max ||
            stop_after_parts != floor(stop_after_parts)) {
            stop("stop_after_parts must be a positive integer or NULL", call. = FALSE)
        }
        stop_after_parts <- as.integer(stop_after_parts)
    }
    courier_request(
        operation = "resume",
        workspace = courier_path(workspace, "workspace"),
        transfer_id = courier_string(transfer_id, "transfer_id"),
        stop_after_parts = stop_after_parts
    )
}

courier_status <- function(workspace, transfer_id, refresh = FALSE) {
    if (!is.logical(refresh) || length(refresh) != 1L || is.na(refresh)) {
        stop("refresh must be TRUE or FALSE", call. = FALSE)
    }
    courier_request(
        operation = "status",
        workspace = courier_path(workspace, "workspace"),
        transfer_id = courier_string(transfer_id, "transfer_id"),
        refresh = refresh
    )
}
