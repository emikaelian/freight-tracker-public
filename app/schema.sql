-- Freight Tracker schema. Safe to run repeatedly (everything is IF NOT EXISTS / idempotent).
-- Both containers run this at startup; db.init_schema() serialises them with an advisory lock.

-- The view is rebuilt at the end of this file so it always matches the current columns.
DROP VIEW IF EXISTS loads_ext;

CREATE TABLE IF NOT EXISTS drivers (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    folder_id   TEXT NOT NULL UNIQUE,          -- Google Drive folder ID
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    last_sync   TIMESTAMPTZ,
    last_error  TEXT,                          -- e.g. "folder not shared with service account"
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per load. Two PDFs of the same load point to the same row (see files.load_id).
CREATE TABLE IF NOT EXISTS loads (
    id               SERIAL PRIMARY KEY,
    driver_id        INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    bill_number      TEXT,
    pickup_location  TEXT,
    pickup_address   TEXT,
    pickup_date      DATE,
    drop_location    TEXT,
    drop_address     TEXT,
    drop_date        DATE,
    weight_lbs       NUMERIC(12,2),
    rate_usd         NUMERIC(12,2),
    review_reasons   TEXT[] NOT NULL DEFAULT '{}',   -- non-empty = shows up in Needs Review
    edited           BOOLEAN NOT NULL DEFAULT FALSE, -- true once you fix it by hand; collector won't overwrite
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The same load = same driver + bill # + pickup date + drop date.
-- NULLs are never equal in a unique index, so loads with a missing bill # or date are never merged.
CREATE UNIQUE INDEX IF NOT EXISTS loads_identity
    ON loads (driver_id, bill_number, pickup_date, drop_date);
CREATE INDEX IF NOT EXISTS loads_pickup ON loads (pickup_date);

-- One row per PDF in Drive. The Drive file ID is the primary key, so a PDF can never be counted twice.
CREATE TABLE IF NOT EXISTS files (
    drive_file_id    TEXT PRIMARY KEY,
    driver_id        INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    name             TEXT NOT NULL,
    web_link         TEXT,
    uploaded_at      TIMESTAMPTZ,
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'processing', 'done', 'failed', 'ignored')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    load_id          INTEGER REFERENCES loads(id) ON DELETE SET NULL,
    pickup_date_text TEXT,                       -- dates exactly as printed on the PDF
    drop_date_text   TEXT,
    raw_result       JSONB,                      -- full Gemini answer, for debugging
    processed_at     TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS files_status ON files (status);
CREATE INDEX IF NOT EXISTS files_load ON files (load_id);

-- Small key/value table: lets the web app ask the collector to sync right now.
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);


-- =====================================================================  v2: drivers, equipment, stops, routes

ALTER TABLE drivers ADD COLUMN IF NOT EXISTS phone     TEXT;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS email     TEXT;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS notes     TEXT;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS motive_id TEXT;   -- for a future Motive integration

CREATE TABLE IF NOT EXISTS trucks (
    id          SERIAL PRIMARY KEY,
    unit_number TEXT NOT NULL UNIQUE,
    vin         TEXT,
    plate       TEXT,
    make        TEXT,
    model       TEXT,
    year        INTEGER,
    mpg         NUMERIC(5,2),                 -- NULL = use the default MPG setting
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    notes       TEXT,
    motive_id   TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS trailers (
    id             SERIAL PRIMARY KEY,
    trailer_number TEXT NOT NULL UNIQUE,
    vin            TEXT,
    plate          TEXT,
    kind           TEXT,                      -- e.g. 53' dry van, reefer
    active         BOOLEAN NOT NULL DEFAULT TRUE,
    notes          TEXT,
    motive_id      TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Who had which truck / trailer, and when. end_date NULL = still assigned.
CREATE TABLE IF NOT EXISTS truck_assignments (
    id         SERIAL PRIMARY KEY,
    driver_id  INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    truck_id   INTEGER NOT NULL REFERENCES trucks(id) ON DELETE CASCADE,
    start_date DATE NOT NULL,
    end_date   DATE,
    CHECK (end_date IS NULL OR end_date >= start_date)
);
CREATE INDEX IF NOT EXISTS truck_assign_driver ON truck_assignments (driver_id, start_date);

CREATE TABLE IF NOT EXISTS trailer_assignments (
    id         SERIAL PRIMARY KEY,
    driver_id  INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    trailer_id INTEGER NOT NULL REFERENCES trailers(id) ON DELETE CASCADE,
    start_date DATE NOT NULL,
    end_date   DATE,
    CHECK (end_date IS NULL OR end_date >= start_date)
);
CREATE INDEX IF NOT EXISTS trailer_assign_driver ON trailer_assignments (driver_id, start_date);

-- Per-load additions
ALTER TABLE loads ADD COLUMN IF NOT EXISTS broker_name     TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS truck_id        INTEGER REFERENCES trucks(id) ON DELETE SET NULL;   -- manual override
ALTER TABLE loads ADD COLUMN IF NOT EXISTS trailer_id      INTEGER REFERENCES trailers(id) ON DELETE SET NULL; -- manual override
ALTER TABLE loads ADD COLUMN IF NOT EXISTS ratecon_truck   TEXT;   -- truck # printed on the rate con / in the file name
ALTER TABLE loads ADD COLUMN IF NOT EXISTS ratecon_trailer TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS route_miles     NUMERIC(9,1);
ALTER TABLE loads ADD COLUMN IF NOT EXISTS route_geometry  JSONB;  -- [[lat, lng], ...] for the map
ALTER TABLE loads ADD COLUMN IF NOT EXISTS route_status    TEXT;   -- NULL = not tried, 'ok', 'error'
ALTER TABLE loads ADD COLUMN IF NOT EXISTS route_error     TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS route_provider  TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS route_at        TIMESTAMPTZ;

-- Every pickup and drop of a load, in order. loads.pickup_* / drop_* keep the FIRST pickup and LAST drop.
CREATE TABLE IF NOT EXISTS stops (
    id            SERIAL PRIMARY KEY,
    load_id       INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('pickup', 'drop')),
    location_name TEXT,
    address       TEXT,
    stop_date     DATE,
    date_text     TEXT,           -- date/time exactly as printed
    lat           DOUBLE PRECISION,
    lng           DOUBLE PRECISION,
    leg_miles     NUMERIC(9,1),   -- miles from the previous stop
    UNIQUE (load_id, seq)
);
CREATE INDEX IF NOT EXISTS stops_load ON stops (load_id);

-- Defaults for settings edited on the Equipment page
INSERT INTO settings (key, value) VALUES ('default_mpg', '6.5') ON CONFLICT (key) DO NOTHING;
INSERT INTO settings (key, value) VALUES ('diesel_price', '3.75') ON CONFLICT (key) DO NOTHING;

-- Backfill: loads created before multi-stop support get one pickup + one drop stop
INSERT INTO stops (load_id, seq, kind, location_name, address, stop_date)
SELECT l.id, 1, 'pickup', l.pickup_location, l.pickup_address, l.pickup_date
  FROM loads l
 WHERE NOT EXISTS (SELECT 1 FROM stops s WHERE s.load_id = l.id)
   AND (l.pickup_location IS NOT NULL OR l.pickup_address IS NOT NULL OR l.pickup_date IS NOT NULL);
INSERT INTO stops (load_id, seq, kind, location_name, address, stop_date)
SELECT l.id, 2, 'drop', l.drop_location, l.drop_address, l.drop_date
  FROM loads l
 WHERE NOT EXISTS (SELECT 1 FROM stops s WHERE s.load_id = l.id AND s.kind = 'drop')
   AND (l.drop_location IS NOT NULL OR l.drop_address IS NOT NULL OR l.drop_date IS NOT NULL);

-- =====================================================================  v3: Unassigned folder, moves, renames
ALTER TABLE loads ALTER COLUMN driver_id DROP NOT NULL;   -- NULL = unassigned
ALTER TABLE files ALTER COLUMN driver_id DROP NOT NULL;
ALTER TABLE files ADD COLUMN IF NOT EXISTS folder_id        TEXT;     -- Drive folder the PDF is in now
ALTER TABLE files ADD COLUMN IF NOT EXISTS target_folder_id TEXT;     -- where the app wants it (a move is pending if different)
ALTER TABLE files ADD COLUMN IF NOT EXISTS via_unassigned   BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE files ADD COLUMN IF NOT EXISTS rename_wanted    BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE files ADD COLUMN IF NOT EXISTS original_name    TEXT;
ALTER TABLE files ADD COLUMN IF NOT EXISTS rename_note      TEXT;     -- e.g. "waiting for: truck"
ALTER TABLE files ADD COLUMN IF NOT EXISTS drive_error      TEXT;
ALTER TABLE stops ADD COLUMN IF NOT EXISTS city  TEXT;
ALTER TABLE stops ADD COLUMN IF NOT EXISTS state TEXT;

UPDATE files f SET folder_id = d.folder_id
  FROM drivers d WHERE f.driver_id = d.id AND f.folder_id IS NULL;
UPDATE files SET original_name = name WHERE original_name IS NULL;

-- =====================================================================  v3.2: preloaded trailers
-- A load waiting without a driver can sit on a preloaded trailer. When a driver gets the load,
-- that trailer becomes the driver's from the drop date of their previous load ("hook date").
-- trailer_swap remembers exactly which trailer periods were changed, so a reassignment can undo it:
--   {"driver_id": 3, "trailer_id": 7, "start": "2026-10-05", "created": 41,
--    "ended": [{"id": 12, "old_end": null}, ...]}
ALTER TABLE loads ADD COLUMN IF NOT EXISTS preloaded_trailer_id INTEGER REFERENCES trailers(id) ON DELETE SET NULL;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS trailer_swap JSONB;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS trailer_note TEXT;   -- e.g. "Alfred's trailers were changed by hand - not undone"

-- =====================================================================  v3.3: charges & revised rate cons
-- Money lines of a load. source 'pdf' = read from the newest rate con (replaced when a revised one
-- arrives); 'manual' = added on the load page. counts = FALSE for notes like "lumper paid by broker".
CREATE TABLE IF NOT EXISTS load_charges (
    id          SERIAL PRIMARY KEY,
    load_id     INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,          -- linehaul fuel stop_off lumper detention layover tonu other
    description TEXT,
    amount      NUMERIC(12,2) NOT NULL,
    source      TEXT NOT NULL DEFAULT 'pdf' CHECK (source IN ('pdf', 'manual')),
    counts      BOOLEAN NOT NULL DEFAULT TRUE,
    file_id     TEXT,                   -- the PDF it was read from
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS load_charges_load ON load_charges (load_id);
ALTER TABLE loads ADD COLUMN IF NOT EXISTS maybe_same_as INTEGER REFERENCES loads(id) ON DELETE SET NULL;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS ack_file TEXT;   -- newest PDF you already reviewed (hand-edited loads)

-- =====================================================================  v4.0: load status, appointment times
ALTER TABLE loads ADD COLUMN IF NOT EXISTS loaded_at    TIMESTAMPTZ;   -- marked Loaded (NULL = booked)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS delivered_at TIMESTAMPTZ;   -- marked Delivered
ALTER TABLE stops ADD COLUMN IF NOT EXISTS appt_time TIME;   -- local appointment time at the stop
ALTER TABLE stops ADD COLUMN IF NOT EXISTS tz        TEXT;   -- IANA zone of the stop, e.g. America/Chicago

-- Live updates: tell the web app something changed (it refreshes open pages).
CREATE OR REPLACE FUNCTION freight_notify() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('freight_changes', TG_TABLE_NAME);
    RETURN NULL;
END $$ LANGUAGE plpgsql;
-- v5.3.20: per row, and only when the row really changed (the trigger's arguments = bookkeeping columns that don't
-- count, e.g. "last checked at"). A statement trigger fired for every UPDATE, even one that changed nothing - the Drive
-- sync rewrote every PDF name and every driver's last_sync, so open pages reloaded about once a second during a sync.
CREATE OR REPLACE FUNCTION freight_notify_row() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND (to_jsonb(OLD) - COALESCE(TG_ARGV, '{}'::text[])) = (to_jsonb(NEW) - COALESCE(TG_ARGV, '{}'::text[])) THEN
        RETURN NULL;
    END IF;
    PERFORM pg_notify('freight_changes', TG_TABLE_NAME);   -- the same message twice in one transaction is sent once
    RETURN NULL;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS loads_notify ON loads;
CREATE TRIGGER loads_notify AFTER INSERT OR UPDATE OR DELETE ON loads
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row('updated_at');
DROP TRIGGER IF EXISTS files_notify ON files;
CREATE TRIGGER files_notify AFTER INSERT OR UPDATE OR DELETE ON files
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row('processed_at');
DROP TRIGGER IF EXISTS charges_notify ON load_charges;
CREATE TRIGGER charges_notify AFTER INSERT OR UPDATE OR DELETE ON load_charges
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
DROP TRIGGER IF EXISTS drivers_notify ON drivers;
CREATE TRIGGER drivers_notify AFTER INSERT OR UPDATE OR DELETE ON drivers
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row('last_sync', 'tg_last_at');

-- v4.1.9: where a trailer was left when its driver swapped to a preloaded trailer
ALTER TABLE trailers ADD COLUMN IF NOT EXISTS parked_at    TEXT;   -- "Nampa, ID" (NULL = with a driver / unknown)
ALTER TABLE trailers ADD COLUMN IF NOT EXISTS parked_since DATE;
ALTER TABLE trailer_assignments ADD COLUMN IF NOT EXISTS left_at TEXT;   -- where the driver left it at the end
-- a trailer that gets a driver is no longer parked anywhere
CREATE OR REPLACE FUNCTION trailer_unpark() RETURNS trigger AS $$
BEGIN
    UPDATE trailers SET parked_at = NULL, parked_since = NULL WHERE id = NEW.trailer_id AND parked_at IS NOT NULL;
    RETURN NEW;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trailer_assignments_unpark ON trailer_assignments;
CREATE TRIGGER trailer_assignments_unpark AFTER INSERT ON trailer_assignments
    FOR EACH ROW EXECUTE FUNCTION trailer_unpark();

-- =====================================================================  v4.2: split loads (relay)
-- A load can be split into 2 legs: leg 1 (the load's driver) drops the loaded trailer at a handoff place
-- ("YARD" or a city) and leg 2 (another driver, or nobody yet) hooks it there and delivers it.
-- The load itself (rate con, stops, money) is not changed; the legs are worked out from this row.
-- Status: leg 1 Loaded = loads.loaded_at, leg 1 Delivered = leg1_done_at (dropped at the handoff);
--         leg 2 Loaded = leg2_loaded_at, leg 2 Delivered = loads.delivered_at (the load is delivered).
-- leg1_swap / leg2_swap remember the trailer changes made at the handoff, so they can be undone.
CREATE TABLE IF NOT EXISTS load_splits (
    load_id           INTEGER PRIMARY KEY REFERENCES loads(id) ON DELETE CASCADE,
    handoff           TEXT NOT NULL,
    handoff_date      DATE NOT NULL,
    empty_trailer_id  INTEGER REFERENCES trailers(id) ON DELETE SET NULL,   -- leg 1 driver takes it there (NULL = no swap)
    loaded_trailer_id INTEGER REFERENCES trailers(id) ON DELETE SET NULL,   -- set when leg 1 drops it
    leg1_done_at      TIMESTAMPTZ,
    leg1_swap         JSONB,
    leg2_driver_id    INTEGER REFERENCES drivers(id) ON DELETE SET NULL,
    leg2_loaded_at    TIMESTAMPTZ,
    leg2_swap         JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS load_splits_leg2 ON load_splits (leg2_driver_id);
ALTER TABLE load_splits ADD COLUMN IF NOT EXISTS empty_later BOOLEAN NOT NULL DEFAULT FALSE;  -- v4.2.1: empty trailer not decided yet
ALTER TABLE trailers ADD COLUMN IF NOT EXISTS parked_load_id INTEGER REFERENCES loads(id) ON DELETE SET NULL;  -- left loaded for leg 2
DROP TRIGGER IF EXISTS splits_notify ON load_splits;
CREATE TRIGGER splits_notify AFTER INSERT OR UPDATE OR DELETE ON load_splits
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
CREATE OR REPLACE FUNCTION trailer_unpark() RETURNS trigger AS $$
BEGIN
    UPDATE trailers SET parked_at = NULL, parked_since = NULL, parked_load_id = NULL
     WHERE id = NEW.trailer_id AND (parked_at IS NOT NULL OR parked_load_id IS NOT NULL);
    RETURN NEW;
END $$ LANGUAGE plpgsql;

-- =====================================================================  v4.2.5: drivers away (vacation, home time)
-- Away from start_date; back_on = first day back (NULL = not sure yet). Hidden from the board and from
-- "Who needs a load" while away; the Drive folder keeps syncing.
CREATE TABLE IF NOT EXISTS driver_away (
    id          SERIAL PRIMARY KEY,
    driver_id   INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    start_date  DATE NOT NULL,
    back_on     DATE,
    reason      TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (back_on IS NULL OR back_on > start_date)
);
CREATE INDEX IF NOT EXISTS driver_away_driver ON driver_away (driver_id, start_date);
DROP TRIGGER IF EXISTS away_notify ON driver_away;
CREATE TRIGGER away_notify AFTER INSERT OR UPDATE OR DELETE ON driver_away
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();

-- =====================================================================  v4.3: preloads page, yards, where each trailer is
-- Yards: "home" = our own yard (one), "shipper" = a shipper's lot where preloads wait (e.g. North Platte, NE).
-- A trailer left at a place whose city/state matches a yard (or "YARD" for our yard) is shown in that yard.
CREATE TABLE IF NOT EXISTS yards (
    id     SERIAL PRIMARY KEY,
    name   TEXT NOT NULL,
    city   TEXT,
    state  TEXT,
    kind   TEXT NOT NULL DEFAULT 'shipper' CHECK (kind IN ('home', 'shipper')),
    sort   INTEGER NOT NULL DEFAULT 0
);
INSERT INTO yards (name, kind, sort)
     SELECT 'Our yard', 'home', 0 WHERE NOT EXISTS (SELECT 1 FROM yards WHERE kind = 'home');
INSERT INTO yards (name, city, state, kind, sort)
     SELECT 'North Platte', 'North Platte', 'NE', 'shipper', 1 WHERE NOT EXISTS (SELECT 1 FROM yards WHERE kind = 'shipper');
-- A trailer's place set by hand ("Set location"). Cleared when a driver gets the trailer.
ALTER TABLE trailers ADD COLUMN IF NOT EXISTS loc_place  TEXT;          -- "YARD", "North Platte, NE", any text
ALTER TABLE trailers ADD COLUMN IF NOT EXISTS loc_state  TEXT;          -- Empty / Loaded / In shop / Out of service
ALTER TABLE trailers ADD COLUMN IF NOT EXISTS loc_note   TEXT;
ALTER TABLE trailers ADD COLUMN IF NOT EXISTS loc_set_at TIMESTAMPTZ;
-- A load on the Preloads page: marked as a preload, or it has a preloaded trailer.
ALTER TABLE loads ADD COLUMN IF NOT EXISTS preload BOOLEAN NOT NULL DEFAULT FALSE;
-- Preload status before a driver hooks it: NULL = by date (loading day passed -> loaded in the yard),
-- 'scheduled' / 'yard' = set by hand. Hooked = the load is Loaded.
ALTER TABLE loads ADD COLUMN IF NOT EXISTS yard_state TEXT;
CREATE OR REPLACE FUNCTION trailer_unpark() RETURNS trigger AS $$
BEGIN
    UPDATE trailers SET parked_at = NULL, parked_since = NULL, parked_load_id = NULL,
                        loc_place = NULL, loc_state = NULL, loc_note = NULL, loc_set_at = NULL
     WHERE id = NEW.trailer_id
       AND (parked_at IS NOT NULL OR parked_load_id IS NOT NULL OR loc_place IS NOT NULL OR loc_state IS NOT NULL);
    RETURN NEW;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trailers_notify ON trailers;
CREATE TRIGGER trailers_notify AFTER INSERT OR UPDATE OR DELETE ON trailers
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
DROP TRIGGER IF EXISTS trailer_assignments_notify ON trailer_assignments;
CREATE TRIGGER trailer_assignments_notify AFTER INSERT OR UPDATE OR DELETE ON trailer_assignments
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
DROP TRIGGER IF EXISTS yards_notify ON yards;
CREATE TRIGGER yards_notify AFTER INSERT OR UPDATE OR DELETE ON yards
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();

-- =====================================================================  v4.4: ELDs (GTG via Logitex, Sharp), live map, IFTA
-- One row per ELD account. The token is stored encrypted (APP_ENCRYPTION_KEY in .env); a token in .env
-- (LOGITEX_TOKEN / SHARP_TOKEN) wins over the stored one. Only the last 4 characters are ever shown.
CREATE TABLE IF NOT EXISTS eld_connections (
    id            SERIAL PRIMARY KEY,
    provider      TEXT NOT NULL CHECK (provider IN ('logitex', 'sharp', 'motive')),
    name          TEXT NOT NULL,
    secret_enc    TEXT,
    secret_last4  TEXT,
    company_id    TEXT,                 -- Logitex: your company UUID (every request is filtered by it)
    account_id    TEXT,                 -- Logitex: optional Eld-Account-Id header
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    last_ok_at    TIMESTAMPTZ,
    last_error    TEXT,
    last_poll_at  TIMESTAMPTZ,
    lists_at      TIMESTAMPTZ,          -- truck / driver lists refreshed (once a day)
    hist_at       TIMESTAMPTZ,          -- mileage history fetched (Logitex, every 15 min)
    req_day       DATE,
    req_count     INTEGER NOT NULL DEFAULT 0,
    info          TEXT,                 -- e.g. "8 trucks · 9 drivers"
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Trucks and drivers as each ELD knows them, linked once to yours (auto by unit # / VIN / name, you confirm).
CREATE TABLE IF NOT EXISTS eld_vehicles (
    id          SERIAL PRIMARY KEY,
    conn_id     INTEGER NOT NULL REFERENCES eld_connections(id) ON DELETE CASCADE,
    ext_id      TEXT NOT NULL,
    name        TEXT,
    vin         TEXT,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    truck_id    INTEGER REFERENCES trucks(id) ON DELETE SET NULL,
    match_how   TEXT,                   -- 'unit', 'vin', 'hand', 'check' (a guess to confirm)
    ignored     BOOLEAN NOT NULL DEFAULT FALSE,
    hist_until  TIMESTAMPTZ,            -- Logitex history fetched up to here
    last_at     TIMESTAMPTZ,
    UNIQUE (conn_id, ext_id)
);
CREATE TABLE IF NOT EXISTS eld_drivers (
    id          SERIAL PRIMARY KEY,
    conn_id     INTEGER NOT NULL REFERENCES eld_connections(id) ON DELETE CASCADE,
    ext_id      TEXT NOT NULL,
    name        TEXT,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    driver_id   INTEGER REFERENCES drivers(id) ON DELETE SET NULL,
    match_how   TEXT,
    ignored     BOOLEAN NOT NULL DEFAULT FALSE,
    UNIQUE (conn_id, ext_id)
);
-- Positions: every check (every few minutes) + Logitex history. Odometer in MILES, speed in MPH.
CREATE TABLE IF NOT EXISTS truck_positions (
    id              BIGSERIAL PRIMARY KEY,
    eld_vehicle_id  INTEGER NOT NULL REFERENCES eld_vehicles(id) ON DELETE CASCADE,
    truck_id        INTEGER REFERENCES trucks(id) ON DELETE SET NULL,
    at              TIMESTAMPTZ NOT NULL,
    lat             DOUBLE PRECISION,
    lng             DOUBLE PRECISION,
    odometer_mi     NUMERIC(12,2),
    speed_mph       NUMERIC(6,1),
    state           TEXT,
    place           TEXT,
    fuel_pct        NUMERIC(5,1),
    eld_driver_ext  TEXT,
    source          TEXT NOT NULL DEFAULT 'live',
    UNIQUE (eld_vehicle_id, at)
);
CREATE INDEX IF NOT EXISTS truck_positions_truck_at ON truck_positions (truck_id, at);
CREATE INDEX IF NOT EXISTS truck_positions_at ON truck_positions (at);
-- Parked = not working for now (reason, back on date - it returns by itself); data is still collected.
-- Off = trucks.active FALSE (sold / retired): no data collected, history kept.
ALTER TABLE trucks ADD COLUMN IF NOT EXISTS park_reason TEXT;
ALTER TABLE trucks ADD COLUMN IF NOT EXISTS park_since  DATE;
ALTER TABLE trucks ADD COLUMN IF NOT EXISTS park_until  DATE;
DROP TRIGGER IF EXISTS trucks_notify ON trucks;
CREATE TRIGGER trucks_notify AFTER INSERT OR UPDATE OR DELETE ON trucks
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
-- (no notify on ELD tables: positions change every few minutes; the map refreshes itself)

-- v4.3.5: the rate con's Customer Reference Number (Landstar), shown as Ref # on the shipper list
ALTER TABLE loads ADD COLUMN IF NOT EXISTS customer_ref TEXT;

-- v4.5.0: factoring + pay week (must be above the view, which takes l.*)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS factored_at  TIMESTAMPTZ;      -- BOLs uploaded to the factoring company
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_week     DATE;             -- Tuesday of the week it's paid in (NULL = by delivery)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_note     TEXT;             -- why it was moved
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_amount   NUMERIC(12,2);    -- amount on the settlement if not the load total
-- v4.6.2: a note to the driver, sent with the load (Telegram + email); kept for a resend
ALTER TABLE loads ADD COLUMN IF NOT EXISTS driver_note  TEXT;
-- v4.6.7: "No BOL needed" - off Waiting for BOL and no yellow BOL tag on Factoring (Undo clears it)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS bol_skip_at   TIMESTAMPTZ;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS bol_skip_note TEXT;
-- v4.6.13 -- Edit numbers: what's paid for this load on its check (NULL = the usual: driver's %, amount - fees)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_pct      NUMERIC(5,2);
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_tpct     NUMERIC(5,2);
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_driver   NUMERIC(12,2);
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_edit_note TEXT;
-- v5.0 -- who assigned the driver (users.id; the users table is created at the end of this file)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS assigned_by INTEGER;

-- ===================================================================== v5.1.1 loads typed in by hand
-- A rate con PDF attached in the app (New load / Edit load) is kept on the server (RC_DIR/<load id>/ratecon.pdf),
-- not in Google Drive. ratecon_file = that path, ratecon_name = the file name it had.
ALTER TABLE loads ADD COLUMN IF NOT EXISTS ratecon_file TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS ratecon_name TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS created_by   INTEGER;   -- users.id of who typed the load in (NULL = from a rate con in Drive)
-- v5.3.3 "Check times": "✓ Times are right" = the stop times as they were then (the warning comes back if they change)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS times_ok_sig TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS times_ok_by  INTEGER;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS times_ok_at  TIMESTAMPTZ;
-- v5.3.4 Settlements: a load kept off every check - paid outside the app (when, how) or removed from settlements
ALTER TABLE loads ADD COLUMN IF NOT EXISTS paid_outside_on   DATE;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS paid_outside_how  TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS paid_outside_note TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS paid_outside_by   INTEGER;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_skip_at       TIMESTAMPTZ;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pay_skip_by       INTEGER;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS late_note         TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS trailer_clash     JSONB;
-- v5.3.22 (owner, 11/14): our own load (we are the broker and the carrier) - the app makes its RC, a BOL per drop, the invoice
ALTER TABLE loads ADD COLUMN IF NOT EXISTS own_load          BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS cust_name         TEXT;          -- customer (bill to)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS cust_addr         TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS cust_phone        TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS commodity         TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS pieces            TEXT;          -- "22 pallets"
ALTER TABLE loads ADD COLUMN IF NOT EXISTS equipment         TEXT;          -- "53' dry van"
ALTER TABLE loads ADD COLUMN IF NOT EXISTS temp_req          TEXT;          -- "34 °F continuous"
ALTER TABLE loads ADD COLUMN IF NOT EXISTS doc_note          TEXT;          -- special instructions printed on the RC / BOL         -- v5.3.20: the trailer swap was held back: {start, entries}          -- v5.3.19: revised rate con lowered a paid / factored load (Needs review)
-- v5.4.0 (owner, 11/24): sent to OTR (factoring) through their API - the invoice OTR made for this load
ALTER TABLE loads ADD COLUMN IF NOT EXISTS otr_invoice_id    TEXT;          -- OTR's invoiceId (files are attached to it)
ALTER TABLE loads ADD COLUMN IF NOT EXISTS otr_invoice_no    TEXT;          -- what we sent as InvoiceNo / PoNumber
ALTER TABLE loads ADD COLUMN IF NOT EXISTS otr_po            TEXT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS otr_env           TEXT;          -- stage | live
ALTER TABLE loads ADD COLUMN IF NOT EXISTS otr_sent_at       TIMESTAMPTZ;
-- v5.4.4 (owner 11/30): OTR said "Call Office" - we called, OK to send (this load only). v5.4.5: moved to the broker
-- (brokers.otr_call_ok_*); a load's mark is carried over to its broker once and then cleared.
ALTER TABLE loads ADD COLUMN IF NOT EXISTS otr_call_ok_at    TIMESTAMPTZ;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS otr_call_ok_by    INT;
ALTER TABLE loads ADD COLUMN IF NOT EXISTS otr_call_ok_note  TEXT;

-- =====================================================================  loads_ext view
-- One row per load with: driver name, the truck and trailer in effect (manual override,
-- [trailer: else the preloaded trailer], else the driver's assignment on the pickup date,
-- else the number on the rate con),
-- estimated fuel and rate per mile.
CREATE VIEW loads_ext AS
WITH s AS (
    SELECT COALESCE((SELECT value FROM settings WHERE key = 'default_mpg'), '6.5')::numeric  AS default_mpg,
           COALESCE((SELECT value FROM settings WHERE key = 'diesel_price'), '3.75')::numeric AS diesel_price
)
SELECT l.*,
       COALESCE(d.name, 'Unassigned')                 AS driver,
       CASE WHEN l.delivered_at IS NOT NULL THEN 'delivered'
            WHEN l.loaded_at IS NOT NULL THEN 'loaded'
            -- loads picked up before the board was started are history: not tracked, nothing to mark
            WHEN l.pickup_date < (SELECT value::date FROM settings WHERE key = 'board_start') THEN 'old'
            ELSE 'booked' END AS status,
       ta_tr.unit_number                              AS assigned_truck_number,   -- override or driver's truck only
       COALESCE(l.truck_id, ta.truck_id)              AS eff_truck_id,      -- v4.2.1: no rate con fallback
       tr.unit_number                                 AS truck_number,
       COALESCE(l.trailer_id, l.preloaded_trailer_id, tla.trailer_id) AS eff_trailer_id,
       pt.trailer_number                              AS preloaded_trailer_number,
       tl.trailer_number                              AS trailer_number,
       COALESCE(tr.mpg, s.default_mpg)                AS mpg,
       s.diesel_price                                 AS diesel_price,
       CASE WHEN l.route_miles > 0
            THEN round(l.route_miles / COALESCE(tr.mpg, s.default_mpg) * s.diesel_price, 2) END AS est_fuel,
       m.total_usd, m.lumper_usd, m.extras_usd,
       m.total_usd - m.lumper_usd - m.extras_usd      AS linehaul_usd,
       m.total_usd - m.lumper_usd                     AS net_usd,       -- lumpers are pass-through money
       CASE WHEN l.route_miles > 0 AND m.total_usd IS NOT NULL
            THEN round((m.total_usd - m.lumper_usd) / l.route_miles, 2) END                    AS rate_per_mile
  FROM loads l
  LEFT JOIN LATERAL (
        SELECT CASE WHEN l.rate_usd IS NULL AND ch.manual IS NULL THEN NULL
                    ELSE COALESCE(l.rate_usd, 0) + COALESCE(ch.manual, 0) END AS total_usd,
               COALESCE(ch.lumper, 0) AS lumper_usd, COALESCE(ch.extras, 0) AS extras_usd
          FROM (SELECT sum(amount) FILTER (WHERE source = 'manual' AND counts) AS manual,
                       sum(amount) FILTER (WHERE counts AND kind = 'lumper') AS lumper,
                       sum(amount) FILTER (WHERE counts AND kind NOT IN ('linehaul', 'fuel', 'lumper')) AS extras
                  FROM load_charges WHERE load_id = l.id) ch) m ON TRUE
  LEFT JOIN drivers d ON d.id = l.driver_id
  CROSS JOIN s
  LEFT JOIN LATERAL (
        SELECT a.truck_id FROM truck_assignments a
         WHERE a.driver_id = l.driver_id
           AND a.start_date <= COALESCE(l.pickup_date, CURRENT_DATE)
           AND (a.end_date IS NULL OR a.end_date >= COALESCE(l.pickup_date, CURRENT_DATE))
         ORDER BY a.start_date DESC LIMIT 1) ta ON TRUE
  LEFT JOIN LATERAL (
        SELECT a.trailer_id FROM trailer_assignments a
         WHERE a.driver_id = l.driver_id
           AND a.start_date <= COALESCE(l.pickup_date, CURRENT_DATE)
           AND (a.end_date IS NULL OR a.end_date >= COALESCE(l.pickup_date, CURRENT_DATE))
         ORDER BY a.start_date DESC LIMIT 1) tla ON TRUE
  LEFT JOIN trucks   tr    ON tr.id = COALESCE(l.truck_id, ta.truck_id)
  LEFT JOIN trucks   ta_tr ON ta_tr.id = COALESCE(l.truck_id, ta.truck_id)
  LEFT JOIN trailers tl    ON tl.id = COALESCE(l.trailer_id, l.preloaded_trailer_id, tla.trailer_id)
  LEFT JOIN trailers pt    ON pt.id = l.preloaded_trailer_id;

-- v3.1: loads that failed only because the route limit was hit go back to "not calculated"
UPDATE loads SET route_status = NULL
 WHERE route_status = 'error'
   AND (route_error LIKE 'HTTP 429%' OR route_error ILIKE '%quota%' OR route_error ILIKE '%RESOURCE_EXHAUSTED%');

-- v4.5: end of an appointment window ("08:00-14:00" -> 14:00). Late = after the end of the window.
ALTER TABLE stops ADD COLUMN IF NOT EXISTS appt_end TIME;

-- v4.3.3: hours of service (Sharp). One row per ELD driver: the latest clocks (time LEFT, in ms) and status.
CREATE TABLE IF NOT EXISTS driver_hos (
    eld_driver_id  INTEGER PRIMARY KEY REFERENCES eld_drivers(id) ON DELETE CASCADE,
    status         SMALLINT,          -- 1 Off duty, 2 Sleeper, 3 Driving, 4 On duty
    status_since   TIMESTAMPTZ,
    drive_ms       BIGINT,            -- driving left (of 11 h)
    shift_ms       BIGINT,            -- left in the 14 h shift
    cycle_ms       BIGINT,            -- left in the 70 h / 8-day cycle
    break_ms       BIGINT,            -- driving left before the 30-min break
    truck_number   TEXT,
    fetched_at     TIMESTAMPTZ NOT NULL
);
ALTER TABLE eld_connections ADD COLUMN IF NOT EXISTS hos_at    TIMESTAMPTZ;
ALTER TABLE eld_connections ADD COLUMN IF NOT EXISTS hos_error TEXT;

-- =====================================================================  v4.4.0 (test): BOLs + loads to drivers (Telegram, email)
-- Telegram: a driver links his Telegram once with a one-time code from his driver page (t.me/<bot>?start=CODE).
-- tg_mode = 'test' when linked while TEST_MODE was on (a test copy only messages those).
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_chat_id      BIGINT;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_username     TEXT;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_linked_at    TIMESTAMPTZ;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_mode         TEXT;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_link_code    TEXT;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_link_expires TIMESTAMPTZ;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS send_via        TEXT;   -- telegram / email / both (NULL = what he has)
CREATE UNIQUE INDEX IF NOT EXISTS drivers_tg_chat ON drivers (tg_chat_id) WHERE tg_chat_id IS NOT NULL;

-- One BOL = one PDF (one or more pages) for one drop of a load. Saved on the server (BOL_DIR), not in Drive.
-- status: 'asking' = the driver still has to say which load / stop (Telegram), 'review' = waiting for you,
--         'accepted', 'rejected'. A load is Delivered when every drop has an accepted BOL.
CREATE TABLE IF NOT EXISTS bols (
    id            SERIAL PRIMARY KEY,
    load_id       INTEGER REFERENCES loads(id) ON DELETE CASCADE,
    stop_id       INTEGER REFERENCES stops(id) ON DELETE SET NULL,
    driver_id     INTEGER REFERENCES drivers(id) ON DELETE SET NULL,
    source        TEXT NOT NULL CHECK (source IN ('upload', 'telegram', 'email')),
    status        TEXT NOT NULL DEFAULT 'review' CHECK (status IN ('asking', 'review', 'accepted', 'rejected')),
    pages         INTEGER NOT NULL DEFAULT 0,
    size_bytes    INTEGER NOT NULL DEFAULT 0,
    sender        TEXT,                 -- "@username" / email address
    reply_to      TEXT,                 -- email Message-ID to answer, Telegram chat id
    reject_reason TEXT,
    note          TEXT,
    received_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS bols_load ON bols (load_id);
CREATE INDEX IF NOT EXISTS bols_status ON bols (status);
DROP TRIGGER IF EXISTS bols_notify ON bols;
CREATE TRIGGER bols_notify AFTER INSERT OR UPDATE OR DELETE ON bols
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row('updated_at');

-- Everything sent to a driver (load, resend, BOL accepted / rejected), and his "Got it" / "Loaded" taps.
CREATE TABLE IF NOT EXISTS driver_messages (
    id         SERIAL PRIMARY KEY,
    driver_id  INTEGER REFERENCES drivers(id) ON DELETE CASCADE,
    load_id    INTEGER REFERENCES loads(id) ON DELETE CASCADE,
    channel    TEXT NOT NULL CHECK (channel IN ('telegram', 'email')),
    kind       TEXT NOT NULL,          -- load / resend / bol_ok / bol_reject / ask
    ok         BOOLEAN NOT NULL DEFAULT TRUE,
    detail     TEXT,                   -- error, or "TEST: sent to ... instead of ..."
    ext_id     TEXT,                   -- Telegram message id / email Message-ID
    sent_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    acked_at   TIMESTAMPTZ,            -- "Got it"
    loaded_tap TIMESTAMPTZ             -- "Loaded" pressed in Telegram
);
CREATE INDEX IF NOT EXISTS driver_messages_load ON driver_messages (load_id, sent_at);
DROP TRIGGER IF EXISTS driver_messages_notify ON driver_messages;
CREATE TRIGGER driver_messages_notify AFTER INSERT OR UPDATE OR DELETE ON driver_messages
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
-- Telegram: "Send BOL" pressed on a load -> his next photos go to that load. Pages can be added to a BOL until open_until.
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_expect_load INTEGER REFERENCES loads(id) ON DELETE SET NULL;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_expect_at   TIMESTAMPTZ;
ALTER TABLE bols ADD COLUMN IF NOT EXISTS open_until TIMESTAMPTZ;

-- =====================================================================  v4.5.0 (test): factoring + driver settlements
-- Pay week = Tuesday..Monday by delivery date (the load's last drop date); the check is paid the next Tuesday.
-- pay_week moves a load to another week's check (later, or earlier = paid up front before it's delivered).
-- (the loads columns are added above the loads_ext view)
-- Each driver's cut: both taken from the gross of each load.
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS dispatch_pct NUMERIC(5,2) NOT NULL DEFAULT 10;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS trailer_pct  NUMERIC(5,2) NOT NULL DEFAULT 0;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS escrow_week  NUMERIC(10,2) NOT NULL DEFAULT 0;   -- held back every week
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS address      TEXT;           -- printed on the settlement

-- One settlement = one driver, one week. 'paid' locks it: `paid_totals` keeps exactly what was paid.
CREATE TABLE IF NOT EXISTS settlements (
    id           SERIAL PRIMARY KEY,
    driver_id    INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    week_start   DATE NOT NULL,                 -- a Tuesday
    escrow       NUMERIC(10,2),                 -- NULL = the driver's weekly escrow
    note         TEXT,
    paid_at      TIMESTAMPTZ,
    paid_totals  JSONB,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (driver_id, week_start)
);
-- Lines typed on a settlement: extra revenue (bonus, detention...), fuel (fuel / DEF / cash advance / dead head), deductions.
CREATE TABLE IF NOT EXISTS settlement_lines (
    id            SERIAL PRIMARY KEY,
    settlement_id INTEGER NOT NULL REFERENCES settlements(id) ON DELETE CASCADE,
    kind          TEXT NOT NULL CHECK (kind IN ('revenue', 'fuel', 'deduction')),
    day           DATE,
    label         TEXT,                          -- revenue: what; deduction: Insurance, IFTA, ...
    reason        TEXT,
    amount        NUMERIC(12,2) NOT NULL DEFAULT 0,   -- revenue / deduction amount, fuel: diesel $
    pct           NUMERIC(5,2),                  -- revenue: dispatch % on this line (bonus = 0)
    def_amt       NUMERIC(12,2) NOT NULL DEFAULT 0,
    cash_adv      NUMERIC(12,2) NOT NULL DEFAULT 0,
    dead_head     NUMERIC(12,2) NOT NULL DEFAULT 0,
    source        TEXT NOT NULL DEFAULT 'hand',  -- hand / nastc (later)
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS settlement_lines_s ON settlement_lines (settlement_id);
DROP TRIGGER IF EXISTS settlements_notify ON settlements;
CREATE TRIGGER settlements_notify AFTER INSERT OR UPDATE OR DELETE ON settlements
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
-- Compact look (helper texts hidden). On by default.
INSERT INTO settings (key, value) VALUES ('compact', '1') ON CONFLICT (key) DO NOTHING;

-- =====================================================================  v4.5.2 (test): Telegram by phone, BOL copies in Drive, SMS
-- Drivers connect to the bot by sharing their phone (must match an active driver), or with a personal link.
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_phone   TEXT;          -- the number he shared in Telegram (10 digits)
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_how     TEXT;          -- phone / link / approved (NULL = linked before 4.5.2)
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_note    TEXT;          -- e.g. "unlinked ... when he was set inactive"
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_last_at TIMESTAMPTZ;   -- last message / button from him
-- People who talked to the bot without being linked: asked for the phone, waiting for approval, strangers, ignored.
-- One row per Telegram account. Nothing they send is saved.
CREATE TABLE IF NOT EXISTS tg_people (
    id             SERIAL PRIMARY KEY,
    tg_user_id     BIGINT NOT NULL UNIQUE,
    chat_id        BIGINT NOT NULL,
    who            TEXT,
    phone          TEXT,
    status         TEXT NOT NULL DEFAULT 'stranger' CHECK (status IN ('asked', 'waiting', 'stranger', 'ignored')),
    want_driver_id INTEGER REFERENCES drivers(id) ON DELETE SET NULL,   -- came with this driver's personal link
    what           TEXT,
    first_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- BOL copies in the BOL Google account's Drive (the app only ever creates files there).
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS bol_drive_folder TEXT;    -- the app-made "BOLs - name" folder
ALTER TABLE bols ADD COLUMN IF NOT EXISTS drive_file_id   TEXT;
ALTER TABLE bols ADD COLUMN IF NOT EXISTS drive_copied_at TIMESTAMPTZ;
ALTER TABLE bols ADD COLUMN IF NOT EXISTS drive_error     TEXT;
ALTER TABLE bols ADD COLUMN IF NOT EXISTS drive_tries     INTEGER NOT NULL DEFAULT 0;
ALTER TABLE bols ADD COLUMN IF NOT EXISTS drive_tried_at  TIMESTAMPTZ;
-- SMS ("RC sent") through the office Android phone.
ALTER TABLE driver_messages DROP CONSTRAINT IF EXISTS driver_messages_channel_check;
ALTER TABLE driver_messages ADD CONSTRAINT driver_messages_channel_check CHECK (channel IN ('telegram', 'email', 'sms'));
-- v4.5.3: a BOL marked received by hand, without a file (paper BOL, handled outside the app)
-- (v4.6.8: the list of sources is set once, further down, with 'drive' - setting it here without 'drive' broke a restart)

-- =====================================================================  v4.6.0 (test): chat with drivers through the Telegram bot
-- direction: 'in' = from the driver, 'out' = from dispatch. kind: text / voice / photo / file / location / answer / bol
CREATE TABLE IF NOT EXISTS chat_messages (
    id          SERIAL PRIMARY KEY,
    driver_id   INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    load_id     INTEGER REFERENCES loads(id) ON DELETE SET NULL,
    direction   TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    kind        TEXT NOT NULL DEFAULT 'text',
    body        TEXT,
    file_name   TEXT,                -- saved under CHAT_DIR/<id>/
    mime        TEXT,
    size_bytes  INTEGER,
    duration_s  INTEGER,             -- voice messages
    lat         DOUBLE PRECISION,
    lon         DOUBLE PRECISION,
    tg_msg_id   BIGINT,
    ok          BOOLEAN NOT NULL DEFAULT TRUE,
    error       TEXT,
    urgent      BOOLEAN NOT NULL DEFAULT FALSE,
    bol_id      INTEGER REFERENCES bols(id) ON DELETE SET NULL,
    broadcast   BOOLEAN NOT NULL DEFAULT FALSE,
    sent_by     TEXT,
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at     TIMESTAMPTZ          -- incoming: when dispatch saw it
);
CREATE INDEX IF NOT EXISTS chat_driver ON chat_messages (driver_id, id);
CREATE INDEX IF NOT EXISTS chat_unread ON chat_messages (direction, read_at) WHERE direction = 'in' AND read_at IS NULL;
DROP TRIGGER IF EXISTS chat_messages_notify ON chat_messages;
CREATE TRIGGER chat_messages_notify AFTER INSERT OR UPDATE OR DELETE ON chat_messages
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
-- the driver's last shared location (live location keeps updating it)
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_lat    DOUBLE PRECISION;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_lon    DOUBLE PRECISION;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_loc_at TIMESTAMPTZ;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_loc_live_until TIMESTAMPTZ;
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS quick TEXT;     -- the quick question asked (its answer buttons)

-- v4.6.4: a PDF removed from its load in the app only (it stays in Drive; the collector still knows it, so it isn't read again)
ALTER TABLE files ADD COLUMN IF NOT EXISTS hidden_at TIMESTAMPTZ;

-- v4.6.4: BOLs dropped into the drivers' BOL folders in Google Drive (read-only) -> BOLs to review, matched by load #
ALTER TABLE bols DROP CONSTRAINT IF EXISTS bols_source_check;
ALTER TABLE bols ADD CONSTRAINT bols_source_check CHECK (source IN ('upload', 'telegram', 'email', 'manual', 'drive', 'app'));   -- v5.2.4: 'app' here too (this runs before the v5.1 line on every start)
CREATE TABLE IF NOT EXISTS drive_bol_files (
    drive_file_id TEXT PRIMARY KEY,
    name          TEXT,
    folder_name   TEXT,
    web_link      TEXT,
    modified_at   TIMESTAMPTZ,
    result        TEXT NOT NULL,       -- review / no_load / already / own_copy / error
    note          TEXT,
    load_id       INTEGER REFERENCES loads(id) ON DELETE SET NULL,
    bol_id        INTEGER REFERENCES bols(id) ON DELETE SET NULL,
    seen_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- v4.6.6: the shipper list emailed to the shipper - who gets it (per yard), the note above the table, what was sent
ALTER TABLE yards ADD COLUMN IF NOT EXISTS ship_emails  TEXT;
ALTER TABLE yards ADD COLUMN IF NOT EXISTS ship_message TEXT;
ALTER TABLE yards ADD COLUMN IF NOT EXISTS ship_cc      TEXT;   -- v4.6.8
ALTER TABLE yards ADD COLUMN IF NOT EXISTS ship_bcc     TEXT;
CREATE TABLE IF NOT EXISTS shipper_list_sends (
    id        SERIAL PRIMARY KEY,
    yard_id   INTEGER REFERENCES yards(id) ON DELETE CASCADE,
    day       DATE NOT NULL,
    sent_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    to_addrs  TEXT,
    subject   TEXT,
    n_loads   INTEGER,
    sig       JSONB,                 -- load # -> what the shipper was told (to see what changed since)
    ok        BOOLEAN NOT NULL DEFAULT TRUE,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS shipper_list_sends_day ON shipper_list_sends (yard_id, day, sent_at);

-- v4.6.7: each driver's own BOL folder in Drive, watched for new BOLs (as well as / instead of one main BOL folder)
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS bol_watch_folder TEXT;

-- v4.6.11: two loads with the same load # that are really different loads ("They're different loads")
CREATE TABLE IF NOT EXISTS load_twins_ok (
    a INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    b INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    PRIMARY KEY (a, b)
);

-- v4.6.12: pay weeks are Mon-Sun now (by pickup; BOL in by the Tuesday after, 2 PM). Weeks saved as their Tuesday
-- (the old Tue-Mon weeks) move to the Monday before, once - Mondays stay as they are.
UPDATE loads SET pay_week = pay_week - 1 WHERE pay_week IS NOT NULL AND extract(isodow from pay_week) = 2;
UPDATE settlements s SET week_start = s.week_start - 1
 WHERE extract(isodow from s.week_start) = 2
   AND NOT EXISTS (SELECT 1 FROM settlements o WHERE o.driver_id = s.driver_id AND o.week_start = s.week_start - 1);

-- v4.6.13: the printed settlement (like the driver's sheet) and the ⋮ menu on each load of a check
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS short_code TEXT;          -- printed as "NAME / CODE", typed by hand
ALTER TABLE settlements ADD COLUMN IF NOT EXISTS made_on DATE;         -- the 2nd date on the sheet: first time anything went on it
UPDATE settlements SET made_on = (created_at AT TIME ZONE 'UTC')::date WHERE made_on IS NULL;
ALTER TABLE settlements ADD COLUMN IF NOT EXISTS sent_at  TIMESTAMPTZ; -- 📨 Send to driver
ALTER TABLE settlements ADD COLUMN IF NOT EXISTS sent_via TEXT;
ALTER TABLE settlements ADD COLUMN IF NOT EXISTS sent_note TEXT;
-- Extras on a load (layover, detention, TONU...): they go with the load to whichever check it's on
CREATE TABLE IF NOT EXISTS load_extras (
    id         SERIAL PRIMARY KEY,
    load_id    INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL DEFAULT 'Layover',
    day        DATE,
    amount     NUMERIC(12,2) NOT NULL,
    take_pct   BOOLEAN NOT NULL DEFAULT FALSE,   -- usually the driver gets all of it
    note       TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS load_extras_load ON load_extras (load_id);
-- the deduction list follows the driver's sheet now
UPDATE settlement_lines SET label = 'Miscellaneous' WHERE kind = 'deduction' AND label = 'Misc.';

-- v4.6.15: BOLs taken from the Drive BOL folders before v4.6.12 didn't keep their Drive file - found again from the
-- list of files the app saw there, so they open in Drive (they were never on the web side)
UPDATE bols b SET drive_file_id = f.drive_file_id, drive_copied_at = COALESCE(b.drive_copied_at, now())
  FROM drive_bol_files f
 WHERE f.bol_id = b.id AND b.source = 'drive' AND b.drive_file_id IS NULL;

-- v4.6.15: one BOL for every stop of a multi-stop load ("SOLO BOL"): it sits on the 1st drop and counts for all of them
ALTER TABLE bols ADD COLUMN IF NOT EXISTS all_stops BOOLEAN NOT NULL DEFAULT FALSE;

-- v4.7.0: the NASTC fuel report, uploaded on the settlement page. The PDF itself isn't kept - only its lines
-- (card last 4 only). Its lines go on each driver's settlement as fuel lines (one a day) + a fuel discount line.
CREATE TABLE IF NOT EXISTS fuel_reports (
    id           SERIAL PRIMARY KEY,
    file_hash    TEXT NOT NULL,
    file_name    TEXT,
    period_start DATE,
    period_end   DATE,
    summary      JSONB,                       -- the report's own totals (diesel, DEF, cash advance...)
    status       TEXT NOT NULL DEFAULT 'draft',   -- draft / applied / undone
    uploaded_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    applied_at   TIMESTAMPTZ,
    replaced     JSONB                        -- fuel lines typed by hand that the report replaced (Undo puts them back)
);
CREATE TABLE IF NOT EXISTS fuel_report_lines (
    id          SERIAL PRIMARY KEY,
    report_id   INTEGER NOT NULL REFERENCES fuel_reports(id) ON DELETE CASCADE,
    seq         INTEGER,
    tx_date     DATE,
    kind        TEXT NOT NULL,                -- fuel / def / cash / fee / skip
    item        TEXT,                         -- as on the report (Diesel, DEF, Cash Adv, ...)
    unit        TEXT,
    card_last4  TEXT,
    name_prompt TEXT,
    location    TEXT,
    state       TEXT,
    gallons     NUMERIC(10,3),
    price       NUMERIC(10,4),
    gross       NUMERIC(12,2) NOT NULL DEFAULT 0,  -- the pump amount (what the driver is charged)
    discount    NUMERIC(12,2) NOT NULL DEFAULT 0,
    fees        NUMERIC(12,2) NOT NULL DEFAULT 0,
    driver_id   INTEGER REFERENCES drivers(id) ON DELETE SET NULL,
    match       TEXT,                         -- truck / name / hand / none
    problem     TEXT,                         -- why it needs you
    applied_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS fuel_report_lines_r ON fuel_report_lines (report_id);
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS fuel_report_id INTEGER REFERENCES fuel_reports(id) ON DELETE SET NULL;
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS orig    JSONB;     -- the report's numbers (Back to the report numbers)
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS detail  JSONB;     -- the stops of that day (where, gallons, price, fee)
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS edited  BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS note    TEXT;

-- v4.8.0: driver documents with an expiry date (CDL, medical card...) - the files live in DOCS_DIR on the server
CREATE TABLE IF NOT EXISTS driver_docs (
    id          SERIAL PRIMARY KEY,
    driver_id   INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    note        TEXT,
    expires_on  DATE,
    file_path   TEXT,
    file_name   TEXT,
    size_bytes  INTEGER NOT NULL DEFAULT 0,
    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS driver_docs_driver ON driver_docs (driver_id);

-- v4.8.1: a load that isn't in the app, on one check only; fuel fee per purchase; escrow in and out
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS fee NUMERIC(12,2) NOT NULL DEFAULT 0;
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS manual_load BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS broker TEXT;
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS pu_place TEXT;
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS dr_place TEXT;
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS day2 DATE;
ALTER TABLE settlement_lines ADD COLUMN IF NOT EXISTS driver_amt NUMERIC(12,2);
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS escrow_start NUMERIC(12,2) NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS escrow_moves (
    id         SERIAL PRIMARY KEY,
    driver_id  INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    day        DATE NOT NULL,
    amount     NUMERIC(12,2) NOT NULL,            -- money sent to him from his escrow (outside a check)
    how        TEXT,
    note       TEXT,
    on_week    DATE,                              -- the settlement it shows on ("already paid")
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS escrow_moves_driver ON escrow_moves (driver_id);
ALTER TABLE settlement_lines DROP CONSTRAINT IF EXISTS settlement_lines_kind_check;
ALTER TABLE settlement_lines ADD CONSTRAINT settlement_lines_kind_check CHECK (kind IN ('revenue', 'fuel', 'deduction', 'escrow'));

-- =====================================================================  v5.0 (test): personal logins, 2FA, roles, Face ID
-- Roles and what each may do. super_admin can do everything and can't be changed (locked).
CREATE TABLE IF NOT EXISTS roles (
    id         SERIAL PRIMARY KEY,
    key        TEXT UNIQUE,                    -- built-in roles: super_admin / admin / dispatcher (NULL = made in Settings)
    name       TEXT NOT NULL UNIQUE,
    built_in   BOOLEAN NOT NULL DEFAULT FALSE,
    locked     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- One row per role and area: none / view / edit (a missing row = none).
CREATE TABLE IF NOT EXISTS role_permissions (
    role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    area    TEXT NOT NULL,
    level   TEXT NOT NULL CHECK (level IN ('none', 'view', 'edit')),
    PRIMARY KEY (role_id, area)
);
CREATE TABLE IF NOT EXISTS users (
    id                   SERIAL PRIMARY KEY,
    email                TEXT,                 -- the login (lower case); NULL only for the old admin until his first login
    legacy_username      TEXT,                 -- the old ADMIN_USER, used once to sign in and set the email
    full_name            TEXT NOT NULL DEFAULT '',
    role_id              INTEGER NOT NULL REFERENCES roles(id),
    password_hash        TEXT NOT NULL,
    must_change_password BOOLEAN NOT NULL DEFAULT FALSE,
    totp_secret          TEXT,                 -- encrypted with APP_ENCRYPTION_KEY; NULL = 2FA not set up yet
    totp_last_step       BIGINT,               -- a 6-digit code works only once
    failed_logins        INTEGER NOT NULL DEFAULT 0,
    locked_until         TIMESTAMPTZ,
    session_version      INTEGER NOT NULL DEFAULT 1,   -- +1 = signed out everywhere
    active               BOOLEAN NOT NULL DEFAULT TRUE,
    driver_id            INTEGER,              -- later: driver accounts (no link to drivers yet: clearing drivers must not clear users)
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by           INTEGER REFERENCES users(id) ON DELETE SET NULL,
    last_login_at        TIMESTAMPTZ,
    last_seen_at         TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users (lower(email)) WHERE email IS NOT NULL;
CREATE TABLE IF NOT EXISTS user_recovery_codes (
    id        SERIAL PRIMARY KEY,
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    used_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS user_recovery_codes_user ON user_recovery_codes (user_id);
-- "Trust this device for 30 days": the browser keeps a random token, we keep its hash.
CREATE TABLE IF NOT EXISTS user_trusted_devices (
    id           SERIAL PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash   TEXT NOT NULL UNIQUE,
    device       TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ,
    expires_at   TIMESTAMPTZ NOT NULL
);
-- Face ID / Touch ID (passkeys): only the public key is kept - the face or finger never leaves the phone.
CREATE TABLE IF NOT EXISTS user_passkeys (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id TEXT NOT NULL UNIQUE,         -- base64url
    public_key    BYTEA NOT NULL,
    sign_count    BIGINT NOT NULL DEFAULT 0,
    device        TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at  TIMESTAMPTZ
);
-- Sign-ins, wrong tries, resets, user and role changes. Kept 1 year.
CREATE TABLE IF NOT EXISTS login_events (
    id       BIGSERIAL PRIMARY KEY,
    at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
    email    TEXT,                 -- what was typed (also when no such user)
    event    TEXT NOT NULL,        -- ok / wrong_password / wrong_code / locked / recovery_code_used / passkey / logout / ...
    detail   TEXT,
    by_user  INTEGER REFERENCES users(id) ON DELETE SET NULL,   -- who did it (user and role changes)
    ip       TEXT,
    agent    TEXT
);
CREATE INDEX IF NOT EXISTS login_events_at ON login_events (at DESC);
-- Who did what (filled from 5.0 on; older rows stay empty)
ALTER TABLE chat_messages   ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE driver_messages ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE bols            ADD COLUMN IF NOT EXISTS decided_by INTEGER REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE settlements     ADD COLUMN IF NOT EXISTS paid_by INTEGER REFERENCES users(id) ON DELETE SET NULL;

-- =====================================================================  v5.1 (test): driver app - accounts, Today, Loads
-- A driver's app account is a user with the built-in, locked "driver" role, linked to one driver (users.driver_id).
-- Drivers have no password and no authenticator: they set up Face ID from an invite email; backup = a code by email.
CREATE UNIQUE INDEX IF NOT EXISTS users_driver ON users (driver_id) WHERE driver_id IS NOT NULL;
ALTER TABLE users ADD COLUMN IF NOT EXISTS driver_ready_at TIMESTAMPTZ;      -- first Face ID saved from an invite
ALTER TABLE users ADD COLUMN IF NOT EXISTS app_off_at      TIMESTAMPTZ;      -- the office turned his app access off
ALTER TABLE users ADD COLUMN IF NOT EXISTS app_off_by      INTEGER REFERENCES users(id) ON DELETE SET NULL;
-- One row per invite email. Only the newest of a driver works; the link works once, for 48 hours (only its hash is kept).
CREATE TABLE IF NOT EXISTS driver_invites (
    id         SERIAL PRIMARY KEY,
    driver_id  INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    sent_to    TEXT,
    sent_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at    TIMESTAMPTZ,
    voided_at  TIMESTAMPTZ               -- a newer invite was sent / app access turned off
);
CREATE INDEX IF NOT EXISTS driver_invites_driver ON driver_invites (driver_id, created_at DESC);
-- Backup sign-in: a 6-digit code by email (only its hash), 10 minutes, one use, 5 tries.
CREATE TABLE IF NOT EXISTS login_codes (
    id         SERIAL PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash  TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    tries      INTEGER NOT NULL DEFAULT 0,
    used_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS login_codes_user ON login_codes (user_id, created_at DESC);
-- BOLs sent from the driver app (the scanner, step 2) + who sent them
ALTER TABLE bols DROP CONSTRAINT IF EXISTS bols_source_check;
ALTER TABLE bols ADD CONSTRAINT bols_source_check CHECK (source IN ('upload', 'telegram', 'email', 'manual', 'drive', 'app'));
ALTER TABLE bols ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;


-- ===================================================================== v5.2 scanner in the driver app + load documents
-- A BOL sent from the app carries the phone's own id for that send, so a retry (no signal) never makes a second copy.
ALTER TABLE bols ADD COLUMN IF NOT EXISTS client_ref TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS bols_client_ref ON bols (client_ref) WHERE client_ref IS NOT NULL;
-- Other documents of a load (lumper receipt, scale ticket, in/out times, receipt, photos, other): from the driver app or
-- uploaded in the office. Files on the server: LOADDOCS_DIR/<id>/p001.jpg ... + doc.pdf (never in Drive).
CREATE TABLE IF NOT EXISTS load_docs (
    id          SERIAL PRIMARY KEY,
    load_id     INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    stop_id     INTEGER REFERENCES stops(id) ON DELETE SET NULL,
    stop_text   TEXT,                       -- "Drop 1 · Dallas, TX" when it was sent (stops can be replaced later)
    kind        TEXT NOT NULL CHECK (kind IN ('pu_bol', 'lumper', 'scale', 'times', 'receipt', 'photos', 'other')),
    title       TEXT,                       -- the name typed for "Other"
    amount      NUMERIC(12,2),
    driver_id   INTEGER REFERENCES drivers(id) ON DELETE SET NULL,
    user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    source      TEXT NOT NULL CHECK (source IN ('app', 'office', 'telegram')),
    pages       INTEGER NOT NULL DEFAULT 0,
    size_bytes  INTEGER NOT NULL DEFAULT 0,
    seen_at     TIMESTAMPTZ,                -- opened in the office (NULL = New)
    seen_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    charge_id   INTEGER REFERENCES load_charges(id) ON DELETE SET NULL,
    client_ref  TEXT UNIQUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS load_docs_load ON load_docs (load_id, created_at);
DROP TRIGGER IF EXISTS load_docs_notify ON load_docs;
CREATE TRIGGER load_docs_notify AFTER INSERT OR UPDATE OR DELETE ON load_docs
    FOR EACH ROW EXECUTE FUNCTION freight_notify_row();
-- v5.2.1 how a scan was taken (camera size, "phone-camera" or "photos") - to see what each phone gives
ALTER TABLE bols ADD COLUMN IF NOT EXISTS scan_info TEXT;
ALTER TABLE load_docs ADD COLUMN IF NOT EXISTS scan_info TEXT;
-- v5.2.5 Factoring: the office's own order of the loads, per tab (ready / wait / up). Loads with no place go at the end.
-- Which order a tab shows (By day / Driver / Broker / Amount / My order) is the setting 'fact_sort:<tab>'.
CREATE TABLE IF NOT EXISTS fact_order (
    tab      TEXT NOT NULL,
    load_id  INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    pos      INTEGER NOT NULL,
    PRIMARY KEY (tab, load_id)
);
-- v5.3.0 push notifications to the driver app (Web Push). A phone that said Allow = one row here.
CREATE TABLE IF NOT EXISTS push_subs (
    id          SERIAL PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    driver_id   INTEGER REFERENCES drivers(id) ON DELETE CASCADE,
    endpoint    TEXT NOT NULL UNIQUE,      -- the phone's private delivery address at Apple / Google
    p256dh      TEXT NOT NULL,
    auth        TEXT NOT NULL,
    platform    TEXT,                      -- iPhone / Android / Computer
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_ok_at  TIMESTAMPTZ,
    last_error  TEXT,
    gone_at     TIMESTAMPTZ                -- Apple / Google said this address is gone (app removed, notifications off)
);
CREATE INDEX IF NOT EXISTS push_subs_driver ON push_subs (driver_id) WHERE gone_at IS NULL;
-- what each driver turned off for himself (no row = on)
CREATE TABLE IF NOT EXISTS push_prefs (
    driver_id  INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    on_        BOOLEAN NOT NULL,
    PRIMARY KEY (driver_id, kind)
);
-- what was already told about each of his loads (so nothing is sent twice)
CREATE TABLE IF NOT EXISTS push_seen (
    driver_id     INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    load_id       INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    seen_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    sig           TEXT,                    -- the stops' times + addresses when last told
    bol_nag_at    TIMESTAMPTZ,             -- "BOL missing" sent
    last_reject   INTEGER NOT NULL DEFAULT 0,   -- the last rejected BOL told about
    PRIMARY KEY (driver_id, load_id)
);
-- the outbox: every notification waits here until it may go (quiet hours) and is sent
CREATE TABLE IF NOT EXISTS push_out (
    id          SERIAL PRIMARY KEY,
    driver_id   INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,             -- new / changed / bol_missing / retake / test
    load_id     INTEGER REFERENCES loads(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    body        TEXT,
    url         TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    not_before  TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at     TIMESTAMPTZ,
    result      TEXT
);
CREATE INDEX IF NOT EXISTS push_out_due ON push_out (not_before) WHERE sent_at IS NULL;
-- how each driver opens the app (Home Screen / browser), his phone, notifications allowed or not - reported by the app
ALTER TABLE users ADD COLUMN IF NOT EXISTS app_mode      TEXT;        -- home / browser
ALTER TABLE users ADD COLUMN IF NOT EXISTS app_platform  TEXT;        -- iPhone / Android / Computer
ALTER TABLE users ADD COLUMN IF NOT EXISTS app_seen_at   TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN IF NOT EXISTS push_perm     TEXT;        -- granted / denied / default / unsupported
ALTER TABLE users ADD COLUMN IF NOT EXISTS push_remind   BOOLEAN NOT NULL DEFAULT FALSE;   -- office: show him the banner again
-- v5.3.1 Send to driver & mark paid: every send (time, how, the check, corrected or not); undo paid after a send = reopened
ALTER TABLE settlements ADD COLUMN IF NOT EXISTS send_log    JSONB;
ALTER TABLE settlements ADD COLUMN IF NOT EXISTS reopened_at TIMESTAMPTZ;
-- v5.3.3 rate con dates & times: a window that ends on another day, the kind of appointment, and a log of the
-- rate cons whose times didn't add up (and whether the second look with the stronger model fixed them)
ALTER TABLE stops ADD COLUMN IF NOT EXISTS appt_end_date DATE;
ALTER TABLE stops ADD COLUMN IF NOT EXISTS appt_kind     TEXT;    -- appointment / window / fcfs / call
CREATE TABLE IF NOT EXISTS time_checks (
    id           BIGSERIAL PRIMARY KEY,
    at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    file_id      TEXT,
    load_id      INTEGER,
    issues_first TEXT[] NOT NULL DEFAULT '{}',
    model        TEXT,
    issues_after TEXT[],
    used         BOOLEAN NOT NULL DEFAULT FALSE,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS time_checks_at ON time_checks (at);
-- v5.3.4 the order of the loads on a check: a sort (column name, or 'mine') and the dragged places for 'mine'
ALTER TABLE settlements ADD COLUMN IF NOT EXISTS rev_sort TEXT;
CREATE TABLE IF NOT EXISTS check_order (
    driver_id  INTEGER NOT NULL,
    week_start DATE NOT NULL,
    item       TEXT NOT NULL,        -- 'l<load id>' or 'm<settlement line id>' (a load not in the app)
    pos        INTEGER NOT NULL,
    PRIMARY KEY (driver_id, week_start, item)
);
-- v5.3.8 Telegram: what the driver said he'll send next (📄 Send BOL → which stop; 📎 Other document → kind, amount),
-- a document still taking pages, and files sent without a button (the bot asks "What is this?" first)
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_expect_kind   TEXT;          -- 'bol' or a load_docs kind
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_expect_stop   TEXT;          -- a stop id, or 'all' (one BOL for every stop)
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_expect_amount NUMERIC(10,2);
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_await         TEXT;          -- 'amount' = his next text is the amount
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_doc_id        INTEGER;
ALTER TABLE drivers ADD COLUMN IF NOT EXISTS tg_doc_until     TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS tg_pending (
    id          SERIAL PRIMARY KEY,
    driver_id   INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    files       JSONB NOT NULL DEFAULT '[]',     -- [[file_id, name, mime], ...]
    caption     TEXT,
    media_group TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    used_at     TIMESTAMPTZ
);
ALTER TABLE load_docs DROP CONSTRAINT IF EXISTS load_docs_source_check;
ALTER TABLE load_docs ADD CONSTRAINT load_docs_source_check CHECK (source IN ('app', 'office', 'telegram'));

-- v5.3.13 (owner, 11/05): BOL PU - a BOL from the pickup (or sent before unloading) is a load document, not the delivery BOL
ALTER TABLE load_docs DROP CONSTRAINT IF EXISTS load_docs_kind_check;
ALTER TABLE load_docs ADD CONSTRAINT load_docs_kind_check CHECK (kind IN ('pu_bol', 'lumper', 'scale', 'times', 'receipt', 'photos', 'other'));
-- a PDF from the Unassigned folder that was a document for a load (not a rate con): it stays known (never read again),
-- belongs to no load as a rate con, and the collector moves / renames it in Drive (doc_name)
ALTER TABLE files ADD COLUMN IF NOT EXISTS doc_load_id INTEGER REFERENCES loads(id) ON DELETE SET NULL;
ALTER TABLE files ADD COLUMN IF NOT EXISTS doc_id      INTEGER REFERENCES load_docs(id) ON DELETE SET NULL;
ALTER TABLE files ADD COLUMN IF NOT EXISTS doc_name    TEXT;

-- v5.3.19 (owner, 11/08): money added to a load after its check was paid / it was sent to factoring (a revised rate con
-- with detention on the same load #, or typed by hand). It goes on the driver's next open check (pay_week) and, when the
-- load was already factored, to Factoring as its own item. driver_amt = what the driver gets, typed in Settlements.
ALTER TABLE load_extras ADD COLUMN IF NOT EXISTS pay_week    DATE;          -- set = on this check, not under its load
ALTER TABLE load_extras ADD COLUMN IF NOT EXISTS driver_amt  NUMERIC(12,2); -- typed driver pay (else all / minus dispatch %)
ALTER TABLE load_extras ADD COLUMN IF NOT EXISTS source      TEXT;          -- NULL = typed on the check, 'ratecon', 'after_paid'
ALTER TABLE load_extras ADD COLUMN IF NOT EXISTS file_id     TEXT;          -- the revised rate con it came from
ALTER TABLE load_extras ADD COLUMN IF NOT EXISTS factor      BOOLEAN NOT NULL DEFAULT FALSE;   -- send to factoring by itself
ALTER TABLE load_extras ADD COLUMN IF NOT EXISTS factored_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS load_extras_pay_week ON load_extras (pay_week) WHERE pay_week IS NOT NULL;

-- v5.3.22: a stop's PO / reference # and phone (printed on our RC and BOL)
ALTER TABLE stops ADD COLUMN IF NOT EXISTS po_ref TEXT;
ALTER TABLE stops ADD COLUMN IF NOT EXISTS phone  TEXT;


-- v5.4.0 (owner, 11/24): brokers - MC # (OTR needs it), DOT, address; every load with that broker name belongs to it
CREATE OR REPLACE FUNCTION broker_key(n TEXT) RETURNS TEXT LANGUAGE sql IMMUTABLE AS $$
  SELECT NULLIF(regexp_replace(regexp_replace(
           btrim(regexp_replace(regexp_replace(upper(coalesce(n, '')), '[^A-Z0-9]+', ' ', 'g'), '\s+', ' ', 'g')),
           ' (LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LP)$', ''),
           ' (LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LP)$', ''), '')
$$;
CREATE TABLE IF NOT EXISTS brokers (
    id             SERIAL PRIMARY KEY,
    name           TEXT NOT NULL,                -- as written on the loads
    name_key       TEXT NOT NULL UNIQUE,         -- broker_key(name): "Sample Brokerage, LLC" = "SAMPLE BROKERAGE"
    legal_name     TEXT,                         -- from FMCSA
    mc             TEXT,                         -- digits only
    dot            TEXT,
    address        TEXT,
    phone          TEXT,
    notes          TEXT,
    otr_status     TEXT,                         -- approved | call | not | unknown (OTR broker check)
    otr_message    TEXT,
    otr_checked_at TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO brokers (name, name_key)
SELECT DISTINCT ON (broker_key(broker_name)) btrim(broker_name), broker_key(broker_name)
  FROM loads WHERE broker_key(broker_name) IS NOT NULL
 ORDER BY broker_key(broker_name), id DESC
ON CONFLICT (name_key) DO NOTHING;
ALTER TABLE brokers ADD COLUMN IF NOT EXISTS otr_failed_at TIMESTAMPTZ;  -- v5.4.3: the last OTR broker check failed (asked again after an hour)
-- v5.4.5 (owner 11/30): "✓ Called OTR — OK" once per broker: counts for all its loads while OTR keeps saying Call Office;
-- cleared when OTR's answer (or the MC) changes
ALTER TABLE brokers ADD COLUMN IF NOT EXISTS otr_call_ok_at   TIMESTAMPTZ;
ALTER TABLE brokers ADD COLUMN IF NOT EXISTS otr_call_ok_by   INT;
ALTER TABLE brokers ADD COLUMN IF NOT EXISTS otr_call_ok_note TEXT;
UPDATE brokers b SET otr_call_ok_at = m.otr_call_ok_at, otr_call_ok_by = m.otr_call_ok_by, otr_call_ok_note = m.otr_call_ok_note
  FROM (SELECT DISTINCT ON (broker_key(broker_name)) broker_key(broker_name) AS k, otr_call_ok_at, otr_call_ok_by, otr_call_ok_note
          FROM loads WHERE otr_call_ok_at IS NOT NULL AND broker_key(broker_name) IS NOT NULL
         ORDER BY broker_key(broker_name), otr_call_ok_at DESC) m
 WHERE b.name_key = m.k AND b.otr_call_ok_at IS NULL AND b.otr_status = 'call';
UPDATE loads SET otr_call_ok_at = NULL, otr_call_ok_by = NULL, otr_call_ok_note = NULL WHERE otr_call_ok_at IS NOT NULL;

-- v5.4.0: what was sent to OTR - one row per file (so a file is never sent twice), and every call's answer
CREATE TABLE IF NOT EXISTS otr_docs (
    id         SERIAL PRIMARY KEY,
    load_id    INTEGER NOT NULL REFERENCES loads(id) ON DELETE CASCADE,
    env        TEXT NOT NULL,
    file_key   TEXT NOT NULL,                    -- rc | bol:<id> | doc:<id>
    label      TEXT,
    doc_type   INTEGER,                          -- OTR InvoiceDocTypes: 1 POD, 3 rate con, 7 other
    sent_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_by    INTEGER,
    UNIQUE (load_id, env, file_key)
);
CREATE TABLE IF NOT EXISTS otr_log (
    id        BIGSERIAL PRIMARY KEY,
    at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    load_id   INTEGER,
    env       TEXT,
    action    TEXT NOT NULL,                     -- token | broker | create | search | upload | test
    status    INTEGER,                           -- HTTP status (NULL = no answer)
    ok        BOOLEAN NOT NULL DEFAULT FALSE,
    sent      JSONB,                             -- what was sent (never the password, the key or the token)
    answer    TEXT,                              -- OTR's answer (first 2000 characters)
    by_user   INTEGER
);
CREATE INDEX IF NOT EXISTS otr_log_load ON otr_log (load_id, at);

-- v5.4.2 (owner, 11/28): work done in the background (sending settlements) - who started it, how far it got, what happened.
-- The page doesn't wait; the person who started it gets a notice when it's done (or that it stopped: a restart).
CREATE TABLE IF NOT EXISTS bg_jobs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,                  -- settlements
    user_id     INTEGER,
    title       TEXT NOT NULL,                  -- "Sending 5 checks · week of 11/16"
    week        DATE,
    ids         INTEGER[] NOT NULL DEFAULT '{}', -- driver ids
    total       INTEGER NOT NULL DEFAULT 0,
    n_done      INTEGER NOT NULL DEFAULT 0,
    results     JSONB NOT NULL DEFAULT '[]',   -- [{id, name, ok, text}]
    state       TEXT NOT NULL DEFAULT 'running', -- running | done | stopped
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    seen_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS bg_jobs_user ON bg_jobs (user_id, started_at DESC);
