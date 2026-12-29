"""Live pictures of a run, taking over, and what other people and other organisations cannot do with them."""

import base64

from test_execution_control import API, bearer, clean, complete, lease, make_job, result  # noqa: F401

FRAME = {"data": base64.b64encode(b"jpeg").decode(), "width": 1280, "height": 800, "url": "https://shop.example.com/", "control": True}


def work(client, leased, **frame):
    return client.post(f"/internal/v1/jobs/{leased['job']['job_id']}/live", headers=bearer(leased), json=frame).json()


def beat(client, leased):
    return client.post(f"/internal/v1/jobs/{leased['job']['job_id']}/heartbeat", headers=bearer(leased)).json()


def test_pictures_come_only_while_somebody_watches(client, make_org):
    o = make_org()
    run_id, job_id, _ = make_job(o)
    leased = lease(client).json()
    assert beat(client, leased)["watch"] is False
    url = f"{API}/test-runs/{run_id}/live"
    first = client.get(url, headers=o.headers).json()
    assert first["jobs"] == [] and first["frame"] is None
    assert beat(client, leased)["watch"] is True
    assert work(client, leased, **FRAME) == {"watch": True, "held": False, "inputs": []}
    seen = client.get(url, headers=o.headers).json()
    assert seen["job_id"] == job_id and seen["frame"]["data"] == FRAME["data"] and seen["jobs"][0]["control"]
    again = client.get(url, headers=o.headers, params={"job_id": job_id, "after": seen["number"]}).json()
    assert again["frame"] is None and again["number"] == seen["number"]
    complete(client, leased, result(leased))
    assert client.get(url, headers=o.headers).json()["jobs"] == []


def test_taking_over_pauses_the_job_and_passes_inputs_once(client, make_org):
    o = make_org()
    run_id, job_id, _ = make_job(o)
    leased = lease(client).json()
    url, job = f"{API}/test-runs/{run_id}/live", {"job_id": job_id}
    click = {"kind": "click", "x": 0.5, "y": 0.25}
    refused = client.post(f"{url}/input", headers=o.headers, json=job | {"inputs": [click]})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "live_not_held"
    assert client.post(f"{url}/take", headers=o.headers, json=job).status_code == 204
    assert beat(client, leased)["pause"] is True
    assert client.post(f"{url}/input", headers=o.headers, json=job | {"inputs": [click]}).status_code == 204
    reply = work(client, leased, control=True)
    assert reply["held"] and [(i["kind"], i["x"]) for i in reply["inputs"]] == [("click", 0.5)]
    assert work(client, leased, control=True)["inputs"] == []
    assert client.post(f"{url}/release", headers=o.headers, json=job).status_code == 204
    assert work(client, leased, control=True)["held"] is False and beat(client, leased)["pause"] is False
    types = [e["type"] for e in client.get(f"{API}/test-runs/{run_id}/events", headers=o.headers).json()["items"]]
    assert "live.taken" in types and "live.released" in types


def test_who_cannot_look_or_take_over(client, make_org):
    o, other, reader = make_org(), make_org(), make_org("viewer")
    run_id, job_id, _ = make_job(o)
    other_run, other_job, _ = make_job(other, key="other")
    url = f"{API}/test-runs/{run_id}/live"
    assert client.get(url, headers=other.headers).status_code == 404
    assert client.post(f"{url}/take", headers=other.headers, json={"job_id": job_id}).status_code == 404
    # A job of another run, also through one's own run
    assert client.post(f"{API}/test-runs/{other_run}/live/take", headers=other.headers, json={"job_id": job_id}).status_code == 404
    mine, my_job, _ = make_job(reader, key="mine")
    assert client.get(f"{API}/test-runs/{mine}/live", headers=reader.headers).status_code == 200
    assert client.post(f"{API}/test-runs/{mine}/live/take", headers=reader.headers, json={"job_id": my_job}).status_code == 403
    # Nobody works on it yet
    assert client.post(f"{url}/take", headers=o.headers, json={"job_id": job_id}).status_code == 409


def test_bad_inputs_are_refused(client, make_org):
    o = make_org()
    run_id, job_id, _ = make_job(o)
    lease(client)
    url, job = f"{API}/test-runs/{run_id}/live", {"job_id": job_id}
    client.post(f"{url}/take", headers=o.headers, json=job)
    for bad in ({"kind": "click", "x": 1.5}, {"kind": "eval", "text": "1"}, {"kind": "text", "text": "x" * 2001}):
        assert client.post(f"{url}/input", headers=o.headers, json=job | {"inputs": [bad]}).status_code == 422
