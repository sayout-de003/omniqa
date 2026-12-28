"""Requests that may have an effect outside the application under test, or remove data. The control plane leaves them out of
a plan and the worker refuses them again. The name is all that is known, so a doubtful one counts."""

import re

_WORDS = r"(?:^|[/_\-.\s])(?:{})(?:$|[/_\-.\s])"
_MESSAGE = re.compile(_WORDS.format(
    r"e?mails?|sms|notify|notifications?|invites?|invitations?|messages?|send|resend|broadcast|newsletters?|campaigns?|webhooks?|"
    r"contact|fax|push|remind(?:er)?s?|publish|tweet|slack|share|forgot(?:[_-]password)?|reset[_-]password|password[_-]reset"), re.I)
_MONEY = re.compile(_WORDS.format(
    r"pay|payments?|charges?|payouts?|pay[_-]outs?|transfers?|withdraw(?:als?)?|deposits?|refunds?|captures?|checkouts?|purchases?|"
    r"donat(?:e|ions?)|subscribe|top[_-]?ups?|settle(?:ments?)?|disburse(?:ments?)?|remit(?:tances?)?"), re.I)

_REMOVAL = re.compile(_WORDS.format(r"delete|remove|destroy|purge|wipe|erase|truncate|clear|reset|empty|drop"), re.I)


def _spaced(path: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", re.sub(r"\{[^}]*\}", "", path.split("?")[0]))


def sends_message(method: str, path: str) -> bool:
    """The request may reach a person: an email, a text message, a webhook."""
    return method.upper() not in ("GET", "HEAD", "OPTIONS") and bool(_MESSAGE.search(_spaced(path)))


def moves_money(method: str, path: str) -> bool:
    """The request may reach a payment provider. Its name is all that is known from outside."""
    return method.upper() not in ("GET", "HEAD", "OPTIONS") and bool(_MONEY.search(_spaced(path)))


def removes_data(method: str, path: str) -> bool:
    """DELETE, or another method on an address that says the same, such as POST /items/{id}/delete."""
    return method.upper() == "DELETE" or (method.upper() not in ("GET", "HEAD", "OPTIONS") and bool(_REMOVAL.search(_spaced(path))))
