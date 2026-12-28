"""Repeats the scenario of a finding against the project's own application inside the sandbox.

The application has no network at all. The scenario runs in this worker, as every scenario does. The only way between the
two is a listener on this machine's loopback: each connection to it becomes one `docker exec` that talks to the
application's own localhost. Nothing is published, and the application cannot open a connection to anything."""

import copy
import http.client
import re
import socket
import threading
import time

from omniqa_contracts.enums import Autonomy, EvidenceType, ExecutionResultStatus
from omniqa_contracts.protocol import ExecuteScenarioInput, NetworkPolicy, ReplayTarget, ScenarioResult

from ..errors import InfrastructureError
from ..proxy import FilteringProxy
from .docker import DockerSandbox
from .plan import Plan

READY_SECONDS = 120
SETUP_SECONDS = 300
MAX_CONNECTIONS = 32
_ENGINES = ("browser", "api")


class NotReplayed(Exception):
    """The scenario could not be repeated. That says nothing about the patch."""


class AppBridge:
    def __init__(self, box: DockerSandbox, container: str, port: int):
        self.box, self.container, self.app_port = box, container, port
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._open: set[socket.socket] = set()
        self._lock = threading.Lock()
        try:  # the same port keeps absolute links to localhost working
            self._server = socket.create_server(("127.0.0.1", port), backlog=64)
        except OSError:
            self._server = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.port = self._server.getsockname()[1]

    def __enter__(self) -> "AppBridge":
        threading.Thread(target=self._accept, name="app-bridge", daemon=True).start()
        return self

    def __exit__(self, *_exc) -> None:
        # Shutdown first: close alone does not wake a thread that waits in accept.
        with self._lock:
            sockets = [self._server, *self._open]
        for s in sockets:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._server.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        with self._slots, client:
            with self._lock:
                self._open.add(client)
            p = self.box.connect(self.container, self.app_port)
            threading.Thread(target=self._send, args=(client, p), daemon=True).start()
            try:
                while data := p.stdout.read(65536):
                    client.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                p.kill()
                p.wait()
                p.stdout.close()
                with self._lock:
                    self._open.discard(client)

    @staticmethod
    def _send(client: socket.socket, p) -> None:
        try:
            while data := client.recv(65536):
                p.stdin.write(data)
        except (OSError, ValueError):
            pass
        finally:
            try:
                p.stdin.close()
            except OSError:
                pass


def unsupported(target: ReplayTarget) -> str | None:
    if target.scenario.adapter not in _ENGINES:
        return f"Scenarios for {target.scenario.adapter} cannot be repeated in the sandbox."
    if not target.start_command:
        return "No start command is set for this repository."
    return None


def replay(ctx, box: DockerSandbox, plan: Plan, volume: str, deps: str, target: ReplayTarget, label: str) -> ScenarioResult:
    """`volume` holds a fresh copy of the project that no test has run in. Raises NotReplayed."""
    where = {"mounts": {volume: "/work", deps: "/deps:ro"}, "cwd": "/work/src", "env": {**plan.env, **target.environment}}
    for argv in target.setup_commands:
        ctx.event("repair.replay_setup", f"Preparing the application {label}")
        code, output = box.run(plan.image, argv, network="none", timeout=min(SETUP_SECONDS, max(ctx.remaining_seconds(), 1)), **where)
        if code != 0:
            ctx.upload(EvidenceType.TEST_OUTPUT, output or "(no output)", "text/plain", f"Application setup, {label}")
            raise NotReplayed("A setup command took too long." if code is None else f"A setup command failed with exit code {code}.")
    container = box.start(plan.image, target.start_command, **where)
    try:
        with AppBridge(box, container, target.port) as bridge:
            _wait_until_ready(ctx, box, container, bridge.port, target.ready_path)
            ctx.event("repair.replaying", f"Repeating the original scenario {label}")
            result = _run(ctx, bridge.port, target, label)
            if not box.running(container) and result.status != ExecutionResultStatus.FAILED:
                raise NotReplayed("The application stopped while the scenario ran.")
            return result
    finally:
        ctx.upload(EvidenceType.TEST_OUTPUT, box.logs(container) or "(no output)", "text/plain", f"Application output, {label}")
        box.remove(container)


def _wait_until_ready(ctx, box: DockerSandbox, container: str, port: int, path: str) -> None:
    """Any HTTP answer counts: a start page may need a sign-in."""
    deadline = time.monotonic() + READY_SECONDS
    while True:
        ctx.check_cancelled()
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            c.request("GET", path)
            c.getresponse()
            return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            c.close()
        if not box.running(container):
            raise NotReplayed("The application stopped before it answered. See its output.")
        if time.monotonic() > deadline:
            raise NotReplayed(f"The application did not answer within {READY_SECONDS} seconds. Check the port of the start configuration.")
        time.sleep(1)


def _path_only(url: str | None) -> str | None:
    """The test accounts belong to a deployed environment. Here only the path of their login page applies."""
    return re.sub(r"^[a-z]+://[^/?#]+", "", url) or "/" if url else url


def _run(ctx, port: int, target: ReplayTarget, label: str) -> ScenarioResult:
    host = f"127.0.0.1:{port}"
    limits = ctx.policy.network
    network = NetworkPolicy(allowed_hosts=[host], allow_private=True, max_requests=limits.max_requests,
                            requests_per_second=limits.requests_per_second)
    view = copy.copy(ctx)  # everything else, such as cancelling and metering, stays the job's own
    for name in ("event", "check_cancelled", "remaining_seconds", "meter"):
        setattr(view, name, getattr(ctx, name))
    view.input = ExecuteScenarioInput(base_url=f"http://{host}", scenario=target.scenario, scenario_execution_id="replay",
                                      api_auth=target.api_auth)
    # A disposable copy with its own data: nothing here needs protection from the scenario.
    view.policy = ctx.policy.model_copy(update={"autonomy": Autonomy.TEST, "allow_destructive": True, "allow_security_active": True,
                                                "is_production": False, "network": network})
    view.accounts = [a.model_copy(update={"login_url": _path_only(a.login_url), "api_login_url": _path_only(a.api_login_url)})
                     for a in ctx.accounts]

    prefix = f"Replay {label}"

    def upload(type, data, mime_type, label="", scenario_execution_id=None, extra=None):  # there is no such execution on the server
        return ctx.upload(type, data, mime_type, f"{prefix}: {label}", extra=extra)

    view.upload = upload
    with FilteringProxy(network) as proxy:
        view.proxy, view.proxy_url = proxy, proxy.url
        try:
            if target.scenario.adapter == "api":
                from ..api_engine import execute_scenario
            else:
                from ..browser.runner import execute_scenario
            return ScenarioResult.model_validate(execute_scenario(view))
        except ImportError:
            raise NotReplayed("This worker has no browser, so browser scenarios cannot be repeated on it.") from None
        except InfrastructureError as e:
            raise NotReplayed(f"The scenario did not run: {e}") from None
