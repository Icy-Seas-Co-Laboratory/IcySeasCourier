\name{courier-transfer}
\alias{courier_connect}
\alias{courier_prepare}
\alias{courier_resume}
\alias{courier_status}
\title{Prepare, resume, and monitor Courier transfers}
\usage{
courier_connect(workspace, registry, invitation)
courier_prepare(workspace, source, project)
courier_resume(workspace, transfer_id, stop_after_parts = NULL)
courier_status(workspace, transfer_id, refresh = FALSE)
}
\arguments{
  \item{workspace}{Local directory that holds Courier transfer state. Use
    the same private workspace in each process that opens this transfer.}
  \item{registry}{URL of the Courier Data Registry.}
  \item{invitation}{A Registry upload invitation, or an empty string when
    reconnecting an existing workspace.}
  \item{source}{Path to the dataset's source directory.}
  \item{project}{Authorized project ID or a legacy project code.}
  \item{transfer_id}{Local transfer ID returned by preparation.}
  \item{stop_after_parts}{Optional positive integer that pauses this run
    after the given number of newly accepted parts.}
  \item{refresh}{Logical value. Request the latest Registry status when
    \code{TRUE}.}
}
\description{
Connect exchanges an invitation and opens a workspace. Prepare inventories a
source directory. Resume starts or continues that transfer from accepted
multipart state. Status reports confirmed progress and verification state.
}
\value{
Connect returns a named list with the authorized projects and optional user
information. Prepare, resume, and status return named lists with the local
transfer ID, Registry transfer ID when available, status, confirmed bytes, and
total bytes. Large byte counts can be returned as decimal strings. Engine
failures raise a \code{courier_error} condition with \code{kind} and
\code{message} fields.
}
