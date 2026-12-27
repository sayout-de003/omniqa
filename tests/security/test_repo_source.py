import base64
import subprocess
from types import SimpleNamespace

import pytest
from omniqa_contracts.protocol import NetworkPolicy, RepositorySource
from omniqa_worker.errors import PolicyBlocked
from omniqa_worker.proxy import FilteringProxy
from omniqa_worker.repo import source as src
from omniqa_worker.runtime import JobContext


@pytest.mark.parametrize("url", [
    "http://github.com/a/b", "ssh://git@github.com/a/b", "git@github.com:a/b", "file:///etc", "ext::sh -c id",
    "https://user:pw@github.com/a/b", "https://github.com/a/b?x=1", "--upload-pack=id", "https://github.com/a b"])
def test_only_plain_https_urls_are_cloned(url):
    with pytest.raises(src.RepositoryError):
        src.check_clone_url(url)


@pytest.mark.parametrize("bad", [{"branch": "--upload-pack=id"}, {"branch": "a..b"}, {"commit_sha": "HEAD; id"}])
def test_refs_cannot_become_options(tmp_path, bad):
    with pytest.raises(src.RepositoryError):
        src.clone(RepositorySource(clone_url="https://github.com/a/b", **bad), tmp_path / "r", None, lambda: None)


def test_token_stays_out_of_argv_disk_and_errors(tmp_path, monkeypatch):
    token = "ghs_" + "s3cr3t" * 6
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    calls = []

    class FakeGit:
        def __init__(self, argv, env, stdout, **_):
            calls.append((argv, env))
            self.returncode = 128 if "fetch" in argv else 0
            stdout.write(f"fatal: header Authorization: Basic {basic} refused".encode())

        def poll(self):
            return self.returncode

    monkeypatch.setattr(src.subprocess, "Popen", FakeGit)
    with pytest.raises(src.RepositoryError) as e:
        src.clone(RepositorySource(clone_url="https://github.com/a/b", token=token), tmp_path / "r", "http://p", lambda: None)
    assert token not in str(e.value) and basic not in str(e.value)
    assert all(token not in a and basic not in a for argv, _ in calls for a in argv)
    fetch = next((argv, env) for argv, env in calls if "fetch" in argv)
    assert fetch[1]["GIT_CONFIG_VALUE_0"].endswith(basic) and fetch[1]["https_proxy"] == "http://p"
    assert "http.followRedirects=false" in fetch[0]
    assert not any(token in p.read_text(errors="replace") for p in tmp_path.rglob("*") if p.is_file())


def test_local_folders_must_be_shared_by_the_agent(tmp_path):
    shared, private = tmp_path / "shared", tmp_path / "private"
    for d in (shared, private):
        d.mkdir()
    (shared / "escape").symlink_to(private)
    ctx = SimpleNamespace(config=SimpleNamespace(local_paths=[shared]))
    ctx.allow_local_path = lambda p: JobContext.allow_local_path(ctx, p)
    assert src.open_source(ctx, RepositorySource(local_path=str(shared)))[0] == shared.resolve()
    for path in (private, shared / "escape", shared / ".." / "private"):
        with pytest.raises(PolicyBlocked):
            src.open_source(ctx, RepositorySource(local_path=str(path)))


def test_copy_leaves_links_and_git_metadata_behind(tmp_path):
    root = tmp_path / "r"
    (root / ".git").mkdir(parents=True)
    (root / ".git/config").write_text("x")
    (root / "a.py").write_text("1")
    (root / "passwd").symlink_to("/etc/passwd")
    src.copy_tree(root, tmp_path / "copy")
    assert [p.name for p in (tmp_path / "copy").iterdir()] == ["a.py"]


def test_real_clone_through_the_filtering_proxy(tmp_path):
    """Uses GitHub's own sample repository. Runs in CI, which has network access."""
    repo = RepositorySource(clone_url="https://github.com/octocat/Hello-World.git")
    with FilteringProxy(NetworkPolicy(allowed_hosts=["github.com"])) as proxy:
        sha = src.clone(repo, tmp_path / "w" / "r", proxy.url, lambda: None)
    assert len(sha) == 40 and (tmp_path / "w/r/README").is_file()
    log = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=tmp_path / "w/r", capture_output=True, text=True)
    assert log.stdout.strip() == "1"
    with FilteringProxy(NetworkPolicy(allowed_hosts=["example.com"])) as proxy, pytest.raises(src.RepositoryError):
        src.clone(repo, tmp_path / "w2" / "r", proxy.url, lambda: None)
