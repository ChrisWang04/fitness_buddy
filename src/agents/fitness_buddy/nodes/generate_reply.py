"""Generate reply node — creates the conversational, user-facing response.

Reference: https://github.com/Victoria824/FounderBuddy/blob/main/src/agents/founder_buddy/nodes/generate_reply.py

This node is the "for the human" half of the turn:
  1. Reads the context_packet the router loaded (shared rules + current section prompt).
  2. Builds the model input the way the reference does — system prompt, a progress
     note, a "new section" instruction when the section has no saved content yet,
     then the recent conversation.
  3. Calls the LLM (streaming) with that message list.
  4. Returns the AI reply as a message.

CRASH-AVOIDANCE (why the memory_updater→router loop is safe): the message list
passed to the model must NEVER end on an assistant message — Anthropic Sonnet
rejects that as an unsupported "assistant prefill". On a loop-back the raw
history ends with the reply we just generated, so we strip any TRAILING
AIMessage(s) before sending. The list then ends on the user's message (or a
SystemMessage), and the loop can emit the next section's opener the same turn.

The paired generate_decision node is the "for the machine" half — it turns the
same exchange into a structured routing decision.
"""

import logging
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from core.llm import get_model

from ..enums import SectionID, SectionStatus
from ..models import FitnessBuddyState
from ..prompts import get_section_template
from ..sections.base_prompt import BASE_RULES

logger = logging.getLogger(__name__)


def _text(content) -> str:
    """Message content may be a plain string or a list of content blocks."""
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict)).strip()
    return (content or "").strip()


def _strip_trailing_ai(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Return messages with any trailing assistant message(s) removed, so the
    list handed to the model never ends on an AIMessage (prefill-safe)."""
    end = len(messages)
    while end > 0 and isinstance(messages[end - 1], AIMessage):
        end -= 1
    return list(messages[:end])


async def generate_reply_node(state: FitnessBuddyState, config: RunnableConfig) -> dict:
    """Generate a conversational reply for the current section."""
    packet = state.get("context_packet")
    system_prompt = packet.system_prompt if packet else BASE_RULES

    messages: list[BaseMessage] = [SystemMessage(content=system_prompt)]

    # Progress note + a "new section" instruction (only when the current section
    # has no saved content yet), mirroring the reference. This keeps the model
    # anchored to the current section and, on a loop-back into a freshly-entered
    # section, makes it open that section instead of continuing the previous one.
    current = state.get("current_section", list(SectionID)[0])
    if not isinstance(current, SectionID):
        try:
            current = SectionID(current)
        except (ValueError, TypeError):
            current = list(SectionID)[0]
    section_states = state.get("section_states", {})

    completed = [
        get_section_template(SectionID(sid)).name
        for sid, st in section_states.items()
        if st.status == SectionStatus.DONE
    ]
    progress = (
        "\n\nSYSTEM STATUS:\n"
        f"- Total sections: {len(list(SectionID))}\n"
        f"- Completed: {len(completed)} sections"
        + (f" ({', '.join(completed)})" if completed else "")
        + f"\n- Currently working on: {get_section_template(current).name}\n"
    )
    messages.append(SystemMessage(content=progress))

    section_state = section_states.get(current.value)
    if not section_state or not section_state.content:
        instruction = (
            f"IMPORTANT: You are now in the {current.value} section — a NEW section "
            "with no content yet. Follow this section's prompt to open it. Do NOT "
            "reference or restate content from previous sections."
        )
        if state.get("turn_reply_id"):
            # Loop-back opener: the reply just before this, in the same turn, already
            # acknowledged the user's answer. Acknowledging it again reads as a
            # duplicate ("Perfect, got it." / "Great, I've got all that noted!").
            # Not applied on a fresh user turn, which still needs a response.
            instruction += (
                " The message right before this one already acknowledged their last "
                "answer, so don't thank or acknowledge it again: open this section directly."
            )
        messages.append(SystemMessage(content=instruction))

    # Recent conversation, with any trailing assistant message(s) stripped so the
    # model input never ends on an AIMessage (the loop-back crash fix).
    messages.extend(_strip_trailing_ai(state.get("messages", [])))

    # get_model() returns the configured chat model with streaming=True, so tokens
    # stream out over the /stream endpoint automatically.
    model = get_model()
    response = await model.ainvoke(messages, config)

    logger.info("generate_reply | section=%s", current.value)

    # Second reply in the same turn (the loop-back opener for a newly entered
    # section): fold it into the turn's first reply instead of adding a second
    # message, so each user turn gets exactly one assistant message. Returning a
    # message with an existing id makes add_messages replace it in place. The
    # client already streamed both, separated by a blank line, so the merged text
    # matches what was shown.
    reply_id = state.get("turn_reply_id")
    if reply_id:
        first = next(
            (m for m in reversed(state.get("messages", [])) if getattr(m, "id", None) == reply_id),
            None,
        )
        if first is not None:
            merged = AIMessage(
                content=f"{_text(first.content)}\n\n{_text(response.content)}", id=reply_id
            )
            return {"messages": [merged], "loop_back_opener": True, "awaiting_user_input": True}
        # Can't find it (shouldn't happen): keep the opener rather than lose it.
        return {"messages": [response], "loop_back_opener": True, "awaiting_user_input": True}

    if not response.id:
        response.id = str(uuid4())  # add_messages would assign one we couldn't track
    return {
        "messages": [response],
        "turn_reply_id": response.id,
        "loop_back_opener": False,
        "awaiting_user_input": True,
    }
