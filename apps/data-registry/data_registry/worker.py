import logging
import signal
import time
from threading import Event, Thread

from .config import Settings, get_settings
from .db import SessionLocal
from .logging_config import configure_logging
from .storage import get_object_storage
from .verification import VerificationClaim, claim_transfer, renew_claim, verify_claim

running = True


def stop(*_args) -> None:
    global running
    running = False


def renew_while_running(
    claim: VerificationClaim,
    settings: Settings,
    finished: Event,
    lost: Event,
    logger: logging.Logger,
) -> None:
    interval = settings.verification_lease_seconds / 3
    while not finished.wait(interval):
        try:
            with SessionLocal() as database:
                if not renew_claim(database, settings, claim):
                    lost.set()
                    return
        except Exception:
            logger.exception("verification_lease_renewal_failed")


def main() -> None:
    configure_logging()
    logger = logging.getLogger("data_registry.verification")
    settings = get_settings()
    storage = get_object_storage()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    logger.info("verification_worker_started")
    while running:
        try:
            with SessionLocal() as database:
                claim = claim_transfer(database, settings)
        except Exception:
            logger.exception("verification_claim_failed")
            time.sleep(settings.verification_poll_seconds)
            continue
        if claim is None:
            time.sleep(settings.verification_poll_seconds)
            continue
        logger.info("verification_started", extra={"transfer_id": str(claim.transfer_id)})
        finished, lost = Event(), Event()
        heartbeat = Thread(
            target=renew_while_running,
            args=(claim, settings, finished, lost, logger),
            name="verification-lease",
        )
        heartbeat.start()
        try:
            with SessionLocal() as database:
                committed = verify_claim(database, storage, settings, claim, lost.is_set)
        except Exception:
            logger.exception("verification_execution_failed")
            committed = None
        finally:
            finished.set()
            heartbeat.join()
        if committed is None:
            time.sleep(settings.verification_poll_seconds)
            continue
        logger.info(
            "verification_finished" if committed else "verification_lease_lost",
            extra={"transfer_id": str(claim.transfer_id)},
        )
    logger.info("verification_worker_stopped")


if __name__ == "__main__":
    main()
