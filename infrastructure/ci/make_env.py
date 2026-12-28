"""A .env for a test deployment, with fresh random secrets: python make_env.py > .env"""

import re
import secrets
from pathlib import Path

required = True
for line in (Path(__file__).parents[2] / ".env.example").read_text().splitlines():
    if line.startswith("# ----"):
        required = "required" in line
    if required and re.fullmatch(r"\w+=", line):
        line += secrets.token_urlsafe(48)
    print(line)
