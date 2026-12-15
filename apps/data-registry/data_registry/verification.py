import hashlib
import io
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import blake3
import xxhash
import zstandard
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, lazyload, selectinload

from .audit import record_event
from .config import Settings
from .models import Transfer, TransferFile, TransferObject, VerificationAttempt
from .pack import PackFormatError, iter_pack_members
from .storage import ObjectStorage


@dataclass(frozen=True)
class VerificationClaim:
    transfer_id: uuid.UUID
    attempt_id: uuid.UUID


class VerificationMismatch(Exception):
    pass


class VerificationLeaseLost(Exception):
    pass


def _within_budget(transfer: Transfer, settings: Settings) -> bool:
    return (
        transfer.verification_attempt_count - transfer.verification_retry_base
        < settings.verification_max_attempts
    )


def _lock_transfer(database: Session, transfer_id: uuid.UUID) -> Transfer | None:
    return database.scalar(
        select(Transfer)
        .options(lazyload("*"))
        .where(Transfer.id == transfer_id)
        .with_for_update(of=Transfer)
        .execution_options(populate_existing=True)
    )


def _owns_claim(
    transfer: Transfer | None, attempt: VerificationAttempt | None, now: datetime
) -> bool:
    if transfer is None or attempt is None or transfer.verification_lease_expires_at is None:
        return False
    expires_at = transfer.verification_lease_expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return (
        transfer.status == "verifying"
        and attempt.status == "running"
        and attempt.transfer_id == transfer.id
        and attempt.attempt_number == transfer.verification_attempt_count
        and expires_at > now
    )


def claim_transfer(database: Session, settings: Settings) -> VerificationClaim | None:
    now = datetime.now(UTC)
    lease_time = timedelta(seconds=settings.verification_lease_seconds)
    stale_before = now - lease_time
    transfer = database.scalar(
        select(Transfer)
        .options(lazyload("*"))
        .where(
            or_(
                (Transfer.status == "finalizing")
                & or_(
                    Transfer.verification_retry_after.is_(None),
                    Transfer.verification_retry_after <= now,
                ),
                (Transfer.status == "verifying")
                & or_(
                    Transfer.verification_lease_expires_at <= now,
                    Transfer.verification_lease_expires_at.is_(None)
                    & or_(
                        Transfer.verification_started_at.is_(None),
                        Transfer.verification_started_at <= stale_before,
                    ),
                ),
            ),
        )
        .order_by(Transfer.completed_at, Transfer.created_at)
        .limit(1)
        .with_for_update(skip_locked=True, of=Transfer)
    )
    if transfer is None:
        database.rollback()
        return None

    if transfer.status == "verifying" or not _within_budget(transfer, settings):
        abandoned = database.scalar(
            select(VerificationAttempt).where(
                VerificationAttempt.transfer_id == transfer.id,
                VerificationAttempt.attempt_number == transfer.verification_attempt_count,
                VerificationAttempt.status == "running",
            )
        )
        error = (
            "verification worker lease expired"
            if transfer.status == "verifying"
            else "verification attempt budget exhausted"
        )
        _record_failure(database, transfer, abandoned, error, settings, now)
        database.commit()
        return None

    transfer.status = "verifying"
    transfer.verification_started_at = now
    transfer.verification_lease_expires_at = now + lease_time
    transfer.verification_retry_after = None
    transfer.verification_attempt_count += 1
    transfer.verification_error = None
    attempt = VerificationAttempt(
        transfer_id=transfer.id,
        attempt_number=transfer.verification_attempt_count,
        status="running",
    )
    database.add(attempt)
    database.flush()
    record_event(
        database,
        actor="worker:ingest-verifier",
        action="transfer.verification_started",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={"attempt_number": attempt.attempt_number},
    )
    claim = VerificationClaim(transfer_id=transfer.id, attempt_id=attempt.id)
    database.commit()
    return claim


def renew_claim(database: Session, settings: Settings, claim: VerificationClaim) -> bool:
    transfer = _lock_transfer(database, claim.transfer_id)
    attempt = database.get(VerificationAttempt, claim.attempt_id, populate_existing=True)
    now = datetime.now(UTC)
    if not _owns_claim(transfer, attempt, now):
        database.rollback()
        return False
    assert transfer is not None
    transfer.verification_lease_expires_at = now + timedelta(
        seconds=settings.verification_lease_seconds
    )
    database.commit()
    return True


def verify_claim(
    database: Session,
    storage: ObjectStorage,
    settings: Settings,
    claim: VerificationClaim,
    claim_lost: Callable[[], bool] | None = None,
) -> bool:
    transfer = database.scalar(
        select(Transfer)
        .options(
            lazyload("*"),
            selectinload(Transfer.transport_objects).selectinload(TransferObject.files),
        )
        .where(Transfer.id == claim.transfer_id)
    )
    attempt = database.get(VerificationAttempt, claim.attempt_id)
    if not _owns_claim(transfer, attempt, datetime.now(UTC)):
        database.rollback()
        return False
    assert transfer is not None

    # Retain the immutable metadata snapshot without holding a transaction or row lock
    # while reading any objects. Only a still-active claim may apply these results.
    database.expunge_all()
    database.rollback()

    def check_claim() -> None:
        if claim_lost is not None and claim_lost():
            raise VerificationLeaseLost

    file_results: dict[uuid.UUID, tuple[int, str]] = {}
    transport_bytes = 0
    failure: tuple[str, bool] | None = None
    try:
        for transport_object in transfer.transport_objects:
            check_claim()
            transport_bytes += storage.object_size(transport_object.object_key)
            object_results = verify_transport_object(storage, transport_object, check_claim)
            for transfer_file, size, digest in object_results:
                file_results[transfer_file.id] = (size, digest)
        if len(file_results) != transfer.file_count:
            raise VerificationMismatch("verified files do not match manifest file count")
        check_claim()
    except VerificationLeaseLost:
        return False
    except VerificationMismatch as error:
        failure = (str(error), True)
    except Exception as error:
        failure = (f"object storage error: {type(error).__name__}", False)

    transfer = _lock_transfer(database, claim.transfer_id)
    attempt = database.get(VerificationAttempt, claim.attempt_id, populate_existing=True)
    now = datetime.now(UTC)
    if not _owns_claim(transfer, attempt, now):
        database.rollback()
        return False
    assert transfer is not None and attempt is not None

    if failure is not None:
        error, permanent = failure
        _record_failure(database, transfer, attempt, error, settings, now, permanent)
        database.commit()
        return True

    for transfer_file in transfer.files:
        transfer_file.verified_size, transfer_file.verified_sha256 = file_results[transfer_file.id]
        transfer_file.verified_at = now
        transfer_file.verification_error = None
        transfer_file.status = "verified"
    for transport_object in transfer.transport_objects:
        transport_object.status = "verified"
    transfer.status = "complete"
    transfer.transport_bytes = transport_bytes
    transfer.verified_at = now
    transfer.verification_error = None
    transfer.verification_lease_expires_at = None
    attempt.status = "complete"
    attempt.completed_at = now
    attempt.verified_file_count = len(file_results)
    attempt.verified_bytes = sum(size for size, _ in file_results.values())
    record_event(
        database,
        actor="worker:ingest-verifier",
        action="transfer.verified",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={
            "manifest_sha256": transfer.manifest_sha256,
            "file_count": attempt.verified_file_count,
            "original_bytes": attempt.verified_bytes,
        },
    )
    database.commit()
    return True


def _record_failure(
    database: Session,
    transfer: Transfer,
    attempt: VerificationAttempt | None,
    error: str,
    settings: Settings,
    now: datetime,
    permanent: bool = False,
) -> None:
    terminal = permanent or not _within_budget(transfer, settings)
    transfer.status = "failed" if terminal else "finalizing"
    transfer.verification_lease_expires_at = None
    transfer.verification_error = error
    if terminal:
        transfer.verification_retry_after = None
        for file in transfer.files:
            if file.status != "verified":
                file.verification_error = error
    else:
        used_attempts = transfer.verification_attempt_count - transfer.verification_retry_base
        retry_seconds = min(60, 2 ** max(0, min(used_attempts - 1, 6)))
        transfer.verification_retry_after = now + timedelta(seconds=retry_seconds)

    status = "failed" if terminal else "retryable"
    if attempt is not None:
        attempt.status = status
        attempt.completed_at = now
        attempt.error = error
    record_event(
        database,
        actor="worker:ingest-verifier",
        action="transfer.verification_failed",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={
            "attempt_number": transfer.verification_attempt_count,
            "status": status,
            "error": error,
        },
    )


def verify_file(
    storage: ObjectStorage,
    transfer_file: TransferFile,
    check_claim: Callable[[], None] | None = None,
) -> tuple[int, str]:
    body = storage.open_object(transfer_file.object_key)
    reader = body
    if transfer_file.compression == "zstd":
        reader = zstandard.ZstdDecompressor().stream_reader(body)
    elif transfer_file.compression != "none":
        body.close()
        raise VerificationMismatch(
            f"{transfer_file.relative_path}: unsupported compression {transfer_file.compression}"
        )
    try:
        return hash_stream(reader, transfer_file.hash_algorithm or "sha256", check_claim)
    finally:
        reader.close()
        if reader is not body:
            body.close()


def verify_file_against_manifest(
    storage: ObjectStorage,
    transfer_file: TransferFile,
    check_claim: Callable[[], None] | None = None,
) -> tuple[int, str]:
    size, digest = verify_file(storage, transfer_file, check_claim)
    if size != transfer_file.original_size:
        raise VerificationMismatch(
            f"{transfer_file.relative_path}: expected "
            f"{transfer_file.original_size} bytes, got {size}"
        )
    if digest != transfer_file.original_sha256:
        label = (
            "SHA-256"
            if (transfer_file.hash_algorithm or "sha256") == "sha256"
            else (transfer_file.hash_algorithm or "sha256").upper()
        )
        raise VerificationMismatch(
            f"{transfer_file.relative_path}: {label} does not match immutable manifest"
        )
    return size, digest


def verify_transport_object(
    storage: ObjectStorage,
    transport_object: TransferObject,
    check_claim: Callable[[], None] | None = None,
) -> list[tuple[TransferFile, int, str]]:
    files = sorted(transport_object.files, key=lambda item: item.member_index or 0)
    if transport_object.kind == "file":
        if len(files) != 1:
            raise VerificationMismatch("standalone transport object must contain exactly one file")
        size, digest = verify_file_against_manifest(storage, files[0], check_claim)
        return [(files[0], size, digest)]
    if transport_object.kind != "pack":
        raise VerificationMismatch(f"unsupported transport object kind {transport_object.kind}")

    body = storage.open_object(transport_object.object_key)
    results: list[tuple[TransferFile, int, str]] = []
    try:
        try:
            for index, member in enumerate(iter_pack_members(body)):
                if index >= len(files):
                    raise VerificationMismatch("pack contains an unexpected extra member")
                expected = files[index]
                if (
                    member.path != expected.relative_path
                    or member.size != expected.original_size
                    or member.digest_algorithm != expected.hash_algorithm
                    or member.digest != expected.original_sha256
                ):
                    raise VerificationMismatch(
                        f"{expected.relative_path}: pack member metadata does not match manifest"
                    )
                size, digest = hash_stream(member.reader, expected.hash_algorithm, check_claim)
                if size != expected.original_size or digest != expected.original_sha256:
                    raise VerificationMismatch(
                        f"{expected.relative_path}: pack content does not match immutable manifest"
                    )
                results.append((expected, size, digest))
        except PackFormatError as error:
            raise VerificationMismatch(f"invalid Courier pack: {error}") from error
    finally:
        body.close()
    if len(results) != len(files):
        raise VerificationMismatch("pack ended before every manifest member was present")
    return results


def hash_stream(
    reader, algorithm: str, check_claim: Callable[[], None] | None = None
) -> tuple[int, str]:
    if algorithm == "sha256":
        digest = hashlib.sha256()
    elif algorithm == "xxhash3":
        digest = xxhash.xxh3_128()
    elif algorithm == "blake3":
        digest = blake3.blake3()
    else:
        raise VerificationMismatch(f"unsupported hash algorithm {algorithm}")
    size = 0
    while chunk := reader.read(io.DEFAULT_BUFFER_SIZE * 128):
        if check_claim is not None:
            check_claim()
        digest.update(chunk)
        size += len(chunk)
    return size, digest.hexdigest()
