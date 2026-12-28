"""Ready-made objectives and the words that link plain language to features, techniques and personas. Data only: a new
objective needs a new entry here and no new code."""

from typing import TypedDict

STRATEGIES = {
    "goal": "Follow the workflows that belong to the objective, first those that nobody has verified yet",
    "unusual_path": "Repeat, interrupt, reorder and abandon workflows, go back, reload and use a second tab",
    "persona": "Do the same work as different kinds of people",
    "adversarial": "Send what the application does not expect",
    "cross_feature": "Combine features that share data",
    "regression": "Try again what failed before or depends on changed code",
}
DEFAULT_PERSONAS = ["first_time", "impatient", "error_prone", "mobile"]


class Preset(TypedDict):
    key: str
    title: str
    objective: str
    description: str
    strategies: list[str]
    personas: list[str]
    words: list[str]  # looked up in place of the objective's own words. Empty = the whole application
    needs_feature: bool


PRESETS: list[Preset] = [
    {"key": "break_workflow", "title": "Try to break this workflow", "objective": "Try to break this workflow.",
     "description": "Repeats, interrupts and abandons the workflow of the chosen feature, and sends it what it does not expect.",
     "strategies": ["unusual_path", "adversarial", "persona"], "personas": ["impatient", "error_prone", "concurrent"], "words": [],
     "needs_feature": True},
    {"key": "first_time_customer", "title": "Use it as a first-time customer", "objective": "Use the application as a first-time customer.",
     "description": "Starts on the first page, finds the way to each workflow through links, and makes the mistakes of a beginner.",
     "strategies": ["persona", "goal"], "personas": ["first_time", "error_prone", "mobile"], "words": [], "needs_feature": False},
    {"key": "wrong_refunds", "title": "Look for wrong refunds", "objective": "Look for wrong refunds.",
     "description": "Refunds, cancellations and returns: done twice, out of order and at the same time.",
     "strategies": ["goal", "unusual_path", "adversarial", "cross_feature"], "personas": ["impatient", "concurrent"],
     "words": ["refund", "return", "credit", "chargeback"], "needs_feature": False},
    {"key": "wrong_amounts", "title": "Look for wrong prices and totals", "objective": "Look for wrong prices and totals.",
     "description": "Prices, discounts, taxes and totals, with unusual quantities and combinations.",
     "strategies": ["goal", "adversarial", "cross_feature"], "personas": ["error_prone"],
     "words": ["price", "total", "discount", "coupon", "tax", "cart", "checkout", "invoice", "quote"], "needs_feature": False},
    {"key": "lost_work", "title": "Find ways to lose work", "objective": "Find ways in which people lose their work.",
     "description": "Reloads, goes back, leaves halfway, signs out in another tab and works on a poor connection.",
     "strategies": ["unusual_path", "persona"], "personas": ["impatient", "low_bandwidth", "concurrent"], "words": [], "needs_feature": False},
    {"key": "duplicates", "title": "Find duplicates", "objective": "Find ways to create the same thing twice.",
     "description": "Fast double clicks, going back after saving, and several people at once.",
     "strategies": ["unusual_path", "persona"], "personas": ["impatient", "concurrent"], "words": [], "needs_feature": False},
    {"key": "after_change", "title": "Check what the last change may have broken",
     "objective": "Check what the last change may have broken.",
     "description": "Starts with earlier defects and with features that depend on the changed files.",
     "strategies": ["regression", "goal", "cross_feature"], "personas": [], "words": [], "needs_feature": False},
]
BY_KEY = {p["key"]: p for p in PRESETS}

# Words that say nothing about a feature.
COMMON = set("""a about after again all also an and any app application are as at be been before being break broken bug but by can
check could defect do does every explore feature find for from get go happen has have how i if in into is issue it its look make may
might more must my no not of on or other our out page people possible problem really see should site so some system test that the
their them then there these they thing this those through to try under up use user using want was way we website what when where
whether which while who will with without work workflow would wrong you your correct correctly properly well""".split())

# Verbs that almost every area offers. Alone they do not choose a feature.
GENERIC = {"create", "new", "add", "edit", "update", "change", "delete", "remove", "search", "filter", "save", "open", "view", "list", "show"}

# Used only when no feature carries the word itself.
RELATED = [
    {"refund", "payment", "charge", "billing", "invoice", "return", "credit"},
    {"checkout", "cart", "basket", "order", "purchase", "buy"},
    {"price", "total", "amount", "discount", "coupon", "tax", "quote"},
    {"login", "signin", "session", "password", "auth"},
    {"register", "registration", "signup", "onboarding", "trial"},
    {"user", "member", "account", "profile", "team"},
    {"booking", "reservation", "appointment", "calendar", "slot"},
    {"stock", "inventory", "warehouse", "product", "item"},
    {"permission", "role", "admin", "access"},
    {"document", "file", "upload", "attachment"},
    {"ticket", "issue", "support", "request"},
]

TECHNIQUE_WORDS = {
    "double_submit": "twice double duplicate repeatedly fast rapid impatient",
    "repeat_workflow": "again repeat twice",
    "back_after_submit": "back return previous",
    "reload_after_submit": "reload refresh",
    "abandon_then_complete": "abandon leave halfway unfinished draft",
    "reload_midway": "reload refresh interrupt lose lost midway",
    "error_first": "mistake error empty correct missing",
    "second_tab": "tab tabs stale window",
    "signed_out_midway": "logout session expired expire signed",
    "offline_then_retry": "offline connection network interrupted",
    "two_visitors": "simultaneous same concurrent both race parallel together",
    "use_after_delete": "deleted removed gone",
    "action_twice": "twice again double duplicate",
    "extreme_values": "large huge big maximum limit number overflow",
    "odd_address": "address url id guess missing",
    "odd_query": "parameter query page sort filter",
    "malformed_request": "api malformed invalid json request",
    "use_new_record": "together combine shared used",
    "side_by_side": "tab together combine same",
}
PERSONA_WORDS = {
    "first_time": "first-time beginner newcomer newbie novice", "impatient": "impatient hurry", "error_prone": "mistakes careless clumsy",
    "mobile": "phone mobile smartphone", "low_bandwidth": "slow offline bandwidth", "keyboard": "keyboard", "administrator": "administrator",
    "concurrent": "simultaneous simultaneously concurrent", "experienced": "expert experienced", "restricted": "restricted",
}
