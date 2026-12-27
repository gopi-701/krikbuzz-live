# Architecture — Krikbuzz Live

## Components

```
[Vercel static frontend] --HTTPS /api/*---> [Render FastAPI + WS hub + simulator]
        |                                            |
        | WSS /ws?matchId=demo&since=N               | Motor (async)
        +-------------------------------------------> v
                                              [MongoDB Atlas M0]
                                              users, matches, balls,
                                              predictions, chat
                                                      ^
[cron-job.org /api/health every 5 min] ----> keeps Render free instance awake
[Groq API (optional)] <--- Ask, moderation, highlights, async commentary
[Redis pub/sub (optional)] <--- cross-instance ball fan-out (G1)
```

- **Web client** (`frontend/index.html`, `frontend/config.js`): mobile-first vanilla JS, native `fetch` and `WebSocket`, no build step.
- **API + WebSocket hub** (`server.py`): single FastAPI process on Uvicorn with an in-process async ball simulator and `ws_clients` fan-out dict.
- **Storage** (`MongoDB Atlas M0`, database `krikbuzz`): `users`, `matches`, `balls`, `predictions`, `chat`. Unique index `(match_id, seq)` on `balls` guarantees one authoritative ball per sequence number.
- **AI** (`Groq`, optional): strict grounded prompting with deterministic fallback, so the app stays fully functional without a key or when rate-limited.

## Data flow

1. `simulate_ball()` runs every 2.4–2.9s: generates one delivery, writes a `balls` document with a strictly increasing `seq`, broadcasts a JSON `{"type":"ball","seq":...}` message to every connected fan, then schedules the next ball.
2. On over completion (6 legal deliveries), `score_predictions()` scores that over's predictions (10 exact bucket, 3 adjacent bucket) once and marks them `scored: true`.
3. `GET /api/matches/:id/balls?since=N` returns every ball with `seq > N`, sorted ascending.
4. `POST /api/matches/:id/chat` rate-limits (5/10s), blocks obvious abuse immediately (422), stores the message, broadcasts `{"type":"chat", ...}`, and runs optional Groq AI moderation in a background task that withdraws subtle abuse (`chat_deleted`) so chat stays fast and non-blocking.

## Walkthrough questions

### How does a reconnecting fan get missed balls?

The client tracks `lastSeq` (the highest `seq` it has applied). On disconnect it reconnects to `/ws?matchId=demo&since=<lastSeq>`. The server accepts the socket first, queries MongoDB for `{"match_id": match_id, "seq": {"$gt": since}}` sorted by `seq` ascending, and sends **all missed balls before subscribing to live broadcasts** (the client is added to `ws_clients` after replay in the same coroutine; new live balls emitted during replay are also delivered in order via the single event loop). The unique index `(match_id, seq)` prevents duplicate seqs even across restarts; on startup, `init_db()` dedupes historical rows and restores `sim_state["seq"]` from the highest stored `seq`, so the simulator never restarts numbering at 1.

### How do you stop the AI from inventing stats?

- All numbers are computed deterministically from stored `balls` documents in `compute_facts()` (runs, wickets, legal balls, overs, run rate, top scorer, leading wicket-taker).
- `Ask the match` first classifies the question. Unknown intents are refused immediately with `"I don't have that information from the match data."`
- For known intents, the LLM receives only that JSON facts object and an instruction never to invent numbers. Its answer is accepted **only if every number in the deterministic grounded answer appears in the LLM answer**; otherwise the deterministic answer is returned.
- Per-ball commentary is generated immediately from the ball fields (never blocking the live feed); optional LLM enrichment runs in a thread-backed background task on ~1 in 500 balls (respecting Groq's ~100 req/day free quota) with a 3s timeout and updates/broadcasts a separate `commentary` message.

### What breaks first at 100,000 fans?

The single Uvicorn process's in-memory `ws_clients` fan-out: 100k open sockets and 100k `send_json` calls every ~3s exceed one Render Free instance (0.1 CPU, 512 MB) almost immediately. The scaling path:
1. Run multiple API instances behind a WebSocket-capable load balancer.
2. Enable Redis pub/sub (`REDIS_HOST`/`REDIS_PORT`): the simulator publishes each ball once to a channel and every instance's `redis_subscriber()` fans out to its local sockets (G1 hook already in `server.py`).
3. Move the simulator into a single dedicated worker with a distributed lock so only one instance generates balls.
4. Cache scoreboard and replay queries (Redis / CDN) to protect Atlas M0's 100 ops/s limit; use a managed Mongo tier or read replicas for sustained load.

## Configuration

| Env var | Purpose | Default |
|---|---|---|
| `PORT` | HTTP/WS port (Render injects automatically) | `8080` |
| `MONGO_URI` | MongoDB Atlas connection string | `mongodb://localhost:27017` |
| `JWT_SECRET` | HS256 signing secret (set in Render) | dev default |
| `GROQ_API_KEY` | Optional LLM key | empty (deterministic mode) |
| `GROQ_MODEL` | Groq model id | `openai/gpt-oss-20b` |
| `CORS_ORIGINS` | Comma-separated allowed origins | `*` |
| `REDIS_HOST` / `REDIS_PORT` | Optional pub/sub for G1 scale-out | `localhost:6379` |

## Demo accounts (seeded idempotently on startup)

- Fan: `test@example.com` / `password123`
- Admin: `admin@krikbuzz.live` / `admin12345` (required for `/api/matches/:id/simulate`)
