"""Outbound notification calls."""

import requests

MAIL_URL = "https://mail.example.invalid"
SMS_URL = "https://sms.example.invalid"


def send_email(order_id: int) -> None:
    requests.post(f"{MAIL_URL}/send", json={"order": order_id}).raise_for_status()


def send_sms(order_id: int) -> None:
    requests.post(f"{SMS_URL}/send", json={"order": order_id}, timeout=5).raise_for_status()
