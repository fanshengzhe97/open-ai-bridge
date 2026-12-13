"""Client envelopes only. Inline tag examples in a visible answer are ordinary text."""
import re

PRIVATE_ENVELOPE = re.compile(
    r"^\s*(?:</?(?:environment_context|user_instructions|system(?:_message)?|developer|"
    r"turn_aborted|subagent_notification|context|instructions|additional_metadata|"
    r"app-context|response-annotations|send_user_message_question_reply|"
    r"think(?:ing)?|reasoning|private_reasoning|tool_(?:call|result)s?|ai_bridge_context)\b|"
    r"# AGENTS\.md instructions for |# Response annotations:|Message Type: |<\|)",
    re.I,
)
