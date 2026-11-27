"""All tunable settings in one place: config.toml, overridden by environment variables.

Precedence: built-in defaults < config.toml (or the file in AGENT_CONFIG) < environment variables.

Environment variables:
    LLM_PROVIDER, LLM_MODEL, LLM_BASE_URL, LLM_API_KEY, LLM_EFFORT      the model (see [llm] below)
    OLLAMA_URL, OLLAMA_MODEL                                            older names, still honoured
    FLAGSMITH_MCP_URL, ASSISTANT_DB
    AGENT_<SECTION>_<KEY>, e.g. AGENT_CONTEXT_CHAT_TURNS=10             any other setting
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Where settings and data live: FS_HOME, else this repo when running from a checkout, else ~/.fs-agent (installed package)
HOME = Path(os.environ.get("FS_HOME") or (ROOT if (ROOT / "pyproject.toml").exists() else Path.home() / ".fs-agent"))
HOME.mkdir(parents=True, exist_ok=True)

DEFAULTS: dict[str, dict] = {
    "llm": {
        "provider": "ollama",          # ollama | openai (any OpenAI-compatible API) | anthropic
        "model": "",                   # empty: qwen3:4b for ollama, claude-opus-5-5 for anthropic; required for openai
        "base_url": "",                # empty: http://localhost:11434 (ollama), https://api.openai.com/v1 (openai)
        "api_key": "",                 # prefer the LLM_API_KEY environment variable; never commit a key
        "effort": "low",               # anthropic: low | medium | high (these are short routing/extraction calls)
        "anthropic_fallbacks": True,   # anthropic: server-side refusal fallback (fallbacks: "default")
        "timeout_seconds": 240,
        "think_in_agent": False,       # ollama: separate reasoning in the agent loop (cleaner, but far slower on a laptop)
        "context_tokens": 8192,        # ollama: context window for the agent loop (memory: 14B + 8k fits a 16 GB Mac)
    },
    "agent": {"mode": "model", "max_steps": 6},
    "delegation": {"escalate_after_minutes": 30},
    "auth": {"logout_flagsmith": False},   # true: signing out also invalidates the person's Flagsmith token (and dashboard session)   # an unanswered request suggests the approver's lead (company directory)   # mode "rules": the old keyword routing (also used if the model is down)
    "flagsmith": {"api_url": "", "mcp_url": "http://127.0.0.1:8030/mcp", "mcp_ref": "899aa383636d28d426e8e0645d0f06c9e63f60f0"},
    "memory": {
        "notes_in_change_prompt": 30,  # "remember ..." notes the change agent sees
        "notes_in_chat": 10,           # notes small-talk replies see
    },
    "context": {
        "chat_turns": 6,               # earlier messages a chat reply sees
        "model_history_messages": 24,  # messages the change agent's model loop sees
        "followup_minutes": 30,        # how long "what about prod?" / "turn it off" refer to the last topic
        "peer_messages": 4,            # a teammate's own recent messages their agent may quote
    },
    "background": {                    # seconds between checks
        "watcher_seconds": 10, "guard_seconds": 30, "workflow_seconds": 5, "scheduler_seconds": 15,
    },
    "thresholds": {
        "rollout_max_drop_points": 15, # a rollout pauses if the new variant converts this many points worse
        "rollout_min_checkouts": 5,
        "guard_min_checkouts": 5,      # a guardrail needs this many checkouts in the last hour before it judges
    },
    "server": {"db": str(HOME / "data" / "assistant.db"), "port": 8800},
}


def _coerce(old, new: str):
    if isinstance(old, bool):
        return new.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(old, int):
        return int(new)
    if isinstance(old, float):
        return float(new)
    return new


def load() -> dict:
    cfg = {k: dict(v) for k, v in DEFAULTS.items()}
    path = Path(os.environ.get("AGENT_CONFIG") or HOME / "config.toml")
    if path.exists():
        for section, values in tomllib.loads(path.read_text()).items():
            if section in cfg and isinstance(values, dict):
                cfg[section].update(values)
    env = os.environ
    named = {("llm", "provider"): "LLM_PROVIDER", ("llm", "model"): "LLM_MODEL", ("llm", "base_url"): "LLM_BASE_URL",
             ("llm", "api_key"): "LLM_API_KEY", ("llm", "effort"): "LLM_EFFORT",
             ("flagsmith", "mcp_url"): "FLAGSMITH_MCP_URL", ("server", "db"): "ASSISTANT_DB"}
    for (s, k), var in named.items():
        if env.get(var):
            cfg[s][k] = env[var]
    if env.get("OLLAMA_URL") and not env.get("LLM_BASE_URL") and cfg["llm"]["provider"] == "ollama":
        cfg["llm"]["base_url"] = env["OLLAMA_URL"]
    if env.get("OLLAMA_MODEL") and not env.get("LLM_MODEL") and cfg["llm"]["provider"] == "ollama":
        cfg["llm"]["model"] = env["OLLAMA_MODEL"]
    for s, values in cfg.items():
        for k, v in list(values.items()):
            var = f"AGENT_{s}_{k}".upper()
            if var in env:
                values[k] = _coerce(v, env[var])
    llm = cfg["llm"]
    llm["provider"] = llm["provider"].lower()
    llm["model"] = llm["model"] or {"ollama": "qwen3:14b", "anthropic": "claude-opus-5-5"}.get(llm["provider"], "")
    llm["base_url"] = (llm["base_url"] or {"ollama": "http://localhost:11434", "openai": "https://api.openai.com/v1"}.get(llm["provider"], "")).rstrip("/")
    if llm["provider"] == "anthropic" and not llm["api_key"]:
        llm["api_key"] = env.get("ANTHROPIC_API_KEY", "")
    if llm["provider"] == "openai" and not llm["api_key"]:
        llm["api_key"] = env.get("OPENAI_API_KEY", "")
    return cfg


CFG = load()
LLM, MEMORY, CONTEXT, BACKGROUND, THRESHOLDS = CFG["llm"], CFG["memory"], CFG["context"], CFG["background"], CFG["thresholds"]


def describe() -> str:
    """For logs and the UI: provider and model, never the key."""
    return f"{LLM['provider']}:{LLM['model']}"
