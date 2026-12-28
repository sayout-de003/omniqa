"""Fixtures for the proofs in samples/*/tests/hidden: both variants of an application run as real servers, and every proof
states what each variant does."""

import os
import re
import secrets
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any

import httpx
import pytest
from applications import APPLICATIONS, Application, prepare

proves = pytest.mark.proves


class Live:
    def __init__(self, app: Application, variant: str, url: str, token: str):
        self.app, self.twin, self.url, self.token = app, variant == "twin", url, token
        self.clients: list[httpx.Client] = []

    def reset(self) -> None:
        httpx.post(f"{self.url}/__test__/reset", headers={"X-Test-Token": self.token}, timeout=20).raise_for_status()

    def guest(self) -> httpx.Client:
        client = httpx.Client(base_url=self.url, follow_redirects=True, timeout=30)
        self.clients.append(client)
        return client

    def sign_in(self, role: str) -> httpx.Client:
        user, password = self.app.accounts[role]
        client = self.guest()
        r = client.post("/login", data={"email": user, "password": password})
        assert r.status_code == 200, r.text
        return client

    def expect(self, seen: Any, *, exam: Any, twin: Any) -> None:
        assert exam != twin, "a proof needs a difference"
        assert seen == (twin if self.twin else exam)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session", params=["exam", "twin"])
def server(request, application_key, tmp_path_factory):
    app = APPLICATIONS[application_key]
    work = tmp_path_factory.mktemp(f"{app.key}-{request.param}")
    copy = prepare(app, work / "app", request.param)
    port, token = _free_port(), secrets.token_hex(12)
    with (work / "server.log").open("wb") as log:
        process = subprocess.Popen(app.command(port), cwd=copy, stdout=log, stderr=subprocess.STDOUT,
                                   env=os.environ | app.environment(work / "app.db", token))
    live = Live(app, request.param, f"http://127.0.0.1:{port}", token)
    try:
        for _ in range(150):
            if process.poll() is not None:
                break
            try:
                httpx.get(f"{live.url}/login", timeout=2)
                break
            except httpx.HTTPError:
                time.sleep(0.2)
        assert process.poll() is None, (work / "server.log").read_text()
        yield live
    finally:
        process.terminate()
        process.wait(15)


@pytest.fixture
def live(server):
    server.reset()
    yield server
    while server.clients:
        server.clients.pop().close()


@pytest.fixture(scope="session")
def chromium():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def open_page(live, chromium):
    """A page of a signed-in person, on a computer or on a phone."""
    contexts = []

    def go(role: str, path: str, *, phone: bool = False):
        size = {"width": 390, "height": 844} if phone else {"width": 1280, "height": 800}
        context = chromium.new_context(viewport=size, base_url=live.url)
        contexts.append(context)
        cookies = live.sign_in(role).cookies
        context.add_cookies([{"name": c.name, "value": c.value, "url": live.url} for c in cookies.jar])
        page = context.new_page()
        page.goto(path)
        return page

    yield go
    for context in contexts:
        context.close()


def at_once(*calls: Callable[[], httpx.Response]) -> list[httpx.Response]:
    barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

    def work(i: int) -> None:
        barrier.wait(10)
        results[i] = calls[i]()

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert all(r is not None for r in results), "a request did not finish"
    return results


def statuses(responses: list[httpx.Response]) -> list[int]:
    return sorted(r.status_code for r in responses)


class _Fields(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values: dict[str, str] = {}
        self.area = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input" and a.get("name"):
            self.values[a["name"]] = a.get("value") or ""
        elif tag == "textarea" and a.get("name"):
            self.area = a["name"]
            self.values[self.area] = ""

    def handle_endtag(self, tag):
        if tag == "textarea":
            self.area = ""

    def handle_data(self, data):
        if self.area:
            self.values[self.area] += data


def fields(html: str) -> dict[str, str]:
    """What a browser would send back with the form of this page, without selections."""
    parser = _Fields()
    parser.feed(html)
    return parser.values


def main_part(html: str) -> str:
    return re.search(r"<main.*?</main>", html, re.DOTALL)[0]
