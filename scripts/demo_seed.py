"""Fills an EMPTY demo database with made-up loads, drivers and trucks (nothing here is real).

    createdb freight_demo
    DATABASE_URL=postgresql://freight:freight@127.0.0.1:5433/freight_demo python -m scripts.demo_seed

It empties the tables first, so it refuses to run unless "demo" is in the database's name.
"""
import random
from datetime import datetime, time, timedelta

from app import db, money

PLACES = {"DENVER": ("CO", 39.74, -104.99), "KANSAS CITY": ("MO", 39.10, -94.58), "DALLAS": ("TX", 32.78, -96.80),
          "SALT LAKE CITY": ("UT", 40.76, -111.89), "OMAHA": ("NE", 41.26, -95.93), "PHOENIX": ("AZ", 33.45, -112.07),
          "CHICAGO": ("IL", 41.88, -87.63), "BOISE": ("ID", 43.62, -116.20), "MEMPHIS": ("TN", 35.15, -90.05)}
DRIVERS = ["Alex Sample", "Casey Example", "Jordan Demo", "Morgan Placeholder", "Riley Specimen", "Taylor Mockup"]
BROKERS = ["Example Logistics", "Sample Freight Brokers", "Placeholder Transport", "Demo Cargo Group"]


def main() -> None:
    db.init_schema()
    rnd = random.Random(7)
    today = money.today()
    ws = money.week_start(today)
    with db.conn() as c:
        name = c.execute("SELECT current_database() AS n").fetchone()["n"]
        if "demo" not in name:
            raise SystemExit(f"Refusing: '{name}' is not a demo database.")
        c.execute("TRUNCATE drivers, trucks, trailers, loads, stops, bols, brokers, settlements RESTART IDENTITY CASCADE")
        for k, v in (("board_start", "2020-01-01"), ("pay_bol_rule_from", "2020-01-01T00:00:00-06:00"),
                     ("company_name", "Example Freight LLC"),
                     ("collector_heartbeat", datetime.now(money.TZ).isoformat())):
            c.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, v))
        for b in BROKERS:
            c.execute("INSERT INTO brokers (name, name_key, mc, otr_status, otr_checked_at) VALUES (%s, broker_key(%s), %s, 'approved', now())",
                      (b, b, f"0000{len(b)}"))
        ids = []
        for i, n in enumerate(DRIVERS):
            d = c.execute("""INSERT INTO drivers (name, folder_id, phone, dispatch_pct, trailer_pct, escrow_week, short_code)
                             VALUES (%s, %s, %s, 10, 5, 100, %s) RETURNING id""",
                          (n, f"demo-{i}", f"(555) 010-00{i:02d}", "".join(w[0] for w in n.split()))).fetchone()["id"]
            t = c.execute("INSERT INTO trucks (unit_number, make, year, mpg) VALUES (%s, %s, %s, 6.8) RETURNING id",
                          (str(101 + i), rnd.choice(["Freightliner", "Volvo", "Kenworth"]), 2020 + i % 5)).fetchone()["id"]
            tl = c.execute("INSERT INTO trailers (trailer_number, kind) VALUES (%s, 'Dry van') RETURNING id", (f"T{501 + i}",)).fetchone()["id"]
            old = today - timedelta(days=90)
            c.execute("INSERT INTO truck_assignments (driver_id, truck_id, start_date) VALUES (%s, %s, %s)", (d, t, old))
            c.execute("INSERT INTO trailer_assignments (driver_id, trailer_id, start_date) VALUES (%s, %s, %s)", (d, tl, old))
            ids.append(d)
        bill = 700100
        for i, d in enumerate(ids):
            here = rnd.choice(list(PLACES))
            for day in (-14, -12, -10, -7, -5, -3, 0, 2, 4):
                there = rnd.choice([p for p in PLACES if p != here])
                pu = ws + timedelta(days=day + i % 2)   # half of them a day later
                dr = pu + timedelta(days=1)
                miles = rnd.randint(480, 1150)
                bill += rnd.randint(3, 19)
                done, loaded = dr < today, pu <= today
                lid = c.execute("""INSERT INTO loads (driver_id, bill_number, pickup_date, drop_date, rate_usd, broker_name, weight_lbs,
                                       route_miles, route_status, loaded_at, delivered_at, factored_at)
                                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'ok', %s, %s, %s) RETURNING id""",
                                (d, str(bill), pu, dr, round(miles * rnd.uniform(2.1, 2.9) / 25) * 25, rnd.choice(BROKERS),
                                 rnd.randint(18000, 43000), miles,
                                 datetime.combine(pu, time(10), money.TZ) if loaded else None,
                                 datetime.combine(dr, time(14), money.TZ) if done else None,
                                 datetime.combine(dr, time(18), money.TZ) if dr < ws - timedelta(days=2) else None)).fetchone()["id"]
                for seq, (kind, city, on, hh) in enumerate((("pickup", here, pu, rnd.randint(7, 11)), ("drop", there, dr, rnd.randint(8, 15))), 1):
                    st, lat, lng = PLACES[city]
                    sid = c.execute("""INSERT INTO stops (load_id, seq, kind, location_name, address, city, state, stop_date, appt_time, lat, lng, tz)
                                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'America/Denver') RETURNING id""",
                                    (lid, seq, kind, f"Example Warehouse {city.title()}", f"100 Sample St, {city.title()}, {st}",
                                     city, st, on, time(hh), lat, lng)).fetchone()["id"]
                c.execute("""UPDATE loads SET pickup_location = %s, drop_location = %s WHERE id = %s""",
                          (f"{here}, {PLACES[here][0]}", f"{there}, {PLACES[there][0]}", lid))
                if done:
                    c.execute("""INSERT INTO bols (load_id, stop_id, driver_id, source, status, pages, received_at, decided_at)
                                 VALUES (%s, %s, %s, 'manual', 'accepted', 1, %s, %s)""",
                              (lid, sid, d, datetime.combine(dr, time(15), money.TZ), datetime.combine(dr, time(16), money.TZ)))
                c.execute("INSERT INTO driver_messages (load_id, driver_id, channel, kind, ok) VALUES (%s, %s, 'telegram', 'load', TRUE)", (lid, d))
                here = there
    print("Demo data is in.")


if __name__ == "__main__":
    main()
