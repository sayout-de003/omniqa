"""infrastructure/online.py: what it writes, without starting anything."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location("online", ROOT / "infrastructure/online.py")
online = importlib.util.module_from_spec(spec)
spec.loader.exec_module(online)


def test_an_update_keeps_the_secrets():
    text = online.settings("OMNIQA_MASTER_KEY=keep\nOMNIQA_DASHBOARD_URL=http://127.0.0.1:5273\n", "qa.example.com")
    assert "OMNIQA_MASTER_KEY=keep\n" in text and "OMNIQA_DASHBOARD_URL=https://qa.example.com\n" in text
    assert text.count("OMNIQA_DOMAIN=") == 1 and online.settings(text, "qa.example.com") == text


def test_only_installers_are_offered(tmp_path):
    (tmp_path / "in" / "artifact").mkdir(parents=True)
    for name in ("OmniQA-mac-arm64.dmg", "OmniQA-windows-x64.exe", "other.exe", "self-test.json"):
        (tmp_path / "in" / "artifact" / name).write_bytes(b"x")
    assert online.apps(tmp_path / "in", tmp_path / "out") == ["OmniQA-mac-arm64.dmg", "OmniQA-windows-x64.exe"]
    latest = json.loads((tmp_path / "out" / "latest.json").read_text())
    assert [f["name"] for f in latest["files"]] == ["OmniQA-mac-arm64.dmg", "OmniQA-windows-x64.exe"] and latest["version"]
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["OmniQA-mac-arm64.dmg", "OmniQA-windows-x64.exe", "latest.json"]
    with pytest.raises(SystemExit):
        online.apps(tmp_path / "out" / "nothing", tmp_path / "out")


def test_the_gateway_has_the_address_that_the_api_trusts():
    overlay = (ROOT / "infrastructure/docker/compose.online.yml").read_text()
    assert "172.30.77.11" in overlay and "172.30.77.11/32" in online.settings("", "qa.example.com")
