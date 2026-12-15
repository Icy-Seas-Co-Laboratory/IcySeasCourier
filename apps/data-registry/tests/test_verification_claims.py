import hashlib
import io
import logging
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from threading import Event, Thread

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from data_registry import worker
from data_registry.api import retry_failed_transfer
from data_registry.config import Settings
from data_registry.db import Base
from data_registry.models import (
    CourierSession,
    Project,
    Transfer,
    TransferFile,
    TransferObject,
    UploadInvitation,
    VerificationAttempt,
)
from data_registry.verification import claim_transfer, renew_claim, verify_claim

PAYLOAD = b"date,temperature\n2026-12-15,5.32\n"
POSTGRES_URL = os.environ.get("COURIER_TEST_POSTGRES_URL")


@pytest.fixture(params=("sqlite", "postgresql") if POSTGRES_URL else ("sqlite",))
def queue_database(
    request: pytest.FixtureRequest, database_factory: sessionmaker[Session]
) -> Iterator[sessionmaker[Session]]:
    if request.param == "sqlite":
        yield database_factory
        return

    assert POSTGRES_URL is not None
    control = create_engine(POSTGRES_URL)
    schema = f"courier_verify_{uuid.uuid4().hex}"
    with control.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_engine(POSTGRES_URL, connect_args={"options": f"-csearch_path={schema}"})
    try:
        Base.metadata.create_all(engine)
        yield sessionmaker(engine, expire_on_commit=False)
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        control.dispose()


def create_finalized_transfer(
    factory: sessionmaker[Session], sequence: int = 1
) -> tuple[uuid.UUID, str]:
    now = datetime.now(UTC)
    with factory() as database:
        project = Project(project_code=f"P{28000 + sequence}", name="Verification queue fixture")
        invitation = UploadInvitation(
            token_hash=f"invite-{sequence}",
            created_by="fixture",
            expires_at=now + timedelta(days=1),
        )
        invitation.projects = [project]
        session = CourierSession(
            invitation=invitation,
            token_hash=f"access-{sequence}",
            client_identifier="fixture",
            courier_version="0.4.4",
            expires_at=now + timedelta(hours=1),
        )
        database.add(session)
        database.flush()
        transfer = Transfer(
            public_id=f"ISC-TR-VERIFY-QUEUE-{sequence}",
            project=project,
            invitation_id=invitation.id,
            client_session_id=session.id,
            idempotency_key="draft",
            courier_version="0.4.4",
            manifest_version=3,
            source_name="specimen",
            file_count=1,
            original_bytes=len(PAYLOAD),
            status="finalizing",
            manifest_sha256="a" * 64,
            manifest_submitted_at=now,
            completed_at=now,
        )
        item = TransferObject(
            id=uuid.uuid4(),
            kind="file",
            compression="none",
            encoding_version=1,
            original_bytes=len(PAYLOAD),
            object_key=f"fixture/{sequence}/payload",
            status="uploaded",
        )
        file = TransferFile(
            relative_path="casts/001.csv",
            original_size=len(PAYLOAD),
            original_sha256=hashlib.sha256(PAYLOAD).hexdigest(),
            modified_at=now,
            compression="none",
            transport_encoding_version=1,
            object_key=item.object_key,
            status="uploaded",
            transport_object=item,
            member_index=0,
        )
        transfer.transport_objects = [item]
        transfer.files = [file]
        database.add(transfer)
        database.commit()
        return transfer.id, transfer.public_id


class StoredPayload:
    def object_size(self, _key: str) -> int:
        return len(PAYLOAD)

    def open_object(self, _key: str) -> io.BytesIO:
        return io.BytesIO(PAYLOAD)


def test_renew_preserves_claim_and_prevents_double_acquisition(
    queue_database: sessionmaker[Session], settings: Settings
) -> None:
    transfer_id, _ = create_finalized_transfer(queue_database)
    with queue_database() as database:
        claim = claim_transfer(database, settings)
        assert claim is not None
        transfer = database.get(Transfer, transfer_id)
        earlier = datetime.now(UTC) + timedelta(seconds=10)
        transfer.verification_lease_expires_at = earlier
        database.commit()
    with queue_database() as database:
        assert renew_claim(database, settings, claim)
        assert claim_transfer(database, settings) is None
        transfer = database.get(Transfer, transfer_id)
        deadline = transfer.verification_lease_expires_at
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        assert deadline > earlier
        assert transfer.verification_attempt_count == 1


def test_stale_worker_cannot_apply_evidence_after_reassignment(
    queue_database: sessionmaker[Session], settings: Settings
) -> None:
    transfer_id, _ = create_finalized_transfer(queue_database)
    with queue_database() as database:
        old_claim = claim_transfer(database, settings)
        assert old_claim is not None

    with queue_database() as stale_worker:

        class ExpiringStorage(StoredPayload):
            def open_object(self, key: str) -> io.BytesIO:
                # The verifier released the metadata transaction before reading S3.
                assert not stale_worker.in_transaction()
                past = datetime.now(UTC) - timedelta(seconds=1)
                with queue_database() as database:
                    transfer = database.scalar(
                        select(Transfer)
                        .where(Transfer.id == transfer_id)
                        .with_for_update(nowait=True, of=Transfer)
                    )
                    transfer.verification_lease_expires_at = past
                    database.commit()
                    assert claim_transfer(database, settings) is None
                    assert database.get(VerificationAttempt, old_claim.attempt_id).status == (
                        "retryable"
                    )
                    transfer = database.get(Transfer, transfer_id)
                    assert transfer.verification_retry_after is not None
                    assert claim_transfer(database, settings) is None
                    transfer.verification_retry_after = past
                    database.commit()
                    self.new_claim = claim_transfer(database, settings)
                    assert self.new_claim is not None
                return super().open_object(key)

        storage = ExpiringStorage()
        assert not verify_claim(stale_worker, storage, settings, old_claim)

    with queue_database() as database:
        assert not renew_claim(database, settings, old_claim)
        transfer = database.get(Transfer, transfer_id)
        assert transfer.status == "verifying"
        assert transfer.files[0].verified_at is None
        assert verify_claim(database, StoredPayload(), settings, storage.new_claim)
        transfer = database.get(Transfer, transfer_id)
        assert transfer.status == "complete"
        assert transfer.verified_at is not None
        assert transfer.files[0].verified_sha256 == hashlib.sha256(PAYLOAD).hexdigest()


def test_abandoned_final_attempt_releases_queue_and_manual_retry_keeps_history(
    queue_database: sessionmaker[Session], settings: Settings
) -> None:
    settings = settings.model_copy(update={"verification_max_attempts": 1})
    transfer_id, public_id = create_finalized_transfer(queue_database)
    with queue_database() as database:
        first = claim_transfer(database, settings)
        assert first is not None
        transfer = database.get(Transfer, transfer_id)
        transfer.verification_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        database.commit()
        assert claim_transfer(database, settings) is None
        assert database.get(Transfer, transfer_id).status == "failed"
        assert database.get(VerificationAttempt, first.attempt_id).status == "failed"

        retry_failed_transfer(public_id, database, "fixture-admin")
        second = claim_transfer(database, settings)
        assert second is not None
        assert verify_claim(database, StoredPayload(), settings, second)
        assert database.get(Transfer, transfer_id).verification_attempt_count == 2
        assert database.get(VerificationAttempt, first.attempt_id).status == "failed"
        assert database.get(VerificationAttempt, second.attempt_id).status == "complete"


def test_claim_skips_rows_locked_by_another_worker(
    queue_database: sessionmaker[Session], settings: Settings
) -> None:
    if queue_database.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL row-level locks")
    transfer_id, _ = create_finalized_transfer(queue_database)
    available_id, _ = create_finalized_transfer(queue_database, sequence=2)
    with queue_database() as locking_worker, queue_database() as claiming_worker:
        locking_worker.scalar(
            select(Transfer).where(Transfer.id == transfer_id).with_for_update(of=Transfer)
        )
        claim = claim_transfer(claiming_worker, settings)
        assert claim is not None and claim.transfer_id == available_id
        assert claim_transfer(claiming_worker, settings) is None
        locking_worker.rollback()
        released = claim_transfer(claiming_worker, settings)
        assert released is not None and released.transfer_id == transfer_id


def test_worker_renews_during_a_slow_storage_read(
    queue_database: sessionmaker[Session], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    if queue_database.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires independent connections for the verification heartbeat")
    settings = settings.model_copy(update={"verification_lease_seconds": 1})
    transfer_id, _ = create_finalized_transfer(queue_database)
    with queue_database() as database:
        claim = claim_transfer(database, settings)
        assert claim is not None
    monkeypatch.setattr(worker, "SessionLocal", queue_database)
    finished, lost = Event(), Event()
    heartbeat = Thread(
        target=worker.renew_while_running,
        args=(claim, settings, finished, lost, logging.getLogger(__name__)),
    )

    class SlowStorage(StoredPayload):
        def open_object(self, key: str) -> io.BytesIO:
            # The read must outlast the original lease without blocking the heartbeat.
            lost.wait(1.2)
            return super().open_object(key)

    heartbeat.start()
    try:
        with queue_database() as database:
            assert verify_claim(database, SlowStorage(), settings, claim, lost.is_set)
            transfer = database.get(Transfer, transfer_id)
            assert transfer.status == "complete"
    finally:
        finished.set()
        heartbeat.join()
