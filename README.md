# QueueSmart: Queue Management System

## Problem

Banks, clinics and admission offices run on paper tokens and shouted names. Customers don't know how long they'll wait, staff can't see who is next, and urgent cases (emergencies, seniors) get lost in the crowd. QueueSmart issues digital tokens, orders them by priority and arrival time, and shows live position and wait estimates to everyone.

## Features

- Per-service token numbering (`A-1`, `A-2`, `B-1`, ...).
- Duplicate protection: one active (waiting or serving) ticket per phone per service.
- Priority queue: emergency (2), then senior/disabled (1), then normal (0). Ties go to the oldest ticket.
- `call_next` per counter. A counter that is already serving someone is blocked (HTTP 409).
- Serve, no-show and cancel actions. No-show and cancelled tickets are never called again.
- Wait time = people ahead in sorted order × the service's average time. It is recalculated on every request.
- Real-time updates over Server-Sent Events (`/api/stream`), with a 3 s polling fallback in the UI.
- Three views in one page: Customer, Admin and a full-screen Display Board.
- Swagger UI at `/api/docs`, CORS enabled, JSON errors with proper status codes.

## Tech stack

| Layer | Choice |
|---|---|
| Backend | Python, Flask |
| Database | SQLite (WAL mode) |
| API docs | flasgger (Swagger UI) |
| CORS | flask-cors |
| Frontend | Single `index.html`, Tailwind CDN, vanilla JS, `EventSource` |
| Tests | pytest |

## Run instructions

```powershell
pip install -r requirements.txt
python seed.py            # optional demo data (use --reset to start fresh)
python app.py             # http://localhost:5000
python -m pytest -q       # run tests
```

- App: <http://localhost:5000/>
- Swagger UI: <http://localhost:5000/api/docs>
- Set `DB_PATH` to use a database file other than `queue.db`.
- Import `postman_collection.json` into Postman. The `baseUrl` variable defaults to `http://localhost:5000`.

## API

| Method | Path | Description | Errors |
|---|---|---|---|
| GET | `/api/services` | List services | |
| POST | `/api/services` | Create service `{name, prefix, avg_service_time}` | 400 |
| GET | `/api/services/{id}` | Get a service | 404 |
| GET | `/api/services/{id}/waiting` | Ordered waiting list with live position and wait | 404 |
| GET | `/api/counters?service_id=` | List counters (includes `serving_label`) | |
| POST | `/api/counters` | Create counter `{service_id, name}` | 400, 404 |
| POST | `/api/counters/{id}/call_next` | Call highest-priority, oldest waiting ticket | 404 (no counter or nobody waiting), 409 (counter busy) |
| GET | `/api/tickets?service_id=&status=` | List tickets | |
| POST | `/api/tickets/join` | Join a queue `{service_id, name, phone, priority}` | 400 (invalid or duplicate), 404 |
| GET | `/api/tickets/{id}` | Get a ticket with position and estimated wait | 404 |
| POST | `/api/tickets/{id}/serve` | Mark a serving ticket as served | 400, 404 |
| POST | `/api/tickets/{id}/noshow` | Mark a waiting or serving ticket as no-show | 400, 404 |
| POST | `/api/tickets/{id}/cancel` | Cancel a waiting ticket | 400, 404 |
| GET | `/api/stream` | SSE stream; emits `update` on any change and `ping` every 20 s | |

## Architecture

```mermaid
flowchart LR
    subgraph Browser
        C[Customer tab]
        A[Admin tab]
        D[Display Board]
    end
    C & A & D -- REST/JSON --> API
    API -- "SSE: update" --> C & A & D
    subgraph Flask["Flask app (app.py)"]
        API[REST endpoints]
        BC[SSE broadcaster]
        SW[flasgger /api/docs]
        API --> BC
    end
    API --> DB[(SQLite queue.db via db.py)]
```

## ER diagram

```mermaid
erDiagram
    SERVICES ||--o{ COUNTERS : has
    SERVICES ||--o{ TICKETS : issues
    COUNTERS ||--o{ TICKETS : serves
    COUNTERS |o--o| TICKETS : current_ticket

    SERVICES {
        int id PK
        text name
        text prefix UK
        int avg_service_time
    }
    COUNTERS {
        int id PK
        int service_id FK
        text name
        int current_ticket_id FK
    }
    TICKETS {
        int id PK
        int service_id FK
        int token_number
        text token_label
        text name
        text phone
        text status "waiting|serving|served|noshow|cancelled"
        int priority "0 normal, 1 senior/disabled, 2 emergency"
        text created_at
        text called_at
        int counter_id FK
    }
```

## Notes

- The SSE broadcaster keeps client queues in process memory. Run a single server process (the built-in threaded server is fine). Multiple workers would need a shared pub/sub such as Redis.
- Tokens are not reused after a ticket is cancelled or marked no-show. A customer who cancels can rejoin and gets a new token.
