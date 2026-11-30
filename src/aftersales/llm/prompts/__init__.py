"""Versioned workflow_v2 prompt templates (SPEC §8.3). Changes are logged in SPEC §0."""

from aftersales.llm.prompts.proposer_v1 import PROMPT_VERSION, build_messages, escape_untrusted

__all__ = ["PROMPT_VERSION", "build_messages", "escape_untrusted"]
