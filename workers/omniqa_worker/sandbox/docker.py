"""Docker isolation for customer code.

One job gets its own volumes and network, and all of them are removed afterwards:
  install  package managers only, no project source; reaches the registries through egress_proxy and nothing else
  test     the project's code; no network at all
Both run as an unprivileged user with a read-only root, no capabilities and fixed CPU, memory, process and time limits.
There is no fallback: without Docker the job fails.
"""

import io
import os
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..errors import InfrastructureError

UID = 10001
MAX_OUTPUT = 2 * 1024 * 1024
PROXY_IMAGE = "python:3.12-slim"


class SandboxUnavailable(InfrastructureError):
    retryable = False


class DockerSandbox:
    def __init__(self, check: Callable[[], None], *, memory: str = "2g", cpus: str = "2", pids: int = 256):
        self.check, self.memory, self.cpus, self.pids = check, memory, cpus, pids
        self.docker = shutil.which("docker")
        self.id = "omniqa-" + secrets.token_hex(6)
        # e.g. runsc (gVisor) or kata, for a stronger boundary than the shared kernel
        self.runtime = os.environ.get("OMNIQA_SANDBOX_RUNTIME", "")
        self._containers: list[str] = []
        self._volumes: list[str] = []
        self._networks: list[str] = []

    @property
    def description(self) -> str:
        return f"docker/{self.runtime or 'default runtime'}"

    def __enter__(self) -> "DockerSandbox":
        if not self.docker:
            raise SandboxUnavailable("Docker is not installed on this worker, so customer code was not run.")
        r = self._cli("info", "--format", "{{.ServerVersion}}", ok=False, timeout=20)
        if r.returncode != 0:
            raise SandboxUnavailable("Docker is not running on this worker, so customer code was not run.")
        return self

    def __exit__(self, *_exc) -> None:
        for args, names in ((("rm", "-f", "-v"), self._containers), (("volume", "rm", "-f"), self._volumes),
                            (("network", "rm"), self._networks)):
            if names:
                self._cli(*args, *names, ok=False, timeout=60)

    def _cli(self, *args: str, ok: bool = True, timeout: float = 60, stdin=subprocess.DEVNULL):
        try:
            r = subprocess.run([self.docker, *args], stdin=stdin, capture_output=True, timeout=timeout)  # noqa: S603
        except subprocess.TimeoutExpired:
            if ok:
                raise InfrastructureError(f"docker {args[0]} did not answer") from None
            return subprocess.CompletedProcess(args, 1, b"", b"timeout")
        if ok and r.returncode != 0:
            raise InfrastructureError(f"docker {args[0]} failed: {r.stderr.decode(errors='replace')[-300:]}")
        return r

    def pull(self, *images: str) -> None:
        for image in dict.fromkeys(images):
            if self._cli("image", "inspect", image, ok=False).returncode != 0:
                self._cli("pull", "--quiet", image, timeout=280)
                self.check()

    def _limits(self, name: str) -> list[str]:
        out = ["--name", name, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--pids-limit", str(self.pids), "--memory", self.memory, "--memory-swap", self.memory,
               "--cpus", self.cpus, "--ulimit", "nofile=4096:4096", "--ulimit", "fsize=536870912",
               "--ulimit", "core=0", "--log-driver", "none", "--label", "omniqa.sandbox=1", "--ipc", "none"]
        return [*out, "--runtime", self.runtime] if self.runtime else out

    def volume(self, image: str, files: Path | dict[str, str], *, folder: str, link: tuple[str, str] | None = None) -> str:
        """A new volume holding `files` under /v/<folder>, owned by the sandbox user."""
        name = f"{self.id}-v{len(self._volumes)}"
        self._cli("volume", "create", "--label", "omniqa.sandbox=1", name)
        self._volumes.append(name)
        archive = tempfile.TemporaryFile()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            def add(path: str, data: bytes, mode: int) -> None:
                info = tarfile.TarInfo(f"{folder}/{path}")
                info.size, info.mode, info.uid, info.gid = len(data), mode, UID, UID
                tar.addfile(info, io.BytesIO(data))

            if isinstance(files, dict):
                for path, text in files.items():
                    add(path, text.encode(), 0o644)
            else:
                for p in sorted(files.rglob("*")):
                    if p.is_file() and not p.is_symlink():
                        add(p.relative_to(files).as_posix(), p.read_bytes(), p.stat().st_mode & 0o755)
        script = f"mkdir -p /v/{folder} && tar -xf - -C /v"
        if link:
            script += f" && ln -s {link[1]} /v/{link[0]}"
        # The only root step. It runs our own command; the project supplies nothing but file contents.
        box = f"{self.id}-c{len(self._containers)}"
        self._containers.append(box)
        limits = self._limits(box)
        archive.seek(0)
        with archive:
            self._cli("run", "--rm", "-i", *limits, "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
                      "--network", "none", "-v", f"{name}:/v", "--entrypoint", "sh", image, "-c",
                      f"{script} && chown -R -h {UID}:{UID} /v", stdin=archive, timeout=120)
        return name

    def registry_network(self, hosts: tuple[str, ...]) -> tuple[str, dict[str, str]]:
        """A network without a route out, plus a proxy on it that tunnels to `hosts`. Returns (network, environment)."""
        net, proxy = f"{self.id}-net", f"{self.id}-proxy"
        self._cli("network", "create", "--internal", "--label", "omniqa.sandbox=1", net)
        self._networks.append(net)
        script = Path(__file__).with_name("egress_proxy.py").read_text()
        self._containers.append(proxy)
        limits = [a if a != self.memory else "256m" for a in self._limits(proxy)]
        i = limits.index("--log-driver")
        del limits[i:i + 2]  # its log carries the ready line
        self._cli("create", *limits, "--user", f"{UID}:{UID}", "--network", "bridge", PROXY_IMAGE,
                  "python", "-c", script, *hosts)
        self._cli("network", "connect", "--alias", "registry-proxy", net, proxy)
        self._cli("start", proxy)
        deadline = time.monotonic() + 20
        while b"ready" not in self._cli("logs", proxy, ok=False).stdout:
            if time.monotonic() > deadline:
                raise InfrastructureError("The registry proxy did not start")
            self.check()
            time.sleep(0.25)
        url = "http://registry-proxy:3128"
        return net, {"HTTPS_PROXY": url, "https_proxy": url, "npm_config_https_proxy": url, "npm_config_proxy": url}

    def run(self, image: str, argv: list[str], *, mounts: dict[str, str], cwd: str, env: dict[str, str], network: str,
            timeout: float) -> tuple[int | None, str]:
        """(exit code, tail of the output). The exit code is None after a timeout."""
        name = f"{self.id}-c{len(self._containers)}"
        self._containers.append(name)
        args = [self.docker, "run", "--rm", "--init", *self._limits(name), "--user", f"{UID}:{UID}", "--network", network,
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m,mode=1777", "-w", cwd]  # noqa: S108 - inside the container
        for source, target in mounts.items():
            args += ["-v", f"{source}:{target}"]
        for k, v in {"HOME": "/tmp", **env}.items():  # noqa: S108
            args += ["-e", f"{k}={v}"]
        args += ["--entrypoint", argv[0], image, *argv[1:]]
        p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)  # noqa: S603
        tail = bytearray()

        def read() -> None:
            while chunk := p.stdout.read1(65536):
                tail.extend(chunk)
                if len(tail) > 2 * MAX_OUTPUT:
                    del tail[:-MAX_OUTPUT]

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        try:
            while p.poll() is None:
                self.check()
                if time.monotonic() > deadline:
                    break
                try:
                    p.wait(0.5)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            finished = p.poll() is not None
            if not finished:
                self._cli("kill", name, ok=False, timeout=20)
                try:
                    p.wait(20)
                except subprocess.TimeoutExpired:
                    p.kill()
        reader.join(5)
        output = bytes(tail[-MAX_OUTPUT:]).decode("utf-8", "replace")
        if finished and p.returncode == 125:  # docker's own failure, not the program's
            raise InfrastructureError(f"The sandbox did not start: {output[-300:]}")
        return (p.returncode if finished else None), output

    def read_file(self, image: str, volume: str, path: str, limit: int) -> bytes:
        """`path` was written by untrusted code. It is opened inside a container, so a link leads nowhere useful."""
        name = f"{self.id}-c{len(self._containers)}"
        self._containers.append(name)
        r = self._cli("run", "--rm", *self._limits(name), "--user", f"{UID}:{UID}", "--network", "none",
                      "-v", f"{volume}:/work:ro", "--entrypoint", "head", image, "-c", str(limit + 1), path, ok=False)
        return r.stdout if r.returncode == 0 else b""
