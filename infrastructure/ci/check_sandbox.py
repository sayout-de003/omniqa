"""Run inside the repair worker: does its Docker daemon start containers, and are they cut off?

    docker compose ... exec -T repair-worker python /opt/omniqa/check_sandbox.py
"""

import os
import subprocess
import sys

from omniqa_worker.sandbox.docker import DockerSandbox

IMAGE = "python:3.12-slim"
PROBE = """
import os, socket, urllib.request
print("uid", os.getuid())
for name, address in (("internet", ("1.1.1.1", 443)), ("metadata", ("169.254.169.254", 80))):
    try:
        socket.create_connection(address, 3).close()
        print(name, "open")
    except OSError:
        print(name, "closed")
print("socket", os.path.exists("/sandbox/docker.sock") or os.path.exists("/var/run/docker.sock"))
try:
    open("/usr/x", "w")
    print("root writable")
except OSError:
    print("root read-only")
"""


def main() -> int:
    with DockerSandbox(lambda: None) as box:
        security = box._cli("info", "--format", "{{json .SecurityOptions}}").stdout.decode()
        box.pull(IMAGE)
        code, output = box.run(IMAGE, ["python", "-c", PROBE], mounts={}, cwd="/", env={}, network="none", timeout=60)
        print(box.description, security, output, sep="\n")
        expected = {"uid 10001", "internet closed", "metadata closed", "socket False", "root read-only"}
        missing = expected - set(output.splitlines())
        if code != 0 or missing or "rootless" not in security:
            print("Unexpected:", code, missing)
            return 1
        # What an installation step gets: registries, and nothing else.
        network, env = box.registry_network(("pypi.org",))
        script = ("import urllib.request as u\n"
                  "print(u.urlopen('https://pypi.org/simple/pip/', timeout=20).status)\n"
                  "try:\n u.urlopen('https://example.com', timeout=10); print('example open')\n"
                  "except OSError: print('example closed')")
        code, output = box.run(IMAGE, ["python", "-c", script], mounts={}, cwd="/", env=env, network=network, timeout=90)
        print(output)
        if output.split("\n")[:2] != ["200", "example closed"]:
            return 1
    left = subprocess.run(["docker", "ps", "-aq", "--filter", "label=omniqa.sandbox=1"], capture_output=True, text=True).stdout  # noqa: S603, S607
    if left.strip():
        print("Containers were left behind")
        return 1
    print("daemon at", os.environ.get("DOCKER_HOST"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
