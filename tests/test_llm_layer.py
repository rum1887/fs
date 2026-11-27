"""The model layer, for whichever provider is configured (LLM_PROVIDER etc.), plus offline checks of the
Anthropic conversion. Doesn't need the app.

    .venv/bin/python tests/test_llm_layer.py
    LLM_PROVIDER=openai LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=qwen3:4b .venv/bin/python tests/test_llm_layer.py
"""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from assistant import llm  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    fails += 0 if cond else 1


# offline: what the Anthropic provider would send
schema = {"type": "object", "required": ["agent"], "properties": {"agent": {"type": "string", "enum": ["a", "b"]},
          "n": {"type": "integer", "minimum": 0, "maximum": 100}, "inner": {"type": "object", "properties": {"x": {"type": "string", "format": "double"}}}}}
st = llm._strict_schema(schema)
check(st["additionalProperties"] is False and st["properties"]["inner"]["additionalProperties"] is False, "strict schema: additionalProperties false on every object")
check("minimum" not in st["properties"]["n"] and "format" not in st["properties"]["inner"]["properties"]["x"], "strict schema: unsupported constraints removed")
sys_, msgs = llm._anthropic_messages([
    {"role": "system", "content": "S"}, {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "a", "arguments": {}}, {"id": "t2", "name": "b", "arguments": {"k": 1}}]},
    {"role": "tool", "tool_call_id": "t1", "name": "a", "content": "r1"}, {"role": "tool", "tool_call_id": "t2", "name": "b", "content": "r2"}])
check(sys_ == "S" and msgs[1]["content"][1] == {"type": "tool_use", "id": "t2", "name": "b", "input": {"k": 1}}, "anthropic: tool calls become tool_use blocks")
check(len(msgs) == 3 and [b["tool_use_id"] for b in msgs[2]["content"]] == ["t1", "t2"], "anthropic: all tool results go back in one user message")

# live: the configured provider
print(f"(provider: {llm.label()})")
out = asyncio.run(llm.json("Classify the request. agent is a for greetings, b for anything else.", "hello there",
                           {"type": "object", "required": ["agent"], "properties": {"agent": {"type": "string", "enum": ["a", "b"]}}}))
check(out and out.get("agent") in ("a", "b"), f"json answer matching the schema: {out}")
tools = [{"type": "function", "function": {"name": "get_flag", "description": "Get a feature flag's state",
          "parameters": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}}}]
msgs = [{"role": "system", "content": "Use the tool to answer."}, {"role": "user", "content": "Is the dark_mode flag on?"}]
r = asyncio.run(llm.chat(msgs, tools))
call = r["tool_calls"][0] if r["tool_calls"] else None
check(call and call["name"] == "get_flag" and "dark" in str(call["arguments"]), f"tool call: {call}")
if call:
    msgs += [r["message"], {"role": "tool", "tool_call_id": call["id"], "name": "get_flag", "content": '{"enabled": true}'}]
    r2 = asyncio.run(llm.chat(msgs, tools))
    check(not r2["tool_calls"] and ("on" in r2["content"].lower() or "yes" in r2["content"].lower() or "enabled" in r2["content"].lower()),
          f"tool result round trip: {r2['content'][:100]!r}")
print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
