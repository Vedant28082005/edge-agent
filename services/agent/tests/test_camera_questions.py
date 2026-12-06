"""Camera questions from the chat (S15 camera bug): a describe/"what's in <room>" question goes to the camera, a changed frame is
never answered from memory, and the person question the node sees is the one presence asks."""
from __future__ import annotations

import json

import pytest
from test_sched_nodes import ctx_for, make_sched, run, vclient, vnode  # noqa: F401
from test_sched_vision_snapshot import LIVING, LIVING_SCOPE, snap_short, snap_yesno, vsnap  # noqa: F401

from agent.sched.router import OPEN_Q, OTHER_Q, PRESENCE_Q, STRUCT_Q, classify

ROOMS = ("Living room",)
PRESENCE_QUESTION = "Is there a person visible in the image?"       # presence-node DEFAULT_QUESTION


# ----------------------------------------------------------------------------------------------- 3: routing to the camera
@pytest.mark.parametrize("text,kind", [
    ("describe what the living room camera sees right now", STRUCT_Q),
    ("describe the living room", STRUCT_Q),
    ("what's in the living room?", OPEN_Q),
    ("what is in the living room right now?", OPEN_Q),
    ("what is going on in the living room", OPEN_Q),
    ("what does the camera see?", OPEN_Q),
    ("who is in the living room?", PRESENCE_Q),
    ("is anyone in the living room?", PRESENCE_Q),
])
def test_camera_questions_are_perception_questions(text, kind):
    assert classify(text, ROOMS) == kind


@pytest.mark.parametrize("text", ["what's in my calendar?", "what's in the fridge", "describe my day", "what is in the kitchen?"])
def test_a_room_without_a_camera_or_a_non_camera_topic_is_not_a_camera_question(text):
    assert classify(text, ROOMS) == OTHER_Q


@pytest.mark.parametrize("text", [
    "describe what the living room camera sees right now",
    "describe the living room",
    "what's in the living room?",
    "what is going on in the living room",
    "what does the living room camera see?",
])
async def test_describe_questions_use_the_camera_not_the_planner(vnode, text):
    vnode.reply("/v1/vlm/snapshot", snap_short("A person standing near a sofa."))
    r, tr = await run(make_sched(vsnap(vnode)), ctx_for(text=text, scope=LIVING_SCOPE))
    assert r is not None, "fell through to the planner"
    assert tr.source == "vlm_short" and r.text == 'The camera view (unverified description): "A person standing near a sofa."'
    body = json.loads(vnode.calls[0]["body"])
    assert body["source_id"] == "livingroom" and body["mode"] == "short"


async def test_whats_in_my_calendar_never_reaches_the_camera(vnode):
    vnode.reply("/v1/vlm/snapshot", snap_short())
    r, _ = await run(make_sched(vsnap(vnode)), ctx_for(text="what's in my calendar?"))
    assert r is None and vnode.calls == []


async def test_guest_and_out_of_scope_still_get_no_camera_for_describe(vnode):
    from agent.scope import Scope
    vnode.reply("/v1/vlm/snapshot", snap_short())
    s = make_sched(vsnap(vnode))
    for role, scope in (("guest", LIVING_SCOPE), ("member", Scope(frozenset({"Kitchen"}), frozenset()))):
        r, _ = await run(s, ctx_for(role=role, scope=scope, text="describe what the living room camera sees right now"))
        assert r is None
    assert vnode.calls == []


# ----------------------------------------------------------------------------------------------- 1: no memory of a frame
async def test_the_next_camera_question_reflects_the_new_frame(vnode):
    """Same source, same wording, a different frame in between: the second answer is the new frame's. The agent keeps no
    answer or frame keyed by source or question, so every question is a fresh request to the node."""
    s = make_sched(vsnap(vnode))
    vnode.reply("/v1/vlm/snapshot", snap_yesno("no"))
    r1, _ = await run(s, ctx_for(text="is anyone in the living room?", scope=LIVING_SCOPE))
    vnode.reply("/v1/vlm/snapshot", snap_yesno("yes"))                    # the frame was swapped for one with a person
    r2, _ = await run(s, ctx_for(text="is anyone in the living room?", scope=LIVING_SCOPE))
    vnode.reply("/v1/vlm/snapshot", snap_short("A person on the sofa."))
    r3, _ = await run(s, ctx_for(text="describe what the living room camera sees right now", scope=LIVING_SCOPE))
    assert (r1.text, r2.text) == ("No.", "Yes.") and "person on the sofa" in r3.text
    assert [c["path"] for c in vnode.calls] == ["/v1/vlm/snapshot"] * 3


# ----------------------------------------------------------------------------------------------- 2: same question as presence
@pytest.mark.parametrize("text", ["is anyone in the living room?", "is there someone in the living room", "who is in the living room?",
                                  "is there a person in the living room?", "anybody in the living room?"])
async def test_person_questions_ask_the_node_the_presence_question(vnode, text):
    """Presence asks "Is there a person visible in the image?" of the same source; the chat sends that same question for
    "is anyone ...", so the two can no longer disagree because of wording."""
    vnode.reply("/v1/vlm/snapshot", snap_yesno("yes"))
    r, tr = await run(make_sched(vsnap(vnode)), ctx_for(text=text, scope=LIVING_SCOPE))
    body = json.loads(vnode.calls[0]["body"])
    assert body["mode"] == "yesno" and body["question"] == PRESENCE_QUESTION
    assert tr.source == "vlm_yesno" and r.text == "Yes."


async def test_other_presence_nouns_keep_their_own_wording(vnode):
    vnode.reply("/v1/vlm/snapshot", snap_yesno("no"))
    await run(make_sched(vsnap(vnode)), ctx_for(text="is there a dog in the living room?", scope=LIVING_SCOPE))
    assert json.loads(vnode.calls[0]["body"])["question"] == "is there a dog in the living room?"


# ----------------------------------------------------------------------------------------------- the VLM never sees the user's sentence
DESCRIBE_PROMPT = "Describe the image in one short sentence."


@pytest.mark.parametrize("text", [
    "describe what the living room camera sees right now",
    "describe the living room",
    "what's in the living room?",
    "what is going on in the living room",
    "what does the living room camera see?",
    "what do you see in the living room?",
])
async def test_describe_questions_send_the_fixed_prompt_never_the_user_text(vnode, text):
    """Live bug: the 2B VLM was given "describe what the living room camera sees right now" and answered the sentence ("I can't
    describe what the camera sees...") instead of the picture."""
    vnode.reply("/v1/vlm/snapshot", snap_short("A sofa and a lamp."))
    r, tr = await run(make_sched(vsnap(vnode)), ctx_for(text=text, scope=LIVING_SCOPE))
    body = json.loads(vnode.calls[0]["body"])
    assert body["mode"] == "short" and body["question"] == DESCRIBE_PROMPT
    assert text.lower() not in json.dumps(body).lower() and "camera" not in body["question"].lower()
    assert tr.source == "vlm_short" and r.text == 'The camera view (unverified description): "A sofa and a lamp."'


async def test_who_is_in_the_room_keeps_the_presence_question_and_a_short_fallback_describes(vnode):
    vnode.reply("/v1/vlm/snapshot", snap_yesno("yes"))
    await run(make_sched(vsnap(vnode)), ctx_for(text="who is in the living room?", scope=LIVING_SCOPE))
    assert json.loads(vnode.calls[0]["body"])["question"] == PRESENCE_QUESTION
    from agent.sched.router import PRESENCE_Q, snapshot_question
    assert snapshot_question(PRESENCE_Q, "vlm_short", "who is in the living room?") == DESCRIBE_PROMPT


async def test_a_specific_open_question_keeps_the_users_words(vnode):
    vnode.reply("/v1/vlm/snapshot", snap_short("Blue."))
    await run(make_sched(vsnap(vnode)), ctx_for(text="what colour is the sofa in the living room camera?", scope=LIVING_SCOPE))
    assert json.loads(vnode.calls[0]["body"])["question"] == "what colour is the sofa in the living room camera?"


async def test_an_attached_image_keeps_the_users_words(vnode):
    from test_sched_nodes import IMG
    vnode.reply("/v1/vlm/short", {"text": "A sofa.", "truncated": False, "latency_ms": 5.0, "queue_ms": 0.0, "cached": False})
    await run(make_sched(vsnap(vnode)), ctx_for(images=[IMG], text="describe the living room"))
    assert b"describe the living room" in vnode.calls[0]["body"]
