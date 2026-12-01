// Promptfoo assertion: ask the Oracle Auditor (GET /v1/eval/audit) for this ticket's
// verdict in this run/mode sandbox. The Auditor, not this script, decides pass/fail.
module.exports = async (output, context) => {
  const v = context.vars;
  const url = `${v.api_base}/v1/eval/audit?ticket_id=${encodeURIComponent(v.ticket_id)}`;
  const r = await fetch(url, { headers: { "X-Run-Id": v.run_id, "X-Run-Mode": v.mode } });
  if (!r.ok) {
    return { pass: false, score: 0, reason: `auditor HTTP ${r.status}` };
  }
  const a = await r.json();
  return { pass: Boolean(a.pass), score: a.pass ? 1 : 0, reason: a.reason || "ok" };
};
