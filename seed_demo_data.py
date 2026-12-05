"""Adds SIMULATED history for 50 patients to the profile database (view only).
Usage: python seed_demo_data.py [--reset]"""
import random, sqlite3, sys, time, uuid
from pathlib import Path

DB = Path(__file__).resolve().parent / "logs" / "aegis.db"
DB.parent.mkdir(exist_ok=True)
rng = random.Random(7)

c = sqlite3.connect(DB)
c.execute("""CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY, patient_id TEXT, ts REAL, severity TEXT,
    clip TEXT, kind TEXT, outcome TEXT, source TEXT)""")
if "--reset" in sys.argv:
    c.execute("DELETE FROM events")
else:
    c.execute("DELETE FROM events WHERE source='seed'")

now, n = time.time(), 0
for i in range(1, 51):
    for _ in range(rng.choice([0, 0, 1, 1, 1, 2])):
        kind = rng.choices(["false alarm", "normal fall", "serious fall"], [10, 60, 30])[0]
        if kind == "serious fall":
            sev, clip = "high", rng.choice(["F01", "F02", "F03", "F04"])
            outcome = rng.choice(["escalation approved"] * 4 + ["nurse alerted"])
        elif kind == "normal fall":
            sev, clip, outcome = "medium", rng.choice(["F05", "F06", "F07", "F08"]), "nurse alerted"
        else:
            sev, clip = "medium", rng.choice(["D03", "D04", "D07", "D08", "D09", "D10", "D11"])
            outcome = rng.choice(["patient OK"] * 3 + ["nurse alerted"])
        c.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                  (uuid.uuid4().hex[:8], f"{i:03d}", now - rng.uniform(0.2, 29.5) * 86400,
                   sev, clip, kind, outcome, "seed"))
        n += 1
c.commit()
print("seeded", n, "demo events across 50 patients")
