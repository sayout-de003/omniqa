#!/usr/bin/env python3
"""Puts OmniQA online on this Linux server. Needs Docker with Compose, and a domain that points here.

    python3 infrastructure/online.py up omniqa.example.com
    python3 infrastructure/online.py apps ~/installers      offer the desktop apps for download

`up` writes .env with fresh secrets the first time and keeps the secrets of an existing one. Run it again to update.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV, DOWNLOADS = ROOT / ".env", ROOT / "downloads"
COMPOSE = ["docker", "compose", "--env-file", str(ENV), "-f", str(ROOT / "infrastructure/docker/docker-compose.yml"),
           "-f", str(ROOT / "infrastructure/docker/compose.online.yml")]
INSTALLER = re.compile(r"OmniQA-(mac|windows)-(arm64|x64)\.(dmg|exe)")
LABELS = {"OmniQA-mac-arm64.dmg": "Mac with Apple chip", "OmniQA-mac-x64.dmg": "Mac with Intel chip",
          "OmniQA-windows-x64.exe": "Windows"}


def settings(text: str, domain: str) -> str:
    """The text of .env with the addresses of this domain. Everything else stays."""
    wanted = {"OMNIQA_DOMAIN": domain, "OMNIQA_DASHBOARD_URL": f"https://{domain}",
              "OMNIQA_TRUSTED_PROXIES": "172.30.77.10/32,172.30.77.11/32"}
    for name, value in wanted.items():
        line = f"{name}={value}"
        text, found = re.subn(rf"^{name}=.*$", line, text, flags=re.M)
        if not found:
            text = f"{text.rstrip()}\n{line}\n"
    return text


def up(domain: str) -> None:
    if not re.fullmatch(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain):
        sys.exit("Give the domain alone, for example omniqa.example.com")
    if ENV.exists():
        text = ENV.read_text()
    else:
        text = subprocess.run([sys.executable, str(ROOT / "infrastructure/ci/make_env.py")],  # noqa: S603
                              check=True, capture_output=True, text=True).stdout
    # Made with the right mode from the start, because it holds every secret.
    fresh = ENV.with_name(".env.new")
    fresh.unlink(missing_ok=True)
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(settings(text, domain))
    fresh.replace(ENV)
    DOWNLOADS.mkdir(exist_ok=True)
    subprocess.run([*COMPOSE, "up", "-d", "--build", "--wait", "--wait-timeout", "600"], check=True)  # noqa: S603
    print(f"\nOmniQA runs at https://{domain}. The first certificate can take a minute."
          "\nKeep a copy of .env in a safe place away from this server: without it, stored passwords cannot be read.")


def apps(folder: Path, target: Path = DOWNLOADS) -> list[str]:
    """Copies the installers out of the workflow's artifacts, and tells the dashboard about them."""
    found = {p.name: p for p in sorted(folder.rglob("*")) if p.is_file() and INSTALLER.fullmatch(p.name)}
    if not found:
        sys.exit(f"No installers in {folder}. Expected names such as OmniQA-mac-arm64.dmg.")
    target.mkdir(exist_ok=True)
    for name, source in found.items():
        shutil.copyfile(source, target / f"{name}.new")
        (target / f"{name}.new").replace(target / name)
        (target / name).chmod(0o644)
    here = [n for n in LABELS if (target / n).exists()]
    version = json.loads((ROOT / "apps/desktop/package.json").read_text())["version"]
    (target / "latest.json").write_text(json.dumps({"version": version, "files": [
        {"name": n, "label": LABELS[n], "size": (target / n).stat().st_size} for n in here]}, indent=1))
    (target / "latest.json").chmod(0o644)
    return here


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["up", domain]:
            up(domain.lower())
        case ["apps", folder]:
            print("Offered for download:", ", ".join(apps(Path(folder).expanduser())))
        case _:
            sys.exit(__doc__)
