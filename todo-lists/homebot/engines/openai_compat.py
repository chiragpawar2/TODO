"""One engine for Gemini, Groq, OpenRouter, Cerebras and Ollama.

All of them expose the same OpenAI-shaped chat API, so they differ only by
base URL, model name and which environment variable holds the key. That is why
switching provider is a one-line change in config.yaml.
"""

from __future__ import annotations

import json
import os
from typing import Any

from .base import Engine, Reply, ToolCall


def _ipv4_fallback_client():
    """An HTTP client that still works where IPv6 is handed out but goes nowhere.

    Browsers and curl quietly fall back to IPv4 on such networks; this client
    does not, so every request would hang. Binding to an IPv4 source address
    makes the IPv6 attempts fail at once and the IPv4 address is used.
    """
    from openai import DefaultHttpxClient
    try:
        import httpx2 as httpx
    except ImportError:  # older openai releases ship plain httpx
        import httpx
    return DefaultHttpxClient(transport=httpx.HTTPTransport(local_address="0.0.0.0"))

# base_url, default model, env var holding the key, where to get one
PRESETS: dict[str, dict[str, Any]] = {
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        # Same order as the phone app. gemini-3.8-flash stays as a last resort:
        # on 2026-12-22 it gave no answer within 55 s on every key.
        "model": "gemini-3.5-flash-lite",
        "backups": ["gemini-3.5-flash", "gemini-flash-latest", "gemini-3.1-flash-lite", "gemini-3.8-flash"],
        "api_key_env": "GEMINI_API_KEY",
        "signup": "https://aistudio.google.com/apikey",
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
        "api_key_env": "GROQ_API_KEY",
        "signup": "https://console.groq.com/keys",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "qwen/qwen3-8b:free",
        "api_key_env": "OPENROUTER_API_KEY",
        "signup": "https://openrouter.ai/keys",
    },
    "cerebras": {
        "base_url": "https://api.cerebras.ai/v1",
        "model": "qwen-3-32b",
        "api_key_env": "CEREBRAS_API_KEY",
        "signup": "https://cloud.cerebras.ai",
    },
    "ollama": {
        "base_url": "http://localhost:11434/v1",
        "model": "qwen3:8b",
        "api_key_env": None,  # a local model needs no key
        "signup": "https://ollama.com (then: ollama pull qwen3:8b)",
    },
}


class OpenAICompatEngine(Engine):
    def __init__(self, engine: str, model: str | None, base_url: str | None,
                 api_key_env: str | None, max_tokens: int):
        try:
            from openai import OpenAI
        except ImportError as e:  # pragma: no cover - dependency guidance
            raise RuntimeError(
                "The 'openai' package is required for this engine.\n"
                "  pip install -r requirements.txt"
            ) from e

        preset = PRESETS.get(engine, {})
        self.name = engine
        self.model = model or preset.get("model")
        self.max_tokens = max_tokens
        base = base_url or preset.get("base_url")
        env_var = api_key_env or preset.get("api_key_env")

        if not base:
            raise RuntimeError(
                f"Engine '{engine}' is not a known preset, so config.yaml must set "
                f"brain.base_url and brain.model explicitly. "
                f"Known presets: {', '.join(PRESETS)}."
            )

        key = os.environ.get(env_var) if env_var else None
        if env_var and not key:
            raise RuntimeError(self.describe_missing_key(env_var, preset.get("signup", "")))

        # Models tried in order: the chosen one first, then the preset's backups
        # (the same ones the phone app falls back to). The first one that
        # answers is remembered, so a slow or busy model costs one wait only.
        self.models = [self.model] + [m for m in preset.get("backups", []) if m != self.model]

        # Ollama needs no key but the client insists on a non-empty string.
        self.client = OpenAI(api_key=key or "not-needed", base_url=base,
                             http_client=_ipv4_fallback_client(),
                             # with backups, move on quickly instead of retrying one model
                             max_retries=0 if len(self.models) > 1 else 2,
                             timeout=30 if len(self.models) > 1 else 120)

    # --- translation to the OpenAI dialect ---------------------------------

    @staticmethod
    def _tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in tools
        ]

    @staticmethod
    def _messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["text"]})
            elif m["role"] == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": m.get("text") or None}
                if m.get("tool_calls"):
                    entry["tool_calls"] = [
                        {
                            **c.extra,
                            "id": c.id,
                            "type": "function",
                            "function": {"name": c.name, "arguments": json.dumps(c.args)},
                        }
                        for c in m["tool_calls"]
                    ]
                out.append(entry)
            elif m["role"] == "tool":
                out.append(
                    {"role": "tool", "tool_call_id": m["id"], "content": m["content"]}
                )
        return out

    # --- the request -------------------------------------------------------

    def complete(self, system, messages, tools) -> Reply:
        from openai import APIConnectionError, APIStatusError

        for i, model in enumerate(self.models):
            try:
                response = self.client.chat.completions.create(
                    model=model,
                    max_tokens=self.max_tokens,
                    messages=self._messages(system, messages),
                    tools=self._tools(tools),
                    tool_choice="auto",
                )
                break
            except (APIConnectionError, APIStatusError) as e:
                # Busy (429/5xx), unknown model (404) or no answer in time:
                # try the next model. Anything else, or the last model, is real.
                status = getattr(e, "status_code", None)
                if i == len(self.models) - 1 or status not in (None, 404, 429, 500, 502, 503, 504):
                    raise
        if model != self.models[0]:
            self.models.remove(model)
            self.models.insert(0, model)
        self.model = model
        choice = response.choices[0].message

        calls: list[ToolCall] = []
        for call in getattr(choice, "tool_calls", None) or []:
            # Arguments arrive as a JSON string. Smaller open models sometimes
            # emit malformed JSON, so a bad parse becomes an empty-args call
            # rather than a crash - dispatch() will report the missing argument
            # and the model gets a chance to correct itself.
            try:
                args = json.loads(call.function.arguments or "{}")
            except (json.JSONDecodeError, TypeError):
                args = {}
            if not isinstance(args, dict):
                args = {}
            calls.append(ToolCall(id=call.id, name=call.function.name, args=args,
                                  extra=dict(getattr(call, "model_extra", None) or {})))

        return Reply(text=(choice.content or "").strip(), tool_calls=calls)
