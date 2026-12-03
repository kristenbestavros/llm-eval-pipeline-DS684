"""Chat clients: a local vLLM server, and an offline mock for rehearsals and tests.

A model is named by a spec "provider:model", e.g. "vllm:llama" or "mock:rubric-judge".
Every call returns a Result with a status. Failures (api_error, empty) carry no text, so
they can never be mistaken for a model response or turned into a score.

A call takes either one (system, user) pair or a full `messages=` list.

No hosted provider and no API key is involved. A Hugging Face token, if one is needed for a
gated repository, is read from HF_TOKEN and is scrubbed from anything printed or saved.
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

DEFAULT_VLLM_BASE_URL = "http://127.0.0.1:8000/v1"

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


def retry_after_seconds(headers=None):
    """Server-requested wait from a Retry-After header (seconds or an HTTP date)."""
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
    return None


# The Hugging Face token is never printed, logged or saved: the study repository is public,
# and the token is only ever read from the environment (or existing `huggingface-cli` state).
SECRET_ENV_NAMES = ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HUGGINGFACEHUB_API_TOKEN")

# Token shapes that must be masked even when they are not in this process's environment
# (for example a token echoed back inside a server error message).
SECRET_PATTERNS = (re.compile(r"\bhf_[A-Za-z0-9]{16,}"),)


def scrub(text):
    """Remove any credential (in the environment, or token-shaped) from text that may be saved or shown."""
    if not text:
        return text
    for k in (os.environ.get(n) for n in SECRET_ENV_NAMES):
        if k and len(k) >= 8:
            text = text.replace(k, "***")
    for rx in SECRET_PATTERNS:
        text = rx.sub("***", text)
    return text


def hf_token():
    """The Hugging Face token from the environment, or None. Never printed or saved."""
    for name in SECRET_ENV_NAMES:
        if os.environ.get(name):
            return os.environ[name]
    return None


def parse_spec(spec):
    """Split "provider:model" on the first colon."""
    provider, sep, model = spec.partition(":")
    if not sep or not model or provider not in PROVIDERS:
        raise ValueError(f"Model spec {spec!r} must look like vllm:<alias> (local vLLM server) "
                         f"or mock:<name> (offline rehearsal)")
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


def messages_sha256(msgs):
    """Stable hash of the exact conversation sent, recorded as run provenance."""
    return hashlib.sha256(json.dumps(msgs, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def chat(spec, system=None, user=None, *, messages=None, temperature=None, top_p=None, max_tokens=4096,
         seed=None, json_schema=None, vllm_base_url=None, timeout=None, on_retry=None):
    """Call one model. Retries only HTTP 429/503, up to MAX_ATTEMPTS in total.

    Pass either (system, user) or messages=[{"role","content"}, ...] for a multi-turn call.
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
                json_schema=json_schema, vllm_base_url=vllm_base_url, timeout=timeout,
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
    result.detail = scrub(result.detail)
    result.attempts = attempt
    result.latency_s = round(time.monotonic() - start, 2)
    result.meta.setdefault("messages_sha256", messages_sha256(msgs))
    result.meta.setdefault("turns_sent", len(msgs))
    return result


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
VLLM_STRUCTURED_MODES = ("response_format_json_schema", "structured_outputs", "guided_json",
                         "response_format_json_object", "prompt_only")
_vllm_mode = {}            # base_url -> the mode that server accepted
_vllm_mode_lock = threading.Lock()


def resolve_vllm_url(explicit=None):
    """The vLLM server to call: the explicit argument, else VLLM_BASE_URL, else the local default."""
    return (explicit or os.environ.get("VLLM_BASE_URL") or DEFAULT_VLLM_BASE_URL).rstrip("/")


def server_root(base):
    """vLLM serves /version and /tokenize at the server root, not under /v1."""
    return base[:-3] if base.endswith("/v1") else base


def vllm_structured_payload(mode, json_schema):
    """The request fields that ask for JSON-schema-constrained output in one vLLM dialect."""
    if mode == "response_format_json_schema":
        return {"response_format": {"type": "json_schema",
                                    "json_schema": {"name": "judgment", "schema": json_schema, "strict": True}}}
    if mode == "structured_outputs":
        # Newer releases (which removed guided_json) take it under this field.
        return {"structured_outputs": {"json": json_schema}}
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
        if json_schema:
            # Remember only what a STRUCTURED request was accepted with. A plain call always
            # "succeeds" as prompt_only, and caching that would stop every later judgment
            # from even trying the schema options.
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
        r = requests.get(f"{server_root(base)}/version", timeout=10)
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
        r = requests.post(f"{server_root(base)}/tokenize",
                          json={"model": model, "messages": messages, "add_generation_prompt": True}, timeout=30)
        if r.status_code == 200:
            tokens = r.json().get("tokens")
            if tokens:
                return "tokens:" + hashlib.sha256(json.dumps(tokens).encode("utf-8")).hexdigest()
    except Exception:
        pass
    return "messages:" + messages_sha256(messages)


# --------------------
# Concurrency. vLLM batches concurrent requests on the GPU, so sending one at a time leaves
# most of it idle. Results come back in input order, so output files are written in the same
# order as a sequential run, and resuming works the same way.
# --------------------

DEFAULT_WORKERS = 16


def map_ordered(fn, items, workers):
    """fn(item) for every item, up to `workers` calls at once, yielded in input order."""
    if workers <= 1:
        for item in items:
            yield fn(item)
        return
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=workers) as pool:
        yield from pool.map(fn, items)


def workers_for(spec, requested):
    """The mock keeps call-order state (MOCK_JUDGE_PLAN, invalid_every), so it runs one at a time."""
    return 1 if spec.startswith("mock:") else max(1, int(requested))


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


PROVIDERS = {"vllm": vllm_chat, "mock": mock_chat}


# --------------------
# Local prerequisite checks (no model calls)
# --------------------

def preflight(specs, vllm_url=None):
    """Return a list of (ok, message) for the given model specs: is the vLLM server serving them?"""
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
    return checks

