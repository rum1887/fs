"""One model layer for every agent. Pick the provider in config.toml or with LLM_PROVIDER / LLM_MODEL / LLM_API_KEY.

    await llm.json(system, user, schema)      -> dict | None    strict JSON matching `schema` (or any JSON for schema="json")
    await llm.chat(messages, tools)           -> {"content", "tool_calls": [{"id", "name", "arguments"}], "message"}

Messages use one neutral shape everywhere: {"role": "system"|"user"|"assistant"|"tool", "content": str,
"tool_calls": [...] (assistant), "tool_call_id"/"name" (tool)}. Tools are OpenAI-style function definitions.
Append the returned "message" to the conversation as-is: it keeps what the provider needs for the next turn.

Providers
    ollama     local models through Ollama (no key). JSON via `format`; tools via Ollama's tool calling.
    openai     any OpenAI-compatible Chat Completions API: OpenAI, Azure OpenAI, Groq, OpenRouter, vLLM, LM Studio...
    anthropic  Claude through the official Anthropic SDK. JSON via structured outputs (output_config.format).
The key never leaves the server and is never logged.
"""
from __future__ import annotations

import copy
import json as _json
import re
import uuid

import httpx

from .config import LLM

PROVIDER, MODEL = LLM["provider"], LLM["model"]
_anthropic = None


class LLMError(Exception):
    pass


# ---------------- public API ----------------

async def json(system: str, user: str, schema: dict | str = "json", temperature: float = 0) -> dict | None:
    """One request, one JSON object back. None if the model or provider is unavailable or the answer isn't JSON."""
    try:
        if PROVIDER == "anthropic":
            text = await _anthropic_json(system, user, schema)
        elif PROVIDER == "openai":
            text = await _openai_json(system, user, schema, temperature)
        else:
            text = await _ollama_json(system, user, schema, temperature)
        return _parse_json(text)
    except Exception as e:   # provider down, bad key, refusal, unparseable answer: callers treat None as "no answer"
        print(f"llm.json ({PROVIDER}) failed: {type(e).__name__}: {str(e)[:200]}", flush=True)
        return None


async def chat(messages: list[dict], tools: list[dict] | None = None, temperature: float = 0.2) -> dict:
    """One turn of a tool-calling conversation. Raises LLMError if the provider is unavailable."""
    try:
        if PROVIDER == "anthropic":
            return await _anthropic_chat(messages, tools or [])
        if PROVIDER == "openai":
            return await _openai_chat(messages, tools or [], temperature)
        return await _ollama_chat(messages, tools or [], temperature)
    except httpx.HTTPError as e:
        raise LLMError(f"{PROVIDER} unavailable: {type(e).__name__}") from e


def label() -> str:
    return f"{PROVIDER}:{MODEL}"


def _parse_json(text: str | None) -> dict | None:
    if not text:
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    m = re.search(r"\{.*\}", text, re.S)      # tolerate ```json fences or a stray sentence around the object
    return _json.loads(m.group(0) if m else text)


def _timeout() -> float:
    return float(LLM.get("timeout_seconds") or 120)


# ---------------- Ollama ----------------

async def _ollama_post(body: dict) -> dict:
    async with httpx.AsyncClient(timeout=_timeout()) as c:
        r = await c.post(f"{LLM['base_url']}/api/chat", json={"model": MODEL, "stream": False, "think": False, **body,
                                                             "keep_alive": "30m"})
        r.raise_for_status()
        return r.json()["message"]


async def _ollama_json(system, user, schema, temperature):
    m = await _ollama_post({"format": schema, "options": {"temperature": temperature},
                            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    return m.get("content")


async def _ollama_chat(messages, tools, temperature):
    out = []
    for m in messages:
        if m["role"] == "assistant" and m.get("tool_calls"):
            out.append({"role": "assistant", "content": m.get("content") or "",
                        "tool_calls": [{"function": {"name": t["name"], "arguments": t["arguments"]}} for t in m["tool_calls"]]})
        elif m["role"] == "tool":
            out.append({"role": "tool", "content": m["content"], "tool_name": m.get("name", "")})
        else:
            out.append({"role": m["role"], "content": m.get("content") or ""})
    # the agent loop: with think on, the model reasons in a separate field and the reply stays clean
    r = await _ollama_post({"messages": out, "tools": tools, "think": bool(LLM.get("think_in_agent")),
                            "options": {"temperature": temperature, "num_ctx": int(LLM.get("context_tokens") or 12288),
                                        "num_predict": 400}})   # a tool call or a short reply; stops rambling
    calls = []
    for t in r.get("tool_calls") or []:
        args = t["function"].get("arguments") or {}
        if isinstance(args, str):
            try:
                args = _json.loads(args)
            except ValueError:
                args = {}
        calls.append({"id": uuid.uuid4().hex[:12], "name": t["function"]["name"], "arguments": args})
    content = r.get("content") or ""
    return {"content": content, "tool_calls": calls, "message": {"role": "assistant", "content": content, "tool_calls": calls}}


# ---------------- OpenAI-compatible ----------------

def _openai_headers() -> dict:
    if not MODEL:
        raise LLMError("set LLM_MODEL for the openai provider")
    h = {"Content-Type": "application/json"}
    if LLM.get("api_key"):
        h["Authorization"] = f"Bearer {LLM['api_key']}"
    return h


async def _openai_post(body: dict) -> dict:
    async with httpx.AsyncClient(timeout=_timeout()) as c:
        r = await c.post(f"{LLM['base_url']}/chat/completions", headers=_openai_headers(), json={"model": MODEL, **body})
        if r.status_code >= 400:
            raise LLMError(f"{r.status_code}: {r.text[:200]}")
        return r.json()["choices"][0]["message"]


async def _openai_json(system, user, schema, temperature):
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    if isinstance(schema, dict):
        try:
            m = await _openai_post({"messages": msgs, "temperature": temperature, "response_format": {
                "type": "json_schema", "json_schema": {"name": "answer", "schema": schema, "strict": False}}})
            return m.get("content")
        except LLMError:   # servers without json_schema support: plain JSON mode with the schema in the prompt
            msgs[0]["content"] += "\nReply with JSON matching this schema: " + _json.dumps(schema)[:6000]
    m = await _openai_post({"messages": msgs, "temperature": temperature, "response_format": {"type": "json_object"}})
    return m.get("content")


async def _openai_chat(messages, tools, temperature):
    out = []
    for m in messages:
        if m["role"] == "assistant" and m.get("tool_calls"):
            out.append({"role": "assistant", "content": m.get("content") or None, "tool_calls": [
                {"id": t["id"], "type": "function", "function": {"name": t["name"], "arguments": _json.dumps(t["arguments"])}}
                for t in m["tool_calls"]]})
        elif m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        else:
            out.append({"role": m["role"], "content": m.get("content") or ""})
    body = {"messages": out, "temperature": temperature}
    if tools:
        body["tools"] = tools
    r = await _openai_post(body)
    calls = []
    for t in r.get("tool_calls") or []:
        try:
            args = _json.loads(t["function"].get("arguments") or "{}")
        except ValueError:
            args = {}
        calls.append({"id": t["id"], "name": t["function"]["name"], "arguments": args})
    content = r.get("content") or ""
    return {"content": content, "tool_calls": calls, "message": {"role": "assistant", "content": content, "tool_calls": calls}}


# ---------------- Anthropic (official SDK) ----------------

def _client():
    global _anthropic
    if _anthropic is None:
        import anthropic
        kw = {"timeout": _timeout()}
        if LLM.get("api_key"):
            kw["api_key"] = LLM["api_key"]
        if LLM.get("base_url"):
            kw["base_url"] = LLM["base_url"]
        _anthropic = anthropic.AsyncAnthropic(**kw)   # without a key, the SDK uses ANTHROPIC_API_KEY or an `ant auth login` profile
    return _anthropic


UNSUPPORTED = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength", "maxLength",
               "pattern", "minItems", "maxItems", "uniqueItems", "title", "default", "examples"}


def _strict_schema(s):
    """Structured outputs need additionalProperties: false on every object and no numeric/string constraints."""
    if isinstance(s, list):
        return [_strict_schema(x) for x in s]
    if not isinstance(s, dict):
        return s
    s = {k: _strict_schema(v) for k, v in s.items() if k not in UNSUPPORTED}
    if s.get("type") == "object" or "properties" in s:
        s["additionalProperties"] = False
        s.setdefault("properties", {})
    if s.get("format") not in (None, "date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"):
        s.pop("format")
    return s


async def _anthropic_create(**kw):
    """messages.create with effort, and the server-side refusal fallback when enabled."""
    kw = {"model": MODEL, "max_tokens": 16000, "output_config": {"effort": LLM.get("effort") or "low", **kw.pop("output_config", {})}, **kw}
    if LLM.get("anthropic_fallbacks"):
        r = await _client().beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
    else:
        r = await _client().messages.create(**kw)
    if r.stop_reason == "refusal":
        raise LLMError("the model declined this request")
    return r


def _text(r) -> str:
    return "".join(b.text for b in r.content if b.type == "text")


async def _anthropic_json(system, user, schema):
    import anthropic
    msgs = [{"role": "user", "content": user}]
    if isinstance(schema, dict):
        try:
            r = await _anthropic_create(system=system, messages=msgs,
                                        output_config={"format": {"type": "json_schema", "schema": _strict_schema(copy.deepcopy(schema))}})
            return _text(r)
        except anthropic.BadRequestError:   # a schema structured outputs can't take: ask for the JSON in the prompt instead
            system += "\nReply with only a JSON object matching this schema: " + _json.dumps(schema)[:6000]
    else:
        system += "\nReply with only a JSON object."
    return _text(await _anthropic_create(system=system, messages=msgs))


def _anthropic_messages(messages):
    system, out = [], []
    for m in messages:
        if m["role"] == "system":
            system.append(m["content"])
        elif m["role"] == "assistant":
            if m.get("_anthropic"):                      # replay the exact content blocks (keeps thinking blocks valid)
                out.append({"role": "assistant", "content": m["_anthropic"]})
            elif m.get("tool_calls"):
                out.append({"role": "assistant", "content": ([{"type": "text", "text": m["content"]}] if m.get("content") else []) + [
                    {"type": "tool_use", "id": t["id"], "name": t["name"], "input": t["arguments"]} for t in m["tool_calls"]]})
            else:
                out.append({"role": "assistant", "content": m.get("content") or ""})
        elif m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) and \
                    all(b.get("type") == "tool_result" for b in out[-1]["content"]):
                out[-1]["content"].append(block)       # all results for one turn go back in one user message
            else:
                out.append({"role": "user", "content": [block]})
        else:
            out.append({"role": "user", "content": m.get("content") or ""})
    return "\n\n".join(system), out


async def _anthropic_chat(messages, tools):
    import anthropic
    system, msgs = _anthropic_messages(messages)
    kw = {"system": system, "messages": msgs}
    if tools:
        kw["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                        "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}} for t in tools]
    try:
        r = await _anthropic_create(**kw)
    except anthropic.APIConnectionError as e:
        raise LLMError("Anthropic API unreachable") from e
    except anthropic.APIStatusError as e:
        raise LLMError(f"Anthropic API error {e.status_code}") from e
    calls = [{"id": b.id, "name": b.name, "arguments": b.input} for b in r.content if b.type == "tool_use"]
    content = _text(r)
    return {"content": content, "tool_calls": calls,
            "message": {"role": "assistant", "content": content, "tool_calls": calls,
                        "_anthropic": [b.model_dump(exclude_none=True) for b in r.content
                                       if b.type in ("text", "tool_use", "thinking", "redacted_thinking")]}}
