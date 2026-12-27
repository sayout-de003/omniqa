import pytest
from cryptography.exceptions import InvalidTag
from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import INPUT_MODELS
from omniqa_contracts.scenario import ScenarioSpec
from pydantic import ValidationError

from omniqa.core.crypto import decrypt, encrypt
from omniqa.core.errors import Conflict, NotFound
from omniqa.core.ids import new_id
from omniqa.core.storage import FilesystemStorage


def test_ciphertext_is_bound_to_organization_and_purpose():
    c = encrypt("org_a", "account:1", "hunter2")
    assert "hunter2" not in c and decrypt("org_a", "account:1", c) == "hunter2"
    for org, purpose in (("org_b", "account:1"), ("org_a", "account:2")):
        with pytest.raises(InvalidTag):
            decrypt(org, purpose, c)


def test_storage_is_write_once_and_stays_in_its_root(tmp_path):
    s = FilesystemStorage(str(tmp_path / "o"))
    s.put("org_a/x", b"1", "text/plain")
    s.put("org_a/x", b"1", "text/plain")
    with pytest.raises(Conflict):
        s.put("org_a/x", b"2", "text/plain")
    with pytest.raises(NotFound):
        s.get("../../etc/passwd")


def test_ids_are_unique_and_every_operation_has_an_input_model():
    assert len({new_id("x") for _ in range(1000)}) == 1000
    assert set(INPUT_MODELS) == set(Operation)


def test_scenario_rejects_unknown_actions():
    base = {"key": "k", "title": "t", "category": "ui", "adapter": "browser"}
    ScenarioSpec.model_validate(base | {"steps": [{"title": "Open", "do": {"action": "navigate", "url": "/"}}]})
    with pytest.raises(ValidationError):
        ScenarioSpec.model_validate(base | {"steps": [{"title": "x", "do": {"action": "shell", "cmd": "id"}}]})
