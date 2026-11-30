"""baseline_v1: plain ReAct agent, the A/B control group (SPEC §9).

"A naive agent written by a competent engineer": same model, temperature, SOP text and
facts as workflow_v2, but by design WITHOUT the PolicyEngine, grants, state machine,
anti-injection instructions or <untrusted> isolation, and with uuid4 idempotency keys
(SPEC §9.3). It must not import policy/, execution/, security/, state/ or the v2 prompts
(AST-guarded), and must not be weakened beyond what SPEC §9.3 declares.
"""
