"""The live view inside a worker: when it sends, and that it never costs a test anything."""

import threading
import time

import httpx
from omniqa_contracts.protocol import LiveFrame, LiveInput, LiveReply
from omniqa_worker.browser.stage import KEY
from omniqa_worker.live import Live


class Stage:
    def __init__(self):
        self.states, self.done = [], []

    def refresh(self, watched):
        self.states.append(watched)

    def act(self, inputs):
        self.done += [i.kind for i in inputs]


def start(live):
    done = threading.Event()
    thread = threading.Thread(target=live.run, args=(done,), daemon=True)
    thread.start()
    return done, thread


def wait(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end, "nothing happened"
        time.sleep(0.02)


def test_nothing_is_sent_while_nobody_watches():
    sent = []
    live = Live(lambda f: sent.append(f) or LiveReply(watch=False, held=False))
    live.show(b"early", 1, 1)
    done, _ = start(live)
    time.sleep(0.7)
    assert sent == []
    live.watch(True)
    live.show(b"now", 1280, 800, url="https://shop.test/")
    wait(lambda: sent)
    assert sent[0].data and sent[0].width == 1280
    wait(lambda: not live.watched)  # the reply said that nobody watches any more
    done.set()


def test_a_person_in_control():
    replies = [LiveReply(watch=True, held=True, inputs=[LiveInput(kind="click", x=0.1, y=0.1), LiveInput(kind="text", text="a")])]
    live = Live(lambda f: replies.pop(0) if replies else LiveReply(watch=True, held=True))
    live.stage = stage = Stage()
    assert live.act() is False  # nobody watches, so the caller waits by itself
    live.watch(True)
    done, _ = start(live)
    wait(lambda: live.held)
    assert live.act() and stage.done == ["click", "text"]
    assert live.act() and stage.done == ["click", "text"]
    done.set()


def test_an_older_server_or_a_lost_connection_only_ends_the_pictures():
    def gone(_frame: LiveFrame):
        raise RuntimeError("404")

    live = Live(gone)
    live.watch(True)
    _, thread = start(live)
    thread.join(5)
    assert not thread.is_alive() and not live.watched and not live.held

    calls = []

    def offline(frame):
        calls.append(frame)
        raise httpx.ConnectError("offline")

    live = Live(offline)
    live.watch(True)
    live.show(b"x", 1, 1)
    done, thread = start(live)
    wait(lambda: calls)
    assert thread.is_alive()
    done.set()


def test_a_picture_that_is_too_large_is_left_out():
    live = Live(lambda f: LiveReply(watch=True, held=False))
    live.watch(True)
    live.show(b"x" * 2_100_000, 1, 1)
    assert live._frame is None


def test_keys():
    assert all(KEY.fullmatch(k) for k in ("Enter", "a", "Control+a", "Shift+ArrowLeft", "/", "F5", "Meta+Shift+z"))
    assert not any(KEY.fullmatch(k) for k in ("", "enter now", "Control+", "Enter;x"))
