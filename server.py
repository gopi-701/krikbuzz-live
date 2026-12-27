#!/usr/bin/env python3
"""Krikbuzz Live - Full Stack Cricket Match Centre.

FastAPI + MongoDB + native WebSocket hub + always-live ball simulator.
AI features use Groq when GROQ_API_KEY is set, with deterministic grounded
fallbacks so the app never depends on an external API to stay up.
"""
import asyncio
import datetime
import json
from contextlib import asynccontextmanager
import logging
import os
import random
import time
from collections import defaultdict

import bcrypt
import httpx
import jwt
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, EmailStr, Field

# Redis pub/sub is strictly opt-in: only used when REDIS_HOST is set.
REDIS_HOST = os.getenv("REDIS_HOST")
try:
    if REDIS_HOST:
        import redis.asyncio as redis_async
        REDIS_AVAILABLE = True
        redis_client = redis_async.Redis(
            host=REDIS_HOST,
            port=int(os.getenv("REDIS_PORT", 6379)),
            decode_responses=True,
            socket_connect_timeout=0.3,
        )
    else:
        REDIS_AVAILABLE = False
        redis_client = None
except Exception:
    REDIS_AVAILABLE = False
    redis_client = None

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("krikbuzz")

# ──────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────
PORT = int(os.getenv("PORT", "8080"))
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
JWT_SECRET = os.getenv("JWT_SECRET", "krikbuzz-secret-dev-key-change-in-production")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MIN = 1440
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if REDIS_AVAILABLE:
        asyncio.create_task(redis_subscriber())
    simulator = asyncio.create_task(simulate_ball())
    try:
        yield
    finally:
        simulator.cancel()

app = FastAPI(title="Krikbuzz Live API", version="1.3.0", lifespan=lifespan)

@app.middleware("http")
async def version_header(request, call_next):
    response = await call_next(request)
    response.headers["X-Krikbuzz-Version"] = "1.3.0"
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials="*" not in CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ──────────────────────────────────────────────
# MongoDB
# ──────────────────────────────────────────────
client = AsyncIOMotorClient(MONGO_URI)
db = client.krikbuzz
users_col = db.users
matches_col = db.matches
balls_col = db.balls
predictions_col = db.predictions
chat_col = db.chat

# ──────────────────────────────────────────────
# Models
# ──────────────────────────────────────────────
class UserSignup(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)
    name: str

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class PredictionRequest(BaseModel):
    innings: int = 1
    over: int = Field(ge=1)
    bucket: str = Field(pattern=r"^(0-5|6-10|11\+)$")

class ChatRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)

class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)

# ──────────────────────────────────────────────
# Auth helpers & dependencies
# ──────────────────────────────────────────────
def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()

def verify_password(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode(), hashed.encode())
    except Exception:
        return False

def create_token(data: dict, secret: str = JWT_SECRET) -> str:
    payload = data.copy()
    payload["exp"] = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=JWT_EXPIRE_MIN)
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)

def decode_token(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])

def _extract_payload(credentials: HTTPAuthorizationCredentials | None):
    if credentials is None:
        return None
    try:
        return decode_token(credentials.credentials)
    except Exception:
        return None

def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer(auto_error=False))):
    payload = _extract_payload(credentials)
    if payload is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return payload

def get_user_from_token_optional(credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer(auto_error=False))):
    return _extract_payload(credentials)

# ──────────────────────────────────────────────
# Health & Auth endpoints
# ──────────────────────────────────────────────
@app.get("/api/health")
async def health():
    return {"status": "ok"}

@app.get("/api/debug/state")
async def debug_state():
    """Observability for live simulator state (safe, read-only)."""
    return {"sim_state": sim_state, "ws_clients": {k: len(v) for k, v in ws_clients.items()}}

@app.post("/api/auth/signup")
async def signup(user: UserSignup):
    if await users_col.find_one({"email": user.email}):
        raise HTTPException(status_code=400, detail="Email already registered")
    doc = {
        "email": user.email,
        "password": hash_password(user.password),
        "name": user.name,
        "role": "fan",
        "created_at": datetime.datetime.now(datetime.timezone.utc),
    }
    await users_col.insert_one(doc)
    return {
        "token": create_token({"sub": user.email, "role": "fan"}),
        "user": {"email": user.email, "name": user.name, "role": "fan"},
    }

@app.post("/api/auth/login")
async def login(user: UserLogin):
    doc = await users_col.find_one({"email": user.email})
    if not doc or not verify_password(user.password, doc["password"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return {
        "token": create_token({"sub": doc["email"], "role": doc["role"]}),
        "user": {"email": doc["email"], "name": doc["name"], "role": doc["role"]},
    }

# ──────────────────────────────────────────────
# Matches & Balls
# ──────────────────────────────────────────────
@app.get("/api/matches")
async def list_matches():
    matches = await matches_col.find().to_list(length=None)
    for m in matches:
        m["_id"] = str(m.get("_id", ""))
    return {"matches": matches}

@app.get("/api/matches/{match_id}/balls")
async def get_balls(match_id: str, since: int = 0):
    balls = await balls_col.find(
        {"match_id": match_id, "seq": {"$gt": since}}
    ).sort("seq", 1).to_list(length=None)
    return {"balls": [{k: v for k, v in b.items() if k != "_id"} for b in balls]}

# ──────────────────────────────────────────────
# WebSocket hub
# ──────────────────────────────────────────────
class WSClient:
    def __init__(self, ws: WebSocket, match_id: str, since: int, user_email: str):
        self.ws = ws
        self.match_id = match_id
        self.since = since
        self.user_email = user_email
        self.lock = asyncio.Lock()
        self.last_ball_seq = since

ws_clients: dict[str, list[WSClient]] = defaultdict(list)

async def broadcast(match_id: str, payload: dict):
    """Fan out one message to every connected fan of this match, in seq order."""
    dead = []
    for c in list(ws_clients.get(match_id, [])):
        async with c.lock:
            try:
                if payload.get("type") == "ball":
                    seq = payload.get("seq", 0)
                    if seq <= c.last_ball_seq:
                        continue
                    c.last_ball_seq = seq
                await asyncio.wait_for(c.ws.send_json(payload), timeout=0.3)
            except Exception:
                dead.append(c)
    if dead:
        ws_clients[match_id] = [c for c in ws_clients[match_id] if c not in dead]
    if REDIS_AVAILABLE and redis_client:
        try:
            await asyncio.wait_for(redis_client.publish(
                f"krikbuzz:match:{match_id}",
                json.dumps({"match_id": match_id, "payload": payload}, default=str),
            ), timeout=0.3)
        except Exception:
            pass

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    q = ws.query_params
    match_id = q.get("matchId", "demo")
    try:
        since = max(0, int(q.get("since", 0)))
    except (TypeError, ValueError):
        since = 0
    token = q.get("token")

    # Token is optional on WebSocket (contract: /ws?matchId=<id>&since=<seq>).
    user_email = "guest"
    if token:
        try:
            user_email = decode_token(token).get("sub", "guest")
        except Exception:
            pass

    await ws.accept()
    client = WSClient(ws, match_id, since, user_email)
    ws_clients[match_id].append(client)

    try:
        # Hold the client's send lock for the entire replay so live broadcasts
        # cannot overtake missed balls. last_ball_seq also prevents duplicates
        # if a ball is generated while the replay query is running.
        async with client.lock:
            missed = await balls_col.find(
                {"match_id": match_id, "seq": {"$gt": since}}
            ).sort("seq", 1).to_list(length=None)
            for b in missed:
                if b["seq"] <= client.last_ball_seq:
                    continue
                client.last_ball_seq = b["seq"]
                await asyncio.wait_for(ws.send_json({
                    "type": "ball",
                    "seq": b["seq"],
                    "over": b["over"],
                    "ball": b["ball"],
                    "runs": b["runs"],
                    "wickets": b["wickets"],
                    "batsman": b["batsman"],
                    "bowler": b["bowler"],
                    "commentary": b.get("commentary", ""),
                }), timeout=0.5)

        while True:
            await ws.receive_text()
    except Exception:
        pass
    finally:
        ws_clients[match_id] = [c for c in ws_clients[match_id] if c.ws != ws]

async def redis_subscriber():
    if not REDIS_AVAILABLE or not redis_client:
        return
    try:
        pub_sub = redis_client.pubsub()
        await pub_sub.subscribe("krikbuzz:fanout")
        while True:
            message = await pub_sub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message and message.get("type") == "message":
                try:
                    data = json.loads(message["data"])
                    for c in list(ws_clients.get(data["match_id"], [])):
                        await c.ws.send_json(data["payload"])
                except Exception:
                    pass
    except Exception as e:
        logger.warning("Redis subscriber error: %s", e)

# ──────────────────────────────────────────────
# Grounded stats + AI layer
# ──────────────────────────────────────────────
REFUSAL = "I don't have that information from the match data."

def compute_facts(balls: list[dict]) -> dict:
    total_runs = sum(b.get("runs", 0) for b in balls)
    total_wickets = sum(1 for b in balls if b.get("wickets"))
    legal_balls = len(balls)
    overs = legal_balls // 6
    rem = legal_balls % 6
    batsmen = defaultdict(int)
    bowlers = defaultdict(int)
    for b in balls:
        batsmen[b.get("batsman", "Unknown")] += b.get("runs", 0)
        bowlers[b.get("bowler", "Unknown")] += 1 if b.get("wickets") else 0
    top_scorer = max(batsmen.items(), key=lambda kv: kv[1], default=("Unknown", 0))
    top_bowler = max(bowlers.items(), key=lambda kv: kv[1], default=("Unknown", 0))
    return {
        "runs": total_runs,
        "wickets": total_wickets,
        "legal_balls": legal_balls,
        "overs": f"{overs}.{rem}",
        "completed_overs": overs,
        "run_rate": round((total_runs * 6) / legal_balls, 2) if legal_balls else 0.0,
        "top_scorer": {"name": top_scorer[0], "runs": top_scorer[1]},
        "leading_wicket_taker": {"name": top_bowler[0], "wickets": top_bowler[1]},
    }

def classify_intent(question: str) -> str:
    q = question.lower()
    if "top scorer" in q or "top batsman" in q or "most runs" in q:
        return "top_scorer"
    if "wicket" in q or "top bowler" in q or "leading" in q:
        return "leading_wicket_taker"
    if "run rate" in q or "rr" in q:
        return "run_rate"
    if "score" in q or "runs" in q or "how many" in q:
        return "score"
    if "over" in q:
        return "overs"
    return "unknown"

def grounded_answer(question: str, facts: dict) -> str:
    intent = classify_intent(question)
    if intent == "top_scorer":
        return f"Top scorer: {facts['top_scorer']['name']} with {facts['top_scorer']['runs']} runs"
    if intent == "leading_wicket_taker":
        return f"Leading wicket-taker: {facts['leading_wicket_taker']['name']} with {facts['leading_wicket_taker']['wickets']} wickets"
    if intent == "run_rate":
        return f"Current run rate: {facts['run_rate']:.2f} runs per over"
    if intent == "score":
        return f"Current score: {facts['runs']}/{facts['wickets']} ({facts['overs']} overs)"
    if intent == "overs":
        return f"{facts['overs']} overs bowled"
    return REFUSAL

def _sync_llm_chat(system: str, user: str, max_tokens: int, timeout: float) -> str | None:
    """Sync HTTP in a worker thread so DNS/TLS never blocks the WS event loop."""
    try:
        with httpx.Client(timeout=timeout) as http:
            res = http.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": GROQ_MODEL,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    "temperature": 0,
                    "max_tokens": max_tokens,
                },
            )
            if res.status_code != 200:
                return None
            return res.json()["choices"][0]["message"]["content"].strip()
    except Exception:
        return None

async def llm_chat(system: str, user: str, max_tokens: int = 120, timeout: float = 3.0) -> str | None:
    """Optional Groq call; returns None on missing key / timeout / error."""
    if not GROQ_API_KEY:
        return None
    return await asyncio.to_thread(_sync_llm_chat, system, user, max_tokens, timeout)

BANNED_WORDS = ["shit", "fuck", "bitch", "asshole", "damn", "hell", "idiot", "stupid"]

moderation_cache: dict[str, bool] = {}

def is_obviously_abusive(text: str) -> bool:
    t = text.lower().strip()
    return any(word in t for word in BANNED_WORDS)

async def ai_moderate_background(doc: dict, match_id: str):
    """Non-blocking AI moderation: withdraw messages the LLM flags as abuse."""
    t = doc["text"].lower().strip()
    if t in moderation_cache:
        abusive = moderation_cache[t]
    else:
        verdict = await llm_chat(
            "You are a cricket chat moderator. Reply with exactly YES if the message is abuse, harassment or hate speech, otherwise NO.",
            doc["text"],
            max_tokens=4,
            timeout=2.0,
        )
        if verdict is None:
            return
        abusive = verdict.upper().startswith("YES")
        if len(moderation_cache) < 200:
            moderation_cache[t] = abusive
    if abusive:
        await chat_col.delete_one({"_id": doc["_id"]})
        await broadcast(match_id, {"type": "chat_deleted", "message_id": str(doc["_id"])})

def template_commentary(ball: dict) -> str:
    runs = ball["runs"]
    if ball["wickets"]:
        return f"Wicket! {ball['batsman']} is out to {ball['bowler']} — a huge moment in the match."
    if runs == 0:
        return f"Dot ball from {ball['bowler']} to {ball['batsman']} — tight bowling."
    if runs >= 6:
        return f"SIX! {ball['batsman']} launches {ball['bowler']} for a maximum."
    if runs == 4:
        return f"FOUR! {ball['batsman']} finds the gap against {ball['bowler']}."
    return f"{ball['batsman']} takes {runs} run{'s' if runs != 1 else ''} off {ball['bowler']}."

async def ai_enrich_commentary(ball_msg: dict):
    """Background AI commentary enrichment; never blocks the live ball feed."""
    line = await llm_chat(
        "You are a cricket commentator. Write ONE short energetic line (max 18 words) using ONLY the given ball data. No invented facts, no extra numbers.",
        json.dumps({k: ball_msg[k] for k in ("over", "ball", "runs", "wickets", "batsman", "bowler")}),
        max_tokens=40,
        timeout=3.0,
    )
    if not line or len(line.split()) > 25:
        return
    await balls_col.update_one({"match_id": "demo", "seq": ball_msg["seq"]}, {"$set": {"commentary": line}})
    await broadcast("demo", {"type": "commentary", "seq": ball_msg["seq"], "commentary": line})

async def ai_highlights(facts: dict) -> list[str]:
    text = await llm_chat(
        "Give exactly 3 short innings highlights, one per line, using ONLY these facts. No invented stats.",
        json.dumps(facts),
        max_tokens=100,
        timeout=3.0,
    )
    if text:
        lines = [l.strip("- • ") for l in text.splitlines() if l.strip()]
        if len(lines) >= 3:
            return lines[:3]
    return [
        f"Total of {facts['runs']} runs from {facts['overs']} overs",
        f"{facts['wickets']} wickets fell during the innings",
        f"Top scorer: {facts['top_scorer']['name']} with {facts['top_scorer']['runs']} runs",
    ]

# ──────────────────────────────────────────────
# Simulator state & startup recovery
# ──────────────────────────────────────────────
sim_state = {
    "match_id": "demo",
    "current_over": 0,
    "current_ball": 0,
    "total_runs": 0,
    "total_wickets": 0,
    "over_runs": 0,
    "seq": 0,
    "batsman": "Striker",
    "bowler": "Fast 1",
    "innings": 1,
    "overs_in_innings": 5,
    "highlights": [],
}
batsmen = ["Striker", "Non-Striker", "Tailender 1", "Tailender 2"]
bowlers = ["Fast 1", "Fast 2", "Spin 1", "Spin 2"]
BUCKETS = ["0-5", "6-10", "11+"]

def bucket_for(runs: int) -> str:
    return "0-5" if runs <= 5 else ("6-10" if runs <= 10 else "11+")

async def score_predictions(match_id: str, innings: int, over: int, over_runs: int):
    """Score exact bucket = 10 pts, adjacent bucket = 3 pts, once per over."""
    actual = bucket_for(over_runs)
    actual_idx = BUCKETS.index(actual)
    preds = await predictions_col.find({
        "match_id": match_id, "innings": innings, "over": over, "scored": {"$ne": True}
    }).to_list(length=None)
    for p in preds:
        try:
            idx = BUCKETS.index(p["bucket"])
        except ValueError:
            continue
        points = 10 if idx == actual_idx else (3 if abs(idx - actual_idx) == 1 else 0)
        await predictions_col.update_one(
            {"_id": p["_id"]},
            {"$set": {"score": points, "actual_bucket": actual, "scored": True}},
        )

async def init_db():
    """Dedupe historical balls, enforce unique seq, seed demo data, restore state."""
    # Remove duplicate (match_id, seq) rows left by older restarts BEFORE building the unique index.
    cursor = balls_col.find({}, {"match_id": 1, "seq": 1, "_id": 1}).sort("seq", 1)
    seen = set()
    dupes = []
    async for doc in cursor:
        key = (doc.get("match_id"), doc.get("seq"))
        if key in seen:
            dupes.append(doc["_id"])
        else:
            seen.add(key)
    if dupes:
        await balls_col.delete_many({"_id": {"$in": dupes}})
        logger.info("Removed %d duplicate ball rows", len(dupes))
    await balls_col.create_index([("match_id", 1), ("seq", 1)], unique=True)

    await matches_col.update_one(
        {"match_id": "demo"},
        {"$set": {"match_id": "demo", "name": "Krikbuzz Live Demo", "status": "live"}},
        upsert=True,
    )
    for email, pw, name, role in [
        ("test@example.com", "password123", "Test Fan", "fan"),
        ("admin@krikbuzz.live", "admin12345", "Match Admin", "admin"),
    ]:
        if not await users_col.find_one({"email": email}):
            await users_col.insert_one({
                "email": email,
                "password": hash_password(pw),
                "name": name,
                "role": role,
                "created_at": datetime.datetime.now(datetime.timezone.utc),
            })

    last = await balls_col.find({"match_id": "demo"}).sort("seq", -1).limit(1).to_list(length=1)
    if last:
        b = last[0]
        all_balls = await balls_col.find({"match_id": "demo"}).sort("seq", 1).to_list(length=None)
        innings = b.get("innings", 1)
        innings_balls = [x for x in all_balls if x.get("innings", 1) == innings]
        # An over always ends on 6 legal deliveries, so completed overs = len // 6.
        completed_overs = len(innings_balls) // 6
        balls_in_over = len(innings_balls) % 6
        over_runs = sum(x.get("runs", 0) for x in innings_balls[completed_overs * 6:])
        sim_state.update({
            "seq": b["seq"],
            "innings": innings,
            "current_over": completed_overs,
            "current_ball": balls_in_over,
            "over_runs": over_runs,
            "total_runs": sum(x.get("runs", 0) for x in innings_balls),
            "total_wickets": sum(1 for x in innings_balls if x.get("wickets")),
            "batsman": b.get("batsman", "Striker"),
            "bowler": b.get("bowler", "Fast 1"),
        })
        logger.info("Restored simulator state at seq=%s innings=%s over=%s ball=%s",
                    sim_state["seq"], innings, completed_overs, balls_in_over)

async def simulate_ball():
    """Generate one ball every 2.4-2.9s, store it, broadcast it, loop forever."""
    s = sim_state
    if s["current_over"] >= s["overs_in_innings"]:
        facts = compute_facts(await balls_col.find({"match_id": "demo"}).to_list(length=None))
        s["highlights"] = await ai_highlights(facts)
        s["innings"] += 1
        s["current_over"] = 0
        s["current_ball"] = 0
        s["over_runs"] = 0
        s["total_runs"] = 0
        s["total_wickets"] = 0

    s["seq"] += 1
    seq = s["seq"]
    over = s["current_over"] + 1
    ball_num = s["current_ball"] + 1

    r = random.random()
    if r < 0.06:
        runs, wickets = 6, 0
    elif r < 0.14:
        runs, wickets = 4, 0
    elif r < 0.58:
        runs, wickets = random.choice([0, 1, 2, 3]), 0
    elif r < 0.80:
        runs, wickets = 1, 0
    else:
        runs, wickets = 0, 1

    s["total_runs"] += runs
    if wickets:
        s["total_wickets"] += 1
    s["over_runs"] += runs
    s["batsman"] = random.choice(batsmen)
    s["bowler"] = random.choice(bowlers)

    ball_doc = {
        "match_id": s["match_id"],
        "seq": seq,
        "innings": s["innings"],
        "over": over,
        "ball": ball_num,
        "batsman": s["batsman"],
        "bowler": s["bowler"],
        "runs": runs,
        "wickets": wickets,
        "commentary": "",
        "created_at": datetime.datetime.now(datetime.timezone.utc),
    }
    ball_doc["commentary"] = template_commentary(ball_doc)
    try:
        await asyncio.wait_for(balls_col.insert_one(ball_doc), timeout=3.0)
    except Exception as e:
        logger.error("Failed to insert ball seq=%s: %s", seq, e)
        s["seq"] -= 1
        asyncio.create_task(_next_ball())
        return

    broadcast_msg = {
        "type": "ball",
        "seq": seq,
        "over": over,
        "ball": ball_num,
        "runs": runs,
        "wickets": wickets,
        "batsman": s["batsman"],
        "bowler": s["bowler"],
        "commentary": ball_doc["commentary"],
    }
    await broadcast(s["match_id"], broadcast_msg)
    # Groq free tier allows ~100 req/day; enrich ~1 in 500 balls (~58/day)
    # asynchronously so the live feed is never blocked and quota is respected.
    if GROQ_API_KEY and seq % 500 == 0:
        asyncio.create_task(ai_enrich_commentary(broadcast_msg))

    if ball_num == 6:
        await score_predictions(s["match_id"], s["innings"], over, s["over_runs"])
        s["current_over"] += 1
        s["current_ball"] = 0
        s["over_runs"] = 0
    else:
        s["current_ball"] = ball_num

    asyncio.create_task(_next_ball())

async def _next_ball():
    await asyncio.sleep(random.uniform(2.4, 2.9))
    await simulate_ball()

# ──────────────────────────────────────────────
# Predictions & Leaderboard
# ──────────────────────────────────────────────
@app.post("/api/matches/{match_id}/predictions")
async def create_prediction(match_id: str, pred: PredictionRequest, user: dict = Depends(get_current_user)):
    email = user["sub"]
    role = user.get("role", "fan")
    if role != "fan":
        raise HTTPException(status_code=403, detail="Fans only")

    # Completed overs are locked; current and upcoming overs are open before they finish.
    current_over = sim_state["current_over"] + 1 if sim_state["match_id"] == match_id else 1
    if pred.over < current_over:
        raise HTTPException(status_code=409, detail="Over is locked")

    existing = await predictions_col.find_one({
        "match_id": match_id, "email": email, "over": pred.over, "innings": pred.innings
    })
    if existing:
        raise HTTPException(status_code=400, detail="You already predicted this over")

    await predictions_col.insert_one({
        "match_id": match_id,
        "email": email,
        "name": user.get("name", email),
        "innings": pred.innings,
        "over": pred.over,
        "bucket": pred.bucket,
        "score": 0,
        "scored": False,
        "created_at": datetime.datetime.now(datetime.timezone.utc),
    })
    return {"status": "predicted", "over": pred.over, "bucket": pred.bucket}

@app.get("/api/matches/{match_id}/leaderboard")
async def leaderboard(match_id: str):
    preds = await predictions_col.find({"match_id": match_id}).to_list(length=None)
    fan_scores = defaultdict(int)
    for p in preds:
        fan_scores[p["email"]] += p.get("score", 0)
    return {
        "predictions": len(preds),
        "fan_scores": dict(fan_scores),
        "leaderboard": sorted(fan_scores.items(), key=lambda kv: kv[1], reverse=True),
    }

# ──────────────────────────────────────────────
# Fan Chat
# ──────────────────────────────────────────────
chat_rate_limit: dict[str, list[float]] = defaultdict(list)

@app.post("/api/matches/{match_id}/chat")
async def send_chat(match_id: str, chat: ChatRequest, user: dict = Depends(get_current_user)):
    email = user["sub"]
    if is_obviously_abusive(chat.text):
        raise HTTPException(status_code=422, detail="Message blocked by moderator")

    now = time.time()
    recent = [t for t in chat_rate_limit[email] if now - t < 10]
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="Rate limit exceeded: 5 messages per 10 seconds")
    recent.append(now)
    chat_rate_limit[email] = recent

    doc = {
        "match_id": match_id,
        "email": email,
        "text": chat.text,
        "created_at": datetime.datetime.now(datetime.timezone.utc),
    }
    await chat_col.insert_one(doc)
    await broadcast(match_id, {
        "type": "chat", "message_id": str(doc["_id"]),
        "email": email, "text": chat.text,
        "created_at": doc["created_at"].isoformat(),
    })
    if GROQ_API_KEY:
        asyncio.create_task(ai_moderate_background(doc, match_id))
    return {"status": "sent", "text": chat.text}

@app.get("/api/matches/{match_id}/chat")
async def get_chat(match_id: str, limit: int = 20):
    docs = await chat_col.find({"match_id": match_id}).sort("created_at", -1).limit(min(limit, 50)).to_list(length=None)
    for d in docs:
        d["_id"] = str(d["_id"])
        d["created_at"] = d["created_at"].isoformat()
    return {"messages": list(reversed(docs))}

# ──────────────────────────────────────────────
# Ask the Match (grounded, refuses unknown)
# ──────────────────────────────────────────────
@app.post("/api/matches/{match_id}/ask")
async def ask_match(match_id: str, ask: AskRequest, user: dict = Depends(get_current_user)):
    balls = await balls_col.find({"match_id": match_id}).sort("seq", 1).to_list(length=None)
    facts = compute_facts(balls)
    fallback = grounded_answer(ask.question, facts)
    if classify_intent(ask.question) == "unknown" or not GROQ_API_KEY:
        return {"answer": fallback}

    ai_answer = await llm_chat(
        "You answer cricket questions using ONLY the JSON match facts provided. "
        "Never invent numbers or names. If a fact is missing, reply exactly: "
        + REFUSAL,
        f"Facts: {json.dumps(facts)}\nQuestion: {ask.question}",
        max_tokens=80,
    )
    # Guardrail: LLM answer must contain the exact grounded number, else use deterministic answer.
    import re
    expected_numbers = set(re.findall(r"\d+(?:\.\d+)?", fallback))
    if ai_answer and expected_numbers and all(n in ai_answer for n in expected_numbers):
        return {"answer": ai_answer}
    return {"answer": fallback}

# ──────────────────────────────────────────────
# Innings Highlights (G2)
# ──────────────────────────────────────────────
@app.get("/api/matches/{match_id}/innings-highlights")
async def innings_highlights(match_id: str):
    if sim_state["highlights"] and sim_state["match_id"] == match_id:
        return {"highlights": sim_state["highlights"]}
    balls = await balls_col.find({"match_id": match_id}).sort("seq", 1).to_list(length=None)
    return {"highlights": await ai_highlights(compute_facts(balls))}

# ──────────────────────────────────────────────
# Simulate (Admin only)
# ──────────────────────────────────────────────
@app.post("/api/matches/{match_id}/simulate")
async def simulate_match(match_id: str, user: dict = Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    return {"status": "simulator active", "match_id": match_id, "seq": sim_state["seq"]}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
