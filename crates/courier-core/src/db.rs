use std::path::Path;

use chrono::{DateTime, Utc};
use rusqlite::{Connection, OpenFlags, OptionalExtension, params};
use uuid::Uuid;

use crate::{
    CourierError, FileRecord, PartRecord, RegistrySessionRecord, Result, Transfer,
    TransferFileProgress, TransferFileProgressPage, TransportMemberRecord, TransportObjectKind,
    TransportObjectRecord, model::TransferStatus,
};

pub struct TransferStore {
    conn: Connection,
}

impl TransferStore {
    /// Runs SQLite's full structural check without applying schema migrations.
    pub fn integrity_check(path: impl AsRef<Path>) -> Result<Vec<String>> {
        let conn = Connection::open(path)?;
        let mut statement = conn.prepare("PRAGMA integrity_check")?;
        let rows = statement.query_map([], |row| row.get(0))?;
        rows.collect::<std::result::Result<Vec<String>, _>>()
            .map_err(Into::into)
    }

    pub fn open(path: impl AsRef<Path>) -> Result<Self> {
        let conn = Connection::open(path)?;
        conn.pragma_update(None, "journal_mode", "WAL")?;
        conn.pragma_update(None, "foreign_keys", "ON")?;
        let store = Self { conn };
        store.migrate()?;
        Ok(store)
    }

    /// Observe existing state without running migrations or requesting a write lock.
    pub fn open_read_only(path: impl AsRef<Path>) -> Result<Self> {
        let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        Ok(Self { conn })
    }

    pub fn open_in_memory() -> Result<Self> {
        let store = Self {
            conn: Connection::open_in_memory()?,
        };
        store.conn.pragma_update(None, "foreign_keys", "ON")?;
        store.migrate()?;
        Ok(store)
    }

    fn migrate(&self) -> Result<()> {
        self.conn
            .execute_batch(include_str!("../migrations/001_initial.sql"))?;
        let version: i64 = self.conn.query_row(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations",
            [],
            |row| row.get(0),
        )?;
        if version < 2 {
            self.conn
                .execute_batch(include_str!("../migrations/002_upload_sessions.sql"))?;
        }
        if version < 3 {
            self.conn
                .execute_batch(include_str!("../migrations/003_registry_state.sql"))?;
        }
        if version < 4 {
            self.conn.execute_batch(include_str!(
                "../migrations/004_registry_secrets_external.sql"
            ))?;
        }
        if version < 5 {
            self.conn
                .execute_batch(include_str!("../migrations/005_hash_algorithm.sql"))?;
        }
        if version < 6 {
            self.conn
                .execute_batch(include_str!("../migrations/006_manifest_version.sql"))?;
        }
        if version < 7 {
            self.conn
                .execute_batch(include_str!("../migrations/007_transport_objects.sql"))?;
        }
        if version < 8 {
            self.conn
                .execute_batch(include_str!("../migrations/008_manifest_v3_only.sql"))?;
        }
        if version < 9 {
            self.conn
                .execute_batch(include_str!("../migrations/009_registry_endpoints.sql"))?;
        }
        if version < 10 {
            self.conn.execute_batch(include_str!(
                "../migrations/010_scoped_registry_sessions.sql"
            ))?;
        }
        if version < 11 {
            self.conn.execute_batch(include_str!(
                "../migrations/011_immutable_manifest_snapshot.sql"
            ))?;
        }
        if version < 12 {
            self.conn
                .execute_batch(include_str!("../migrations/012_transfer_events.sql"))?;
        }
        Ok(())
    }

    pub fn record_transfer_event(
        &self,
        transfer_id: Uuid,
        kind: &str,
        details: &crate::TransferEventDetails,
    ) -> Result<()> {
        self.conn.execute(
            "INSERT INTO transfer_events(id,transfer_id,occurred_at,kind,details_json) VALUES (?1,?2,?3,?4,?5)",
            params![Uuid::new_v4().to_string(), transfer_id.to_string(), Utc::now().to_rfc3339(), kind, serde_json::to_string(details)?],
        )?;
        Ok(())
    }

    pub fn pending_transfer_events(
        &self,
        transfer_id: Uuid,
        limit: usize,
    ) -> Result<Vec<crate::TransferEvent>> {
        let mut query = self.conn.prepare(
            "SELECT id,occurred_at,kind,details_json FROM transfer_events WHERE transfer_id=?1 AND synced_at IS NULL ORDER BY sequence LIMIT ?2",
        )?;
        let rows = query.query_map(params![transfer_id.to_string(), limit.min(100)], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
            ))
        })?;
        let mut events = Vec::new();
        for row in rows {
            let (id, occurred_at, kind, details) = row?;
            let payload = serde_json::json!({"id":id,"occurred_at":occurred_at,"kind":kind,"details":serde_json::from_str::<serde_json::Value>(&details)?});
            events.push(serde_json::from_value(payload)?);
        }
        Ok(events)
    }

    /// Acknowledgement retains local history and marks only this transfer's matching UUIDs.
    pub fn acknowledge_transfer_events(&self, transfer_id: Uuid, ids: &[Uuid]) -> Result<()> {
        let transaction = self.conn.unchecked_transaction()?;
        for id in ids {
            transaction.execute(
                "UPDATE transfer_events SET synced_at=?1 WHERE transfer_id=?2 AND id=?3",
                params![
                    Utc::now().to_rfc3339(),
                    transfer_id.to_string(),
                    id.to_string()
                ],
            )?;
        }
        transaction.commit()?;
        Ok(())
    }

    pub fn transfers_with_pending_events(&self, after: Option<Uuid>) -> Result<Vec<Uuid>> {
        let mut query = self.conn.prepare(
            "SELECT id FROM transfers WHERE server_transfer_id IS NOT NULL AND id > ?1 AND EXISTS (SELECT 1 FROM transfer_events WHERE transfer_id=transfers.id AND synced_at IS NULL) ORDER BY id LIMIT 20",
        )?;
        let ids = query.query_map(
            [after.map(|id| id.to_string()).unwrap_or_default()],
            |row| row.get::<_, String>(0),
        )?;
        ids.map(|id| {
            Uuid::parse_str(&id?).map_err(|error| CourierError::Configuration(error.to_string()))
        })
        .collect()
    }

    pub fn create_transfer(&self, transfer: &Transfer) -> Result<()> {
        self.conn.execute("INSERT INTO transfers (id, server_transfer_id, project_id, source_root, created_at, updated_at, status, file_count, original_bytes, manifest_version, registry_session_id) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)", params![transfer.id.to_string(), transfer.server_transfer_id, transfer.project_id, transfer.source_root.to_string_lossy(), transfer.created_at.to_rfc3339(), transfer.updated_at.to_rfc3339(), transfer.status.to_string(), transfer.file_count, transfer.original_bytes, transfer.manifest_version, transfer.registry_session_id])?;
        Ok(())
    }

    pub fn transition(&self, id: Uuid, next: TransferStatus) -> Result<()> {
        let current = self
            .get_transfer(id)?
            .ok_or_else(|| CourierError::TransferNotFound(id.to_string()))?;
        if !current.status.can_transition_to(next) {
            return Err(CourierError::InvalidTransition {
                from: current.status.to_string(),
                to: next.to_string(),
            });
        }
        self.conn.execute(
            "UPDATE transfers SET status=?1, updated_at=?2 WHERE id=?3",
            params![next.to_string(), Utc::now().to_rfc3339(), id.to_string()],
        )?;
        Ok(())
    }

    /// Reconciles an asynchronous Registry response without allowing a delayed response to
    /// move a transfer backward from a terminal state.
    pub fn reconcile_registry_status(&self, id: Uuid, remote: TransferStatus) -> Result<()> {
        let allowed_current = match remote {
            TransferStatus::Verifying => &[TransferStatus::Finalizing][..],
            TransferStatus::Complete | TransferStatus::Failed => {
                &[TransferStatus::Finalizing, TransferStatus::Verifying][..]
            }
            _ => &[],
        };
        let current = self
            .get_transfer(id)?
            .ok_or_else(|| CourierError::TransferNotFound(id.to_string()))?;
        if current.status == remote
            || matches!(
                current.status,
                TransferStatus::Complete | TransferStatus::Failed | TransferStatus::Cancelled
            )
        {
            return Ok(());
        }
        if !allowed_current.contains(&current.status) {
            return Err(CourierError::InvalidTransition {
                from: current.status.to_string(),
                to: remote.to_string(),
            });
        }

        let placeholders = allowed_current
            .iter()
            .map(|status| format!("'{}'", status))
            .collect::<Vec<_>>()
            .join(",");
        self.conn.execute(
            &format!(
                "UPDATE transfers SET status=?1, updated_at=?2 WHERE id=?3 AND status IN ({placeholders})"
            ),
            params![remote.to_string(), Utc::now().to_rfc3339(), id.to_string()],
        )?;
        Ok(())
    }

    pub fn replace_inventory(&mut self, transfer_id: Uuid, files: &[FileRecord]) -> Result<()> {
        let tx = self.conn.transaction()?;
        tx.execute(
            "DELETE FROM files WHERE transfer_id=?1",
            [transfer_id.to_string()],
        )?;
        let mut bytes = 0_u64;
        for file in files {
            bytes = bytes.saturating_add(file.size);
            tx.execute("INSERT INTO files (id,transfer_id,relative_path,absolute_path,size,mtime_ns,sha256,status,bytes_completed,hash_algorithm) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)", params![file.id.to_string(), transfer_id.to_string(), file.relative_path.to_string_lossy(), file.absolute_path.to_string_lossy(), file.size, file.mtime_ns, file.sha256, file.status.to_string(), file.bytes_completed, file.hash_algorithm.to_string()])?;
        }
        tx.execute(
            "UPDATE transfers SET file_count=?1, original_bytes=?2, updated_at=?3 WHERE id=?4",
            params![
                files.len() as u64,
                bytes,
                Utc::now().to_rfc3339(),
                transfer_id.to_string()
            ],
        )?;
        tx.commit()?;
        Ok(())
    }

    pub fn get_transfer(&self, id: Uuid) -> Result<Option<Transfer>> {
        self.conn.query_row("SELECT id,server_transfer_id,project_id,source_root,created_at,updated_at,status,file_count,original_bytes,manifest_version,registry_session_id FROM transfers WHERE id=?1", [id.to_string()], row_to_transfer).optional().map_err(Into::into)
    }

    pub fn manifest_snapshot(&self, id: Uuid) -> Result<Option<String>> {
        self.conn
            .query_row(
                "SELECT manifest_json FROM transfers WHERE id=?1",
                [id.to_string()],
                |row| row.get(0),
            )
            .optional()
            .map(Option::flatten)
            .map_err(Into::into)
    }

    /// Persists the first manifest generated for this transfer and always
    /// returns that original snapshot on subsequent attempts.
    pub fn ensure_manifest_snapshot(&self, id: Uuid, candidate: &str) -> Result<String> {
        self.conn.execute(
            "UPDATE transfers SET manifest_json=?1 WHERE id=?2 AND manifest_json IS NULL",
            params![candidate, id.to_string()],
        )?;
        self.manifest_snapshot(id)?
            .ok_or_else(|| CourierError::TransferNotFound(id.to_string()))
    }

    pub fn list_transfers(&self) -> Result<Vec<Transfer>> {
        let mut stmt = self.conn.prepare("SELECT id,server_transfer_id,project_id,source_root,created_at,updated_at,status,file_count,original_bytes,manifest_version,registry_session_id FROM transfers ORDER BY created_at DESC")?;
        let rows = stmt.query_map([], row_to_transfer)?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    pub fn delete_transfer(&self, id: Uuid) -> Result<bool> {
        let deleted = self
            .conn
            .execute("DELETE FROM transfers WHERE id=?1", [id.to_string()])?;
        Ok(deleted > 0)
    }

    pub fn incomplete_transfers(&self) -> Result<Vec<Transfer>> {
        Ok(self
            .list_transfers()?
            .into_iter()
            .filter(|t| {
                !matches!(
                    t.status,
                    TransferStatus::Complete | TransferStatus::Cancelled
                )
            })
            .collect())
    }

    pub fn files_for_transfer(&self, transfer_id: Uuid) -> Result<Vec<FileRecord>> {
        let mut stmt = self.conn.prepare("SELECT id,transfer_id,relative_path,absolute_path,size,mtime_ns,sha256,status,bytes_completed,hash_algorithm FROM files WHERE transfer_id=?1 ORDER BY relative_path")?;
        let rows = stmt.query_map([transfer_id.to_string()], row_to_file)?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    /// Count confirmed logical bytes. Compressed packs contribute their logical
    /// size only when their files are marked uploaded.
    pub fn confirmed_logical_bytes(&self, transfer_id: Uuid) -> Result<u64> {
        self.conn
            .query_row(
                "WITH confirmed AS (
                    SELECT p.object_id, SUM(p.source_length) AS bytes
                    FROM transport_parts p
                    JOIN transport_objects o ON o.id=p.object_id
                    WHERE o.transfer_id=?1 AND o.kind='file' AND p.status='complete'
                    GROUP BY p.object_id
                 )
                 SELECT COALESCE(SUM(CASE
                     WHEN f.status='uploaded' THEN f.size
                     WHEN o.kind='file' THEN MIN(f.size, COALESCE(c.bytes, 0))
                     ELSE f.bytes_completed END), 0)
                 FROM files f
                 LEFT JOIN transport_members m ON m.file_id=f.id
                 LEFT JOIN transport_objects o ON o.id=m.object_id AND o.transfer_id=f.transfer_id
                 LEFT JOIN confirmed c ON c.object_id=o.id
                 WHERE f.transfer_id=?1",
                [transfer_id.to_string()],
                |row| row.get(0),
            )
            .map_err(Into::into)
    }

    /// Returns at most 100 logical files without loading inventory or pack membership graphs.
    /// The active object is a runtime hint; confirmed bytes come only from recovery records.
    pub fn transfer_file_progress(
        &self,
        transfer_id: Uuid,
        offset: u64,
        limit: u64,
        active_object_id: Option<Uuid>,
    ) -> Result<TransferFileProgressPage> {
        let limit = limit.clamp(1, 100);
        let sql_offset = i64::try_from(offset).unwrap_or(i64::MAX);
        let total = self.conn.query_row(
            "SELECT COUNT(*) FROM files WHERE transfer_id=?1",
            [transfer_id.to_string()],
            |row| row.get(0),
        )?;
        let mut statement = self.conn.prepare(
            "WITH page AS (
                SELECT f.id,f.relative_path,f.size,f.status,o.id AS object_id,o.kind,
                       o.transport_bytes,
                       CASE WHEN o.id=?2 THEN 0 ELSE 1 END AS active_order
                FROM files f
                LEFT JOIN transport_members m ON m.file_id=f.id
                LEFT JOIN transport_objects o ON o.id=m.object_id AND o.transfer_id=f.transfer_id
                WHERE f.transfer_id=?1
                ORDER BY active_order, f.status='uploaded', f.relative_path, f.id
                LIMIT ?3 OFFSET ?4
             ), confirmed AS (
                SELECT t.object_id,SUM(t.transport_length) AS bytes
                FROM (SELECT DISTINCT object_id FROM page WHERE object_id IS NOT NULL) objects
                JOIN transport_parts t ON t.object_id=objects.object_id
                WHERE t.status='complete'
                GROUP BY t.object_id
             )
             SELECT p.id,p.relative_path,p.size,p.status,p.object_id,p.kind,p.transport_bytes,
                    COALESCE(c.bytes,0)
             FROM page p LEFT JOIN confirmed c ON c.object_id=p.object_id
             ORDER BY p.active_order,p.status='uploaded',p.relative_path,p.id",
        )?;
        let rows = statement.query_map(
            params![
                transfer_id.to_string(),
                active_object_id.map(|id| id.to_string()),
                limit,
                sql_offset
            ],
            |row| {
                let parse_id = |column| -> rusqlite::Result<Uuid> {
                    let value: String = row.get(column)?;
                    Uuid::parse_str(&value).map_err(|error| {
                        rusqlite::Error::FromSqlConversionFailure(
                            column,
                            rusqlite::types::Type::Text,
                            Box::new(error),
                        )
                    })
                };
                let status: String = row.get(3)?;
                let status = serde_json::from_str(&format!("\"{status}\"")).map_err(|error| {
                    rusqlite::Error::FromSqlConversionFailure(
                        3,
                        rusqlite::types::Type::Text,
                        Box::new(error),
                    )
                })?;
                let kind: Option<String> = row.get(5)?;
                let kind = match kind.as_deref() {
                    Some("file") => Some(TransportObjectKind::File),
                    Some("pack") => Some(TransportObjectKind::Pack),
                    None => None,
                    _ => return Err(rusqlite::Error::InvalidQuery),
                };
                Ok(TransferFileProgress {
                    id: parse_id(0)?,
                    relative_path: row.get::<_, String>(1)?.into(),
                    size: row.get(2)?,
                    status,
                    object_id: if row.get::<_, Option<String>>(4)?.is_some() {
                        Some(parse_id(4)?)
                    } else {
                        None
                    },
                    kind,
                    object_transport_bytes: row.get(6)?,
                    object_confirmed_bytes: row.get(7)?,
                })
            },
        )?;
        let files = rows.collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(TransferFileProgressPage {
            files,
            total,
            offset,
            limit,
        })
    }

    pub fn replace_part_plan(&self, file_id: Uuid, parts: &[PartRecord]) -> Result<()> {
        let tx = self.conn.unchecked_transaction()?;
        let is_transport_object = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM transport_objects WHERE id=?1)",
            [file_id.to_string()],
            |row| row.get::<_, bool>(0),
        )?;
        if is_transport_object {
            tx.execute(
                "DELETE FROM transport_parts WHERE object_id=?1",
                [file_id.to_string()],
            )?;
            for part in parts {
                tx.execute("INSERT INTO transport_parts (object_id,part_number,source_offset,source_length,transport_length,checksum,etag,attempt_count,status,last_error) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)", params![part.file_id.to_string(), part.part_number, part.source_offset, part.source_length, part.transport_length, part.checksum, part.etag, part.attempt_count, part.status.to_string(), part.last_error])?;
            }
        } else {
            tx.execute("DELETE FROM parts WHERE file_id=?1", [file_id.to_string()])?;
            for part in parts {
                tx.execute("INSERT INTO parts (file_id,part_number,source_offset,source_length,transport_length,checksum,etag,attempt_count,status,last_error) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)", params![part.file_id.to_string(), part.part_number, part.source_offset, part.source_length, part.transport_length, part.checksum, part.etag, part.attempt_count, part.status.to_string(), part.last_error])?;
            }
            tx.execute("UPDATE files SET bytes_completed=COALESCE((SELECT SUM(source_length) FROM parts WHERE file_id=?1 AND status='complete'),0) WHERE id=?1", [file_id.to_string()])?;
        }
        tx.commit()?;
        Ok(())
    }

    pub fn replace_transport_plan(
        &mut self,
        transfer_id: Uuid,
        objects: &[TransportObjectRecord],
        members: &[TransportMemberRecord],
    ) -> Result<()> {
        let tx = self.conn.transaction()?;
        tx.execute(
            "DELETE FROM transport_objects WHERE transfer_id=?1",
            [transfer_id.to_string()],
        )?;
        for object in objects {
            tx.execute(
                "INSERT INTO transport_objects (id,transfer_id,kind,compression,encoding_version,original_bytes,transport_bytes,cache_path) VALUES (?1,?2,?3,?4,?5,?6,?7,?8)",
                params![
                    object.id.to_string(),
                    object.transfer_id.to_string(),
                    object.kind.to_string(),
                    object.compression,
                    object.encoding_version,
                    object.original_bytes,
                    object.transport_bytes,
                    object.cache_path.as_ref().map(|path| path.to_string_lossy()),
                ],
            )?;
        }
        for member in members {
            tx.execute(
                "INSERT INTO transport_members (object_id,file_id,member_index) VALUES (?1,?2,?3)",
                params![
                    member.object_id.to_string(),
                    member.file_id.to_string(),
                    member.member_index,
                ],
            )?;
        }
        tx.commit()?;
        Ok(())
    }

    pub fn transport_objects(&self, transfer_id: Uuid) -> Result<Vec<TransportObjectRecord>> {
        let mut statement = self.conn.prepare("SELECT id,transfer_id,kind,compression,encoding_version,original_bytes,transport_bytes,cache_path FROM transport_objects WHERE transfer_id=?1 ORDER BY id")?;
        let rows = statement.query_map([transfer_id.to_string()], |row| {
            let id: String = row.get(0)?;
            let transfer_id: String = row.get(1)?;
            let kind: String = row.get(2)?;
            Ok(TransportObjectRecord {
                id: Uuid::parse_str(&id).map_err(|error| {
                    rusqlite::Error::FromSqlConversionFailure(
                        0,
                        rusqlite::types::Type::Text,
                        Box::new(error),
                    )
                })?,
                transfer_id: Uuid::parse_str(&transfer_id).map_err(|error| {
                    rusqlite::Error::FromSqlConversionFailure(
                        1,
                        rusqlite::types::Type::Text,
                        Box::new(error),
                    )
                })?,
                kind: match kind.as_str() {
                    "file" => TransportObjectKind::File,
                    "pack" => TransportObjectKind::Pack,
                    _ => return Err(rusqlite::Error::InvalidQuery),
                },
                compression: row.get(3)?,
                encoding_version: row.get(4)?,
                original_bytes: row.get(5)?,
                transport_bytes: row.get(6)?,
                cache_path: row.get::<_, Option<String>>(7)?.map(Into::into),
            })
        })?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    pub fn transport_members(&self, transfer_id: Uuid) -> Result<Vec<TransportMemberRecord>> {
        let mut statement = self.conn.prepare("SELECT m.object_id,m.file_id,m.member_index FROM transport_members m JOIN transport_objects o ON o.id=m.object_id WHERE o.transfer_id=?1 ORDER BY m.object_id,m.member_index")?;
        let rows = statement.query_map([transfer_id.to_string()], |row| {
            let object_id: String = row.get(0)?;
            let file_id: String = row.get(1)?;
            Ok(TransportMemberRecord {
                object_id: Uuid::parse_str(&object_id).map_err(|error| {
                    rusqlite::Error::FromSqlConversionFailure(
                        0,
                        rusqlite::types::Type::Text,
                        Box::new(error),
                    )
                })?,
                file_id: Uuid::parse_str(&file_id).map_err(|error| {
                    rusqlite::Error::FromSqlConversionFailure(
                        1,
                        rusqlite::types::Type::Text,
                        Box::new(error),
                    )
                })?,
                member_index: row.get(2)?,
            })
        })?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    pub fn bind_registry_object(
        &self,
        object_id: Uuid,
        server_object_id: Uuid,
        object_key: &str,
    ) -> Result<()> {
        self.conn.execute(
            "UPDATE transport_objects SET server_object_id=?1, object_key=?2 WHERE id=?3",
            params![
                server_object_id.to_string(),
                object_key,
                object_id.to_string()
            ],
        )?;
        Ok(())
    }

    pub fn registry_object_binding(&self, object_id: Uuid) -> Result<Option<(Uuid, String)>> {
        self.conn
            .query_row(
                "SELECT server_object_id,object_key FROM transport_objects WHERE id=?1 AND server_object_id IS NOT NULL AND object_key IS NOT NULL",
                [object_id.to_string()],
                |row| {
                    let id: String = row.get(0)?;
                    let parsed = Uuid::parse_str(&id).map_err(|error| {
                        rusqlite::Error::FromSqlConversionFailure(
                            0,
                            rusqlite::types::Type::Text,
                            Box::new(error),
                        )
                    })?;
                    Ok((parsed, row.get(1)?))
                },
            )
            .optional()
            .map_err(Into::into)
    }

    pub fn parts_for_file(&self, file_id: Uuid) -> Result<Vec<PartRecord>> {
        let is_transport_object = self.has_transport_object(file_id)?;
        let sql = if is_transport_object {
            "SELECT object_id,part_number,source_offset,source_length,transport_length,checksum,etag,attempt_count,status,last_error FROM transport_parts WHERE object_id=?1 ORDER BY part_number"
        } else {
            "SELECT file_id,part_number,source_offset,source_length,transport_length,checksum,etag,attempt_count,status,last_error FROM parts WHERE file_id=?1 ORDER BY part_number"
        };
        let mut stmt = self.conn.prepare(sql)?;
        let rows = stmt.query_map([file_id.to_string()], row_to_part)?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    pub fn set_upload_session(
        &self,
        file_id: Uuid,
        object_key: &str,
        upload_id: &str,
    ) -> Result<()> {
        if self.has_transport_object(file_id)? {
            self.conn.execute(
                "UPDATE transport_objects SET object_key=?1, upload_id=?2 WHERE id=?3",
                params![object_key, upload_id, file_id.to_string()],
            )?;
        } else {
            self.conn.execute(
                "UPDATE files SET object_key=?1, upload_id=?2 WHERE id=?3",
                params![object_key, upload_id, file_id.to_string()],
            )?;
        }
        Ok(())
    }

    pub fn bind_registry_transfer(&self, id: Uuid, server_transfer_id: &str) -> Result<()> {
        self.conn.execute(
            "UPDATE transfers SET server_transfer_id=?1, updated_at=?2 WHERE id=?3",
            params![server_transfer_id, Utc::now().to_rfc3339(), id.to_string()],
        )?;
        Ok(())
    }

    pub fn bind_transfer_registry(&self, id: Uuid, base_url: &str) -> Result<()> {
        self.conn.execute(
            "UPDATE transfers SET registry_url=?1, registry_session_id=?2, updated_at=?3 WHERE id=?4",
            params![base_url, format!("legacy:{base_url}"), Utc::now().to_rfc3339(), id.to_string()],
        )?;
        Ok(())
    }

    pub fn bind_transfer_registry_session(
        &self,
        id: Uuid,
        base_url: &str,
        session_id: &str,
    ) -> Result<()> {
        self.conn.execute(
            "UPDATE transfers SET registry_url=?1, registry_session_id=?2, updated_at=?3 WHERE id=?4",
            params![base_url, session_id, Utc::now().to_rfc3339(), id.to_string()],
        )?;
        Ok(())
    }

    pub fn transfer_registry(&self, id: Uuid) -> Result<Option<String>> {
        self.conn
            .query_row(
                "SELECT registry_url FROM transfers WHERE id=?1 AND registry_url IS NOT NULL",
                [id.to_string()],
                |row| row.get(0),
            )
            .optional()
            .map_err(Into::into)
    }

    pub fn transfer_registry_session(&self, id: Uuid) -> Result<Option<String>> {
        self.conn
            .query_row(
                "SELECT registry_session_id FROM transfers WHERE id=?1 AND registry_session_id IS NOT NULL",
                [id.to_string()],
                |row| row.get(0),
            )
            .optional()
            .map_err(Into::into)
    }

    pub fn set_active_registry(&self, base_url: &str) -> Result<()> {
        self.conn.execute(
            "INSERT INTO app_settings (key,value,updated_at) VALUES ('active_registry_url',?1,?2) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            params![base_url, Utc::now().to_rfc3339()],
        )?;
        Ok(())
    }

    pub fn set_active_registry_session(&self, session_id: &str, base_url: &str) -> Result<()> {
        self.set_active_registry(base_url)?;
        self.conn.execute(
            "INSERT INTO app_settings (key,value,updated_at) VALUES ('active_registry_session_id',?1,?2) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            params![session_id, Utc::now().to_rfc3339()],
        )?;
        Ok(())
    }

    pub fn active_registry_session_id(&self) -> Result<Option<String>> {
        self.conn
            .query_row(
                "SELECT value FROM app_settings WHERE key='active_registry_session_id'",
                [],
                |row| row.get(0),
            )
            .optional()
            .map_err(Into::into)
    }

    pub fn active_registry(&self) -> Result<Option<String>> {
        self.conn
            .query_row(
                "SELECT value FROM app_settings WHERE key='active_registry_url'",
                [],
                |row| row.get(0),
            )
            .optional()
            .map_err(Into::into)
    }

    pub fn bind_registry_file(
        &self,
        file_id: Uuid,
        server_file_id: Uuid,
        object_key: &str,
    ) -> Result<()> {
        self.conn.execute(
            "UPDATE files SET server_file_id=?1, object_key=?2 WHERE id=?3",
            params![server_file_id.to_string(), object_key, file_id.to_string()],
        )?;
        Ok(())
    }

    pub fn registry_file_binding(&self, file_id: Uuid) -> Result<Option<(Uuid, String)>> {
        self.conn
            .query_row(
                "SELECT server_file_id,object_key FROM files WHERE id=?1 AND server_file_id IS NOT NULL AND object_key IS NOT NULL",
                [file_id.to_string()],
                |row| {
                    let id: String = row.get(0)?;
                    let parsed = Uuid::parse_str(&id).map_err(|error| {
                        rusqlite::Error::FromSqlConversionFailure(
                            0,
                            rusqlite::types::Type::Text,
                            Box::new(error),
                        )
                    })?;
                    Ok((parsed, row.get(1)?))
                },
            )
            .optional()
            .map_err(Into::into)
    }

    pub fn save_registry_session(&self, session: &RegistrySessionRecord) -> Result<()> {
        self.conn.execute(
            "INSERT INTO registry_sessions (session_id,base_url,expires_at,refresh_expires_at,projects_json,created_at) VALUES (?1,?2,?3,?4,?5,?6) ON CONFLICT(session_id) DO UPDATE SET base_url=excluded.base_url,expires_at=excluded.expires_at,refresh_expires_at=excluded.refresh_expires_at,projects_json=excluded.projects_json,created_at=excluded.created_at",
            params![
                session.session_id,
                session.base_url,
                session.expires_at.to_rfc3339(),
                session.refresh_expires_at.to_rfc3339(),
                session.projects_json,
                Utc::now().to_rfc3339()
            ],
        )?;
        Ok(())
    }

    pub fn registry_session(&self, session_id: &str) -> Result<Option<RegistrySessionRecord>> {
        self.conn
            .query_row(
                "SELECT session_id,base_url,expires_at,refresh_expires_at,projects_json FROM registry_sessions WHERE session_id=?1",
                [session_id],
                |row| {
                    let expires: String = row.get(2)?;
                    let expires_at = DateTime::parse_from_rfc3339(&expires)
                        .map_err(|error| {
                            rusqlite::Error::FromSqlConversionFailure(
                                2,
                                rusqlite::types::Type::Text,
                                Box::new(error),
                            )
                        })?
                        .with_timezone(&Utc);
                    let refresh_expires: String = row.get(3)?;
                    let refresh_expires_at = DateTime::parse_from_rfc3339(&refresh_expires)
                        .map_err(|error| {
                            rusqlite::Error::FromSqlConversionFailure(
                                3,
                                rusqlite::types::Type::Text,
                                Box::new(error),
                            )
                    })?
                        .with_timezone(&Utc);
                    Ok(RegistrySessionRecord {
                        session_id: row.get(0)?,
                        base_url: row.get(1)?,
                        expires_at,
                        refresh_expires_at,
                        projects_json: row.get(4)?,
                    })
                },
            )
            .optional()
            .map_err(Into::into)
    }

    pub fn upload_session(&self, file_id: Uuid) -> Result<Option<(String, String)>> {
        let table = if self.has_transport_object(file_id)? {
            "transport_objects"
        } else {
            "files"
        };
        self.conn.query_row(&format!("SELECT object_key,upload_id FROM {table} WHERE id=?1 AND object_key IS NOT NULL AND upload_id IS NOT NULL"), [file_id.to_string()], |row| Ok((row.get(0)?, row.get(1)?))).optional().map_err(Into::into)
    }

    pub fn object_key(&self, file_id: Uuid) -> Result<Option<String>> {
        let table = if self.has_transport_object(file_id)? {
            "transport_objects"
        } else {
            "files"
        };
        self.conn
            .query_row(
                &format!("SELECT object_key FROM {table} WHERE id=?1 AND object_key IS NOT NULL"),
                [file_id.to_string()],
                |row| row.get(0),
            )
            .optional()
            .map_err(Into::into)
    }

    pub fn confirm_part(
        &self,
        file_id: Uuid,
        part_number: u32,
        etag: &str,
        checksum: Option<&str>,
        transport_length: u64,
    ) -> Result<()> {
        if self.has_transport_object(file_id)? {
            self.conn.execute("UPDATE transport_parts SET status='complete', etag=?1, checksum=?2, transport_length=?3, attempt_count=attempt_count+1, last_attempt=?4, last_error=NULL WHERE object_id=?5 AND part_number=?6", params![etag, checksum, transport_length, Utc::now().to_rfc3339(), file_id.to_string(), part_number])?;
            Ok(())
        } else {
            self.conn.execute("UPDATE parts SET status='complete', etag=?1, checksum=?2, transport_length=?3, attempt_count=attempt_count+1, last_attempt=?4, last_error=NULL WHERE file_id=?5 AND part_number=?6", params![etag, checksum, transport_length, Utc::now().to_rfc3339(), file_id.to_string(), part_number])?;
            self.refresh_file_progress(file_id)
        }
    }

    pub fn record_part_failure(&self, file_id: Uuid, part_number: u32, error: &str) -> Result<()> {
        if self.has_transport_object(file_id)? {
            self.conn.execute("UPDATE transport_parts SET status='failed', attempt_count=attempt_count+1, last_attempt=?1, last_error=?2 WHERE object_id=?3 AND part_number=?4", params![Utc::now().to_rfc3339(), error, file_id.to_string(), part_number])?;
        } else {
            self.conn.execute("UPDATE parts SET status='failed', attempt_count=attempt_count+1, last_attempt=?1, last_error=?2 WHERE file_id=?3 AND part_number=?4", params![Utc::now().to_rfc3339(), error, file_id.to_string(), part_number])?;
        }
        Ok(())
    }

    pub fn mark_file_uploaded(&self, file_id: Uuid) -> Result<()> {
        self.conn.execute(
            "UPDATE files SET status='uploaded', bytes_completed=size WHERE id=?1",
            [file_id.to_string()],
        )?;
        Ok(())
    }

    pub fn reconcile_remote_parts(&self, file_id: Uuid, remote: &[(u32, String)]) -> Result<()> {
        let tx = self.conn.unchecked_transaction()?;
        let is_transport_object = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM transport_objects WHERE id=?1)",
            [file_id.to_string()],
            |row| row.get::<_, bool>(0),
        )?;
        let (table, column) = if is_transport_object {
            ("transport_parts", "object_id")
        } else {
            ("parts", "file_id")
        };
        tx.execute(
            &format!("UPDATE {table} SET status='pending', etag=NULL WHERE {column}=?1 AND status='complete'"),
            [file_id.to_string()],
        )?;
        for (number, etag) in remote {
            tx.execute(&format!("UPDATE {table} SET status='complete', etag=?1, last_error=NULL WHERE {column}=?2 AND part_number=?3"), params![etag, file_id.to_string(), number])?;
        }
        tx.commit()?;
        if is_transport_object {
            Ok(())
        } else {
            self.refresh_file_progress(file_id)
        }
    }

    fn has_transport_object(&self, id: Uuid) -> Result<bool> {
        self.conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM transport_objects WHERE id=?1)",
                [id.to_string()],
                |row| row.get(0),
            )
            .map_err(Into::into)
    }

    fn refresh_file_progress(&self, file_id: Uuid) -> Result<()> {
        self.conn.execute("UPDATE files SET bytes_completed=COALESCE((SELECT SUM(source_length) FROM parts WHERE file_id=?1 AND status='complete'),0) WHERE id=?1", [file_id.to_string()])?;
        Ok(())
    }
}

fn row_to_transfer(row: &rusqlite::Row<'_>) -> rusqlite::Result<Transfer> {
    let parse_error = |index, e: Box<dyn std::error::Error + Send + Sync>| {
        rusqlite::Error::FromSqlConversionFailure(index, rusqlite::types::Type::Text, e)
    };
    let id_text: String = row.get(0)?;
    let created: String = row.get(4)?;
    let updated: String = row.get(5)?;
    let status: String = row.get(6)?;
    Ok(Transfer {
        id: Uuid::parse_str(&id_text).map_err(|e| parse_error(0, Box::new(e)))?,
        server_transfer_id: row.get(1)?,
        project_id: row.get(2)?,
        source_root: row.get::<_, String>(3)?.into(),
        created_at: DateTime::parse_from_rfc3339(&created)
            .map_err(|e| parse_error(4, Box::new(e)))?
            .with_timezone(&Utc),
        updated_at: DateTime::parse_from_rfc3339(&updated)
            .map_err(|e| parse_error(5, Box::new(e)))?
            .with_timezone(&Utc),
        status: status.parse().map_err(|e| parse_error(6, Box::new(e)))?,
        file_count: row.get(7)?,
        original_bytes: row.get(8)?,
        manifest_version: row.get(9)?,
        registry_session_id: row.get(10)?,
    })
}

fn row_to_file(row: &rusqlite::Row<'_>) -> rusqlite::Result<FileRecord> {
    let parse_error = |index, e: Box<dyn std::error::Error + Send + Sync>| {
        rusqlite::Error::FromSqlConversionFailure(index, rusqlite::types::Type::Text, e)
    };
    let id: String = row.get(0)?;
    let transfer_id: String = row.get(1)?;
    let status: String = row.get(7)?;
    Ok(FileRecord {
        id: Uuid::parse_str(&id).map_err(|e| parse_error(0, Box::new(e)))?,
        transfer_id: Uuid::parse_str(&transfer_id).map_err(|e| parse_error(1, Box::new(e)))?,
        relative_path: row.get::<_, String>(2)?.into(),
        absolute_path: row.get::<_, String>(3)?.into(),
        size: row.get(4)?,
        mtime_ns: row.get(5)?,
        hash_algorithm: row
            .get::<_, String>(9)?
            .parse()
            .map_err(|e| parse_error(9, Box::new(e)))?,
        sha256: row.get(6)?,
        status: serde_json::from_str(&format!("\"{status}\""))
            .map_err(|e| parse_error(7, Box::new(e)))?,
        bytes_completed: row.get(8)?,
    })
}

fn row_to_part(row: &rusqlite::Row<'_>) -> rusqlite::Result<PartRecord> {
    let parse_error = |index, e: Box<dyn std::error::Error + Send + Sync>| {
        rusqlite::Error::FromSqlConversionFailure(index, rusqlite::types::Type::Text, e)
    };
    let file_id: String = row.get(0)?;
    let status: String = row.get(8)?;
    Ok(PartRecord {
        file_id: Uuid::parse_str(&file_id).map_err(|e| parse_error(0, Box::new(e)))?,
        part_number: row.get(1)?,
        source_offset: row.get(2)?,
        source_length: row.get(3)?,
        transport_length: row.get(4)?,
        checksum: row.get(5)?,
        etag: row.get(6)?,
        attempt_count: row.get(7)?,
        status: status.parse().map_err(|e| parse_error(8, Box::new(e)))?,
        last_error: row.get(9)?,
    })
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::*;
    use crate::{FileStatus, PartStatus};

    fn fixture_file(transfer_id: Uuid) -> FileRecord {
        FileRecord {
            id: Uuid::new_v4(),
            transfer_id,
            relative_path: PathBuf::from("nested/data.bin"),
            absolute_path: PathBuf::from("/tmp/data.bin"),
            size: 20,
            mtime_ns: 1,
            hash_algorithm: crate::HashAlgorithm::Sha256,
            sha256: "0".repeat(64),
            status: FileStatus::Ready,
            bytes_completed: 0,
        }
    }

    fn finalizing_transfer(store: &TransferStore) -> Transfer {
        let transfer = Transfer::draft(PathBuf::from("/tmp"), None);
        store.create_transfer(&transfer).unwrap();
        for status in [
            TransferStatus::Inventorying,
            TransferStatus::Ready,
            TransferStatus::Uploading,
            TransferStatus::Finalizing,
        ] {
            store.transition(transfer.id, status).unwrap();
        }
        transfer
    }

    #[test]
    fn failed_event_migration_rolls_back_and_can_be_reopened() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("migration.sqlite");
        {
            let store = TransferStore::open(&path).unwrap();
            let mut names = store
                .conn
                .prepare("SELECT name FROM sqlite_master WHERE type='trigger'")
                .unwrap();
            let triggers = names
                .query_map([], |row| row.get::<_, String>(0))
                .unwrap()
                .collect::<std::result::Result<Vec<_>, _>>()
                .unwrap();
            drop(names);
            for name in triggers {
                store
                    .conn
                    .execute_batch(&format!("DROP TRIGGER {name}"))
                    .unwrap();
            }
            store
                .conn
                .execute_batch(
                    "DROP TABLE transfer_events; DELETE FROM schema_migrations WHERE version=12;",
                )
                .unwrap();
            let broken = include_str!("../migrations/012_transfer_events.sql")
                .replace("COMMIT;", "INVALID SQL; COMMIT;");
            assert!(store.conn.execute_batch(&broken).is_err());
            // Dropping the connection after the error rolls back all migration changes.
        }
        let store = TransferStore::open(&path).unwrap();
        let version: i64 = store
            .conn
            .query_row("SELECT MAX(version) FROM schema_migrations", [], |row| {
                row.get(0)
            })
            .unwrap();
        assert_eq!(version, 12);
        // Replaying after a concurrent opener read version 11 is safe too.
        store
            .conn
            .execute_batch(include_str!("../migrations/012_transfer_events.sql"))
            .unwrap();
    }

    #[test]
    fn event_sync_cursor_can_pass_unsynced_older_batches() {
        let store = TransferStore::open_in_memory().unwrap();
        for _ in 0..25 {
            let transfer = Transfer::draft(PathBuf::from("/source"), None);
            store.create_transfer(&transfer).unwrap();
            store
                .bind_registry_transfer(transfer.id, &format!("ISC-TR-{}", transfer.id))
                .unwrap();
        }
        let first = store.transfers_with_pending_events(None).unwrap();
        assert_eq!(first.len(), 20);
        let second = store
            .transfers_with_pending_events(first.last().copied())
            .unwrap();
        assert_eq!(second.len(), 5);
        assert!(second.iter().all(|id| !first.contains(id)));
        assert!(
            store
                .transfers_with_pending_events(second.last().copied())
                .unwrap()
                .is_empty()
        );
        assert_eq!(store.transfers_with_pending_events(None).unwrap(), first);
    }

    #[test]
    fn event_outbox_survives_restart_and_acknowledges_only_matching_transfer() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("recovery.sqlite");
        let transfer = Transfer::draft(PathBuf::from("/private/source"), None);
        let other = Transfer::draft(PathBuf::from("/other"), None);
        let ids = {
            let store = TransferStore::open(&path).unwrap();
            store.create_transfer(&transfer).unwrap();
            store.create_transfer(&other).unwrap();
            store
                .transition(transfer.id, TransferStatus::Inventorying)
                .unwrap();
            let events = store.pending_transfer_events(transfer.id, 100).unwrap();
            assert_eq!(events.len(), 2);
            assert_eq!(events[1].details.state, Some(TransferStatus::Inventorying));
            assert!(!serde_json::to_string(&events).unwrap().contains("/private"));
            events.iter().map(|event| event.id).collect::<Vec<_>>()
        };
        let store = TransferStore::open(&path).unwrap();
        assert_eq!(
            store
                .pending_transfer_events(transfer.id, 100)
                .unwrap()
                .len(),
            2
        );
        store.acknowledge_transfer_events(other.id, &ids).unwrap();
        assert_eq!(
            store
                .pending_transfer_events(transfer.id, 100)
                .unwrap()
                .len(),
            2
        );
        store
            .acknowledge_transfer_events(transfer.id, &ids)
            .unwrap();
        assert!(
            store
                .pending_transfer_events(transfer.id, 100)
                .unwrap()
                .is_empty()
        );
        let retained: u32 = store
            .conn
            .query_row(
                "SELECT COUNT(*) FROM transfer_events WHERE transfer_id=?1",
                [transfer.id.to_string()],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(retained, 2);
    }

    #[test]
    fn registry_status_reconciliation_ignores_a_late_verifying_response() {
        let store = TransferStore::open_in_memory().unwrap();
        let transfer = finalizing_transfer(&store);

        store
            .reconcile_registry_status(transfer.id, TransferStatus::Complete)
            .unwrap();
        store
            .reconcile_registry_status(transfer.id, TransferStatus::Verifying)
            .unwrap();

        assert_eq!(
            store.get_transfer(transfer.id).unwrap().unwrap().status,
            TransferStatus::Complete
        );
    }

    #[test]
    fn registry_status_reconciliation_rejects_unrelated_local_states() {
        let store = TransferStore::open_in_memory().unwrap();
        let transfer = Transfer::draft(PathBuf::from("/tmp"), None);
        store.create_transfer(&transfer).unwrap();

        let error = store
            .reconcile_registry_status(transfer.id, TransferStatus::Verifying)
            .unwrap_err();

        assert!(matches!(error, CourierError::InvalidTransition { .. }));
    }

    #[test]
    fn deleting_a_transfer_cascades_its_local_inventory() {
        let mut store = TransferStore::open_in_memory().unwrap();
        let transfer = Transfer::draft(PathBuf::from("/tmp"), None);
        store.create_transfer(&transfer).unwrap();
        let file = fixture_file(transfer.id);
        store
            .replace_inventory(transfer.id, std::slice::from_ref(&file))
            .unwrap();

        assert!(store.delete_transfer(transfer.id).unwrap());
        assert!(store.get_transfer(transfer.id).unwrap().is_none());
        assert!(store.files_for_transfer(transfer.id).unwrap().is_empty());
        assert!(!store.delete_transfer(transfer.id).unwrap());
    }

    #[test]
    fn persists_and_reconciles_remote_parts() {
        let mut store = TransferStore::open_in_memory().unwrap();
        let transfer = Transfer::draft(PathBuf::from("/tmp"), None);
        store.create_transfer(&transfer).unwrap();
        let file = fixture_file(transfer.id);
        store
            .replace_inventory(transfer.id, std::slice::from_ref(&file))
            .unwrap();
        let parts = vec![
            PartRecord {
                file_id: file.id,
                part_number: 1,
                source_offset: 0,
                source_length: 10,
                transport_length: None,
                checksum: None,
                etag: None,
                attempt_count: 0,
                status: PartStatus::Pending,
                last_error: None,
            },
            PartRecord {
                file_id: file.id,
                part_number: 2,
                source_offset: 10,
                source_length: 10,
                transport_length: None,
                checksum: None,
                etag: None,
                attempt_count: 0,
                status: PartStatus::Pending,
                last_error: None,
            },
        ];
        store.replace_part_plan(file.id, &parts).unwrap();
        store.confirm_part(file.id, 1, "stale", None, 10).unwrap();
        store
            .reconcile_remote_parts(file.id, &[(2, "remote".into())])
            .unwrap();
        let actual = store.parts_for_file(file.id).unwrap();
        assert_eq!(actual[0].status, PartStatus::Pending);
        assert_eq!(actual[1].status, PartStatus::Complete);
        assert_eq!(actual[1].etag.as_deref(), Some("remote"));
        assert_eq!(
            store.files_for_transfer(transfer.id).unwrap()[0].bytes_completed,
            10
        );
    }

    #[test]
    fn persists_transport_objects_separately_from_logical_files() {
        let mut store = TransferStore::open_in_memory().unwrap();
        let transfer = Transfer::draft(PathBuf::from("/tmp"), None);
        store.create_transfer(&transfer).unwrap();
        let first = fixture_file(transfer.id);
        let mut second = fixture_file(transfer.id);
        second.id = Uuid::new_v4();
        second.relative_path = "nested/second.bin".into();
        store
            .replace_inventory(transfer.id, &[first.clone(), second.clone()])
            .unwrap();
        let object = TransportObjectRecord {
            id: Uuid::new_v4(),
            transfer_id: transfer.id,
            kind: TransportObjectKind::Pack,
            compression: "zstd".into(),
            encoding_version: 2,
            original_bytes: first.size + second.size,
            transport_bytes: Some(21),
            cache_path: Some("/tmp/pack.zst".into()),
        };
        let members = [
            TransportMemberRecord {
                object_id: object.id,
                file_id: first.id,
                member_index: 0,
            },
            TransportMemberRecord {
                object_id: object.id,
                file_id: second.id,
                member_index: 1,
            },
        ];
        store
            .replace_transport_plan(transfer.id, std::slice::from_ref(&object), &members)
            .unwrap();
        let parts = [PartRecord {
            file_id: object.id,
            part_number: 1,
            source_offset: 0,
            source_length: 21,
            transport_length: None,
            checksum: None,
            etag: None,
            attempt_count: 0,
            status: PartStatus::Pending,
            last_error: None,
        }];
        store.replace_part_plan(object.id, &parts).unwrap();
        let server_object_id = Uuid::new_v4();
        store
            .bind_registry_object(object.id, server_object_id, "incoming/pack/payload")
            .unwrap();
        store
            .set_upload_session(object.id, "incoming/pack/payload", "upload-pack")
            .unwrap();
        store
            .confirm_part(object.id, 1, "pack-etag", None, 21)
            .unwrap();

        assert_eq!(
            store.transport_objects(transfer.id).unwrap(),
            vec![object.clone()]
        );
        assert_eq!(store.transport_members(transfer.id).unwrap(), members);
        assert_eq!(
            store.registry_object_binding(object.id).unwrap(),
            Some((server_object_id, "incoming/pack/payload".into()))
        );
        assert_eq!(
            store.upload_session(object.id).unwrap(),
            Some(("incoming/pack/payload".into(), "upload-pack".into()))
        );
        assert_eq!(
            store.parts_for_file(object.id).unwrap()[0].status,
            PartStatus::Complete
        );
        assert_eq!(
            store.files_for_transfer(transfer.id).unwrap()[0].bytes_completed,
            0
        );
    }

    #[test]
    fn file_progress_shares_pack_counters_and_recovers_partial_uploads() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("progress.sqlite");
        let transfer = Transfer::draft("/source".into(), None);
        let pack_id = Uuid::new_v4();
        let file_id = Uuid::new_v4();
        let mut files: Vec<_> = (0..3).map(|_| fixture_file(transfer.id)).collect();
        files[0].relative_path = "a-standalone.bin".into();
        files[1].relative_path = "z-pack-first.bin".into();
        files[2].relative_path = "z-pack-second.bin".into();
        {
            let mut store = TransferStore::open(&path).unwrap();
            store.create_transfer(&transfer).unwrap();
            store.replace_inventory(transfer.id, &files).unwrap();
            let objects = [
                TransportObjectRecord {
                    id: pack_id,
                    transfer_id: transfer.id,
                    kind: TransportObjectKind::Pack,
                    compression: "zstd".into(),
                    encoding_version: 2,
                    original_bytes: 40,
                    transport_bytes: Some(12),
                    cache_path: None,
                },
                TransportObjectRecord {
                    id: file_id,
                    transfer_id: transfer.id,
                    kind: TransportObjectKind::File,
                    compression: "none".into(),
                    encoding_version: 1,
                    original_bytes: 20,
                    transport_bytes: Some(20),
                    cache_path: None,
                },
            ];
            let members = [
                TransportMemberRecord {
                    object_id: file_id,
                    file_id: files[0].id,
                    member_index: 0,
                },
                TransportMemberRecord {
                    object_id: pack_id,
                    file_id: files[1].id,
                    member_index: 0,
                },
                TransportMemberRecord {
                    object_id: pack_id,
                    file_id: files[2].id,
                    member_index: 1,
                },
            ];
            store
                .replace_transport_plan(transfer.id, &objects, &members)
                .unwrap();
            for object in &objects {
                let parts: Vec<_> = (1..=2)
                    .map(|number| PartRecord {
                        file_id: object.id,
                        part_number: number,
                        source_offset: 0,
                        source_length: 6,
                        transport_length: None,
                        checksum: None,
                        etag: None,
                        attempt_count: 0,
                        status: PartStatus::Pending,
                        last_error: None,
                    })
                    .collect();
                store.replace_part_plan(object.id, &parts).unwrap();
            }
            store
                .confirm_part(pack_id, 1, "pack-etag", None, 6)
                .unwrap();
            store.record_part_failure(pack_id, 2, "retry").unwrap();
            store
                .confirm_part(file_id, 1, "file-etag", None, 10)
                .unwrap();
            store.mark_file_uploaded(files[0].id).unwrap();
        }
        let store = TransferStore::open(&path).unwrap();
        let page = store
            .transfer_file_progress(transfer.id, 0, 100, Some(pack_id))
            .unwrap();
        assert_eq!(page.total, 3);
        assert_eq!(page.files[0].id, files[1].id);
        assert_eq!(page.files[1].id, files[2].id);
        for row in &page.files[..2] {
            assert_eq!(row.kind, Some(TransportObjectKind::Pack));
            assert_eq!(row.object_transport_bytes, Some(12));
            assert_eq!(row.object_confirmed_bytes, 6);
            assert_eq!(row.status, FileStatus::Ready);
        }
        assert_eq!(page.files[2].kind, Some(TransportObjectKind::File));
        assert_eq!(page.files[2].object_confirmed_bytes, 10);
        assert_eq!(page.files[2].status, FileStatus::Uploaded);
        // Active standalone object wins even though it is already uploaded.
        let active = store
            .transfer_file_progress(transfer.id, 0, 1, Some(file_id))
            .unwrap();
        assert_eq!(active.files[0].id, files[0].id);
        let second = store
            .transfer_file_progress(transfer.id, 1, 1, Some(file_id))
            .unwrap();
        assert_eq!(second.files[0].id, files[1].id);
        let empty = store
            .transfer_file_progress(transfer.id, u64::MAX, 100, None)
            .unwrap();
        assert!(empty.files.is_empty());
        assert_eq!(
            store.get_transfer(transfer.id).unwrap().unwrap().status,
            TransferStatus::Draft
        );
    }

    #[test]
    fn file_progress_limits_pages_and_handles_inventory_before_planning() {
        let mut store = TransferStore::open_in_memory().unwrap();
        let transfer = Transfer::draft("/source".into(), None);
        store.create_transfer(&transfer).unwrap();
        let files: Vec<_> = (0..105)
            .map(|index| {
                let mut file = fixture_file(transfer.id);
                file.relative_path = format!("file-{index:03}.bin").into();
                file
            })
            .collect();
        store.replace_inventory(transfer.id, &files).unwrap();
        let first = store
            .transfer_file_progress(transfer.id, 0, u64::MAX, None)
            .unwrap();
        assert_eq!(first.limit, 100);
        assert_eq!(first.files.len(), 100);
        assert_eq!(first.total, 105);
        assert!(first.files.iter().all(|row| row.object_id.is_none()
            && row.kind.is_none()
            && row.object_transport_bytes.is_none()
            && row.object_confirmed_bytes == 0));
        let last = store
            .transfer_file_progress(transfer.id, 100, 100, None)
            .unwrap();
        assert_eq!(last.files.len(), 5);
        assert_eq!(last.files[0].relative_path, PathBuf::from("file-100.bin"));
        assert_eq!(
            store
                .transfer_file_progress(transfer.id, 0, 0, None)
                .unwrap()
                .limit,
            1
        );
        assert_eq!(
            store
                .transfer_file_progress(Uuid::new_v4(), 0, 100, None)
                .unwrap()
                .total,
            0
        );
    }

    #[test]
    fn migrations_are_safe_when_database_is_reopened() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("courier.db");
        drop(TransferStore::open(&path).unwrap());
        drop(TransferStore::open(&path).unwrap());
    }

    #[test]
    fn manifest_snapshot_is_written_once_and_reused() {
        let store = TransferStore::open_in_memory().unwrap();
        let transfer = Transfer::draft("/source".into(), Some("P12345".into()));
        store.create_transfer(&transfer).unwrap();

        assert_eq!(
            store
                .ensure_manifest_snapshot(transfer.id, r#"{"courier":"0.3.0"}"#)
                .unwrap(),
            r#"{"courier":"0.3.0"}"#
        );
        assert_eq!(
            store
                .ensure_manifest_snapshot(transfer.id, r#"{"courier":"0.3.1"}"#)
                .unwrap(),
            r#"{"courier":"0.3.0"}"#
        );
    }

    #[test]
    fn endpoint_migration_preserves_the_previous_registry_for_bound_transfers() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("courier-v8.db");
        let connection = Connection::open(&path).unwrap();
        for migration in [
            include_str!("../migrations/001_initial.sql"),
            include_str!("../migrations/002_upload_sessions.sql"),
            include_str!("../migrations/003_registry_state.sql"),
            include_str!("../migrations/004_registry_secrets_external.sql"),
            include_str!("../migrations/005_hash_algorithm.sql"),
            include_str!("../migrations/006_manifest_version.sql"),
            include_str!("../migrations/007_transport_objects.sql"),
            include_str!("../migrations/008_manifest_v3_only.sql"),
        ] {
            connection.execute_batch(migration).unwrap();
        }
        let transfer_id = Uuid::new_v4();
        connection
            .execute(
                "INSERT INTO transfers (id,server_transfer_id,source_root,created_at,updated_at,status,file_count,original_bytes,manifest_version) VALUES (?1,'ISC-TR-OLD','/tmp','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','complete',0,0,3)",
                [transfer_id.to_string()],
            )
            .unwrap();
        connection
            .execute(
                "INSERT INTO registry_sessions (base_url,expires_at,refresh_expires_at,projects_json,created_at) VALUES ('https://registry.example.test','2030-01-01T00:00:00Z','2030-02-01T00:00:00Z','[]','2026-01-01T00:00:00Z')",
                [],
            )
            .unwrap();
        drop(connection);

        let store = TransferStore::open(&path).unwrap();
        assert_eq!(
            store.active_registry().unwrap().as_deref(),
            Some("https://registry.example.test")
        );
        assert_eq!(
            store.active_registry_session_id().unwrap().as_deref(),
            Some("legacy:https://registry.example.test")
        );
        assert_eq!(
            store.transfer_registry(transfer_id).unwrap().as_deref(),
            Some("https://registry.example.test")
        );
    }

    #[test]
    fn persists_scoped_registry_session_and_server_file_binding() {
        let mut store = TransferStore::open_in_memory().unwrap();
        let transfer = Transfer::draft(PathBuf::from("/tmp"), Some("P26014".into()));
        store.create_transfer(&transfer).unwrap();
        let file = fixture_file(transfer.id);
        store
            .replace_inventory(transfer.id, std::slice::from_ref(&file))
            .unwrap();
        let server_file_id = Uuid::new_v4();
        store
            .bind_registry_transfer(transfer.id, "ISC-TR-TEST")
            .unwrap();
        store
            .bind_transfer_registry(transfer.id, "https://registry.example.test")
            .unwrap();
        store
            .set_active_registry("https://registry.example.test")
            .unwrap();
        store
            .bind_registry_file(file.id, server_file_id, "incoming/opaque/payload")
            .unwrap();
        let session = RegistrySessionRecord {
            session_id: "session-1".into(),
            base_url: "http://registry.test".into(),
            expires_at: Utc::now(),
            refresh_expires_at: Utc::now(),
            projects_json: "[]".into(),
        };
        store.save_registry_session(&session).unwrap();
        store
            .save_registry_session(&RegistrySessionRecord {
                session_id: "session-2".into(),
                base_url: "http://registry.test".into(),
                expires_at: Utc::now(),
                refresh_expires_at: Utc::now(),
                projects_json: "[]".into(),
            })
            .unwrap();

        assert_eq!(
            store
                .get_transfer(transfer.id)
                .unwrap()
                .unwrap()
                .server_transfer_id
                .as_deref(),
            Some("ISC-TR-TEST")
        );
        assert_eq!(
            store.registry_file_binding(file.id).unwrap(),
            Some((server_file_id, "incoming/opaque/payload".into()))
        );
        assert_eq!(
            store.transfer_registry(transfer.id).unwrap().as_deref(),
            Some("https://registry.example.test")
        );
        assert_eq!(
            store.active_registry().unwrap().as_deref(),
            Some("https://registry.example.test")
        );
        assert!(store.registry_session("session-1").unwrap().is_some());
        assert!(store.registry_session("session-2").unwrap().is_some());
        let columns = store
            .conn
            .prepare("PRAGMA table_info(registry_sessions)")
            .unwrap()
            .query_map([], |row| row.get::<_, String>(1))
            .unwrap()
            .collect::<std::result::Result<Vec<_>, _>>()
            .unwrap();
        assert!(!columns.iter().any(|column| column == "access_token"));
    }
}
