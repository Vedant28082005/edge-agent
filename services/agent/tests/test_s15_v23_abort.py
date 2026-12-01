"""S15 v23: the request deadline ABORTS the LLM request (closes its HTTP connection, so llama-server stops generating and
frees its single slot), it does not just stop waiting. A real TCP server stands in for llama-server and records the hang-up."""
from __future__ import annotations

import asyncio
import json

from conftest import one
from test_s15_deterministic import env, sets
from test_s15_v23 import HOME

from agent.chat import BUDGET_TEXT
from agent.llm import LlmClient


class HangingLlama:
    """Answers the first requests with `answers`, then never answers; `closed` counts requests the CLIENT hung up on."""

    def __init__(self, answers: tuple[str, ...] = (), stream_first: str = "") -> None:
        self.answers, self.stream_first = list(answers), stream_first
        self.requests, self.closed = 0, 0
        self.hung_up = asyncio.Event()

    async def start(self) -> str:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        self.server.close()

    async def _serve(self, reader, writer) -> None:
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next((int(x.split(b":")[1]) for x in head.lower().split(b"\r\n") if x.startswith(b"content-length:")), 0)
                await reader.readexactly(length)
                self.requests += 1
                if self.answers:
                    body = json.dumps({"choices": [{"message": {"content": self.answers.pop(0)}, "finish_reason": "stop"}]}).encode()
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                    await writer.drain()
                    continue
                if self.stream_first:
                    chunk = ('data: {"choices":[{"delta":{"content":"%s"}}]}\n\n' % self.stream_first).encode()
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
                                 + b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    await writer.drain()
                await reader.read()                              # returns only when the client closes the connection
                break
            self.closed += 1
            self.hung_up.set()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass                                                 # an idle keep-alive connection closing between requests
        finally:
            writer.close()


async def hang_env(tmp_path, server: HangingLlama, **sched):
    e = await env(tmp_path, devices=HOME, **sched)
    client = LlmClient(await server.start(), constrained=False)
    e.agent.planner.llm = client
    e.agent.cfg.deadline_s = 0.3                                 # the bound has a 1 s floor
    return e, client


async def finish(e, client, server):
    await client.aclose()
    await server.stop()
    await e.close()


async def test_planner_deadline_closes_the_connection_and_frees_the_slot(tmp_path):
    server = HangingLlama()
    e, client = await hang_env(tmp_path, server)
    try:
        _, ev = await e.chat("please sort my evening out somehow", timeout=8.0)
        assert BUDGET_TEXT in one(ev, "final")["text"] and sets(e) == []
        await asyncio.wait_for(server.hung_up.wait(), 2.0)
        assert server.closed == 1 and not client._slot.locked()
        await e.chat("please sort my morning out somehow", timeout=8.0)       # the next turn reaches the server at once
        assert server.requests == 2
    finally:
        await finish(e, client, server)


async def test_chat_reply_call_is_under_the_same_deadline(tmp_path):
    server = HangingLlama(answers=('[["chat"]]',))
    e, client = await hang_env(tmp_path, server, generated_prompt=True, chat_route=True)
    try:
        _, ev = await e.chat("tell me something nice about autumn", timeout=8.0)
        assert one(ev, "final")["text"] and sets(e) == []        # the capability line, not a hang
        await asyncio.wait_for(server.hung_up.wait(), 2.0)
        assert server.requests == 2 and server.closed == 1 and not client._slot.locked()
    finally:
        await finish(e, client, server)


async def test_cancelling_a_streamed_reply_closes_the_connection():
    server = HangingLlama(stream_first="Hi")
    client = LlmClient(await server.start())
    got: list[str] = []

    async def consume() -> None:
        async for chunk in client.stream_text([{"role": "user", "content": "x"}], 16):
            got.append(chunk)
    try:
        try:
            await asyncio.wait_for(consume(), 0.5)
        except asyncio.TimeoutError:
            pass
        await asyncio.wait_for(server.hung_up.wait(), 2.0)
        assert got == ["Hi"] and server.closed == 1 and not client._slot.locked()
    finally:
        await client.aclose()
        await server.stop()
