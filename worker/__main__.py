"""Start the workers: `python -m worker [email] [audit] [webhook] [payments]`.

With no arguments every worker runs. Each gets its own thread and polls its
queue until SIGTERM (docker stop / Kamal deploy) or Ctrl+C; the batch in
hand is finished first, so a deploy doesn't drop messages.
"""

import argparse
import logging
import signal
import threading

from app.config import Settings, aws_session, get_settings
from app.orders import OrderStore
from worker.consumer import Handler, QueueConsumer
from worker.handlers.audit import record_audit
from worker.handlers.email import OrderEmailHandler
from worker.handlers.payments import PaymentHandler
from worker.handlers.webhook import WebhookHandler
from worker.ledger import ProcessedEvents

logger = logging.getLogger("worker")


WORKERS = ("email", "audit", "webhook", "payments")


def build_worker(name: str, settings: Settings) -> tuple[str | None, Handler]:
    """(queue name, handler) for one worker."""
    match name:
        case "email":
            ses = aws_session(settings).client("sesv2", endpoint_url=settings.aws_endpoint_url)
            return settings.email_queue_name, OrderEmailHandler(ses, settings.ses_sender_email)
        case "audit":
            return settings.audit_queue_name, record_audit
        case "webhook":
            secret = settings.webhook_signing_secret
            handler = WebhookHandler(settings.webhook_target_url, secret.get_secret_value() if secret else None)
            return settings.webhook_queue_name, handler
        case "payments":
            return settings.payments_fifo_queue_name, PaymentHandler(OrderStore(settings))
    raise ValueError(name)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m worker", description=__doc__.splitlines()[0])
    parser.add_argument("workers", nargs="*", choices=WORKERS)
    selected = parser.parse_args(argv).workers or WORKERS

    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(threadName)s %(name)s %(message)s",
    )
    if not settings.processed_events_table:
        parser.error("PROCESSED_EVENTS_TABLE must be set")

    session = aws_session(settings)
    endpoint = settings.aws_endpoint_url
    stop = threading.Event()

    threads = []
    for name in selected:
        queue_name, handler = build_worker(name, settings)
        if not queue_name:
            parser.error(f"{name.upper()}_QUEUE_NAME must be set")
        # boto3 resources are not thread-safe: each consumer gets its own.
        sqs = session.client("sqs", endpoint_url=endpoint)
        ledger = ProcessedEvents(
            session.resource("dynamodb", endpoint_url=endpoint).Table(settings.processed_events_table)
        )
        consumer = QueueConsumer(sqs, queue_name, handler, ledger, stop)
        threads.append(threading.Thread(target=consumer.run, name=name))

    def shutdown(signum, _frame):
        logger.info("Got %s, finishing current batches", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    for thread in threads:
        thread.start()
    # join() with a timeout so the main thread keeps receiving signals.
    while any(thread.is_alive() for thread in threads):
        for thread in threads:
            thread.join(timeout=1)


if __name__ == "__main__":
    main()
