from pathlib import Path

import omniqa
from omniqa.modules.notifications.service import EVENTS


def test_every_event_a_person_can_choose_is_sent_somewhere():
    root = Path(omniqa.__file__).parent
    source = "\n".join(p.read_text() for p in root.rglob("*.py") if p.parent.name != "notifications")
    assert [e for e in EVENTS if f'"{e}"' not in source] == []
