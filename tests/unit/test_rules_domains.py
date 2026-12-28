import pytest
from omniqa.modules.application_model.recognition import (
    MIN_TERMS,
    UNKNOWN,
    Signal,
    applies,
    domains,
    recognize,
    vocabulary,
)


def app(*names, kind="api"):
    return [Signal(kind, n, n) for n in names]


# Names as such applications use them, not copied from the vocabulary.
APPS = {
    "ecommerce": ["products", "cart", "cart_items", "checkout", "orders", "coupons", "refunds", "Inventory", "shippingAddress"],
    "saas": ["workspaces", "seats", "ApiKey", "members", "invitations", "organizations", "audit-log", "usage_limit", "billing"],
    "banking": ["accounts", "beneficiaries", "transfers", "iban", "account_balance", "transactions", "standing-orders", "currency"],
    "booking": ["rooms", "reservations", "availability", "guest_count", "check_in_date", "check_out_date", "calendar", "hotels"],
    "crm": ["leads", "opportunities", "contacts", "deals", "sales-pipeline", "companies", "activities"],
    "project_management": ["sprints", "backlog", "tasks", "projects", "assignee", "milestones", "boards", "due_date"],
    "learning": ["courses", "lessons", "quizzes", "enrollments", "students", "grades", "assignments"],
    "social": ["posts", "followers", "news-feed", "friend_requests", "likes", "comments", "profiles", "hashtags"],
    "healthcare": ["patients", "prescriptions", "appointments", "medications", "diagnosis", "doctors", "allergies"],
    "ai_application": ["prompts", "conversations", "embeddings", "knowledge-base", "assistants", "completions", "documents", "token_usage"],
}


def test_every_kind_has_its_file():
    assert set(domains()) == set(APPS)
    for d in domains().values():
        assert len({r.key for r in d.risks}) == len(d.risks) >= 5 and d.typical_rules
        assert all(r.title and r.words and r.techniques and r.question.endswith("?") for r in d.risks)


@pytest.mark.parametrize("key", APPS)
def test_recognised(key):
    match = recognize(app(*APPS[key]))
    assert match.domain == key, match.scores
    assert match.basis and match.confidence in ("medium", "high")


@pytest.mark.parametrize("names", [
    [],
    ["users", "settings", "items", "files", "reports", "dashboard"],
    ["login", "account", "profile", "password", "sessions"],
    ["orders", "products"],  # too little
    ["sort_order", "order_by", "load_balancer", "user_account", "class_name", "csrf_token", "error_message", "user_story", "team_lead"],
    ["bestellungen", "warenkorb", "kunden", "rechnungen", "artikel"],  # words that this vocabulary does not know
    ["commandes", "panier", "produits", "clients", "facture"],
    ["Gift", "Rat", "Brand", "Chef", "Handy", "Fabrik"],  # German, not English
    ["librairie", "actuellement", "assister", "lecture", "monnaie"],
])
def test_unknown_when_there_is_no_clear_answer(names):
    match = recognize(app(*names))
    assert (match.domain, match.confidence, match.basis) == (UNKNOWN, "low", [])


def test_two_kinds_at_once_are_unknown():
    assert recognize(app(*APPS["ecommerce"], *APPS["learning"])).domain == UNKNOWN


def test_words_on_pages_alone_weigh_less_than_names():
    names = APPS["booking"]
    assert recognize(app(*names, kind="text")).scores["booking"] < recognize(app(*names)).scores["booking"]
    assert MIN_TERMS > 1


def test_a_typical_rule_needs_its_subject():
    seen = vocabulary(app("orders", "shipping_address"))
    assert applies(["order"], seen) and applies(["shipping address"], seen) and not applies(["coupon"], seen)
