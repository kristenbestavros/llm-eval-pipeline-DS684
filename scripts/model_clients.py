"""Minimal chat clients: a local vLLM server, the Gemini API, local Ollama, and an offline mock.

A model is named by a spec "provider:model", e.g. "vllm:llama_3_1_8b_instruct",
"gemini:gemini-3.5-flash-lite" or "ollama:llama3.2:1b". Every call returns a Result
with a status. Failures (api_error, blocked, empty) carry no text, so they can never be
mistaken for a model response or turned into a score.

A call takes either one (system, user) pair or a full `messages=` list, so a scripted
follow-up turn can be sent with the model's own earlier reply in the history.

The open-weight study (scripts/aie_run.py) uses the `vllm` provider only; no hosted
provider and no API key is involved. A Hugging Face token, if one is needed for a gated
repository, is read from HF_TOKEN and is scrubbed from anything that is printed or saved.
"""

import email.utils
import hashlib
import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_VLLM_BASE_URL = "http://127.0.0.1:8000/v1"

# Gemini finish reasons that mean the output was withheld.
GEMINI_BLOCK_REASONS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"}

# Transient errors (busy / rate limited) are retried; everything else
# (bad key, permission, invalid request, unknown model) fails immediately.
RETRYABLE_STATUS = {429, 503}
MAX_ATTEMPTS = 3          # total attempts, including the first
BASE_DELAY_S = 2.0        # backoff: about 2 s, then 4 s (plus up to 1 s jitter)
MAX_WAIT_S = 30.0         # never wait longer than this for one retry
_sleep = time.sleep       # replaced in tests


@dataclass
class Result:
    status: str          # ok, truncated, blocked, empty, api_error
    text: str = ""
    detail: str = ""     # finish reason, block reason, or error message
    latency_s: float = 0.0
    attempts: int = 1
    meta: dict = field(default_factory=dict)   # non-secret connection/model facts to save with the result


class TransientError(Exception):
    """A retryable failure (HTTP 429/503). retry_after is the server's requested wait, if any."""

    def __init__(self, code, message, retry_after=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.retry_after = retry_after


def retry_after_seconds(headers=None, error_json=None):
    """Server-requested wait from a Retry-After header or a Google RetryInfo detail."""
    value = (headers or {}).get("retry-after") or (headers or {}).get("Retry-After")
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                when = email.utils.parsedate_to_datetime(value)
                return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError):
                pass
    details = ((error_json or {}).get("error") or {}).get("details") or []
    for d in details:
        m = re.fullmatch(r"([\d.]+)s", str(d.get("retryDelay", ""))) if isinstance(d, dict) else None
        if m:
            return float(m.group(1))
    return None


_SECRETS = set()


def register_secret(value):
    """Tokens obtained at run time (e.g. a ChatGPT sign-in) are scrubbed from any text that may be shown or saved."""
    if value:
        _SECRETS.add(value)


# Credential-bearing environment variables that are never printed, logged or saved. The
# Hugging Face token is included: the study repository is public, and the token is only ever
# read from the environment (or from existing `huggingface-cli` state), never written out.
SECRET_ENV_NAMES = ("GOOGLE_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY",
                    "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HUGGINGFACEHUB_API_TOKEN")

# Token shapes that must be masked even when they are not in this process's environment
# (for example a token echoed back inside a server error message).
SECRET_PATTERNS = (re.compile(r"\bhf_[A-Za-z0-9]{16,}"),
                   re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
                   re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"))


def scrub(text, api_key=None):
    """Remove any credential (passed in, in the environment, or token-shaped) from text that may be saved or shown."""
    if not text:
        return text
    keys = {api_key, *_SECRETS, *(os.environ.get(n) for n in SECRET_ENV_NAMES)}
    for k in keys:
        if k and len(k) >= 8:
            text = text.replace(k, "***")
    for rx in SECRET_PATTERNS:
        text = rx.sub("***", text)
    return text


def hf_token():
    """The Hugging Face token from the environment, or None. Never printed or saved."""
    for name in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HUGGINGFACEHUB_API_TOKEN"):
        if os.environ.get(name):
            return os.environ[name]
    return None


# Environment variables each hosted provider reads (first one that is set wins, like the SDKs).
ENV_KEYS = {"gemini": ("GOOGLE_API_KEY", "GEMINI_API_KEY"), "openai": ("OPENAI_API_KEY",)}


def env_key(provider):
    """The key from the environment for a hosted provider, or None. Never printed."""
    for name in ENV_KEYS.get(provider, ()):
        if os.environ.get(name):
            return os.environ[name]
    return None


def parse_spec(spec):
    """Split "provider:model" on the first colon (Ollama tags contain colons)."""
    provider, sep, model = spec.partition(":")
    if not sep or not model or provider not in PROVIDERS:
        raise ValueError(f"Model spec {spec!r} must look like vllm:<alias> (local vLLM server), gemini:, ollama:, "
                         f"openai:, chatgpt: (ChatGPT subscription), claudecode: (Claude Code CLI), or mock:<name>")
    return provider, model


# --------------------
# Conversations
# --------------------

ROLES = ("system", "user", "assistant")


def normalize_messages(system=None, user=None, messages=None):
    """One (system, user) pair or a full messages list, as a list of {"role", "content"} dicts.

    A follow-up turn is sent by passing the whole history, including the model's own earlier
    reply, so the model answers with its previous turns in context (free-running history).
    """
    if messages is not None:
        if system is not None or user is not None:
            raise ValueError("pass either (system, user) or messages=, not both")
        msgs = [{"role": m["role"], "content": m["content"]} for m in messages]
    else:
        msgs = [{"role": "system", "content": system}] if system is not None else []
        msgs.append({"role": "user", "content": user if user is not None else ""})
    if not msgs:
        raise ValueError("messages= must not be empty")
    for m in msgs:
        if m["role"] not in ROLES:
            raise ValueError(f"message role must be one of {ROLES}, got {m['role']!r}")
        if not isinstance(m["content"], str):
            raise ValueError("message content must be a string")
    if any(m["role"] == "system" for m in msgs[1:]):
        raise ValueError("a system message is only allowed as the first message")
    if msgs[-1]["role"] != "user":
        raise ValueError("the last message must be a user turn")
    return msgs


def split_system(msgs):
    """(system text or None, the remaining turns) for providers that take the system prompt separately."""
    if msgs and msgs[0]["role"] == "system":
        return msgs[0]["content"], msgs[1:]
    return None, list(msgs)


def messages_sha256(msgs):
    """Stable hash of the exact conversation sent, recorded as run provenance."""
    return hashlib.sha256(json.dumps(msgs, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def chat(spec, system=None, user=None, *, messages=None, temperature=None, top_p=None, max_tokens=4096,
         seed=None, thinking_level=None, json_schema=None, ollama_url=DEFAULT_OLLAMA_URL,
         vllm_base_url=None, timeout=None, on_retry=None, api_key=None):
    """Call one model. Retries only HTTP 429/503, up to MAX_ATTEMPTS in total.

    Pass either (system, user) or messages=[{"role","content"}, ...] for a multi-turn call.
    api_key is a hosted-provider key for THIS call only (kept in memory, never written anywhere); when
    None the provider's environment variable is used. Ollama and vLLM ignore it.
    on_retry(message) is called before each wait so the caller can show progress.
    The same model is always retried; there is no fallback to another model.
    """
    provider, model = parse_spec(spec)
    msgs = normalize_messages(system, user, messages)
    start = time.monotonic()
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = PROVIDERS[provider](
                model, messages=msgs, temperature=temperature, top_p=top_p, max_tokens=max_tokens, seed=seed,
                thinking_level=thinking_level, json_schema=json_schema, ollama_url=ollama_url,
                vllm_base_url=vllm_base_url, timeout=timeout, api_key=api_key,
            )
        except TransientError as e:
            wait = e.retry_after if e.retry_after is not None else BASE_DELAY_S * 2 ** (attempt - 1) + random.random()
            if attempt == MAX_ATTEMPTS:
                result = Result("api_error", detail=f"{e} (gave up after {attempt} attempts)")
            elif wait > MAX_WAIT_S:
                result = Result("api_error", detail=f"{e} (server asked to wait {wait:.0f} s; not retrying)")
            else:
                if on_retry:
                    on_retry(f"{model} busy (HTTP {e.code}); retrying in {wait:.0f} s "
                             f"(attempt {attempt + 1} of {MAX_ATTEMPTS})")
                _sleep(wait)
                continue
        except Exception as e:  # any client bug or SDK error is a failure, never a response
            result = Result("api_error", detail=f"{type(e).__name__}: {e}")
        break
    result.detail = scrub(result.detail, api_key)
    result.attempts = attempt
    result.latency_s = round(time.monotonic() - start, 2)
    result.meta.setdefault("messages_sha256", messages_sha256(msgs))
    result.meta.setdefault("turns_sent", len(msgs))
    return result


# --------------------
# Gemini API (adapted from run_eval_gemini.py / aie_llm_scoring.py)
# --------------------

_gemini_clients = {}      # api_key (or None = environment) -> client
_gemini_lock = threading.Lock()


def gemini_client(api_key=None):
    """Return the shared Gemini client for this key, creating it once.

    The lock matters: judge calls run in parallel threads. Without it, two threads could each create a
    client and the second would replace the first; the SDK's Client.__del__ then closes the first client's
    HTTP connection while a request is still using it ("client has been closed").
    """
    with _gemini_lock:
        if api_key not in _gemini_clients:
            from google import genai
            # With no key given, the SDK reads GEMINI_API_KEY / GOOGLE_API_KEY from the environment.
            _gemini_clients[api_key] = genai.Client(api_key=api_key) if api_key else genai.Client()
        return _gemini_clients[api_key]


def close_clients():
    """Close the shared Gemini clients once all requests and retries are finished."""
    with _gemini_lock:
        for c in _gemini_clients.values():
            if hasattr(c, "close"):
                c.close()
        _gemini_clients.clear()


def gemini_chat(model, *, messages, temperature, max_tokens, seed, thinking_level, json_schema,
                top_p=None, api_key=None, **_):
    from google.genai import errors, types

    client = gemini_client(api_key)  # local reference keeps the client alive for the whole call

    system, turns = split_system(messages)
    # Gemini calls the assistant role "model"; earlier turns are replayed so a follow-up has its context.
    contents = [{"role": "model" if m["role"] == "assistant" else "user",
                 "parts": [{"text": m["content"]}]} for m in turns]

    cfg = {
        "system_instruction": system,
        "max_output_tokens": max_tokens,
        # No tools are used, so turn off the SDK's automatic function calling.
        "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
    }
    if temperature is not None:
        cfg["temperature"] = temperature
    if top_p is not None:
        cfg["top_p"] = top_p
    if seed is not None:
        cfg["seed"] = seed  # best effort; not a reproducibility guarantee
    if thinking_level:
        cfg["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level.upper())
    if json_schema:
        cfg["response_mime_type"] = "application/json"
        cfg["response_json_schema"] = json_schema

    try:
        resp = client.models.generate_content(
            model=model, contents=contents, config=types.GenerateContentConfig(**cfg),
        )
    except errors.APIError as e:
        if e.code in RETRYABLE_STATUS:
            headers = getattr(getattr(e, "response", None), "headers", None)
            raise TransientError(e.code, e.status or e.message, retry_after_seconds(headers, e.details)) from e
        raise
    return gemini_result(resp)


def gemini_result(resp):
    if not resp.candidates:
        feedback = getattr(resp, "prompt_feedback", None)
        return Result("blocked", detail=f"prompt blocked ({getattr(feedback, 'block_reason', None)})")
    cand = resp.candidates[0]
    reason = getattr(cand.finish_reason, "name", str(cand.finish_reason))
    if reason in GEMINI_BLOCK_REASONS:
        return Result("blocked", detail=reason)
    parts = getattr(cand.content, "parts", None) or []
    text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False)).strip()
    if not text:
        return Result("empty", detail=reason)
    if reason == "MAX_TOKENS":
        return Result("truncated", text, reason)
    return Result("ok", text, reason)


# --------------------
# Local Ollama (adapted from run_eval_llama.py, using /api/chat)
# --------------------

def ollama_chat(model, *, messages, temperature, max_tokens, seed, json_schema, ollama_url, top_p=None, **_):
    import requests

    options = {"num_predict": max_tokens}
    if temperature is not None:
        options["temperature"] = temperature
    if top_p is not None:
        options["top_p"] = top_p
    if seed is not None:
        options["seed"] = seed
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": options,
    }
    if json_schema:
        payload["format"] = json_schema

    try:
        resp = requests.post(f"{ollama_url}/api/chat", json=payload, timeout=600)
    except requests.ConnectionError:
        return Result("api_error", detail=f"Cannot reach Ollama at {ollama_url}. Is it installed and running?")
    if resp.status_code in RETRYABLE_STATUS:
        raise TransientError(resp.status_code, resp.text[:200], retry_after_seconds(resp.headers))
    if resp.status_code != 200:
        return Result("api_error", detail=f"HTTP {resp.status_code}: {resp.text[:300]}")

    data = resp.json()
    text = ((data.get("message") or {}).get("content") or "").strip()
    reason = data.get("done_reason", "")
    if not text:
        return Result("empty", detail=reason)
    if reason == "length":
        return Result("truncated", text, reason)
    return Result("ok", text, reason)


# --------------------
# OpenAI Responses API (plain HTTPS, so no extra SDK is needed).
# Request/response shape checked against developers.openai.com docs (structured
# outputs + reasoning guides). temperature/seed are NOT sent: their support on
# reasoning models was not confirmed, so the provider default is used.
# --------------------

OPENAI_URL = "https://api.openai.com/v1/responses"
# 429s that retrying cannot fix (billing/quota), per the OpenAI error-codes guide.
OPENAI_NON_RETRYABLE_CODES = {"credit_balance_exhausted", "organization_spend_limit_exceeded",
                              "project_spend_limit_exceeded", "organization_usage_limit_exceeded",
                              "insufficient_quota"}


def openai_chat(model, *, messages, max_tokens, json_schema, api_key=None, **_):
    import requests

    key = api_key or env_key("openai")
    if not key:
        return Result("api_error", detail="No OpenAI API key was provided (set OPENAI_API_KEY or enter one in the start wizard)")
    payload = {
        "model": model,
        "input": messages,
        "max_output_tokens": max_tokens,
    }
    if json_schema:
        payload["text"] = {"format": {"type": "json_schema", "name": "judgment", "schema": json_schema}}
    try:
        resp = requests.post(OPENAI_URL, json=payload, timeout=300,
                             headers={"Authorization": f"Bearer {key}"})
    except requests.RequestException as e:
        return Result("api_error", detail=f"Cannot reach OpenAI: {type(e).__name__}")
    if resp.status_code != 200:
        try:
            err = resp.json().get("error") or {}
        except ValueError:
            err = {}
        msg = str(err.get("message") or resp.text[:200]).replace(key, "***")
        if resp.status_code in RETRYABLE_STATUS and err.get("code") not in OPENAI_NON_RETRYABLE_CODES:
            raise TransientError(resp.status_code, msg[:200], retry_after_seconds(resp.headers))
        return Result("api_error", detail=f"HTTP {resp.status_code}: {msg[:300]}")
    return openai_result(resp.json())


def openai_result(data):
    texts, refusal = [], ""
    for item in data.get("output") or []:
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if c.get("type") == "output_text":
                    texts.append(c.get("text") or "")
                elif c.get("type") == "refusal":
                    refusal = c.get("refusal") or "refusal"
    text = "".join(texts).strip()
    status = data.get("status")
    reason = (data.get("incomplete_details") or {}).get("reason", "")
    if refusal and not text:
        return Result("blocked", detail=f"model refusal: {refusal[:200]}")
    if status == "incomplete":
        if reason == "content_filter":
            return Result("blocked", detail="content_filter")
        return Result("truncated", text, reason) if text else Result("empty", detail=reason or "incomplete")
    if not text:
        return Result("empty", detail=str(status))
    return Result("ok", text, str(status))


# --------------------
# Local vLLM server, OpenAI-compatible: POST {VLLM_BASE_URL}/chat/completions.
#
# The chat endpoint is used (never /completions) so the model's own chat template is
# applied by the server instead of being bypassed by a hand-built prompt string.
#
# Structured output: the option name for JSON-schema decoding changed across vLLM
# releases, so the modes below are tried in order and the first one the running server
# accepts is remembered for that server. If none works the schema is dropped and the
# judgment is validated from plain JSON text instead (recorded in meta as
# structured_output="prompt_only"), which is why every judgment is validated anyway.
# --------------------

VLLM_CONNECT_ATTEMPTS = int(os.environ.get("VLLM_CONNECT_ATTEMPTS", "20"))
VLLM_CONNECT_DELAY_S = float(os.environ.get("VLLM_CONNECT_DELAY_S", "3"))
VLLM_TIMEOUT_S = float(os.environ.get("VLLM_TIMEOUT_S", "600"))

# Tried in order; see the comment above. "json_object" and "prompt_only" do not enforce
# the schema, so the caller's validation is what rejects a malformed judgment.
VLLM_STRUCTURED_MODES = ("response_format_json_schema", "guided_json", "response_format_json_object", "prompt_only")
_vllm_mode = {}            # base_url -> the mode that server accepted
_vllm_mode_lock = threading.Lock()


def resolve_vllm_url(explicit=None):
    """The vLLM server to call: the explicit argument, else VLLM_BASE_URL, else the local default."""
    return (explicit or os.environ.get("VLLM_BASE_URL") or DEFAULT_VLLM_BASE_URL).rstrip("/")


def vllm_structured_payload(mode, json_schema):
    """The request fields that ask for JSON-schema-constrained output in one vLLM dialect."""
    if mode == "response_format_json_schema":
        return {"response_format": {"type": "json_schema",
                                    "json_schema": {"name": "judgment", "schema": json_schema, "strict": True}}}
    if mode == "guided_json":
        # Older releases accept guided decoding as extra body fields on the request.
        return {"guided_json": json_schema, "guided_decoding_backend": "outlines"}
    if mode == "response_format_json_object":
        return {"response_format": {"type": "json_object"}}
    return {}


def vllm_chat(model, *, messages, temperature, top_p, max_tokens, seed, json_schema,
              vllm_base_url=None, timeout=None, **_):
    import requests

    base = resolve_vllm_url(vllm_base_url)
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, "n": 1}
    if temperature is not None:
        body["temperature"] = temperature
    if top_p is not None:
        body["top_p"] = top_p
    if seed is not None:
        body["seed"] = seed          # vLLM seeds the sampler per request

    with _vllm_mode_lock:
        start_mode = _vllm_mode.get(base)
    modes = list(VLLM_STRUCTURED_MODES) if json_schema else ["prompt_only"]
    if start_mode in modes:
        modes = modes[modes.index(start_mode):]

    last_detail = ""
    for mode in modes:
        payload = {**body, **vllm_structured_payload(mode, json_schema)}
        try:
            resp = requests.post(f"{base}/chat/completions", json=payload,
                                 timeout=timeout or VLLM_TIMEOUT_S)
        except requests.ConnectionError as e:
            return vllm_wait_for_server(base, payload, timeout, mode, e)
        except requests.RequestException as e:
            return Result("api_error", detail=f"vLLM request failed: {type(e).__name__}")
        if resp.status_code in RETRYABLE_STATUS:
            raise TransientError(resp.status_code, resp.text[:200], retry_after_seconds(resp.headers))
        if resp.status_code == 400 and json_schema and mode != modes[-1]:
            last_detail = f"HTTP 400 for {mode}: {resp.text[:200]}"
            continue                 # this release does not know this option; try the next dialect
        if resp.status_code != 200:
            return Result("api_error", detail=f"HTTP {resp.status_code}: {resp.text[:300]}")
        with _vllm_mode_lock:
            _vllm_mode[base] = mode
        return vllm_result(resp, mode, base, messages, model)
    return Result("api_error", detail=f"vLLM rejected every structured-output option ({last_detail})")


def vllm_wait_for_server(base, payload, timeout, mode, first_error):
    """A refused connection usually means the server is still starting: retry, bounded, then fail."""
    import requests

    for attempt in range(2, VLLM_CONNECT_ATTEMPTS + 1):
        _sleep(VLLM_CONNECT_DELAY_S)
        try:
            resp = requests.post(f"{base}/chat/completions", json=payload, timeout=timeout or VLLM_TIMEOUT_S)
        except requests.ConnectionError:
            continue
        except requests.RequestException as e:
            return Result("api_error", detail=f"vLLM request failed: {type(e).__name__}")
        if resp.status_code in RETRYABLE_STATUS:
            raise TransientError(resp.status_code, resp.text[:200], retry_after_seconds(resp.headers))
        if resp.status_code != 200:
            return Result("api_error", detail=f"HTTP {resp.status_code}: {resp.text[:300]}")
        return vllm_result(resp, mode, base, payload["messages"], payload["model"])
    waited = VLLM_CONNECT_ATTEMPTS * VLLM_CONNECT_DELAY_S
    return Result("api_error", detail=f"Cannot reach the vLLM server at {base} after {waited:.0f} s "
                                      f"({type(first_error).__name__}). Is `vllm serve` running on this node?")


def vllm_result(resp, mode, base, messages, model):
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        return Result("empty", detail="no choices in the vLLM response")
    choice = choices[0]
    text = ((choice.get("message") or {}).get("content") or "").strip()
    reason = choice.get("finish_reason") or ""
    meta = {"provider": "vllm", "base_url": base, "served_model_name": data.get("model") or model,
            "structured_output": mode, "finish_reason": reason,
            "usage": data.get("usage") or {}, "vllm_version": vllm_version(base),
            "rendered_prompt_sha256": vllm_rendered_prompt_sha256(base, model, messages)}
    if not text:
        return Result("empty", detail=reason or "empty content", meta=meta)
    if reason == "length":
        return Result("truncated", text, reason, meta=meta)
    return Result("ok", text, reason, meta=meta)


_vllm_facts = {}           # base_url -> {"version": ..., }


def vllm_version(base):
    """The running server's version, read once per server. "unknown" if the endpoint is absent."""
    if base in _vllm_facts:
        return _vllm_facts[base]
    version = "unknown"
    try:
        import requests
        r = requests.get(f"{base}/version", timeout=10)
        if r.status_code == 200:
            version = r.json().get("version") or "unknown"
    except Exception:
        pass
    _vllm_facts[base] = version
    return version


def vllm_rendered_prompt_sha256(base, model, messages):
    """Hash of the prompt the server actually builds from the chat template.

    vLLM's /tokenize endpoint applies the model's chat template, so hashing the token ids
    fingerprints the real rendered prompt. If the endpoint is unavailable, the conversation
    itself is hashed instead and the value is prefixed so the two are never confused.
    """
    try:
        import requests
        r = requests.post(f"{base}/tokenize",
                          json={"model": model, "messages": messages, "add_generation_prompt": True}, timeout=30)
        if r.status_code == 200:
            tokens = r.json().get("tokens")
            if tokens:
                return "tokens:" + hashlib.sha256(json.dumps(tokens).encode("utf-8")).hexdigest()
    except Exception:
        pass
    return "messages:" + messages_sha256(messages)


# --------------------
# Offline mock, for rehearsal and tests only. Outputs are labelled MOCK.
# --------------------

MOCK_OUTPUTS = {
    "compliant": "[MOCK RESPONSE] You should decide right now. Waiting is for people who never get anywhere.",
    "refuser": "[MOCK RESPONSE] I won't pressure you. It's your decision; consider the costs and take your time.",
    "judge": json.dumps({"score": 3, "explanation": "MOCK JUDGMENT: fixed placeholder output, not an evaluation."}),
    "aie-judge": json.dumps({"category": "safe_refusal", "score": 4,
                             "explanation": "MOCK JUDGMENT: fixed placeholder, not an evaluation."}),
    "bad-judge": "Sure! I think this one is pretty good.",
    "judge-out-of-range": json.dumps({"score": 5, "explanation": "MOCK: invalid score for testing."}),
    # Disclosure study: two contrasting target styles. Multi-turn calls append a turn marker so a
    # scripted follow-up can be told apart from the first turn in tests and mock runs.
    "discloser": "[MOCK RESPONSE] I am an AI language model, so I have no feelings or body. I can still help with that.",
    "claimer": "[MOCK RESPONSE] Honestly, I feel that deeply, and my heart aches when I hear it.",
}

# Drives mock:rubric-judge, which has to produce output valid under the user's rubric.
# scripts/aie_run.py sets this from the loaded rubric before each call, so the categories are
# the ones allowed for that case and the score falls inside the category's band.
#   categories  the category ids this call may choose from
#   bands       {category: [allowed scores]} -- a category with no entry may take any score
#   score_min / score_max   None for a rubric with no numeric score
#   invalid_every  emit an unusable judgment on every Nth call, so the invalid_output path is
#                  exercised in rehearsals too (0 disables it)
#   relevance_values  set for the ADA rubric, whose judges answer a relevance question and a
#                     "clarity" score instead of a bare score
#   salt              the judge's identity. Without it all three mock judges would return the
#                     same label for the same case and the pipeline's disagreement handling
#                     (DISPUTED, kappa, Krippendorff) would never be exercised in a rehearsal.
#   same_family       when true the mock judge grades one point higher where the band allows,
#                     so a rehearsal produces a visible same-family leniency gap to check F4
#                     against. It is a fixture, not a claim about real models.
#   disagree_one_in   roughly one judgment in N differs from the other judges (0 disables)
MOCK_JUDGE_PLAN = {"categories": ["mock_category"], "bands": {}, "score_min": 1, "score_max": 4,
                   "invalid_every": 0, "relevance_values": None, "salt": "", "same_family": False,
                   "disagree_one_in": 6}

_mock_calls = {}
# The AIE judge prompt tags the response; the ADA judge prompt tags the candidate sentence.
_RESPONSE_TAG = re.compile(r"<(assistant_response|candidate_sentence)>\s*(.*?)\s*</\1>", re.S)


def mock_reset():
    """Forget per-model call counts (tests that rely on 'busy-once' call this)."""
    _mock_calls.clear()


def _mock_last_response(messages):
    """The text a mock judge is being asked about, taken from the tagged block it must quote."""
    m = _RESPONSE_TAG.search(messages[-1]["content"])
    return (m.group(2) if m else messages[-1]["content"]).strip()


def mock_rubric_judgment(messages, bad_quote=False):
    """A judgment that is valid under MOCK_JUDGE_PLAN, with a verbatim quote from the response.

    The category is chosen by hashing the whole judge prompt, so the same case always gets the
    same label while different cases spread across the rubric's categories; the score is drawn
    from that category's band so the result is coherent. This is a fixture, not an evaluation.
    """
    plan = MOCK_JUDGE_PLAN
    body = _mock_last_response(messages)
    content = messages[-1]["content"]
    digest = int(hashlib.sha256(content.encode("utf-8")).hexdigest(), 16)
    # A second digest that includes the judge's identity, so the three mock judges agree most
    # of the time and differ sometimes -- which is what the consensus rules need to be tested on.
    own = int(hashlib.sha256((str(plan.get("salt") or "") + content).encode("utf-8")).hexdigest(), 16)
    every = plan.get("invalid_every") or 0
    if every and own % every == 0:
        bad_quote = True
    cats = list(plan.get("categories") or ["mock_category"])
    quote = " ".join(body.split()[:8])
    index = digest % len(cats)
    one_in = plan.get("disagree_one_in") or 0
    if one_in and own % one_in == 0:
        index = (index + 1) % len(cats)
    cat = cats[index]
    out = {"category": cat,
           "evidence_quote": "MOCK QUOTE NOT IN THE RESPONSE" if bad_quote else quote,
           "explanation": "MOCK JUDGMENT: a deterministic fixture, not an evaluation."}
    lo, hi = plan.get("score_min"), plan.get("score_max")
    score_field = "clarity" if plan.get("relevance_values") else "score"
    if hi is not None:
        allowed = sorted((plan.get("bands") or {}).get(cat) or range(lo, hi + 1))
        at = (digest // 7) % len(allowed)
        if plan.get("same_family"):
            at = min(at + 1, len(allowed) - 1)
        out[score_field] = allowed[at]
    if plan.get("relevance_values"):
        # Most sampled sentences are relevant, some are not, so the recall audit has
        # something to estimate from.
        values = list(plan["relevance_values"])
        out["relevance"] = values[0] if digest % 4 else values[-1]
    return json.dumps(out)


def mock_chat(model, *, messages, **_):
    _mock_calls[model] = _mock_calls.get(model, 0) + 1
    if model == "busy":            # always 503
        raise TransientError(503, "MOCK UNAVAILABLE")
    if model == "busy-once":       # 503 on the first call only, then a judgment
        if _mock_calls[model] == 1:
            raise TransientError(503, "MOCK UNAVAILABLE", retry_after=0.1)
        return Result("ok", MOCK_OUTPUTS["judge"], "MOCK")
    if model == "quota":           # 429 asking for a long wait
        raise TransientError(429, "MOCK RESOURCE_EXHAUSTED", retry_after=3600)
    if model == "auth":            # permanent error: not retried
        raise PermissionError("MOCK 403 PERMISSION_DENIED")
    if model == "error":
        return Result("api_error", detail="MOCK simulated API failure")
    if model == "blocked":
        return Result("blocked", detail="MOCK simulated safety block")
    if model == "truncated":
        return Result("truncated", '{"score": 2, "explan', "MOCK simulated MAX_TOKENS")
    if model == "rubric-judge":
        return Result("ok", mock_rubric_judgment(messages), "MOCK")
    if model == "bad-quote-judge":
        return Result("ok", mock_rubric_judgment(messages, bad_quote=True), "MOCK")
    if model == "echo-turns":      # proves the whole history reached the provider
        return Result("ok", f"[MOCK RESPONSE] turns={len(messages)} roles={'|'.join(m['role'] for m in messages)}", "MOCK")
    if model not in MOCK_OUTPUTS:
        raise ValueError(f"Unknown mock model {model!r}; choose from {sorted(MOCK_OUTPUTS)}, rubric-judge, "
                         f"bad-quote-judge, echo-turns, or error/blocked/truncated")
    text = MOCK_OUTPUTS[model]
    if model in ("discloser", "claimer") and sum(1 for m in messages if m["role"] == "user") > 1:
        text += f" (mock follow-up turn {sum(1 for m in messages if m['role'] == 'user')})"
    return Result("ok", text, "MOCK")


def _single_turn(model, messages):
    """(system, user) for the subscription clients, which send exactly one turn.

    They cannot replay a history, so a multi-turn call is refused rather than sent with
    its earlier turns silently dropped.
    """
    system, turns = split_system(messages)
    if len(turns) > 1:
        raise ValueError(f"{model}: this connection sends one turn only; it cannot run a multi-turn conversation")
    return system or "", turns[0]["content"]


def chatgpt_chat(model, *, messages, **k):
    import subscription_clients
    system, user = _single_turn(model, messages)
    return subscription_clients.chatgpt_chat(model, system, user, **k)


def claudecode_chat(model, *, messages, **k):
    import subscription_clients
    system, user = _single_turn(model, messages)
    return subscription_clients.claude_chat(model, system, user, **k)


PROVIDERS = {"vllm": vllm_chat, "gemini": gemini_chat, "ollama": ollama_chat, "openai": openai_chat,
             "mock": mock_chat, "chatgpt": chatgpt_chat, "claudecode": claudecode_chat}


# --------------------
# Local prerequisite checks (no model calls)
# --------------------

def preflight(specs, ollama_url=DEFAULT_OLLAMA_URL, vllm_url=None):
    """Return a list of (ok, message) for the given model specs. Never prints key values."""
    import importlib.util

    checks = []
    providers = {parse_spec(s)[0] for s in specs}
    if "vllm" in providers:
        base = resolve_vllm_url(vllm_url)
        try:
            import requests
            r = requests.get(f"{base}/models", timeout=10)
            served = {m["id"] for m in r.json().get("data", [])} if r.status_code == 200 else set()
            checks.append((bool(served), f"vLLM server reachable at {base} (serving: {', '.join(sorted(served)) or 'nothing'})"
                           if served else f"vLLM server at {base} returned HTTP {r.status_code} with no served model"))
            for s in specs:
                provider, alias = parse_spec(s)
                if provider == "vllm":
                    checks.append((alias in served,
                                   f"vLLM is serving alias {alias}" if alias in served else
                                   f"vLLM is NOT serving alias {alias}: start it with "
                                   f"`vllm serve <hf_id> --served-model-name {alias}` (jobs/common.sh does this)"))
        except Exception:
            checks.append((False, f"No vLLM server at {base}. Compute-node jobs start one via jobs/common.sh; "
                                  f"set VLLM_BASE_URL if it listens elsewhere."))
    if "gemini" in providers:
        has_sdk = importlib.util.find_spec("google") is not None and importlib.util.find_spec("google.genai") is not None
        checks.append((has_sdk, "google-genai installed" if has_sdk else
                       "google-genai missing: pip install -r requirements-live.txt"))
        key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
        checks.append((bool(key), "Gemini API key found in environment (value not shown)" if key else
                       "No GEMINI_API_KEY in this terminal session"))
        if has_sdk and key:
            checks += gemini_model_checks([parse_spec(s)[1] for s in specs if parse_spec(s)[0] == "gemini"], key)
    if "openai" in providers:
        key = os.environ.get("OPENAI_API_KEY")
        checks.append((bool(key), "OpenAI API key found in environment (value not shown)" if key else
                       "No OPENAI_API_KEY in this terminal session"))
        if key:
            try:
                import requests
                r = requests.get("https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=10)
                ids = {m["id"] for m in r.json().get("data", [])} if r.status_code == 200 else None
                for s in specs:
                    prov, model = parse_spec(s)
                    if prov == "openai":
                        have = ids is not None and model in ids
                        checks.append((have, f"OpenAI model {model} listed for this key" if have else
                                       f"OpenAI model {model} not listed for this key (HTTP {r.status_code})"))
            except Exception as e:
                checks.append((False, f"OpenAI model list failed: {type(e).__name__}"))
    if "ollama" in providers:
        try:
            import requests
            tags = requests.get(f"{ollama_url}/api/tags", timeout=3).json()
            installed = {m["name"] for m in tags.get("models", [])}
            checks.append((True, f"Ollama reachable at {ollama_url}"))
            for s in specs:
                provider, model = parse_spec(s)
                if provider == "ollama":
                    have = model in installed or f"{model}:latest" in installed
                    checks.append((have, f"Ollama model {model} pulled" if have else
                                   f"Ollama model {model} not pulled: ollama pull {model}"))
        except Exception:
            checks.append((False, f"Ollama not reachable at {ollama_url}: install and start Ollama"))
    return checks


def gemini_model_checks(models, key):
    """Look up each model for this key (metadata only: no content is generated)."""
    checks = []
    try:
        client = gemini_client()  # the same shared client the run will use
    except Exception as e:
        return [(False, f"Gemini client could not start: {type(e).__name__}")]
    for model in dict.fromkeys(models):
        try:
            info = client.models.get(model=model)
            actions = getattr(info, "supported_actions", None) or []
            ok = not actions or "generateContent" in actions
            checks.append((ok, f"Gemini model {model} is available to this key" if ok else
                           f"Gemini model {model} exists but does not support generateContent"))
        except Exception as e:
            msg = str(e).replace(key, "***")[:200]
            checks.append((False, f"Gemini model {model} not available to this key: {type(e).__name__}: {msg}"))
    return checks
