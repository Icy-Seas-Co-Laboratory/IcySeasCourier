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
