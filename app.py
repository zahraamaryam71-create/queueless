import json
import queue
import threading
import time
from datetime import datetime, timezone

from flask import Flask, Response, g, jsonify, render_template, request
from flask_cors import CORS
from flasgger import Swagger

from db import get_db, init_db

app = Flask(__name__)
CORS(app)

swagger_config = {
    "headers": [],
    "specs": [
        {
            "endpoint": "apispec",
            "route": "/api/docs/apispec.json",
            "rule_filter": lambda rule: True,
            "model_filter": lambda tag: True,
        }
    ],
    "static_url_path": "/flasgger_static",
    "swagger_ui": True,
    "specs_route": "/api/docs",
}

swagger_template = {
    "swagger": "2.0",
    "info": {
        "title": "Queue Management API",
        "description": "Hospital / Bank style queue management system",
        "version": "1.0.0",
    },
    "basePath": "/",
    "consumes": ["application/json"],
    "produces": ["application/json"],
}

swagger = Swagger(app, config=swagger_config, template=swagger_template)

# -- SSE broadcast --
_sse_clients: list[queue.Queue] = []
_sse_lock = threading.Lock()


def _broadcast(event: str = "update", data: dict | None = None):
    payload = f"event: {event}\ndata: {json.dumps(data or {})}\n\n"
    with _sse_lock:
        dead = []
        for q in _sse_clients:
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _sse_clients.remove(q)


# -- DB helpers --

def _db():
    if "db" not in g:
        g.db = get_db()
    return g.db


@app.teardown_appcontext
def _close_db(exc):
    db = g.pop("db", None)
    if db:
        db.close()


def _waiting_position(db, ticket_id: int) -> int:
    """Return 1-based position in the waiting queue for this ticket's service."""
    row = db.execute("SELECT service_id, priority, created_at FROM tickets WHERE id=?",
                     (ticket_id,)).fetchone()
    if not row:
        return 0
    ahead = db.execute(
        """SELECT COUNT(*) FROM tickets
           WHERE service_id=? AND status='waiting'
             AND (priority > ? OR (priority=? AND (created_at < ? OR (created_at=? AND id < ?))))""",
        (row["service_id"], row["priority"], row["priority"], row["created_at"], row["created_at"], ticket_id)
    ).fetchone()[0]
    return ahead + 1


def _estimated_wait(db, ticket_id: int) -> int:
    """Return estimated wait in minutes."""
    row = db.execute(
        "SELECT t.service_id, t.priority, t.created_at, s.avg_service_time "
        "FROM tickets t JOIN services s ON s.id=t.service_id WHERE t.id=?",
        (ticket_id,)
    ).fetchone()
    if not row:
        return 0
    pos = _waiting_position(db, ticket_id)
    return (pos - 1) * row["avg_service_time"]


def _ticket_dict(db, t) -> dict:
    pos = _waiting_position(db, t["id"]) if t["status"] == "waiting" else None
    wait = _estimated_wait(db, t["id"]) if t["status"] == "waiting" else None
    return {
        "id": t["id"],
        "service_id": t["service_id"],
        "token_number": t["token_number"],
        "token_label": t["token_label"],
        "name": t["name"],
        "phone": t["phone"],
        "status": t["status"],
        "priority": t["priority"],
        "created_at": t["created_at"],
        "called_at": t["called_at"],
        "counter_id": t["counter_id"],
        "position": pos,
        "estimated_wait_minutes": wait,
    }


# -- Routes --

@app.route("/")
def index():
    return render_template("index.html")


# -- Services --

@app.route("/api/services", methods=["GET"])
def get_services():
    """
    List all services.
    ---
    tags: [Services]
    responses:
      200:
        description: List of services
    """
    db = _db()
    rows = db.execute("SELECT * FROM services ORDER BY id").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/services", methods=["POST"])
def create_service():
    """
    Create a new service.
    ---
    tags: [Services]
    parameters:
      - in: body
        name: body
        required: true
        schema:
          required: [name, prefix, avg_service_time]
          properties:
            name: {type: string}
            prefix: {type: string}
            avg_service_time: {type: integer}
    responses:
      201:
        description: Created service
      400:
        description: Validation error
    """
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    prefix = (data.get("prefix") or "").strip().upper()
    ast = data.get("avg_service_time", 5)

    if not name or not prefix:
        return jsonify({"error": "name and prefix are required"}), 400
    try:
        ast = int(ast)
        if ast < 1:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "avg_service_time must be a positive integer"}), 400

    db = _db()
    try:
        cur = db.execute(
            "INSERT INTO services(name, prefix, avg_service_time) VALUES(?,?,?)",
            (name, prefix, ast)
        )
        db.commit()
        row = db.execute("SELECT * FROM services WHERE id=?", (cur.lastrowid,)).fetchone()
        _broadcast("update", {"type": "service_created"})
        return jsonify(dict(row)), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/services/<int:sid>", methods=["GET"])
def get_service(sid):
    """
    Get a service by ID.
    ---
    tags: [Services]
    parameters:
      - in: path
        name: sid
        type: integer
        required: true
    responses:
      200:
        description: Service object
      404:
        description: Not found
    """
    db = _db()
    row = db.execute("SELECT * FROM services WHERE id=?", (sid,)).fetchone()
    if not row:
        return jsonify({"error": "Service not found"}), 404
    return jsonify(dict(row))


# -- Counters --

@app.route("/api/counters", methods=["GET"])
def get_counters():
    """
    List all counters, optionally filtered by service_id.
    ---
    tags: [Counters]
    parameters:
      - in: query
        name: service_id
        type: integer
    responses:
      200:
        description: List of counters
    """
    db = _db()
    sid = request.args.get("service_id")
    if sid:
        rows = db.execute(
            "SELECT c.*, t.token_label as serving_label "
            "FROM counters c LEFT JOIN tickets t ON t.id=c.current_ticket_id "
            "WHERE c.service_id=? ORDER BY c.id", (sid,)
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT c.*, t.token_label as serving_label "
            "FROM counters c LEFT JOIN tickets t ON t.id=c.current_ticket_id "
            "ORDER BY c.id"
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/counters", methods=["POST"])
def create_counter():
    """
    Create a new counter.
    ---
    tags: [Counters]
    parameters:
      - in: body
        name: body
        required: true
        schema:
          required: [service_id, name]
          properties:
            service_id: {type: integer}
            name: {type: string}
    responses:
      201:
        description: Created counter
      400:
        description: Validation error
    """
    data = request.get_json(silent=True) or {}
    sid = data.get("service_id")
    name = (data.get("name") or "").strip()

    if not sid or not name:
        return jsonify({"error": "service_id and name are required"}), 400

    db = _db()
    svc = db.execute("SELECT id FROM services WHERE id=?", (sid,)).fetchone()
    if not svc:
        return jsonify({"error": "Service not found"}), 404

    try:
        cur = db.execute(
            "INSERT INTO counters(service_id, name) VALUES(?,?)", (sid, name)
        )
        db.commit()
        row = db.execute("SELECT * FROM counters WHERE id=?", (cur.lastrowid,)).fetchone()
        _broadcast("update", {"type": "counter_created"})
        return jsonify(dict(row)), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# -- Tickets --

@app.route("/api/tickets", methods=["GET"])
def get_tickets():
    """
    List tickets, filtered by service_id and/or status.
    ---
    tags: [Tickets]
    parameters:
      - in: query
        name: service_id
        type: integer
      - in: query
        name: status
        type: string
    responses:
      200:
        description: List of tickets
    """
    db = _db()
    sid = request.args.get("service_id")
    status = request.args.get("status")
    sql = "SELECT * FROM tickets WHERE 1=1"
    params = []
    if sid:
        sql += " AND service_id=?"
        params.append(sid)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY priority DESC, created_at ASC, id ASC"
    rows = db.execute(sql, params).fetchall()
    return jsonify([_ticket_dict(db, r) for r in rows])


@app.route("/api/tickets/join", methods=["POST"])
def join_queue():
    """
    Join a service queue.
    ---
    tags: [Tickets]
    parameters:
      - in: body
        name: body
        required: true
        schema:
          required: [service_id, name, phone]
          properties:
            service_id: {type: integer}
            name: {type: string}
            phone: {type: string}
            priority:
              type: integer
              description: "0=normal, 1=senior/disabled, 2=emergency"
    responses:
      201:
        description: Ticket created
      400:
        description: Duplicate or validation error
      404:
        description: Service not found
    """
    data = request.get_json(silent=True) or {}
    sid = data.get("service_id")
    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    priority = int(data.get("priority", 0))

    if not sid or not name or not phone:
        return jsonify({"error": "service_id, name and phone are required"}), 400
    if priority not in (0, 1, 2):
        return jsonify({"error": "priority must be 0, 1, or 2"}), 400

    db = _db()
    svc = db.execute("SELECT * FROM services WHERE id=?", (sid,)).fetchone()
    if not svc:
        return jsonify({"error": "Service not found"}), 404

    db.execute("BEGIN IMMEDIATE")  # serialize duplicate check + token generation
    # Duplicate check: same phone + same service with active ticket
    existing = db.execute(
        "SELECT id, token_label FROM tickets "
        "WHERE phone=? AND service_id=? AND status IN ('waiting','serving')",
        (phone, sid)
    ).fetchone()
    if existing:
        db.rollback()
        return jsonify({
            "error": "You already have an active ticket for this service",
            "existing_ticket": existing["token_label"]
        }), 400

    # Next token number for this service
    row = db.execute(
        "SELECT COALESCE(MAX(token_number),0)+1 as next FROM tickets WHERE service_id=?",
        (sid,)
    ).fetchone()
    token_number = row["next"]
    token_label = f"{svc['prefix']}-{token_number}"

    cur = db.execute(
        "INSERT INTO tickets(service_id, token_number, token_label, name, phone, priority) "
        "VALUES(?,?,?,?,?,?)",
        (sid, token_number, token_label, name, phone, priority)
    )
    db.commit()

    ticket = db.execute("SELECT * FROM tickets WHERE id=?", (cur.lastrowid,)).fetchone()
    result = _ticket_dict(db, ticket)
    _broadcast("update", {"type": "ticket_joined", "ticket": result})
    return jsonify(result), 201


@app.route("/api/tickets/<int:tid>", methods=["GET"])
def get_ticket(tid):
    """
    Get a single ticket by ID.
    ---
    tags: [Tickets]
    parameters:
      - in: path
        name: tid
        type: integer
        required: true
    responses:
      200:
        description: Ticket object
      404:
        description: Not found
    """
    db = _db()
    t = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    if not t:
        return jsonify({"error": "Ticket not found"}), 404
    return jsonify(_ticket_dict(db, t))


# -- Queue actions --

@app.route("/api/counters/<int:cid>/call_next", methods=["POST"])
def call_next(cid):
    """
    Call the next waiting ticket for a counter.
    ---
    tags: [Queue Actions]
    parameters:
      - in: path
        name: cid
        type: integer
        required: true
    responses:
      200:
        description: Ticket now being served
      409:
        description: Counter already serving someone
      404:
        description: Counter not found or no waiting tickets
    """
    db = _db()
    db.execute("BEGIN IMMEDIATE")
    counter = db.execute("SELECT * FROM counters WHERE id=?", (cid,)).fetchone()
    if not counter:
        db.rollback()
        return jsonify({"error": "Counter not found"}), 404

    if counter["current_ticket_id"]:
        current = db.execute(
            "SELECT token_label, status FROM tickets WHERE id=?",
            (counter["current_ticket_id"],)
        ).fetchone()
        if current and current["status"] == "serving":
            db.rollback()
            return jsonify({
                "error": "Counter is already serving",
                "current_ticket": current["token_label"]
            }), 409

    # Pick highest priority, then oldest
    next_ticket = db.execute(
        """SELECT * FROM tickets
           WHERE service_id=? AND status='waiting'
           ORDER BY priority DESC, created_at ASC, id ASC
           LIMIT 1""",
        (counter["service_id"],)
    ).fetchone()

    if not next_ticket:
        db.rollback()
        return jsonify({"error": "No waiting tickets"}), 404

    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "UPDATE tickets SET status='serving', called_at=?, counter_id=? WHERE id=?",
        (now, cid, next_ticket["id"])
    )
    db.execute(
        "UPDATE counters SET current_ticket_id=? WHERE id=?",
        (next_ticket["id"], cid)
    )
    db.commit()

    ticket = db.execute("SELECT * FROM tickets WHERE id=?", (next_ticket["id"],)).fetchone()
    result = _ticket_dict(db, ticket)
    _broadcast("update", {"type": "ticket_called", "ticket": result, "counter_id": cid})
    return jsonify(result)


@app.route("/api/tickets/<int:tid>/serve", methods=["POST"])
def serve_ticket(tid):
    """
    Mark a ticket as served (completed).
    ---
    tags: [Queue Actions]
    parameters:
      - in: path
        name: tid
        type: integer
        required: true
    responses:
      200:
        description: Ticket marked served
      400:
        description: Ticket is not currently serving
      404:
        description: Ticket not found
    """
    db = _db()
    t = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    if not t:
        return jsonify({"error": "Ticket not found"}), 404
    if t["status"] != "serving":
        return jsonify({"error": f"Ticket status is '{t['status']}', not 'serving'"}), 400

    db.execute("UPDATE tickets SET status='served' WHERE id=?", (tid,))
    if t["counter_id"]:
        db.execute(
            "UPDATE counters SET current_ticket_id=NULL WHERE id=? AND current_ticket_id=?",
            (t["counter_id"], tid)
        )
    db.commit()

    ticket = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    result = _ticket_dict(db, ticket)
    _broadcast("update", {"type": "ticket_served", "ticket": result})
    return jsonify(result)


@app.route("/api/tickets/<int:tid>/noshow", methods=["POST"])
def noshow_ticket(tid):
    """
    Mark a ticket as no-show.
    ---
    tags: [Queue Actions]
    parameters:
      - in: path
        name: tid
        type: integer
        required: true
    responses:
      200:
        description: Ticket marked no-show
      400:
        description: Invalid status transition
      404:
        description: Ticket not found
    """
    db = _db()
    t = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    if not t:
        return jsonify({"error": "Ticket not found"}), 404
    if t["status"] not in ("waiting", "serving"):
        return jsonify({"error": f"Cannot mark no-show from status '{t['status']}'"}), 400

    db.execute("UPDATE tickets SET status='noshow' WHERE id=?", (tid,))
    if t["counter_id"]:
        db.execute(
            "UPDATE counters SET current_ticket_id=NULL WHERE id=? AND current_ticket_id=?",
            (t["counter_id"], tid)
        )
    db.commit()

    ticket = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    result = _ticket_dict(db, ticket)
    _broadcast("update", {"type": "ticket_noshow", "ticket": result})
    return jsonify(result)


@app.route("/api/tickets/<int:tid>/cancel", methods=["POST"])
def cancel_ticket(tid):
    """
    Cancel a waiting ticket.
    ---
    tags: [Queue Actions]
    parameters:
      - in: path
        name: tid
        type: integer
        required: true
    responses:
      200:
        description: Ticket cancelled
      400:
        description: Only waiting tickets can be cancelled
      404:
        description: Ticket not found
    """
    db = _db()
    t = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    if not t:
        return jsonify({"error": "Ticket not found"}), 404
    if t["status"] != "waiting":
        return jsonify({"error": f"Only waiting tickets can be cancelled (current: {t['status']})"}), 400

    db.execute("UPDATE tickets SET status='cancelled' WHERE id=?", (tid,))
    db.commit()

    ticket = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    result = _ticket_dict(db, ticket)
    _broadcast("update", {"type": "ticket_cancelled", "ticket": result})
    return jsonify(result)


# -- Waiting list --

@app.route("/api/services/<int:sid>/waiting", methods=["GET"])
def waiting_list(sid):
    """
    Get ordered waiting list for a service with live estimated waits.
    ---
    tags: [Services]
    parameters:
      - in: path
        name: sid
        type: integer
        required: true
    responses:
      200:
        description: Ordered list of waiting tickets
      404:
        description: Service not found
    """
    db = _db()
    svc = db.execute("SELECT * FROM services WHERE id=?", (sid,)).fetchone()
    if not svc:
        return jsonify({"error": "Service not found"}), 404

    rows = db.execute(
        "SELECT * FROM tickets WHERE service_id=? AND status='waiting' "
        "ORDER BY priority DESC, created_at ASC, id ASC",
        (sid,)
    ).fetchall()
    return jsonify([_ticket_dict(db, r) for r in rows])


# -- SSE stream --

@app.route("/api/stream")
def sse_stream():
    """
    Server-Sent Events stream for real-time updates.
    ---
    tags: [Stream]
    produces:
      - text/event-stream
    responses:
      200:
        description: SSE stream
    """
    client_q: queue.Queue = queue.Queue(maxsize=50)
    with _sse_lock:
        _sse_clients.append(client_q)

    def generate():
        # Send a ping immediately so the client knows the connection is live
        yield "event: ping\ndata: {}\n\n"
        try:
            while True:
                try:
                    msg = client_q.get(timeout=20)
                    yield msg
                except queue.Empty:
                    yield "event: ping\ndata: {}\n\n"
        except GeneratorExit:
            pass
        finally:
            with _sse_lock:
                try:
                    _sse_clients.remove(client_q)
                except ValueError:
                    pass

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# -- Bootstrap --

init_db()

if __name__ == "__main__":
    app.run(debug=True, threaded=True, port=5000)
