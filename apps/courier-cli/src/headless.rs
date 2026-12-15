use std::{
    env,
    path::{Path, PathBuf},
};

use anyhow::{Context, Result};
use clap::Subcommand;
use courier_registry::{headless, upload::UploadStatus};
use uuid::Uuid;

#[derive(Subcommand)]
pub enum Command {
    /// Connect using a project invitation from COURIER_UPLOAD_INVITATION.
    Connect {
        #[arg(long)]
        registry: String,
    },
    /// Inventory a source and persist a transfer ID.
    Prepare {
        source: PathBuf,
        #[arg(long)]
        project: String,
    },
    /// Upload or resume a prepared transfer.
    Resume {
        transfer_id: Uuid,
        /// Pause after this many newly confirmed parts.
        #[arg(long)]
        stop_after_parts: Option<u64>,
    },
    /// Show committed progress and optionally refresh Registry verification.
    Status {
        transfer_id: Uuid,
        #[arg(long)]
        refresh: bool,
    },
}

pub async fn run(workspace: &Path, command: &Command, json: bool) -> Result<()> {
    let status = match command {
        Command::Connect { registry } => {
            let invitation = env::var("COURIER_UPLOAD_INVITATION").unwrap_or_default();
            let connected = headless::connect(workspace, registry, &invitation).await?;
            if json {
                println!("{}", serde_json::to_string(&connected)?);
            } else {
                println!("Connected to {}", connected.registry);
                for project in connected.projects {
                    let reference = project
                        .project_id
                        .as_deref()
                        .unwrap_or(&project.project_code);
                    println!("{reference}  {}", project.name);
                }
            }
            return Ok(());
        }
        Command::Prepare { source, project } => {
            headless::prepare(workspace, source, project).await?
        }
        Command::Resume {
            transfer_id,
            stop_after_parts,
        } => headless::resume(workspace, *transfer_id, *stop_after_parts).await?,
        Command::Status {
            transfer_id,
            refresh,
        } => headless::status(workspace, *transfer_id, *refresh).await?,
    };
    print_status(&status, json)
}

fn print_status(status: &UploadStatus, json: bool) -> Result<()> {
    if json {
        println!(
            "{}",
            serde_json::to_string(status).context("serialize transfer status")?
        );
    } else {
        println!(
            "{}  {}  {} / {} bytes confirmed",
            status.transfer_id, status.status, status.confirmed_bytes, status.total_bytes
        );
        if let Some(id) = &status.server_transfer_id {
            println!("Registry transfer {id}");
        }
    }
    Ok(())
}
