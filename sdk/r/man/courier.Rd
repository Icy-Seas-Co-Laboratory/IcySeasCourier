\name{courier}
\alias{courier_inspect}
\alias{courier_verify}
\alias{courier_restore}
\title{Inspect, verify, or restore a Courier dataset}
\usage{
courier_inspect(path)
courier_verify(path)
courier_restore(transport, destination)
}
\arguments{
  \item{path}{Path to a portable Courier dataset folder.}
  \item{transport}{Path to a Courier v3 archive containing the transfer
    manifest and its transport objects.}
  \item{destination}{Path where the restored portable dataset will be published.}
}
\description{
Inspect reads a portable dataset's manifest. Verify checks its inventory,
evidence, and materialized files. Restore reconstructs and verifies a Courier
v3 transport archive and publishes it as a portable dataset folder.
}
\value{
A named list with the dataset manifest returned by the Courier engine.
Large integers can be returned as decimal strings to preserve precision.
Engine failures raise a \code{courier_error} condition with \code{kind} and
\code{message} fields.
}
