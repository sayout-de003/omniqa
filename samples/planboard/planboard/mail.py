"""Built-in outbox for demonstration. Nothing leaves the application: the invitation link is shown on the members page."""

import time

DELIVERY_SECONDS = 0.3


def deliver(address: str, subject: str) -> None:
    time.sleep(DELIVERY_SECONDS)
