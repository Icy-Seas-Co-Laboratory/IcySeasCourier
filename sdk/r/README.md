# Courier for R

Install from a Courier checkout with R, jsonlite, a C compiler for R, and the
Rust toolchain. From the repository root run:

```sh
R CMD INSTALL sdk/r
```

When installing a source bundle outside the checkout, set `COURIER_WORKSPACE`
to the checkout path or set `COURIER_FFI_LIBRARY` to a `courier-ffi` shared
library built for your operating system and R architecture. Installation puts
that library inside the R package.

```r
library(courier)
info <- courier_inspect("received-dataset")
verified <- courier_verify("received-dataset")
restored <- courier_restore("transport-archive", "restored-dataset")
```

Each call uses the Courier Rust library in the R process. Engine errors raise
an R condition of class `courier_error` with a `kind` field. Package
installation requires a native library. See the
[portable dataset specification](../../schemas/portable-dataset-v1.md) for the
on-disk format.

## Resumable uploads

Connect a local workspace to a Registry with an upload invitation, then prepare
a source folder and start the upload.

```r
workspace <- "~/courier-work"
connection <- courier_connect(
    workspace,
    Sys.getenv("COURIER_REGISTRY_URL"),
    Sys.getenv("COURIER_UPLOAD_INVITATION")
)
project <- connection$projects[[1]]
project_ref <- if (is.null(project$project_id)) project$project_code else project$project_id
transfer <- courier_prepare(workspace, "survey-data", project_ref)
transfer <- courier_resume(workspace, transfer$transfer_id, stop_after_parts = 1L)
```

Keep the source files and workspace available. In a later R process, pass the
same workspace and the returned transfer ID to `courier_resume()` to continue.
Use `courier_status(workspace, transfer_id)` to read locally recorded progress
or pass `refresh = TRUE` to request current Registry status. Progress includes
`confirmed_bytes` and `total_bytes`. Independent Registry verification marks
the transfer complete. Keep the workspace private to the account running
Courier. Connection results contain project information without session tokens.

To exercise the upload integration, provide a development Registry URL in
`COURIER_R_TEST_REGISTRY` and a test upload invitation in
`COURIER_R_TEST_INVITATION`. Run `Rscript --vanilla sdk/r/tests/headless.R`
after installing the package. The test pauses and resumes a synthetic
multipart transfer across R processes. Set `COURIER_R_TEST_PYTHON` to an
interpreter with the matching Courier Python wheel installed to resume in
Python and check Registry verification in R.
