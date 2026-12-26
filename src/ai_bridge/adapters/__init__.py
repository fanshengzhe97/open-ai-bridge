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


def answer_shape(record, desktop):
    """True for a recognized reply, False for a changed envelope, None for non-answers.

    Use the same wire check for diagnostics and delivery. Tool calls, empty
    waits and provisional output cannot prove or invalidate a final reply.
    """
    if desktop:
        if (record.get("type") != "PLANNER_RESPONSE" or record.get("tool_calls")
                or record.get("status") in ("CANCELED", "ERROR", "RUNNING") or record.get("error")):
            return None
        content = record.get("content")
        if not content or isinstance(content, str) and not content.strip():
            return None
        return record.get("source") == "MODEL" and record.get("status") == "DONE" and isinstance(content, str)
    item = record.get("payload")
    if (record.get("type") != "response_item" or not isinstance(item, dict)
            or item.get("type") != "message" or item.get("role") != "assistant"
            or item.get("phase") == "commentary" or item.get("tool_calls")
            or item.get("status") in ("in_progress", "incomplete", "cancelled", "failed")):
        return None
    content = item.get("content")
    if (item.get("phase") != "final_answer" or item.get("status", "completed") != "completed"
            or not isinstance(content, list) or not content):
        return False
    texts = []
    for part in content:
        if not isinstance(part, dict):
            return False
        if part.get("type") == "output_text":
            if not isinstance(part.get("text"), str):
                return False
            texts.append(part["text"])
        elif part.get("text") and part.get("type") != "reasoning":
            # A new text block can retract the preceding, otherwise valid one.
            return False
    if not texts:
        return False
    return True if any(t.strip() for t in texts) else None
