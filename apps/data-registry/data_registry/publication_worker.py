"""Publish independently verified transfers into materialized storage."""

import logging
import signal
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session, selectinload

from .audit import record_event
from .config import Settings, get_settings
from .db import SessionLocal
from .logging_config import configure_logging
from .models import DatasetPublication, Transfer, TransferObject
from .publication import DiskPublication, PublishedDataset, SeaweedPublication, publish_transfer
from .storage import ObjectStorage, get_object_storage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PublicationClaim:
    transfer_id: uuid.UUID
    backend: str
    lease_id: uuid.UUID


def _utc(value: datetime) -> datetime:
    # SQLite fixtures return naive timestamps even for timezone-aware columns.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def claim_publication(database: Session, settings: Settings) -> PublicationClaim | None:
    backend = settings.publication_backend
    if backend == "disabled":
        return None
    now = datetime.now(UTC)
    publication = DatasetPublication
    transfer_id = database.scalar(
        select(Transfer.id)
        .outerjoin(
            publication,
            and_(publication.transfer_id == Transfer.id, publication.backend == backend),
        )
        .where(
            Transfer.status == "complete",
            Transfer.verified_at.is_not(None),
            Transfer.manifest_version == 3,
            or_(
                publication.transfer_id.is_(None),
                and_(publication.status == "pending", publication.retry_at <= now),
                and_(publication.status == "running", publication.lease_expires_at <= now),
            ),
        )
        .order_by(Transfer.verified_at, Transfer.id)
        .limit(1)
        .with_for_update(of=Transfer, skip_locked=True)
    )
    if transfer_id is None:
        database.rollback()
        return None
    job = database.get(DatasetPublication, (transfer_id, backend), with_for_update=True)
    if job is None:
        job = DatasetPublication(transfer_id=transfer_id, backend=backend, attempt_count=0)
        database.add(job)
    else:
        deadline = job.retry_at if job.status == "pending" else job.lease_expires_at
        if job.status not in {"pending", "running"} or deadline is None or _utc(deadline) > now:
            database.rollback()
            return None
    if job.attempt_count >= settings.publication_max_attempts:
        job.status = "failed"
        job.lease_id = None
        job.lease_expires_at = None
        job.retry_at = None
        job.error = "publication attempts exhausted"
        database.commit()
        return None
    lease_id = uuid.uuid4()
    job.status = "running"
    job.attempt_count += 1
    job.error = None
    job.lease_id = lease_id
    job.lease_expires_at = now + timedelta(seconds=settings.publication_lease_seconds)
    job.retry_at = None
    database.commit()
    return PublicationClaim(transfer_id, backend, lease_id)


def renew_publication(database: Session, settings: Settings, claim: PublicationClaim) -> bool:
    now = datetime.now(UTC)
    changed = database.execute(
        update(DatasetPublication)
        .where(
            DatasetPublication.transfer_id == claim.transfer_id,
            DatasetPublication.backend == claim.backend,
            DatasetPublication.status == "running",
            DatasetPublication.lease_id == claim.lease_id,
            DatasetPublication.lease_expires_at > now,
        )
        .values(lease_expires_at=now + timedelta(seconds=settings.publication_lease_seconds))
    ).rowcount
    database.commit()
    return changed == 1


def finish_publication(
    database: Session,
    settings: Settings,
    claim: PublicationClaim,
    result: PublishedDataset | None,
    error: str | None = None,
) -> bool:
    job = database.get(DatasetPublication, (claim.transfer_id, claim.backend), with_for_update=True)
    now = datetime.now(UTC)
    if (
        job is None
        or job.status != "running"
        or job.lease_id != claim.lease_id
        or job.lease_expires_at is None
        or _utc(job.lease_expires_at) <= now
    ):
        database.rollback()
        return False
    job.lease_id = None
    job.lease_expires_at = None
    if result is None:
        job.error = error
        job.status = "failed"
        if job.attempt_count < settings.publication_max_attempts:
            job.status = "pending"
            job.retry_at = now + timedelta(seconds=min(300, 5 * 2 ** min(job.attempt_count - 1, 6)))
    else:
        job.status = "published"
        job.locator = result.locator
        job.manifest = result.manifest
        job.published_at = now
        transfer_public_id = database.scalar(
            select(Transfer.public_id).where(Transfer.id == claim.transfer_id)
        )
        record_event(
            database,
            actor="worker:dataset-publication",
            action="transfer.dataset_published",
            object_type="transfer",
            object_id=transfer_public_id,
            metadata={"backend": claim.backend, "dataset_id": result.manifest["dataset_id"]},
        )
    database.commit()
    return True


def _renew_until_stopped(stop: threading.Event, settings: Settings, claim: PublicationClaim):
    interval = settings.publication_lease_seconds / 3
    while not stop.wait(interval):
        try:
            with SessionLocal() as database:
                if not renew_publication(database, settings, claim):
                    return
        except Exception:
            logger.warning("publication_lease_renewal_failed")


def run_publication(
    settings: Settings,
    storage: ObjectStorage,
    target: DiskPublication | SeaweedPublication,
    claim: PublicationClaim,
) -> None:
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_renew_until_stopped, args=(stop, settings, claim), daemon=True
    )
    heartbeat.start()
    try:
        with SessionLocal() as database:
            transfer = database.get(
                Transfer,
                claim.transfer_id,
                options=[selectinload(Transfer.transport_objects).selectinload(TransferObject.files)],
            )
            if transfer is None:
                return
            database.expunge_all()
        try:
            result = publish_transfer(transfer, storage, target, claim.lease_id.hex)
        except Exception as error:
            # Storage exceptions can contain URI or configuration details.
            logger.warning("publication_attempt_failed", extra={"error_type": type(error).__name__})
            with SessionLocal() as database:
                finish_publication(database, settings, claim, None, type(error).__name__)
        else:
            with SessionLocal() as database:
                if not finish_publication(database, settings, claim, result):
                    logger.warning("publication_lease_lost_before_commit")
    finally:
        stop.set()
        heartbeat.join()


def main() -> None:
    configure_logging()
    settings = get_settings()
    if settings.publication_backend == "disabled":
        logger.info("dataset_publication_disabled")
        return
    storage = get_object_storage()
    target = (
        DiskPublication(settings.publication_disk_root)
        if settings.publication_backend == "disk"
        else SeaweedPublication(storage, settings.publication_s3_prefix)
    )
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    while not stop.is_set():
        try:
            with SessionLocal() as database:
                claim = claim_publication(database, settings)
            if claim is None:
                stop.wait(settings.publication_poll_seconds)
            else:
                run_publication(settings, storage, target, claim)
        except Exception:
            logger.warning("publication_worker_iteration_failed")
            stop.wait(settings.publication_poll_seconds)


if __name__ == "__main__":
    main()
