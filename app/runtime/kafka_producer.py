"""Spider -> Kafka ``news_pipeline`` producer.

Publishes normalized Scrapy items to the same Kafka topic that
:class:`app.runtime.kafka_consumer.KafkaNewsConsumer` reads, so the message
shape matches what :func:`app.pipelines.NewsArticlesPipeline.map_message`
expects: ``title``, ``url``, ``content`` / ``content_md``, ``ctime`` (Unix
seconds), ``author``, ``domain``, ``image_url``, ``site_name``.
"""

import json
import logging
from datetime import datetime, timedelta, timezone

from itemadapter import ItemAdapter
from kafka import KafkaProducer

LOGGER_NAME = "app.runtime.kafka_producer"
DEFAULT_BOOTSTRAP_SERVERS = "localhost:9092"
DEFAULT_TOPIC = "news_pipeline"

SHANGHAI_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
_PUBLISH_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")


def publish_time_to_unix(value):
    """Map the project's ``%Y-%m-%d %H:%M`` Shanghai time to Unix seconds.

    Returns ``None`` when the value is missing or unparseable so the consumer
    leaves ``published_at`` NULL instead of guessing a timestamp.
    """
    text = str(value or "").strip()
    if not text:
        return None
    for pattern in _PUBLISH_TIME_FORMATS:
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            continue
        return parsed.replace(tzinfo=SHANGHAI_TZ).timestamp()
    return None


def item_to_message(item):
    """Map a normalized Scrapy item to the consumer's expected JSON message.

    Returns ``None`` when the item has no title/url, mirroring the consumer's
    ``missing_title_or_url`` skip.
    """
    data = ItemAdapter(item).asdict()
    title = str(data.get("title") or "").strip()
    url = str(data.get("canonical_url") or data.get("url") or "").strip()
    if not title or not url:
        return None
    return {
        "title": title,
        "url": url,
        "content": str(data.get("content") or "").strip() or None,
        "content_md": str(data.get("content_md") or "").strip() or None,
        "ctime": publish_time_to_unix(data.get("publish_time")),
        "author": str(data.get("author") or "").strip() or None,
        "domain": str(data.get("domain") or "").strip() or None,
        "image_url": str(data.get("image_url") or "").strip() or None,
        "site_name": str(data.get("source_site") or data.get("source") or "").strip() or None,
    }


class KafkaNewsProducer:
    """Thin wrapper over :class:`kafka.KafkaProducer` with JSON serialization."""

    def __init__(
        self,
        bootstrap_servers=DEFAULT_BOOTSTRAP_SERVERS,
        topic=DEFAULT_TOPIC,
        security_protocol=None,
        sasl_mechanism=None,
        sasl_username=None,
        sasl_password=None,
        logger=None,
    ):
        self.bootstrap_servers = bootstrap_servers
        self.topic = topic
        self.security_protocol = security_protocol
        self.sasl_mechanism = sasl_mechanism
        self.sasl_username = sasl_username
        self.sasl_password = sasl_password
        self.logger = logger or logging.getLogger(LOGGER_NAME)
        self._producer = None

    def _build_producer(self):
        kwargs = {
            "bootstrap_servers": self.bootstrap_servers,
            "value_serializer": lambda value: json.dumps(value, ensure_ascii=False).encode("utf-8"),
            # 个别站点正文可能很大（含内嵌图片/长实录），调大单请求上限与发送缓冲，
            # 避免 MessageSizeTooLargeError 直接打崩 spider。
            "max_request_size": 10 * 1024 * 1024,
            "buffer_memory": 64 * 1024 * 1024,
        }
        if self.security_protocol:
            kwargs["security_protocol"] = self.security_protocol
            if self.sasl_mechanism:
                kwargs["sasl_mechanism"] = self.sasl_mechanism
                kwargs["sasl_plain_username"] = self.sasl_username
                kwargs["sasl_plain_password"] = self.sasl_password
        return KafkaProducer(**kwargs)

    def open(self):
        self._producer = self._build_producer()

    def publish(self, message):
        if self._producer is None:
            self.open()
        self._producer.send(self.topic, message)

    def flush(self):
        if self._producer is not None:
            self._producer.flush()

    def close(self):
        if self._producer is not None:
            self.flush()
            self._producer.close()
            self._producer = None
