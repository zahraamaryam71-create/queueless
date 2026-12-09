import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    import app as app_module
    from db import init_db

    init_db()
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


def mk_service(client, name="Bank", prefix="A", avg=5):
    r = client.post("/api/services", json={"name": name, "prefix": prefix, "avg_service_time": avg})
    assert r.status_code == 201
    return r.get_json()


def mk_counter(client, sid, name="Counter 1"):
    r = client.post("/api/counters", json={"service_id": sid, "name": name})
    assert r.status_code == 201
    return r.get_json()


def join(client, sid, name="N", phone="1", priority=0):
    return client.post("/api/tickets/join",
                       json={"service_id": sid, "name": name, "phone": phone, "priority": priority})


# ── token generation ─────────────────────────────────────────────────────────
def test_token_generation_increments_per_service(client):
    a = mk_service(client, "Bank", "A")
    b = mk_service(client, "Doctor", "B")
    t1 = join(client, a["id"], phone="1").get_json()
    t2 = join(client, a["id"], phone="2").get_json()
    t3 = join(client, b["id"], phone="3").get_json()
    assert t1["token_label"] == "A-1"
    assert t2["token_label"] == "A-2"
    assert t3["token_label"] == "B-1"


# ── duplicate prevention ─────────────────────────────────────────────────────
def test_duplicate_phone_same_service_rejected(client):
    a = mk_service(client)
    assert join(client, a["id"], phone="999").status_code == 201
    r = join(client, a["id"], phone="999")
    assert r.status_code == 400
    assert "already" in r.get_json()["error"]


def test_same_phone_different_service_allowed(client):
    a = mk_service(client, "Bank", "A")
    b = mk_service(client, "Doctor", "B")
    assert join(client, a["id"], phone="999").status_code == 201
    assert join(client, b["id"], phone="999").status_code == 201


def test_phone_can_rejoin_after_cancel(client):
    a = mk_service(client)
    t = join(client, a["id"], phone="999").get_json()
    client.post(f"/api/tickets/{t['id']}/cancel")
    assert join(client, a["id"], phone="999").status_code == 201


# ── priority ordering ────────────────────────────────────────────────────────
def test_priority_ordering(client):
    a = mk_service(client)
    c = mk_counter(client, a["id"])
    join(client, a["id"], phone="1", priority=0)
    join(client, a["id"], phone="2", priority=1)
    join(client, a["id"], phone="3", priority=2)
    join(client, a["id"], phone="4", priority=1)

    order = []
    for _ in range(4):
        t = client.post(f"/api/counters/{c['id']}/call_next").get_json()
        order.append(t["token_label"])
        client.post(f"/api/tickets/{t['id']}/serve")
    # emergency, then seniors by arrival, then normal
    assert order == ["A-3", "A-2", "A-4", "A-1"]


# ── waiting time ─────────────────────────────────────────────────────────────
def test_waiting_time_calculation(client):
    a = mk_service(client, avg=7)
    t1 = join(client, a["id"], phone="1").get_json()
    t2 = join(client, a["id"], phone="2").get_json()
    t3 = join(client, a["id"], phone="3").get_json()
    assert (t1["position"], t1["estimated_wait_minutes"]) == (1, 0)
    assert (t2["position"], t2["estimated_wait_minutes"]) == (2, 7)
    assert (t3["position"], t3["estimated_wait_minutes"]) == (3, 14)


def test_waiting_time_recalculated_on_change(client):
    a = mk_service(client, avg=5)
    t1 = join(client, a["id"], phone="1").get_json()
    t2 = join(client, a["id"], phone="2").get_json()
    client.post(f"/api/tickets/{t1['id']}/cancel")
    t2 = client.get(f"/api/tickets/{t2['id']}").get_json()
    assert t2["position"] == 1
    assert t2["estimated_wait_minutes"] == 0
    # a higher-priority arrival pushes t2 back
    join(client, a["id"], phone="3", priority=2)
    t2 = client.get(f"/api/tickets/{t2['id']}").get_json()
    assert t2["position"] == 2
    assert t2["estimated_wait_minutes"] == 5


# ── call_next ────────────────────────────────────────────────────────────────
def test_call_next_sets_serving(client):
    a = mk_service(client)
    c = mk_counter(client, a["id"])
    t = join(client, a["id"]).get_json()
    r = client.post(f"/api/counters/{c['id']}/call_next")
    assert r.status_code == 200
    body = r.get_json()
    assert body["id"] == t["id"]
    assert body["status"] == "serving"
    assert body["counter_id"] == c["id"]
    assert body["called_at"]


def test_call_next_blocked_when_counter_busy(client):
    a = mk_service(client)
    c = mk_counter(client, a["id"])
    join(client, a["id"], phone="1")
    join(client, a["id"], phone="2")
    assert client.post(f"/api/counters/{c['id']}/call_next").status_code == 200
    assert client.post(f"/api/counters/{c['id']}/call_next").status_code == 409


def test_call_next_empty_queue_404(client):
    a = mk_service(client)
    c = mk_counter(client, a["id"])
    assert client.post(f"/api/counters/{c['id']}/call_next").status_code == 404


def test_call_next_unknown_counter_404(client):
    assert client.post("/api/counters/999/call_next").status_code == 404


def test_call_next_only_own_service(client):
    a = mk_service(client, "Bank", "A")
    b = mk_service(client, "Doctor", "B")
    cb = mk_counter(client, b["id"])
    join(client, a["id"])
    assert client.post(f"/api/counters/{cb['id']}/call_next").status_code == 404


def test_serve_frees_counter(client):
    a = mk_service(client)
    c = mk_counter(client, a["id"])
    join(client, a["id"], phone="1")
    join(client, a["id"], phone="2")
    t = client.post(f"/api/counters/{c['id']}/call_next").get_json()
    assert client.post(f"/api/tickets/{t['id']}/serve").get_json()["status"] == "served"
    assert client.post(f"/api/counters/{c['id']}/call_next").status_code == 200


# ── noshow / cancel ──────────────────────────────────────────────────────────
def test_noshow_never_called_again(client):
    a = mk_service(client)
    c = mk_counter(client, a["id"])
    t1 = join(client, a["id"], phone="1").get_json()
    t2 = join(client, a["id"], phone="2").get_json()
    called = client.post(f"/api/counters/{c['id']}/call_next").get_json()
    assert called["id"] == t1["id"]
    r = client.post(f"/api/tickets/{t1['id']}/noshow")
    assert r.get_json()["status"] == "noshow"
    nxt = client.post(f"/api/counters/{c['id']}/call_next").get_json()
    assert nxt["id"] == t2["id"]
    client.post(f"/api/tickets/{t2['id']}/serve")
    assert client.post(f"/api/counters/{c['id']}/call_next").status_code == 404


def test_cancel_never_called(client):
    a = mk_service(client)
    c = mk_counter(client, a["id"])
    t1 = join(client, a["id"], phone="1").get_json()
    t2 = join(client, a["id"], phone="2").get_json()
    assert client.post(f"/api/tickets/{t1['id']}/cancel").get_json()["status"] == "cancelled"
    nxt = client.post(f"/api/counters/{c['id']}/call_next").get_json()
    assert nxt["id"] == t2["id"]


def test_cancel_only_waiting(client):
    a = mk_service(client)
    c = mk_counter(client, a["id"])
    t = join(client, a["id"]).get_json()
    client.post(f"/api/counters/{c['id']}/call_next")
    assert client.post(f"/api/tickets/{t['id']}/cancel").status_code == 400


def test_serve_requires_serving_status(client):
    a = mk_service(client)
    t = join(client, a["id"]).get_json()
    assert client.post(f"/api/tickets/{t['id']}/serve").status_code == 400


def test_unknown_ticket_404(client):
    for action in ("serve", "noshow", "cancel"):
        assert client.post(f"/api/tickets/999/{action}").status_code == 404


def test_validation_errors(client):
    a = mk_service(client)
    assert client.post("/api/tickets/join", json={"service_id": a["id"]}).status_code == 400
    assert join(client, a["id"], priority=7).status_code == 400
    assert join(client, 999).status_code == 404
