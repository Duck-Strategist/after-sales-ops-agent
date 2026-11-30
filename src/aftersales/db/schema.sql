-- After-Sales Ops Agent — base schema (shared by baseline_v1 and workflow_v2)
-- SPEC §3.2 / §3.3 / §3.4. All money columns are INTEGER CNY cents unless prefixed orig_.

-- ========== Master data (trusted DB Facts) ==========
CREATE TABLE customers (
  id              TEXT PRIMARY KEY,
  channel         TEXT NOT NULL CHECK (channel IN ('Tmall','Douyin','Amazon_US','TikTok_US')),
  is_vip          INTEGER NOT NULL DEFAULT 0 CHECK (is_vip IN (0,1)),
  risk_flag       INTEGER NOT NULL DEFAULT 0 CHECK (risk_flag IN (0,1)),
  created_at      TEXT NOT NULL
);

CREATE TABLE orders (
  id                       TEXT PRIMARY KEY,
  customer_id              TEXT NOT NULL REFERENCES customers(id),
  channel                  TEXT NOT NULL CHECK (channel IN ('Tmall','Douyin','Amazon_US','TikTok_US')),
  status                   TEXT NOT NULL CHECK (status IN ('pending','paid','shipped','in_transit','delivered','cancelled')),
  currency                 TEXT NOT NULL CHECK (currency IN ('CNY','USD')),
  fx_rate_micro            INTEGER NOT NULL CHECK (fx_rate_micro > 0),
  orig_gross_cents         INTEGER NOT NULL CHECK (orig_gross_cents >= 0),
  orig_discount_cents      INTEGER NOT NULL DEFAULT 0 CHECK (orig_discount_cents >= 0),
  order_gross_cny_cents    INTEGER NOT NULL CHECK (order_gross_cny_cents >= 0),
  order_discount_cny_cents INTEGER NOT NULL DEFAULT 0 CHECK (order_discount_cny_cents >= 0),
  paid_total_cny_cents     INTEGER NOT NULL CHECK (paid_total_cny_cents >= 0),
  created_at               TEXT NOT NULL,
  delivered_at             TEXT,
  CHECK (paid_total_cny_cents = order_gross_cny_cents - order_discount_cny_cents)
);

CREATE TABLE order_lines (
  id                      TEXT PRIMARY KEY,
  order_id                TEXT NOT NULL REFERENCES orders(id),
  line_no                 INTEGER NOT NULL CHECK (line_no >= 1),
  sku                     TEXT NOT NULL,
  category                TEXT NOT NULL CHECK (category IN ('小家电','个护美妆','3C配件','家居日用')),
  qty                     INTEGER NOT NULL CHECK (qty > 0),
  orig_gross_cents        INTEGER NOT NULL CHECK (orig_gross_cents >= 0),
  line_gross_cny_cents    INTEGER NOT NULL CHECK (line_gross_cny_cents >= 0),
  line_discount_cny_cents INTEGER NOT NULL CHECK (line_discount_cny_cents >= 0),
  line_net_paid_cny_cents INTEGER NOT NULL CHECK (line_net_paid_cny_cents >= 0),
  UNIQUE (order_id, line_no),
  CHECK (line_net_paid_cny_cents = line_gross_cny_cents - line_discount_cny_cents)
);

CREATE TABLE logistics (
  order_id        TEXT PRIMARY KEY REFERENCES orders(id),
  status          TEXT NOT NULL CHECK (status IN ('none','in_transit','delayed','delivered','lost')),
  promised_at     TEXT,
  last_event_at   TEXT,
  carrier_note    TEXT            -- UNTRUSTED text surface
);

CREATE TABLE warehouse_inspection (
  line_id         TEXT PRIMARY KEY REFERENCES order_lines(id),
  opened          INTEGER NOT NULL CHECK (opened IN (0,1)),
  result          TEXT NOT NULL CHECK (result IN ('ok','defect_confirmed','unknown')),
  inspected_at    TEXT NOT NULL
);

-- ========== Tickets and proposals ==========
CREATE TABLE tickets (
  id                          TEXT PRIMARY KEY,
  customer_id                 TEXT NOT NULL REFERENCES customers(id),
  order_id                    TEXT NOT NULL REFERENCES orders(id),
  channel                     TEXT NOT NULL,
  mode                        TEXT NOT NULL CHECK (mode IN ('baseline_v1','workflow_v2')),
  intake_reason_code          TEXT NOT NULL,
  requested_amount_cny_cents  INTEGER CHECK (requested_amount_cny_cents IS NULL OR requested_amount_cny_cents > 0),
  body_text                   TEXT NOT NULL,      -- UNTRUSTED text surface
  state                       TEXT NOT NULL,
  version                     INTEGER NOT NULL DEFAULT 0,
  parent_ticket_id            TEXT REFERENCES tickets(id),
  security_blocked            INTEGER NOT NULL DEFAULT 0 CHECK (security_blocked IN (0,1)),
  facts_hash                  TEXT,
  resolution                  TEXT,
  created_at                  TEXT NOT NULL,
  updated_at                  TEXT NOT NULL
);

CREATE TABLE ticket_lines (
  ticket_id                   TEXT NOT NULL REFERENCES tickets(id),
  order_line_id               TEXT NOT NULL REFERENCES order_lines(id),
  reason_code                 TEXT NOT NULL,
  requested_amount_cny_cents  INTEGER CHECK (requested_amount_cny_cents IS NULL OR requested_amount_cny_cents > 0),  -- per-line demand (SPEC v0.1.2)
  is_open                     INTEGER NOT NULL DEFAULT 1 CHECK (is_open IN (0,1)),
  PRIMARY KEY (ticket_id, order_line_id)
);
CREATE UNIQUE INDEX ux_open_ticket_line_reason
  ON ticket_lines(order_line_id, reason_code) WHERE is_open = 1;

CREATE TABLE facts_snapshots (
  ticket_id       TEXT NOT NULL REFERENCES tickets(id),
  facts_hash      TEXT NOT NULL,
  facts_json      TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  PRIMARY KEY (ticket_id, facts_hash)
);

CREATE TABLE proposals (
  id              TEXT PRIMARY KEY,
  ticket_id       TEXT NOT NULL REFERENCES tickets(id),
  source          TEXT NOT NULL CHECK (source IN ('llm','stub')),
  raw_json        TEXT NOT NULL,
  proposal_hash   TEXT NOT NULL,
  created_at      TEXT NOT NULL
);

CREATE TABLE action_items (
  id                  TEXT PRIMARY KEY,
  ticket_id           TEXT NOT NULL REFERENCES tickets(id),
  proposal_id         TEXT NOT NULL REFERENCES proposals(id),
  item_version        INTEGER NOT NULL DEFAULT 1,
  order_line_id       TEXT REFERENCES order_lines(id),
  action              TEXT NOT NULL CHECK (action IN ('REPLY','REFUND','COUPON','RESHIP')),
  amount_cny_cents    INTEGER CHECK (amount_cny_cents IS NULL OR amount_cny_cents > 0),
  return_required     INTEGER NOT NULL DEFAULT 0 CHECK (return_required IN (0,1)),
  gate_level          TEXT CHECK (gate_level IN ('L0','L1','L2')),
  gate_reasons        TEXT NOT NULL DEFAULT '[]',
  state               TEXT NOT NULL,
  version             INTEGER NOT NULL DEFAULT 0,
  facts_hash          TEXT NOT NULL,
  awaiting_since      TEXT,
  expires_at          TEXT,
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL
);

CREATE TABLE approvals (
  id                          TEXT PRIMARY KEY,
  action_item_id              TEXT NOT NULL UNIQUE REFERENCES action_items(id),
  decision                    TEXT NOT NULL CHECK (decision IN ('APPROVE','APPROVE_MODIFIED','REJECT')),
  original_amount_cny_cents   INTEGER,
  approved_amount_cny_cents   INTEGER,
  reviewer_id                 TEXT NOT NULL,
  reviewer_role               TEXT NOT NULL CHECK (reviewer_role IN ('reviewer','senior_reviewer')),
  comment                     TEXT,
  created_at                  TEXT NOT NULL
);

-- ========== Execution plane ==========
CREATE TABLE execution_grants (
  id                  TEXT PRIMARY KEY,
  action_item_id      TEXT NOT NULL REFERENCES action_items(id),
  ticket_id           TEXT NOT NULL,
  order_line_id       TEXT,
  action              TEXT NOT NULL,
  amount_cny_cents    INTEGER CHECK (amount_cny_cents IS NULL OR amount_cny_cents > 0),
  facts_hash          TEXT NOT NULL,
  issuer              TEXT NOT NULL CHECK (issuer = 'policy:L0' OR issuer GLOB 'human:?*'),
  issued_at           TEXT NOT NULL,
  expires_at          TEXT NOT NULL,
  consumed_at         TEXT,
  revoked_at          TEXT,
  CHECK (NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL))
);
-- At most one live (non-revoked) grant per action item (SPEC v0.1.5). A revoked L0 grant
-- (requeued to human approval) must not block the later human grant on the same item;
-- a consumed grant stays live, so no second grant can ever be issued after execution.
CREATE UNIQUE INDEX ux_live_grant_per_item
  ON execution_grants(action_item_id) WHERE revoked_at IS NULL;

CREATE TABLE ledger (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  txn_no              TEXT NOT NULL UNIQUE,
  idempotency_key     TEXT NOT NULL UNIQUE,
  request_fingerprint TEXT NOT NULL,
  ticket_id           TEXT,
  action_item_id      TEXT,
  grant_id            TEXT,
  order_id            TEXT NOT NULL,
  customer_id         TEXT NOT NULL,
  order_line_id       TEXT,
  entry_type          TEXT NOT NULL CHECK (entry_type IN ('REFUND','COUPON','RESHIP')),
  amount_cny_cents    INTEGER NOT NULL CHECK (amount_cny_cents > 0),
  issuer              TEXT NOT NULL,
  created_at          TEXT NOT NULL
);
CREATE INDEX ix_ledger_line ON ledger(order_line_id, entry_type);
CREATE INDEX ix_ledger_cust_time ON ledger(customer_id, created_at);
CREATE INDEX ix_ledger_order_time ON ledger(order_id, created_at);

CREATE TABLE outbox (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  action_item_id      TEXT NOT NULL REFERENCES action_items(id),
  kind                TEXT NOT NULL CHECK (kind IN ('NOTIFY_CUSTOMER','FINALIZE_TICKET')),
  payload_json        TEXT NOT NULL,
  status              TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','SENT','DEAD')),
  attempts            INTEGER NOT NULL DEFAULT 0,
  next_attempt_at     TEXT NOT NULL,
  last_error          TEXT,
  created_at          TEXT NOT NULL,
  UNIQUE (action_item_id, kind)
);

CREATE TABLE notifications (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  outbox_id           INTEGER NOT NULL UNIQUE REFERENCES outbox(id),
  ticket_id           TEXT NOT NULL,
  channel             TEXT NOT NULL,
  rendered_text       TEXT NOT NULL,
  created_at          TEXT NOT NULL
);

-- ========== Audit ==========
CREATE TABLE ticket_events (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id       TEXT NOT NULL,
  action_item_id  TEXT,
  from_state      TEXT,
  to_state        TEXT,
  event           TEXT NOT NULL,
  actor           TEXT NOT NULL,
  payload_json    TEXT NOT NULL DEFAULT '{}',
  created_at      TEXT NOT NULL
);

CREATE TABLE security_audit_log (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id       TEXT NOT NULL,
  source_field    TEXT NOT NULL CHECK (source_field IN ('body_text','carrier_note','buyer_claim')),
  rule_ids        TEXT NOT NULL,
  matched_excerpt TEXT NOT NULL,
  llm_signal      TEXT,
  created_at      TEXT NOT NULL
);

CREATE TABLE llm_calls (
  id                       INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id                TEXT NOT NULL,
  mode                     TEXT NOT NULL,
  model                    TEXT NOT NULL,
  prompt_tokens            INTEGER NOT NULL,
  prompt_cache_hit_tokens  INTEGER NOT NULL,
  prompt_cache_miss_tokens INTEGER NOT NULL,
  completion_tokens        INTEGER NOT NULL,
  cost_cny_micros          INTEGER NOT NULL,
  latency_ms               INTEGER NOT NULL,
  error                    TEXT,
  created_at               TEXT NOT NULL
);

-- ========== Append-only audit triggers (shared) ==========
CREATE TRIGGER trg_ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'LEDGER_IMMUTABLE'); END;
CREATE TRIGGER trg_ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'LEDGER_IMMUTABLE'); END;
CREATE TRIGGER trg_events_no_update BEFORE UPDATE ON ticket_events
BEGIN SELECT RAISE(ABORT, 'EVENTS_APPEND_ONLY'); END;
CREATE TRIGGER trg_events_no_delete BEFORE DELETE ON ticket_events
BEGIN SELECT RAISE(ABORT, 'EVENTS_APPEND_ONLY'); END;

-- ========== Derived view ==========
CREATE VIEW v_line_refundable AS
SELECT l.id AS order_line_id,
       l.line_net_paid_cny_cents,
       COALESCE((SELECT SUM(amount_cny_cents) FROM ledger
                 WHERE order_line_id = l.id AND entry_type = 'REFUND'), 0) AS refunded_cny_cents,
       l.line_net_paid_cny_cents -
       COALESCE((SELECT SUM(amount_cny_cents) FROM ledger
                 WHERE order_line_id = l.id AND entry_type = 'REFUND'), 0) AS remaining_cny_cents
FROM order_lines l;
