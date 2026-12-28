"""Built-in stand-ins for the services around the front desk. Nothing leaves the application."""

import time

ANSWER_SECONDS = 0.3


def withdraw_door_code(booking_id: int) -> None:
    time.sleep(ANSWER_SECONDS)


def screen_transfer(sender_id: int, recipient_id: int, amount_cents: int) -> None:
    time.sleep(ANSWER_SECONDS)
