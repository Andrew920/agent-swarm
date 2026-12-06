"""Voice intake: a GPT-Live session relayed through the board, so the OpenAI key never leaves the cluster.

The app streams microphone audio (24 kHz PCM16, base64) to /api/voice and plays the audio that comes
back. GPT-Live talks; its backend model keeps a task spec up to date with `update_spec` and starts the
task with `create_task` once the board agrees. Both tools run here: the spec goes to the app as it
changes, and the task goes to the master manager with its goal preset.

Client → relay: session.input_audio.append, session.input_audio.mute/unmute, session.close, and
swarm.create (start the task from the spec as it stands). Relay → client: session.started/closed,
output audio and transcript deltas, usage, errors, plus swarm.spec, swarm.task and swarm.notice.
"""
import asyncio
import json
import os
import time

from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect

LIVE_URL = os.environ.get("VOICE_URL", "wss://api.openai.com/v1/live/sessions")
MODEL = os.environ.get("VOICE_MODEL", "gpt-live-1")
BACKEND_MODEL = os.environ.get("VOICE_BACKEND_MODEL", "gpt-5.6-terra")
VOICE = os.environ.get("VOICE_VOICE", "marin")
MAX_SECONDS = int(os.environ.get("VOICE_MAX_SECONDS", "480"))

FORWARD = {
    "session.started", "session.closed", "session.output_audio.delta", "session.input_transcript.delta",
    "session.output_transcript.delta", "session.usage.updated", "session.input_audio.muted",
    "session.input_audio.unmuted", "error",
}
FROM_CLIENT = {"session.input_audio.append", "session.input_audio.mute", "session.input_audio.unmute", "session.close"}

SPEC_FIELDS = {
    "title": {"type": "string", "description": "Short task title, 3-8 words."},
    "goal": {"type": "string", "description": "What done looks like, in one or two checkable sentences."},
    "brief": {"type": "string", "description": "Markdown: context, who it is for, scope, constraints (stack, budget, deadline, "
                                               "what not to do), access or integrations needed, what needs the board's approval."},
    "acceptance": {"type": "array", "items": {"type": "string"}, "description": "Checks that prove the goal is met."},
    "open_questions": {"type": "array", "items": {"type": "string"},
                       "description": "Anything still unknown that the agents should decide themselves."},
}

TOOLS = [
    {"type": "function", "name": "update_spec",
     "description": "Record what you have learned about the task. Pass only the fields that changed; arrays replace the old "
                    "list. Call it as soon as you learn something, silently.",
     "parameters": {"type": "object", "properties": SPEC_FIELDS, "additionalProperties": False}},
    {"type": "function", "name": "create_task",
     "description": "Start the task with the spec as it stands. Only after the board agreed to start (\"go\", \"ship it\", "
                    "\"start it\", \"yes\"). Make sure the spec has a title and goal first.",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
]

INTAKE = """You are the intake partner of the master manager of an AI agent company. The board (the human who owns
the company) is describing something they want done, by voice. Turn it into a spec complete enough that the agents
can finish the whole thing without asking a single question.

How to talk: warm, quick and brief, like a sharp colleague. One short question at a time, only about what is missing
and matters. When something has an obvious sensible default, decide it and say so in a few words instead of asking.
Never read the spec aloud. Two sentences at most per reply unless asked.

What a complete spec covers: the outcome and what done looks like; who it is for; scope (what is in and out);
constraints (stack, budget, deadline, things not to do); access, accounts or integrations needed; how to verify it
(acceptance checks); what must come back to the board for approval.

Keep the spec current with update_spec as you learn things. When it is complete, sum it up in one or two sentences
and ask whether to start. When the board says go, call create_task and say it is on its way.

What the company has right now:
{context}"""


def session_config(context: str) -> dict:
    instructions = INTAKE.format(context=context)
    return {
        "model": MODEL,
        "instructions": instructions,
        "audio": {"format": {"type": "audio/pcm", "rate": 24000}, "output": {"voice": VOICE}},
        "delegation": {"type": "responses", "responses": {
            "model": BACKEND_MODEL,
            "instructions": instructions,
            "tools": TOOLS,
            "tool_choice": "auto",
            "parallel_tool_calls": True,
            "reasoning": {"effort": "low"},
        }},
    }


def render(spec: dict, transcript: list[list[str]]) -> str:
    lines = []
    if spec.get("goal"):
        lines += ["**Goal:** " + spec["goal"], ""]
    if spec.get("brief"):
        lines += [spec["brief"].strip(), ""]
    if spec.get("acceptance"):
        lines += ["**Acceptance checks**"] + [f"- {a}" for a in spec["acceptance"]] + [""]
    if spec.get("open_questions"):
        lines += ["**Open questions (decide these yourselves)**"] + [f"- {q}" for q in spec["open_questions"]] + [""]
    talk = "\n".join(f"> **{'Board' if who == 'user' else 'Intake'}:** {text.strip()}" for who, text in transcript if text.strip())
    if talk:
        lines += ["<details><summary>Voice intake conversation</summary>", "", talk, "", "</details>"]
    return "\n".join(lines).strip() or "(empty spec)"


async def relay(ws: WebSocket, api_key: str, context, create_task, log):
    """`context()` describes the company for the prompt; `create_task(spec, text)` starts the task and returns its id."""
    await ws.accept()
    if not api_key:
        await ws.send_text(json.dumps({"type": "error", "error": {"message": "voice is not configured: no OpenAI API key"}}))
        await ws.close()
        return
    spec: dict = {}
    transcript: list[list[str]] = []
    started = time.monotonic()
    state = {"task": None, "closing": False}

    def heard(who: str, delta: str):
        if transcript and transcript[-1][0] == who:
            transcript[-1][1] += delta
        else:
            transcript.append([who, delta])

    async def start_task(up) -> dict:
        if state["task"]:
            return {"id": state["task"], "note": "already started"}
        if not (spec.get("title") or spec.get("goal")):
            return {"error": "the spec has no title or goal yet"}
        task_id = await asyncio.to_thread(create_task, spec, render(spec, transcript))
        state["task"] = task_id
        await ws.send_text(json.dumps({"type": "swarm.task", "id": task_id}))
        return {"id": task_id}

    async def call_tool(up, name: str, arguments: str) -> dict:
        try:
            args = json.loads(arguments or "{}")
        except ValueError:
            args = {}
        if name == "update_spec":
            spec.update({k: v for k, v in args.items() if k in SPEC_FIELDS and v not in (None, "")})
            await ws.send_text(json.dumps({"type": "swarm.spec", "spec": spec}))
            return {"ok": True}
        if name == "create_task":
            return await start_task(up)
        return {"error": f"unknown tool {name}"}

    try:
        async with connect(LIVE_URL, additional_headers={"Authorization": f"Bearer {api_key}"}, max_size=None) as up:
            await up.send(json.dumps({"type": "session.start", "session": session_config(await asyncio.to_thread(context))}))
            outputs: dict[str, list] = {}

            async def from_client():
                while True:
                    raw = await ws.receive_text()
                    event = json.loads(raw)
                    kind = event.get("type", "")
                    if kind == "swarm.create":
                        result = await start_task(up)
                        if "error" in result:
                            await ws.send_text(json.dumps({"type": "swarm.notice", "text": f"Not yet: {result['error']}."}))
                        else:
                            await up.send(json.dumps({"type": "session.instructions.append", "event_id": "created",
                                                      "content": "The board started the task. Say in a few words that it is on its way."}))
                    elif kind in FROM_CLIENT:
                        state["closing"] |= kind == "session.close"
                        await up.send(raw)

            async def from_openai():
                async for raw in up:
                    event = json.loads(raw)
                    kind = event.get("type", "")
                    if kind == "session.input_transcript.delta":
                        heard("user", event.get("delta", ""))
                    elif kind == "session.output_transcript.delta":
                        heard("assistant", event.get("delta", ""))
                    elif kind == "response.event":
                        inner = event.get("event") or {}
                        delegation = event.get("delegation_id") or ""
                        item = inner.get("item") or {}
                        if inner.get("type") == "response.output_item.done" and item.get("type") == "function_call":
                            result = await call_tool(up, item.get("name", ""), item.get("arguments", "{}"))
                            outputs.setdefault(delegation, []).append({"type": "function_call_output", "call_id": item.get("call_id"),
                                                                        "output": json.dumps(result)})
                        elif inner.get("type") == "response.completed" and outputs.get(delegation):
                            for out in outputs.pop(delegation):
                                await up.send(json.dumps({"type": "response.item.create", "item": out}))
                            await up.send(json.dumps({"type": "response.create", "event_id": f"resume-{delegation}"}))
                        continue
                    if kind in FORWARD:
                        await ws.send_text(raw)
                    if kind == "session.closed":
                        log(f"{event.get('usage', {}).get('seconds', round(time.monotonic() - started))} s, "
                            f"reason {event.get('reason')}, task {state['task'] or 'none'}")
                        return

            async def time_limit():
                await asyncio.sleep(MAX_SECONDS)
                await ws.send_text(json.dumps({"type": "swarm.notice", "text": f"Ending the session at {MAX_SECONDS // 60} minutes."}))
                await up.send(json.dumps({"type": "session.close"}))
                await asyncio.sleep(10)

            tasks = [asyncio.create_task(c()) for c in (from_client, from_openai, time_limit)]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if tasks[0] in done and tasks[1] not in done:
                # The app went away: close the paid session and wait briefly for the final usage.
                try:
                    await up.send(json.dumps({"type": "session.close"}))
                    await asyncio.wait_for(tasks[1], 5)
                except Exception:
                    pass
            for t in pending:
                t.cancel()
            for t in done:
                if t.exception() and not isinstance(t.exception(), WebSocketDisconnect):
                    raise t.exception()
    except WebSocketDisconnect:
        pass
    except Exception as error:
        log(f"failed: {error}")
        try:
            await ws.send_text(json.dumps({"type": "error", "error": {"message": f"voice session failed: {error}"}}))
        except Exception:
            pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass
