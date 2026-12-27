"""End-to-end contract tests for Krikbuzz Live (REST + WebSocket).

Run against a local server automatically, or against a deployed link:
    KRIKBUZZ_BASE_URL=https://your-app.onrender.com pytest tests/test_contract.py
"""
import asyncio
import json
import os
import subprocess
import sys
import time

import httpx
import pytest
import websockets

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.getenv("KRIKBUZZ_BASE_URL")

# Deployed free tiers can take a few seconds to answer; avoid flaky 5s defaults.
_orig_get, _orig_post = httpx.get, httpx.post
def _get(u, **kw):
    kw.setdefault("timeout", 20.0)
    return _orig_get(u, **kw)
def _post(u, **kw):
    kw.setdefault("timeout", 20.0)
    return _orig_post(u, **kw)
httpx.get, httpx.post = _get, _post


@pytest.fixture(scope="session", autouse=True)
def server_process():
    """Start local server when KRIKBUZZ_BASE_URL is not provided."""
    global BASE
    if BASE:
        yield None
        return
    BASE = "http://127.0.0.1:8099"
    env = os.environ.copy()
    env["PORT"] = "8099"
    env.setdefault("JWT_SECRET", "test-secret-for-contract-suite-0123456789")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "server.py")],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    for _ in range(60):
        try:
            if httpx.get(f"{BASE}/api/health", timeout=1.0).status_code == 200:
                break
        except Exception:
            time.sleep(0.5)
    else:
        out = proc.stdout.read().decode(errors="replace")[-2000:] if proc.stdout else ""
        proc.terminate()
        raise RuntimeError(f"Server failed to start:\n{out}")
    yield proc
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()


def url(path: str) -> str:
    return f"{BASE}{path}"


def ws_url(query: str) -> str:
    return url("/ws").replace("http", "ws", 1) + "?" + query


@pytest.fixture(scope="session")
def tokens():
    r = httpx.post(url("/api/auth/login"), json={"email": "test@example.com", "password": "password123"})
    assert r.status_code == 200, r.text
    fan = r.json()["token"]
    r2 = httpx.post(url("/api/auth/login"), json={"email": "admin@krikbuzz.live", "password": "admin12345"})
    assert r2.status_code == 200, r2.text
    return {"fan": fan, "admin": r2.json()["token"]}


def test_1_health():
    r = httpx.get(url("/api/health"))
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_2_auth_signup_login_and_roles(tokens):
    email = f"fan_{int(time.time() * 1000)}@example.com"
    r = httpx.post(url("/api/auth/signup"), json={"email": email, "password": "password123", "name": "New Fan"})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "fan"
    assert r.json()["token"]
    bad = httpx.post(url("/api/auth/login"), json={"email": email, "password": "wrongpass"})
    assert bad.status_code == 401


def test_3_matches_and_balls():
    r = httpx.get(url("/api/matches"))
    assert r.status_code == 200
    assert "matches" in r.json()
    assert any(m["match_id"] == "demo" for m in r.json()["matches"])
    r = httpx.get(url("/api/matches/demo/balls?since=0"))
    assert r.status_code == 200
    balls = r.json()["balls"]
    assert isinstance(balls, list)
    seqs = [b["seq"] for b in balls]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs)), "seq must be strictly increasing"
    if len(seqs) > 2:
        r2 = httpx.get(url(f"/api/matches/demo/balls?since={seqs[-2]}"))
        assert [b["seq"] for b in r2.json()["balls"]] == seqs[-1:]


def test_4_ws_replay_and_50_client_fanout():
    async def run():
        last = httpx.get(url("/api/matches/demo/balls?since=0")).json()["balls"][-1]["seq"]

        # Reconnect replay: strictly increasing, no duplicates or gaps.
        async with websockets.connect(ws_url(f"matchId=demo&since={max(0, last - 3)}")) as replay:
            got = []
            for _ in range(4):
                msg = json.loads(await asyncio.wait_for(replay.recv(), timeout=15))
                assert msg["type"] == "ball"
                got.append(msg["seq"])
            assert got == sorted(set(got)), f"Replay out of order or duplicated: {got}"
            assert got[0] >= max(0, last - 2)

        # 50 concurrent clients all receive the same next live ball within 1s of each other.
        current = httpx.get(url("/api/matches/demo/balls?since=0")).json()["balls"][-1]["seq"]
        clients = await asyncio.gather(*[
            websockets.connect(ws_url(f"matchId=demo&since={current}")) for _ in range(50)
        ])
        try:
            after = httpx.get(url("/api/matches/demo/balls?since=0")).json()["balls"][-1]["seq"]
            target = after + 1

            async def wait_target(c):
                prev = current
                while True:
                    msg = json.loads(await asyncio.wait_for(c.recv(), timeout=15))
                    if msg["type"] != "ball":
                        continue
                    seq = msg["seq"]
                    assert seq > prev, f"Out-of-order or duplicate ball: {prev} -> {seq}"
                    prev = seq
                    if seq == target:
                        return time.monotonic()
            times = await asyncio.gather(*[wait_target(c) for c in clients])
            spread = max(times) - min(times)
            assert spread < 1.0, f"50-client fan-out spread {spread:.2f}s >= 1s"
        finally:
            await asyncio.gather(*[c.close() for c in clients])
    asyncio.run(run())


def test_5_predictions_and_leaderboard():
    email = f"pred_{int(time.time() * 1000)}@example.com"
    reg = httpx.post(url("/api/auth/signup"), json={"email": email, "password": "password123", "name": "Predictor"})
    assert reg.status_code == 200
    h = {"Authorization": f"Bearer {reg.json()['token']}"}
    assert httpx.post(url("/api/matches/demo/predictions"), json={"over": 1, "bucket": "0-5"}).status_code == 401
    state = httpx.get(url("/api/debug/state")).json()["sim_state"]
    innings = state["innings"]
    future = state["current_over"] + 5
    r = httpx.post(url("/api/matches/demo/predictions"), headers=h,
                   json={"innings": innings, "over": future, "bucket": "6-10"})
    assert r.status_code == 200, r.text
    dup = httpx.post(url("/api/matches/demo/predictions"), headers=h,
                     json={"innings": innings, "over": future, "bucket": "6-10"})
    assert dup.status_code == 400
    if state["current_over"] >= 1:
        locked = httpx.post(url("/api/matches/demo/predictions"), headers=h,
                            json={"innings": innings, "over": state["current_over"], "bucket": "0-5"})
        assert locked.status_code == 409
    lb = httpx.get(url("/api/matches/demo/leaderboard"))
    assert lb.status_code == 200
    assert "predictions" in lb.json() and "fan_scores" in lb.json()


def test_6_chat_moderation_and_rate_limit(tokens):
    h = {"Authorization": f"Bearer {tokens['fan']}"}
    assert httpx.post(url("/api/matches/demo/chat"), json={"text": "hello"}).status_code == 401
    abuse = httpx.post(url("/api/matches/demo/chat"), headers=h, json={"text": "you are an idiot"})
    assert abuse.status_code == 422
    for i in range(5):
        ok = httpx.post(url("/api/matches/demo/chat"), headers=h, json={"text": f"Go Cricket! {i}"})
        assert ok.status_code == 200, ok.text
    limited = httpx.post(url("/api/matches/demo/chat"), headers=h, json={"text": "one too many"})
    assert limited.status_code == 429


def test_7_ask_grounded_and_refusal(tokens):
    h = {"Authorization": f"Bearer {tokens['fan']}"}
    assert httpx.post(url("/api/matches/demo/ask"), json={"question": "score?"}).status_code == 401
    r = httpx.post(url("/api/matches/demo/ask"), headers=h, json={"question": "what is the current score?"})
    assert r.status_code == 200
    assert "answer" in r.json() and any(c.isdigit() for c in r.json()["answer"])
    unknown = httpx.post(url("/api/matches/demo/ask"), headers=h,
                         json={"question": "who won the 1999 World Cup final?"})
    assert unknown.status_code == 200
    assert "don't have that information" in unknown.json()["answer"]


def test_8_simulate_admin_only(tokens):
    fan = httpx.post(url("/api/matches/demo/simulate"),
                     headers={"Authorization": f"Bearer {tokens['fan']}"})
    assert fan.status_code == 403
    admin = httpx.post(url("/api/matches/demo/simulate"),
                       headers={"Authorization": f"Bearer {tokens['admin']}"})
    assert admin.status_code == 200
