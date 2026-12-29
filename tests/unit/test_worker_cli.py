import httpx
import pytest
from omniqa_cli import main
from typer.testing import CliRunner

cli = CliRunner()


@pytest.fixture
def server(monkeypatch):
    state = {"run": {"id": "run_1", "status": "completed", "status_detail": "", "gate": {"passed": True, "rules": []}},
             "calls": []}

    def handle(r: httpx.Request) -> httpx.Response:
        state["calls"].append((r.method, r.url.path))
        if r.headers["authorization"] != "Bearer oq_key":
            return httpx.Response(401, json={"error": {"message": "Invalid API key"}})
        if r.url.path.endswith("/report"):
            return httpx.Response(200, text="<report/>")
        return httpx.Response(200, json=state["run"])

    init = main.Api.__init__
    monkeypatch.setattr(main.Api, "__init__", lambda self, url: init(self, url, httpx.MockTransport(handle)))
    monkeypatch.setenv("OMNIQA_API_KEY", "oq_key")
    return state


@pytest.mark.parametrize(("status", "gate", "code"), [
    ("completed", {"passed": True}, 0), ("completed", {"passed": False}, 1), ("partial", {}, 2),
    ("cancelled", {"passed": True}, 2), ("failed", {}, 2), ("completed", {}, 0)])
def test_exit_code_follows_the_gate(server, status, gate, code):
    server["run"] |= {"status": status, "gate": gate}
    assert cli.invoke(main.app, ["run", "--project", "p", "--environment", "e"]).exit_code == code
    assert cli.invoke(main.app, ["report", "run_1"]).exit_code == code


def test_report_file_and_api_errors(server, tmp_path, monkeypatch):
    out = tmp_path / "junit.xml"
    assert cli.invoke(main.app, ["report", "run_1", "--format", "junit", "--output", str(out)]).exit_code == 0
    assert out.read_text() == "<report/>"
    monkeypatch.setenv("OMNIQA_API_KEY", "wrong")
    r = cli.invoke(main.app, ["report", "run_1"])
    assert r.exit_code == 3 and "Invalid API key" in r.output


def test_mcp_takes_its_key_from_a_private_file(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr("omniqa_cli.mcp.serve", lambda http, read_only: seen.update(url=str(http.base_url), auth=http.headers["authorization"]))
    monkeypatch.delenv("OMNIQA_API_KEY", raising=False)
    file = tmp_path / "claude.json"
    file.write_text('{"url": "https://omniqa.test", "key": "oq_file"}')
    assert cli.invoke(main.app, ["mcp", "--settings", str(file)]).exit_code == 0
    assert seen == {"url": "https://omniqa.test/api/v1/", "auth": "Bearer oq_file"}
    file.unlink()
    r = cli.invoke(main.app, ["mcp", "--settings", str(file)])
    assert r.exit_code == 3 and "Connect it again" in r.output
