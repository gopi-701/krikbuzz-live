# Krikbuzz Live

Real-time cricket match centre: live scoreboard, ball-by-ball WebSocket feed with reconnect replay, predictions & leaderboard, moderated fan chat, and grounded AI Q&A/commentary.

## Stack

- **Frontend:** static mobile-first HTML/CSS/JS (`frontend/index.html`, `frontend/config.js`) — hosted on Vercel
- **Backend:** Python FastAPI + Uvicorn + native WebSockets (`server.py`) — hosted on Render Free
- **Database:** MongoDB Atlas M0 (free) — collections `users`, `matches`, `balls`, `predictions`, `chat`
- **AI:** Groq (optional free key) with deterministic grounded fallbacks
- **Uptime:** cron-job.org pings `/api/health` every 5 minutes to keep Render's free instance awake

## Local development

```bash
pip install -r requirements.txt
# Start MongoDB locally, or set MONGO_URI to an Atlas cluster
export MONGO_URI="mongodb://localhost:27017"
export JWT_SECRET="local-dev-secret-at-least-32-chars"
python3 server.py                 # listens on http://localhost:8080
```

Open `frontend/index.html` in a browser (or serve the `frontend/` folder). `frontend/config.js` points to `http://localhost:8080` locally.

**Demo accounts (seeded on startup):**
- Fan: `test@example.com` / `password123`
- Admin: `admin@krikbuzz.live` / `admin12345`

## Deploy (100% free services)

1. Push this repo to GitHub (public).
2. **MongoDB Atlas M0**: create a free cluster, DB user, allow `0.0.0.0/0`, copy the `mongodb+srv://` URI.
3. **Render**: *New Web Service* → connect the repo (`render.yaml` is auto-detected) → set `MONGO_URI` and optionally `GROQ_API_KEY` in Environment. `JWT_SECRET` is auto-generated. Build: `pip install -r requirements.txt`; Start: `uvicorn server:app --host 0.0.0.0 --port $PORT`.
4. **Vercel**: import the repo → set `frontend/config.js` `backendUrl` to the Render URL → deploy static `frontend/`.
5. **cron-job.org**: create a free job calling `https://<render-service>.onrender.com/api/health` every 5 minutes (60s timeout).

## API contract

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/api/health` | public | `{"status":"ok"}` |
| POST | `/api/auth/signup` | public | `{email,password,name}` → `{token,user}` |
| POST | `/api/auth/login` | public | `{email,password}` → `{token,user}` |
| GET | `/api/matches` | public | Match list including `demo` |
| GET | `/api/matches/:id/balls?since=<seq>` | public | All balls after `seq` |
| WS | `/ws?matchId=<id>&since=<seq>` | optional token | Ball + chat fan-out, ordered replay |
| POST | `/api/matches/:id/predictions` | Bearer (fan) | `{innings,over,bucket}` (`0-5`,`6-10`,`11+`) |
| GET | `/api/matches/:id/leaderboard` | public | Prediction count and point scores |
| POST | `/api/matches/:id/chat` | Bearer | `{text}` — 5/10s rate limit, 422 on abuse |
| GET | `/api/matches/:id/chat` | public | Recent messages |
| POST | `/api/matches/:id/ask` | Bearer | `{question}` → grounded `{answer}` or refusal |
| GET | `/api/matches/:id/innings-highlights` | public | 3 innings highlights |
| POST | `/api/matches/:id/simulate` | Bearer (admin) | Admin-only simulator status |

## Tests

```bash
pip install pytest httpx websockets
pytest -q tests/
# Against a deployed backend:
KRIKBUZZ_BASE_URL=https://<render-service>.onrender.com pytest -q tests/test_contract.py
```

Contract suite covers all 11 endpoints, JWT roles, strictly increasing ball seq, 50 concurrent WebSocket clients receiving a ball within 1 second, ordered reconnect replay, prediction locking/double-prediction prevention, chat moderation & rate limit, grounded answers & refusal, and admin-only simulate.

See [ARCHITECTURE.md](ARCHITECTURE.md) for reconnect replay, anti-hallucination guardrails, and the 100k-fan scaling path.
