"""Consumes order events from RabbitMQ and sends notifications."""

import json
import logging

import pika

from worker.sender import send_email, send_sms

log = logging.getLogger(__name__)
QUEUE = "notifications"


def on_order_created(channel, method, properties, body):
    order = json.loads(body)
    try:
        send_email(order["Id"])
    except Exception:
        pass
    try:
        send_sms(order["Id"])
    except Exception:
        log.exception("sms failed")
    channel.basic_ack(method.delivery_tag)


def main() -> None:
    connection = pika.BlockingConnection(pika.ConnectionParameters("rabbitmq"))
    channel = connection.channel()
    channel.queue_declare(queue=QUEUE, durable=True)
    channel.queue_bind(queue=QUEUE, exchange="orders", routing_key="orders.created")
    channel.basic_consume(queue=QUEUE, on_message_callback=on_order_created)
    channel.start_consuming()


if __name__ == "__main__":
    main()
