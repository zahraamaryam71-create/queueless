"""Seed the database with demo data. Usage: python seed.py [--reset]"""
import os
import sys
from datetime import datetime, timedelta, timezone

from db import get_db, init_db, _path

SERVICES = [
    ("Bank Counter", "A", 5),
    ("Doctor", "B", 10),
    ("University Admission", "C", 7),
]

# (service prefix, name, phone, priority)
TICKETS = [
    ("A", "Alice Johnson", "555-0101", 0),
    ("A", "Bob Smith", "555-0102", 1),
    ("A", "Carol White", "555-0103", 0),
    ("B", "David Brown", "555-0104", 0),
    ("B", "Eve Davis", "555-0105", 2),  # emergency
    ("B", "Frank Miller", "555-0106", 1),
    ("C", "Grace Lee", "555-0107", 0),
    ("C", "Henry Wilson", "555-0108", 0),
]


def seed():
    if "--reset" in sys.argv:
        path = _path()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)
    init_db()
    db = get_db()

    if db.execute("SELECT COUNT(*) FROM services").fetchone()[0]:
        print("Database already has data. Run `python seed.py --reset` to start fresh.")
        db.close()
        return

    ids = {}
    for name, prefix, avg in SERVICES:
        cur = db.execute(
            "INSERT INTO services(name, prefix, avg_service_time) VALUES(?,?,?)",
            (name, prefix, avg),
        )
        ids[prefix] = cur.lastrowid
        for n in (1, 2):
            db.execute(
                "INSERT INTO counters(service_id, name) VALUES(?,?)",
                (cur.lastrowid, f"Counter {n}"),
            )

    counts = {p: 0 for p in ids}
    base = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=len(TICKETS))
    for i, (prefix, name, phone, prio) in enumerate(TICKETS):
        counts[prefix] += 1
        num = counts[prefix]
        created = (base + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        db.execute(
            "INSERT INTO tickets(service_id, token_number, token_label, name, phone,"
            " priority, created_at) VALUES(?,?,?,?,?,?,?)",
            (ids[prefix], num, f"{prefix}-{num}", name, phone, prio, created),
        )

    db.commit()
    db.close()
    print(f"Seeded {len(SERVICES)} services, {len(SERVICES) * 2} counters, {len(TICKETS)} tickets.")


if __name__ == "__main__":
    seed()
