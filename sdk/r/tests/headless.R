library(courier)

stopifnot(
    inherits(try(courier_connect(tempdir(), "", "example"), silent = TRUE), "try-error"),
    inherits(try(courier_prepare(tempdir(), tempdir(), NA_character_), silent = TRUE), "try-error"),
    inherits(try(courier_resume(tempdir(), "example", 1.5), silent = TRUE), "try-error"),
    inherits(try(courier_status(tempdir(), "example", refresh = NA), silent = TRUE), "try-error")
)

local({
    registry <- Sys.getenv("COURIER_R_TEST_REGISTRY")
    invitation <- Sys.getenv("COURIER_R_TEST_INVITATION")
    if (!nzchar(registry) || !nzchar(invitation)) {
        return(invisible(NULL))
    }

    root <- tempfile("courier-r-headless-")
    dir.create(root)
    on.exit(unlink(root, recursive = TRUE))
    source <- file.path(root, "source")
    workspace <- file.path(root, "workspace")
    dir.create(source)
    target <- file(file.path(source, "image.bin"), "wb")
    seek(target, where = 33 * 1024^2 - 1, rw = "write")
    writeBin(as.raw(0), target)
    close(target)

    connection <- courier_connect(workspace, registry, invitation)
    Sys.unsetenv("COURIER_R_TEST_INVITATION")
    project <- connection$projects[[1]]
    reference <- if (is.null(project$project_id)) project$project_code else project$project_id
    transfer <- courier_prepare(workspace, source, reference)
    transfer_id <- transfer$transfer_id
    stopifnot(as.numeric(transfer$total_bytes) == 33 * 1024^2)

    resume_script <- file.path(root, "resume.R")
    writeLines(c(
        "args <- commandArgs(trailingOnly = TRUE)",
        "library(courier, lib.loc = args[[1]])",
        "if (length(args) == 4L) {",
        "    output <- courier_resume(args[[2]], args[[3]], stop_after_parts = as.integer(args[[4]]))",
        "} else {",
        "    output <- courier_resume(args[[2]], args[[3]])",
        "}",
        "cat(jsonlite::toJSON(output, auto_unbox = TRUE))"
    ), resume_script)
    child_args <- c(
        "--vanilla", resume_script, dirname(system.file(package = "courier")),
        workspace, transfer_id
    )
    child <- function(command, arguments) {
        result <- suppressWarnings(system2(
            command, shQuote(arguments),
            stdout = TRUE, stderr = TRUE
        ))
        if (!is.null(attr(result, "status"))) {
            stop("The isolated upload process failed", call. = FALSE)
        }
        jsonlite::fromJSON(result, simplifyVector = FALSE, bigint_as_char = TRUE)
    }

    rscript <- file.path(R.home("bin"), "Rscript")
    paused <- child(rscript, c(child_args, "1"))
    stopifnot(
        identical(paused$transfer_id, transfer_id),
        identical(paused$status, "paused"),
        as.numeric(paused$confirmed_bytes) > 0,
        as.numeric(paused$confirmed_bytes) < as.numeric(paused$total_bytes)
    )
    python <- Sys.getenv("COURIER_R_TEST_PYTHON")
    resumed <- if (nzchar(python)) {
        python_script <- file.path(root, "resume.py")
        writeLines(c(
            "import json, sys",
            "from dataclasses import asdict",
            "from icyseas_courier import resume, status",
            "workspace, transfer, confirmed = sys.argv[1:]",
            "assert status(workspace, transfer).confirmed_bytes == int(confirmed)",
            "print(json.dumps(asdict(resume(workspace, transfer))))"
        ), python_script)
        confirmed <- format(as.numeric(paused$confirmed_bytes), scientific = FALSE)
        child(python, c(python_script, workspace, transfer_id, confirmed))
    } else {
        child(rscript, child_args)
    }
    stopifnot(
        identical(resumed$server_transfer_id, paused$server_transfer_id),
        as.numeric(resumed$confirmed_bytes) == as.numeric(resumed$total_bytes)
    )
    deadline <- Sys.time() + 30
    repeat {
        state <- courier_status(workspace, transfer_id, refresh = TRUE)
        if (identical(state$status, "complete")) {
            break
        }
        stopifnot(!identical(state$status, "failed"), Sys.time() < deadline)
        Sys.sleep(0.25)
    }
})
