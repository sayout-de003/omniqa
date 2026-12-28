#!/usr/bin/env python3
"""Tells OmniQA that a deployment has finished. Needs Python 3 only.

Required: OMNIQA_DEPLOY_URL and OMNIQA_DEPLOY_SECRET, both shown when you create a deployment trigger.
Optional: OMNIQA_COMMIT, OMNIQA_BRANCH, OMNIQA_VERSION, OMNIQA_DELIVERY (the same value never starts a second run)
"""

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request


def build(env, now):
    """(body, headers)"""
    fields = {"commit": env.get("OMNIQA_COMMIT"), "branch": env.get("OMNIQA_BRANCH"), "version": env.get("OMNIQA_VERSION")}
    body = json.dumps({k: v for k, v in fields.items() if v}).encode()
    stamp = str(int(now))
    mac = hmac.new(env["OMNIQA_DEPLOY_SECRET"].encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "User-Agent": "omniqa-ci", "X-OmniQA-Signature": f"t={stamp},v1={mac}"}
    if env.get("OMNIQA_DELIVERY"):
        headers["X-OmniQA-Delivery"] = env["OMNIQA_DELIVERY"]
    return body, headers


def main():
    for name in ("OMNIQA_DEPLOY_URL", "OMNIQA_DEPLOY_SECRET"):
        if not os.environ.get(name):
            sys.exit(f"OmniQA: set {name} in your CI settings.")
    url = os.environ["OMNIQA_DEPLOY_URL"]
    if not url.startswith("https://"):
        sys.exit("OmniQA: OMNIQA_DEPLOY_URL must start with https://.")
    body, headers = build(os.environ, time.time())
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers), timeout=60) as r:  # noqa: S310 - https was checked
            runs = json.load(r)["run_ids"]
    except urllib.error.HTTPError as e:
        sys.exit(f"OmniQA refused the request ({e.code}): {e.read(500).decode('utf-8', 'replace')}")
    except urllib.error.URLError as e:
        sys.exit(f"OmniQA is not reachable: {e.reason}")
    print(f"OmniQA run: {', '.join(runs) or 'none'}")


if __name__ == "__main__":
    main()
