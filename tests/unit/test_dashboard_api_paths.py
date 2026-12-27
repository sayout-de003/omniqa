"""Every path the dashboard calls must exist in the API. Catches renames on either side."""

import re
from pathlib import Path

from omniqa.core.app import create_app

SOURCE = Path(__file__).parents[2] / "apps/dashboard/src/api/endpoints.ts"


def dashboard_paths() -> dict[str, list[str]]:
    text = SOURCE.read_text()
    out = {}
    entry = r'^  (\w+): (?:\(([^)]*)\) => )?(?:"([^"]+)"|`([^`]+)`),$'
    for name, args, plain, template in re.findall(entry, text, re.M):
        path = plain or template.replace("${org(o)}", "/organizations/{}").replace("${proj(p)}", "/projects/{}")
        actions = re.search(r'\ba: ("[^)]*)$', args or "")
        if actions:  # a: "pause" | "resume": one path for each
            out[name] = [re.sub(r"\$\{[^}]*\}", "{}", path.replace("${a}", a)) for a in re.findall(r'"([^"]+)"', actions[1])]
        else:
            out[name] = [re.sub(r"\$\{[^}]*\}", "{}", path)]
    return out


def test_every_dashboard_path_exists():
    api = {re.sub(r"\{[^}]*\}", "{}", p).removeprefix("/api/v1") for p in create_app().openapi()["paths"]}
    paths = dashboard_paths()
    assert len(paths) > 60, "the parser no longer understands endpoints.ts"
    missing = {n: [p for p in ps if p not in api] for n, ps in paths.items()}
    assert {n: ps for n, ps in missing.items() if ps} == {}
