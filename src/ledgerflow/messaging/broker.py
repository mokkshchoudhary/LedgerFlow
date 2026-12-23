import json

import pika

from ledgerflow.config import Settings, get_settings
from ledgerflow.observability.tracing import current_trace_context

EXCHANGE = "ledgerflow.events.v1"
WORK_QUEUE = "ledgerflow.work.v1"
ACTIVITY_QUEUE = "ledgerflow.activity.v1"
RETRY_EXCHANGE = "ledgerflow.retry.v1"
RETRY_QUEUE = "ledgerflow.retry.5s.v1"
RETRY_LEVELS = (5, 15, 30, 60)
DEAD_EXCHANGE = "ledgerflow.dead.v1"
DEAD_QUEUE = "ledgerflow.dead.v1"
ROUTING_KEY = "operation.requested"


def connection(
    settings: Settings | None = None, *, connect_timeout: float = 10
) -> pika.BlockingConnection:
    config = settings or get_settings()
    credentials = pika.PlainCredentials("ledgerflow", config.secret("rabbitmq_password"))
    return pika.BlockingConnection(
        pika.ConnectionParameters(
            host=config.rabbitmq_host,
            port=config.rabbitmq_port,
            virtual_host=config.rabbitmq_vhost,
            credentials=credentials,
            heartbeat=30,
            blocked_connection_timeout=10,
            socket_timeout=connect_timeout,
            stack_timeout=connect_timeout + 5,
        )
    )


def resource_name(name: str, settings: Settings | None = None) -> str:
    config = settings or get_settings()
    return f"{config.rabbitmq_queue_prefix}{name}"


def work_queue(settings: Settings | None = None) -> str:
    return resource_name(WORK_QUEUE, settings)


def activity_queue(settings: Settings | None = None) -> str:
    return resource_name(ACTIVITY_QUEUE, settings)


def retry_exchange(settings: Settings | None = None) -> str:
    return resource_name(RETRY_EXCHANGE, settings)


def dead_exchange(settings: Settings | None = None) -> str:
    return resource_name(DEAD_EXCHANGE, settings)


def events_exchange(settings: Settings | None = None) -> str:
    return resource_name(EXCHANGE, settings)


def declare(
    channel: pika.adapters.blocking_connection.BlockingChannel,
    settings: Settings | None = None,
) -> None:
    events = events_exchange(settings)
    retry = retry_exchange(settings)
    dead = dead_exchange(settings)
    channel.exchange_declare(events, "direct", durable=True)
    channel.exchange_declare(retry, "direct", durable=True)
    channel.exchange_declare(dead, "direct", durable=True)
    work = work_queue(settings)
    channel.queue_declare(
        work,
        durable=True,
        arguments={"x-dead-letter-exchange": dead, "x-dead-letter-routing-key": "poison"},
    )
    channel.queue_bind(work, events, ROUTING_KEY)
    activity = activity_queue(settings)
    channel.queue_declare(
        activity,
        durable=True,
        arguments={"x-max-length": 10_000, "x-message-ttl": 86_400_000},
    )
    channel.queue_bind(activity, events, "operation.updated")
    for level in RETRY_LEVELS:
        queue = retry_queue(level, settings)
        channel.queue_declare(
            queue,
            durable=True,
            arguments={
                "x-message-ttl": level * 1000,
                "x-dead-letter-exchange": events,
                "x-dead-letter-routing-key": ROUTING_KEY,
            },
        )
        channel.queue_bind(queue, retry, retry_routing_key(level))
    dead_queue = resource_name(DEAD_QUEUE, settings)
    channel.queue_declare(dead_queue, durable=True)
    channel.queue_bind(dead_queue, dead, "poison")


def publish(
    channel: pika.adapters.blocking_connection.BlockingChannel,
    envelope: dict,
    *,
    settings: Settings,
    retry: bool = False,
    retry_level: int | None = None,
) -> None:
    event_type = envelope.get("type")
    route = (
        ROUTING_KEY
        if event_type
        in {
            "payment.capture.requested",
            "payment.refund.requested",
            "payment.payout.requested",
        }
        else "operation.updated"
    )
    channel.basic_publish(
        exchange=retry_exchange(settings) if retry else events_exchange(settings),
        routing_key=retry_routing_key(retry_level or RETRY_LEVELS[0]) if retry else route,
        body=json.dumps(envelope, separators=(",", ":")).encode(),
        mandatory=True,
        properties=pika.BasicProperties(
            content_type="application/json",
            delivery_mode=2,
            message_id=envelope["event_id"],
            type=envelope["type"],
            headers={
                "schema_version": 1,
                "correlation_id": envelope.get("correlation_id", ""),
                **current_trace_context(),
            },
        ),
    )


def retry_queue(level: int, settings: Settings | None = None) -> str:
    if level not in RETRY_LEVELS:
        raise ValueError("unsupported_retry_level")
    return resource_name(f"ledgerflow.delay.{level}s.v1", settings)


def retry_routing_key(level: int) -> str:
    if level not in RETRY_LEVELS:
        raise ValueError("unsupported_retry_level")
    return f"operation.retry.{level}s"
