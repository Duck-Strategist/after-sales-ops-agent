"""Execution plane (SPEC §7): grants, idempotent ledger, executor.

Nothing outside this package and the approval/state layers may issue grants or write the
ledger. The LLM layer must never import this package (AST-enforced).
"""
