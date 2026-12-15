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

courier_path <- function(path, name) {
    if (!is.character(path) || length(path) != 1L || is.na(path) || !nzchar(path)) {
        stop(sprintf("%s must be a non-empty path", name), call. = FALSE)
    }
    enc2utf8(path.expand(path))
}

courier_request <- function(...) {
    request <- as.character(jsonlite::toJSON(list(...), auto_unbox = TRUE))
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
