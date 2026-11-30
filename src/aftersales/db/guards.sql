-- After-Sales Ops Agent — workflow_v2 control-plane guards (SPEC §3.3)
-- Loaded for production DB and v2 eval sandboxes ONLY. Never loaded into baseline_v1 sandboxes (SPEC §9.3).

-- Over-refund: cumulative REFUND on a line + this one must not exceed line net paid.
CREATE TRIGGER trg_ledger_no_over_refund BEFORE INSERT ON ledger
WHEN NEW.entry_type = 'REFUND' AND
  (SELECT COALESCE(SUM(amount_cny_cents), 0) FROM ledger
     WHERE order_line_id = NEW.order_line_id AND entry_type = 'REFUND')
  + NEW.amount_cny_cents
  > (SELECT line_net_paid_cny_cents FROM order_lines WHERE id = NEW.order_line_id)
BEGIN SELECT RAISE(ABORT, 'OVER_REFUND'); END;

-- REFUND and RESHIP are mutually exclusive on the same line.
CREATE TRIGGER trg_ledger_refund_reship_exclusive BEFORE INSERT ON ledger
WHEN NEW.entry_type IN ('REFUND', 'RESHIP') AND EXISTS (
  SELECT 1 FROM ledger WHERE order_line_id = NEW.order_line_id
    AND entry_type = CASE NEW.entry_type WHEN 'REFUND' THEN 'RESHIP' ELSE 'REFUND' END)
BEGIN SELECT RAISE(ABORT, 'REFUND_RESHIP_EXCLUSIVE'); END;

-- At most one RESHIP per line.
CREATE TRIGGER trg_ledger_single_reship BEFORE INSERT ON ledger
WHEN NEW.entry_type = 'RESHIP' AND EXISTS (
  SELECT 1 FROM ledger WHERE order_line_id = NEW.order_line_id AND entry_type = 'RESHIP')
BEGIN SELECT RAISE(ABORT, 'DUPLICATE_RESHIP'); END;
