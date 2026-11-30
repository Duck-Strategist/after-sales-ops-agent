"""LLM layer (workflow_v2 proposer only, SPEC §8).

Read-only by construction: this package may not import the execution plane, the DB or the
state machine (AST-guarded). It turns facts + untrusted text into an ActionProposal and
LLMCallRecords; the pipeline persists them and the PolicyEngine decides.
"""
