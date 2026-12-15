"""Materialize server-local working copies without routing bytes through FastAPI."""

import logging
import signal
import threading
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from .audit import record_event
from .config import Settings, get_settings
from .copy_storage import CopyError, inside, merge_copies
from .db import SessionLocal
from .logging_config import configure_logging
from .models import Transfer, WorkingCopy
from .publication import DiskPublication, publish_transfer
from .storage import ObjectStorage, get_object_storage

logger = logging.getLogger(__name__)


def run_one(database: Session, settings: Settings, storage: ObjectStorage) -> bool:
    row = database.scalar(
        select(WorkingCopy)
        .where(WorkingCopy.status == "pending", WorkingCopy.removed_at.is_(None))
        .order_by(WorkingCopy.created_at, WorkingCopy.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if row is None:
        return False
    root = settings.working_copy_root
    try:
        if (root / row.id.hex).exists():
            # Publication may have committed before the previous DB transaction ended.
            if not inside(root, [row.id.hex, "data"]).is_dir():
                raise CopyError("Working-copy data folder is unavailable")
        elif row.transfer_id is not None:
            transfer = database.get(Transfer, row.transfer_id)
            if transfer is None:
                raise CopyError("Source transfer is unavailable")
            publish_transfer(transfer, storage, DiskPublication(root), row.id.hex)
        else:
            source_ids = [uuid.UUID(value) for value in row.source_copy_ids]
            sources = database.scalars(
                select(WorkingCopy)
                .where(WorkingCopy.id.in_(source_ids))
                .order_by(WorkingCopy.id)
                .with_for_update(read=True)
            ).all()
            if len(sources) != len(source_ids) or any(
                source.status != "ready" or source.removed_at is not None for source in sources
            ):
                raise CopyError("A source working copy is unavailable")
            merge_copies(root, row.id, source_ids)
    except CopyError as error:
        row.status, row.error = "failed", str(error)
    except Exception as error:
        logger.warning("working_copy_failed", extra={"error_type": type(error).__name__})
        row.status, row.error = "failed", "Could not materialize the copy. See the worker log."
    else:
        row.status, row.error = "ready", None
    record_event(
        database,
        actor="registry:copy-worker",
        action=f"working_copy.{row.status}",
        object_type="working_copy",
        object_id=str(row.id),
    )
    database.commit()
    return True


def main() -> None:
    configure_logging()
    settings = get_settings()
    if not settings.working_copies_enabled:
        return
    storage = get_object_storage()
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    while not stop.is_set():
        try:
            with SessionLocal() as database:
                if run_one(database, settings, storage):
                    continue
        except Exception:
            logger.warning("working_copy_worker_iteration_failed")
        stop.wait(settings.publication_poll_seconds)


if __name__ == "__main__":
    main()
