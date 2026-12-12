"""Produce news items from local ``*.jsonl`` FEED exports into Kafka.

Reads the per-spider ``run_reports/items/*.jsonl`` files and publishes each
normalized item to the ``news_pipeline`` Kafka topic, where
``tools/kafka_consume.py`` reads them into PostgreSQL. Use ``--dry-run`` to
count and preview without touching Kafka.

Examples::

    # Produce all items under run_reports/items to Kafka.
    uv run python tools/kafka_produce.py

    # Preview 5 messages without publishing.
    uv run python tools/kafka_produce.py --dry-run --max-messages 5
"""

import argparse
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.runtime.kafka_producer import (
    DEFAULT_BOOTSTRAP_SERVERS,
    DEFAULT_TOPIC,
    KafkaNewsProducer,
    item_to_message,
)
from app.runtime.runner import configure_output_streams


def _load_settings():
    from scrapy.settings import Settings

    settings = Settings()
    settings.setmodule("app.settings")
    return settings


def _setup_logging():
    configure_output_streams()
    logger = logging.getLogger("app.runtime.kafka_producer")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)sZ %(levelname)s [%(name)s] %(message)s", datefmt="%Y-%m-%dT%H:%M:%S"
        )
    )
    logger.addHandler(handler)
    return logger


def parse_args(argv=None):
    settings = _load_settings()
    parser = argparse.ArgumentParser(description="Produce news items from .jsonl files into Kafka.")
    parser.add_argument(
        "--bootstrap-servers",
        default=settings.get("KAFKA_BOOTSTRAP_SERVERS") or DEFAULT_BOOTSTRAP_SERVERS,
        help="Kafka bootstrap servers, e.g. host:9092",
    )
    parser.add_argument("--topic", default=settings.get("KAFKA_TOPIC") or DEFAULT_TOPIC)
    parser.add_argument("--security-protocol", default=settings.get("KAFKA_SECURITY_PROTOCOL") or None)
    parser.add_argument("--sasl-mechanism", default=settings.get("KAFKA_SASL_MECHANISM") or None)
    parser.add_argument("--sasl-username", default=settings.get("KAFKA_SASL_USERNAME") or None)
    parser.add_argument("--sasl-password", default=settings.get("KAFKA_SASL_PASSWORD") or None)
    parser.add_argument(
        "--items-dir",
        default=str(ROOT / "run_reports" / "items"),
        help="directory containing per-spider *.jsonl item files",
    )
    parser.add_argument("--max-messages", type=int, default=None, help="produce at most N messages, then exit")
    parser.add_argument("--dry-run", action="store_true", help="count and preview without publishing to Kafka")
    return parser.parse_args(argv), settings


def iter_items(items_dir):
    path = Path(items_dir)
    if not path.is_dir():
        raise SystemExit(f"items dir not found: {path}")
    for jsonl in sorted(path.glob("*.jsonl")):
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def main(argv=None):
    args, settings = parse_args(argv)
    logger = _setup_logging()

    producer = None
    if not args.dry_run:
        producer = KafkaNewsProducer(
            bootstrap_servers=args.bootstrap_servers,
            topic=args.topic,
            security_protocol=args.security_protocol,
            sasl_mechanism=args.sasl_mechanism,
            sasl_username=args.sasl_username,
            sasl_password=args.sasl_password,
            logger=logger,
        )
        producer.open()

    published = 0
    skipped = 0
    try:
        for item in iter_items(args.items_dir):
            message = item_to_message(item)
            if message is None:
                skipped += 1
                continue
            if not args.dry_run:
                producer.publish(message)
            published += 1
            if args.max_messages and published >= args.max_messages:
                break
    finally:
        if producer is not None:
            producer.close()

    logger.info("KAFKA_PRODUCE_SUMMARY published=%s skipped=%s", published, skipped)
    return 0


if __name__ == "__main__":
    sys.exit(main())
