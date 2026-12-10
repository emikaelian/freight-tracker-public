"""v5.4.2: settlements are sent in the background - tests wait for the job, then read what it says (the notice's data)."""
import time

from app import db


def wait(timeout: float = 60.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        with db.conn() as c:
            if not c.execute("SELECT 1 FROM bg_jobs WHERE state = 'running' LIMIT 1").fetchone():
                return
        time.sleep(0.05)
    raise AssertionError("a background job didn't finish")


def last(cl) -> dict:
    """The newest finished job of the signed-in person (/jobs/mine) + all its lines as one text."""
    wait()
    fin = cl.get("/jobs/mine").json()["finished"]
    j = fin[-1] if fin else {}
    j["text"] = " ".join(f"{x['name']}: {x['text']}" for x in (j.get("good", []) + j.get("bad", [])))
    return j
