"""Reads the webhooks of GitHub, GitLab and Bitbucket into one form. The signature has been checked by then."""

import re
from dataclasses import dataclass, field
from typing import Any, Literal

_ZERO = re.compile(r"0{40,64}")


@dataclass
class Event:
    kind: Literal["commit", "pull_request", "closed", "reopened", "deployment"]
    repository: str
    sha: str = ""
    branch: str = ""
    pull: int | None = None
    base: str = ""  # compare with this to learn the changed files
    files: list[str] = field(default_factory=list)
    fork: bool = False
    merged: bool = False
    environment: str = ""
    environment_url: str = ""
    delivery: str = ""  # tells two deployments of one commit apart


def github(event: str, p: dict[str, Any]) -> list[Event]:
    repo = (p.get("repository") or {}).get("full_name") or ""
    if event == "pull_request":
        pr, action = p["pull_request"], p.get("action")
        common = {"repository": repo, "sha": pr["head"]["sha"], "branch": pr["head"]["ref"], "pull": p["number"],
                  "fork": (pr["head"].get("repo") or {}).get("full_name") != repo}
        if action in ("opened", "synchronize", "reopened"):
            found = [Event("pull_request", base=(pr.get("base") or {}).get("sha") or "", **common)]
            return found + ([Event("reopened", **common)] if action == "reopened" else [])
        return [Event("closed", merged=bool(pr.get("merged")), **common)] if action == "closed" else []
    if event == "push" and str(p.get("ref", "")).startswith("refs/heads/") and not p.get("deleted"):
        files = {f for c in p.get("commits", []) for k in ("added", "modified", "removed") for f in c.get(k, [])}
        return [Event("commit", repo, sha=p["after"], branch=p["ref"].removeprefix("refs/heads/"), files=sorted(files)[:5000])]
    if event == "deployment_status" and p["deployment_status"].get("state") == "success":
        d, s = p["deployment"], p["deployment_status"]
        return [Event("deployment", repo, sha=d["sha"], branch=d.get("ref") or "", delivery=str(s["id"]),
                      environment=s.get("environment") or d.get("environment") or "", environment_url=s.get("environment_url") or "")]
    return []


def gitlab(p: dict[str, Any]) -> list[Event]:
    kind = p.get("object_kind")
    repo = (p.get("project") or {}).get("path_with_namespace") or ""
    if kind == "push" and str(p.get("ref", "")).startswith("refs/heads/") and not _ZERO.fullmatch(p["after"]):
        before = "" if _ZERO.fullmatch(p.get("before") or "0" * 40) else p["before"]
        return [Event("commit", repo, sha=p["after"], branch=p["ref"].removeprefix("refs/heads/"), base=before)]
    if kind == "merge_request":
        a = p["object_attributes"]
        action = a.get("action")
        common = {"repository": repo, "sha": a["last_commit"]["id"], "branch": a["source_branch"], "pull": a["iid"],
                  "fork": a["source_project_id"] != a["target_project_id"]}
        # `update` is also sent for a new label. `oldrev` is there only when the code changed.
        if action in ("open", "reopen") or (action == "update" and a.get("oldrev")):
            found = [Event("pull_request", **common)]
            return found + ([Event("reopened", **common)] if action == "reopen" else [])
        return [Event("closed", merged=action == "merge", **common)] if action in ("merge", "close") else []
    if kind == "deployment" and p.get("status") == "success":
        return [Event("deployment", repo, sha=str(p.get("commit_url") or "").rstrip("/").rsplit("/", 1)[-1], branch=p.get("ref") or "",
                      delivery=str(p["deployment_id"]), environment=p.get("environment") or "",
                      environment_url=p.get("environment_external_url") or "")]
    return []


def bitbucket(event: str, p: dict[str, Any]) -> list[Event]:
    """Bitbucket sends no deployment events. Use a deployment trigger in the pipeline instead."""
    repo = (p.get("repository") or {}).get("full_name") or ""
    if event == "repo:push":
        out = []
        for c in p["push"]["changes"]:
            new, old = c.get("new"), c.get("old")
            if new and new.get("type") == "branch":
                out.append(Event("commit", repo, sha=new["target"]["hash"], branch=new["name"],
                                 base=((old or {}).get("target") or {}).get("hash") or ""))
        return out
    if event.startswith("pullrequest:"):
        pr = p["pullrequest"]
        source = pr["source"]
        common = {"repository": repo, "sha": source["commit"]["hash"], "branch": source["branch"]["name"], "pull": pr["id"],
                  "fork": ((source.get("repository") or {}).get("full_name") or "").lower() != repo.lower()}
        if event in ("pullrequest:created", "pullrequest:updated"):  # also for a new title; the run's key stops repeats
            return [Event("pull_request", **common)]
        if event in ("pullrequest:fulfilled", "pullrequest:rejected"):
            return [Event("closed", merged=event == "pullrequest:fulfilled", **common)]
    return []
