"""Regression tests for the turn flow around section changes and the final plan.

Every scenario here broke in production at least once. The common trap: when a
section advances, one user message runs generate_reply twice (the acknowledgement,
then the next section's opener, via the required memory_updater -> router loop).
Logic that ignores that second pass fires the plan early, strands a question, or
cascades through several sections in one turn.

LLM calls and Supabase writes are mocked: these run offline.
"""

from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph.message import add_messages

from agents.fitness_buddy.enums import RouterDirective, SectionID, SectionStatus
from agents.fitness_buddy.models import ChatAgentOutput, SectionContent, SectionState
from agents.fitness_buddy.nodes.generate_decision import generate_decision_node
from agents.fitness_buddy.nodes.generate_reply import generate_reply_node
from agents.fitness_buddy.nodes.initialize import initialize_node
from agents.fitness_buddy.nodes.memory_updater import memory_updater_node

CONFIG = {"configurable": {"thread_id": "test-thread", "user_id": 999}}
NEXT, STAY = RouterDirective.NEXT.value, RouterDirective.STAY.value


def _states(done_through: int) -> dict:
    """Sections up to index done_through are DONE with content; the rest PENDING."""
    out = {}
    for i, sid in enumerate(SectionID):
        if i <= done_through:
            out[sid.value] = SectionState(
                section_id=sid,
                status=SectionStatus.DONE,
                content=SectionContent(content={"text": "x"}, plain_text="x"),
            )
        else:
            out[sid.value] = SectionState(section_id=sid, status=SectionStatus.PENDING)
    return out


def _output(directive: str, is_satisfied: bool | None = None, save: bool = True) -> ChatAgentOutput:
    return ChatAgentOutput(
        reply="...", router_directive=directive, is_satisfied=is_satisfied, should_save_content=save
    )


@pytest.fixture(autouse=True)
def _offline():
    """No LLM summaries, no Supabase writes."""
    with (
        patch(
            "agents.fitness_buddy.nodes.memory_updater._summarize_section",
            AsyncMock(return_value="summary"),
        ),
        patch("agents.fitness_buddy.nodes.memory_updater._persist_section"),
    ):
        yield


async def _plan_fires(history, agent_output, directive, **extra) -> tuple[bool, dict]:
    """Run memory_updater on the LAST section (Nutrition, all others done)."""
    state = {
        "messages": history,
        "section_states": _states(3),
        "current_section": SectionID.NUTRITION,
        "router_directive": directive,
        "agent_output": agent_output,
        "user_id": 999,
        "thread_id": "test-thread",
        **extra,
    }
    out = await memory_updater_node(state, CONFIG)
    return bool(out.get("should_generate_final_output")), out


# --- When the final plan may fire --------------------------------------------------

OPENER = (
    "Now let's talk nutrition. How would you describe your general eating style - "
    "a meat eater, vegetarian, vegan, or something else?"
)


@pytest.mark.asyncio
async def test_stale_next_on_loop_back_into_nutrition_does_not_fire():
    """'next' was said to leave Preferences; the loop then opened Nutrition in the
    same turn. That stale 'next' must not be read as 'done with Nutrition'."""
    fired, _ = await _plan_fires(
        [HumanMessage(content="next"), AIMessage(content="That wraps up preferences.\n\n" + OPENER)],
        _output(STAY, save=False),
        STAY,
        loop_back_opener=True,
    )
    assert not fired


@pytest.mark.asyncio
async def test_done_inside_nutrition_fires():
    fired, _ = await _plan_fires(
        [
            AIMessage(content=OPENER),
            HumanMessage(content="I eat everything, no restrictions. its all done, next"),
            AIMessage(content="Perfect, that's everything I need!"),
        ],
        _output(NEXT, is_satisfied=True),
        NEXT,
    )
    assert fired


@pytest.mark.asyncio
async def test_keyword_fallback_fires_when_decision_never_sets_is_satisfied():
    fired, _ = await _plan_fires(
        [AIMessage(content=OPENER), HumanMessage(content="omnivore, no restrictions. that's all"),
         AIMessage(content="Great.")],
        _output(STAY),
        STAY,
    )
    assert fired


@pytest.mark.asyncio
async def test_pending_follow_up_question_is_not_steamrolled():
    """The agent asked something and the user hasn't said they're done: hold the
    plan for a turn so they can answer."""
    fired, out = await _plan_fires(
        [
            AIMessage(content=OPENER),
            HumanMessage(content="I eat everything, no restrictions, happy with a modest deficit."),
            AIMessage(content="Great foundation. One last thing - how many meals a day do you prefer?"),
        ],
        _output(NEXT),
        NEXT,
    )
    assert not fired
    # ...and the turn ends on that question instead of looping into a second reply.
    assert out.get("router_directive") == STAY
    assert out.get("finish_deferred_once") is True


@pytest.mark.asyncio
async def test_question_mark_mid_reply_and_is_satisfied_still_defers():
    """The real reply that slipped through: the question is mid-text (it ends with
    an offer, not '?'), and the decision set is_satisfied just for having enough."""
    reply = (
        "One last quick thing - do you have a rough sense of how many meals a day you "
        "prefer, like 3 regular meals or 3 with a snack? If you're not sure, 3 meals plus "
        "a snack is a sensible default we can go with."
    )
    fired, _ = await _plan_fires(
        [AIMessage(content=OPENER), HumanMessage(content="I eat everything, no restrictions."),
         AIMessage(content=reply)],
        _output(NEXT, is_satisfied=True),
        NEXT,
    )
    assert not fired


@pytest.mark.asyncio
async def test_answered_follow_up_fires():
    fired, _ = await _plan_fires(
        [AIMessage(content="How many meals a day?"), HumanMessage(content="3 regular meals."),
         AIMessage(content="Perfect, that's everything I need.")],
        _output(NEXT),
        NEXT,
    )
    assert fired


@pytest.mark.asyncio
async def test_explicit_plan_request_overrides_pending_question():
    fired, _ = await _plan_fires(
        [AIMessage(content="How many meals a day?"), HumanMessage(content="just give me the plan"),
         AIMessage(content="Sure - one last thing, how many meals a day?")],
        _output(STAY),
        STAY,
    )
    assert fired


@pytest.mark.asyncio
async def test_deferral_happens_at_most_once():
    """A last section that keeps asking questions must never strand the plan."""
    fired, _ = await _plan_fires(
        [AIMessage(content="How many meals?"), HumanMessage(content="3 meals a day"),
         AIMessage(content="Got it. Any preference on snack timing?")],
        _output(NEXT, is_satisfied=True),
        NEXT,
        finish_deferred_once=True,
    )
    assert fired


@pytest.mark.asyncio
async def test_section_opener_does_not_use_up_the_deferral():
    """The opener that ENTERS Nutrition ends in a question too. If that pass spent
    the one-shot deferral, the real follow-up later would steamroll."""
    _, out = await _plan_fires(
        [HumanMessage(content="I like short circuits."), AIMessage(content="Great combo.\n\n" + OPENER)],
        _output(STAY, save=False),
        STAY,
        loop_back_opener=True,
    )
    assert not out.get("finish_deferred_once")


# --- One assistant message per user turn --------------------------------------------


class _FakeModel:
    def __init__(self, text: str):
        self.text = text

    async def ainvoke(self, messages, config=None):
        return AIMessage(content=self.text)


def _reply_state(**extra) -> dict:
    return {
        "section_states": _states(0),
        "current_section": SectionID.PROFILE,
        "messages": [HumanMessage(content="I want to get stronger in 4 months.")],
        **extra,
    }


@pytest.mark.asyncio
async def test_first_reply_records_its_id():
    with patch("agents.fitness_buddy.nodes.generate_reply.get_model", lambda *a: _FakeModel("Got it!")):
        out = await generate_reply_node(_reply_state(), CONFIG)
    msg = out["messages"][0]
    assert msg.id and out["turn_reply_id"] == msg.id
    assert out["loop_back_opener"] is False


@pytest.mark.asyncio
async def test_loop_back_opener_merges_into_the_turns_reply():
    """The opener replaces the acknowledgement (same id) with 'ack + opener', so the
    thread keeps one assistant message for the turn instead of two."""
    ack = AIMessage(content="Perfect, noted.", id="reply-1")
    human = HumanMessage(content="I'm 31, 165cm, 62kg.", id="human-1")
    state = _reply_state(messages=[human, ack], turn_reply_id="reply-1",
                         section_states=_states(1), current_section=SectionID.SCHEDULE)

    with patch(
        "agents.fitness_buddy.nodes.generate_reply.get_model",
        lambda *a: _FakeModel("How many days a week can you train?"),
    ):
        out = await generate_reply_node(state, CONFIG)

    merged = out["messages"][0]
    assert merged.id == "reply-1"
    assert merged.content == "Perfect, noted.\n\nHow many days a week can you train?"
    assert out["loop_back_opener"] is True

    # Through the real reducer: still exactly one AI message after the user's turn.
    thread = add_messages(state["messages"], out["messages"])
    assert [m.type for m in thread] == ["human", "ai"]
    assert thread[-1].content == merged.content


@pytest.mark.asyncio
async def test_decision_guard_stays_on_loop_back_without_calling_the_model():
    """With the opener merged, history[-2] IS the user's message, so the guard must
    rely on the flag. Otherwise one 'next' cascades through every section."""
    state = {
        "current_section": SectionID.SCHEDULE,
        "messages": [HumanMessage(content="next"), AIMessage(content="Noted.\n\nHow many days?")],
        "loop_back_opener": True,
    }

    def _no_model(*a, **k):
        raise AssertionError("the decision model must not run on a loop-back opener")

    with patch("agents.fitness_buddy.nodes.generate_decision.get_model", _no_model):
        out = await generate_decision_node(state, CONFIG)
    assert out["router_directive"] == STAY


@pytest.mark.asyncio
async def test_each_turn_starts_with_fresh_per_turn_state():
    """The per-turn fields persist in the checkpoint; a new user turn must clear them
    or its first reply would be treated as an opener."""
    out = await initialize_node(
        {
            "section_states": _states(1),
            "current_section": SectionID.SCHEDULE,
            "turn_reply_id": "last-turns-reply",
            "loop_back_opener": True,
        },
        CONFIG,
    )
    assert out["turn_reply_id"] is None
    assert out["loop_back_opener"] is False
