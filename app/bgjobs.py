"""v5.4.2 (owner, 11/28): work that runs in the background - sending settlements (one check or the ticked ones).
The page doesn't wait: start() writes a bg_jobs row and runs the work in a thread; each driver's result goes into the row
as it finishes; the person who started it sees a bar on every page while it runs and a notice when it's done
(/jobs/mine, app.js). A restart of the web app stops a running job: on start it's marked "stopped" with what got done."""
import contextvars
import json
import logging
import threading
import uuid

from . import db

log = logging.getLogger("bgjobs")


def busy_drivers(week) -> set:
    """Drivers whose check of this week is being sent right now."""
    with db.conn() as c:
        rows = c.execute("""SELECT ids, results FROM bg_jobs WHERE state = 'running' AND kind = 'settlements' AND week = %s""",
                         (week,)).fetchall()
    out = set()
    for r in rows:
        done = {x.get("id") for x in (r["results"] or [])}
        out |= {i for i in r["ids"] if i not in done}
    return out


def start(kind: str, user_id: int | None, title: str, week, items: list[tuple[int, str]], work) -> str:
    """items = [(driver id, name)]; work(id) -> (ok, text). -> job id. Runs in a thread (the request returns at once)."""
    jid = uuid.uuid4().hex[:12]
    with db.conn() as c:
        c.execute("""INSERT INTO bg_jobs (id, kind, user_id, title, week, ids, total) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                  (jid, kind, user_id, title, week, [i for i, _ in items], len(items)))

    def run():
        try:
            for did, name in items:
                try:
                    ok, text = work(did)
                except Exception as e:  # noqa: BLE001 - one driver failing doesn't stop the others
                    log.exception("background %s %s", kind, did)
                    ok, text = False, f"Not sent - something went wrong ({e.__class__.__name__}). Try again."
                with db.conn() as c:
                    c.execute("""UPDATE bg_jobs SET results = results || %s::jsonb, n_done = n_done + 1 WHERE id = %s""",
                              (json.dumps([{"id": did, "name": name, "ok": bool(ok), "text": text}]), jid))
            state = "done"
        except Exception:  # noqa: BLE001
            log.exception("background job %s", jid)
            state = "stopped"
        with db.conn() as c:
            c.execute("UPDATE bg_jobs SET state = %s, finished_at = now() WHERE id = %s AND state = 'running'", (state, jid))

    threading.Thread(target=contextvars.copy_context().run, args=(run,), name=f"job-{jid}", daemon=True).start()
    return jid


def stop_leftovers() -> int:
    """Web app start: a job still 'running' was cut off by a restart."""
    with db.conn() as c:
        return c.execute("""UPDATE bg_jobs SET state = 'stopped', finished_at = now() WHERE state = 'running'""").rowcount


def view(j: dict) -> dict:
    res = j["results"] or []
    done_ids = {x.get("id") for x in res}
    return {"id": j["id"], "title": j["title"], "state": j["state"], "total": j["total"], "done": j["n_done"],
            "ok": sum(1 for x in res if x.get("ok")), "bad": [x for x in res if not x.get("ok")],
            "good": [x for x in res if x.get("ok")], "week": j["week"].isoformat() if j["week"] else None,
            "left": [i for i in j["ids"] if i not in done_ids], "kind": j["kind"]}


def mine(user_id: int | None) -> dict:
    """Running jobs of this person + finished ones not looked at yet (last 3 days)."""
    with db.conn() as c:
        rows = c.execute("""SELECT * FROM bg_jobs WHERE user_id IS NOT DISTINCT FROM %s
                              AND (state = 'running' OR (seen_at IS NULL AND started_at > now() - interval '3 days'))
                            ORDER BY started_at""", (user_id,)).fetchall()
    return {"running": [view(r) for r in rows if r["state"] == "running"],
            "finished": [view(r) for r in rows if r["state"] != "running"]}


def seen(job_id: str, user_id: int | None) -> None:
    with db.conn() as c:
        c.execute("UPDATE bg_jobs SET seen_at = now() WHERE id = %s AND user_id IS NOT DISTINCT FROM %s AND state <> 'running'",
                  (job_id, user_id))


def last(kind: str, week) -> dict | None:
    with db.conn() as c:
        r = c.execute("""SELECT j.*, u.full_name AS who FROM bg_jobs j LEFT JOIN users u ON u.id = j.user_id
                          WHERE j.kind = %s AND j.week = %s ORDER BY j.started_at DESC LIMIT 1""", (kind, week)).fetchone()
    return {**view(r), "who": r["who"], "started_at": r["started_at"], "finished_at": r["finished_at"]} if r else None
