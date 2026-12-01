"""Chat end to end: an offline motion sensor whose last value was TRUE is answered "unknown", on the fast path and in what the
model is given, never with the stale value."""
from __future__ import annotations

import pytest
from conftest import make_env, one

SENSOR = "ep_0badcafe"


async def env_with_offline_presence(tmp_path, **sched):
    e = await make_env(tmp_path, sched=sched)
    e.fake.devices[SENSOR] = ({"endpoint_id": SENSOR, "name": "Presence sensor", "room": "Hall", "type": "sensor", "tags": [],
                           "online": False, "risk": "normal",
                           "capabilities": [{"id": "motion", "kind": "sensor", "type": "bool"}]})
    e.fake.state[SENSOR] = {"motion": True}                      # the hub still holds the last value
    await e.agent.loader.reload()
    return e


@pytest.mark.parametrize("text", ["is there motion in the hall?", "what is the motion sensor in the hall reading?"])
async def test_fast_path_answer_says_unknown_not_the_last_value(tmp_path, text):
    e = await env_with_offline_presence(tmp_path, fast_path=True, router=True)
    try:
        _ctx, ev = await e.chat(text)
        final = one(ev, "final")["text"].lower()
        results = [d for n, d in ev if n == "tool_result"]
        assert "unknown" in final or "offline" in final, final
        assert "motion is yes" not in final and "motion=true" not in final and ": yes" not in final, (final, results)
        assert results and all(r["result"]["value"] == "unknown" for r in results), results   # nor in any tool result
    finally:
        await e.close()
