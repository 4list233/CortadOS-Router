"""Which model server the local gate fronts on its node, and how: `ollama` (today's), `vllm-mlx` (an MLX
continuous-batching server, docs/LOCAL-RESOURCES.md "MLX backend") or `strata` (Strata on the Windows PC node, #145,
docs/LOCAL-RESOURCES.md "PC node (Strata)"). Read by the gate (local_gate.py) at startup and
by scripts/install_mlx_backend.sh (through this module's CLI) to build the vllm-mlx LaunchAgent. Stdlib only.

Config: a JSON file on the node, default ~/.config/cortados/local-backend.json (CORTADOS_LOCAL_BACKEND_CONFIG or the
gate's --backend-config). No file means `ollama` with no governor and no context limits, so the gate serves GET /api/tags
but refuses every model request until `ollama.models.<tag>.context_tokens` is configured (#183, fit_context).
Example with every key and its reason: tables/local-backend.example.json.

Why no protocol translator: vllm-mlx 0.6.0 serves the Anthropic Messages API itself (POST /v1/messages, read from its
source: server.create_anthropic_message, api/anthropic_adapter.py): text, tool_use / tool_result, streaming SSE
(message_start … content_block_delta incl. input_json_delta and thinking_delta … message_stop), stop reasons and usage.
So the provider's lane relays turns unchanged and the gate adapts only what differs, per backend:

  client route (unchanged)   ollama upstream      vllm-mlx upstream                  strata upstream
  GET  /api/tags             GET /api/tags        GET /v1/models, answered in        GET /v1/models, answered as the
                                                  /api/tags shape (models_to_tags)   served name (strata_tags)
  POST /v1/messages          POST /v1/messages    POST /v1/messages, body adapted    POST /v1/messages, model checked
                                                  (adapt_messages_body)              and set (adapt_messages_body)
  switch status models       GET /api/ps          GET /v1/models                     GET /v1/models (loaded ones)

The adaptation lives in the gate, not the provider's lane, because only the gate knows its node's backend: the lane
stays one Anthropic relay for every node, the gate's client-facing route set (ROUTES) does not grow, and the upstream
route each backend may receive is a fixed table here (UPSTREAM). What it changes on POST /v1/messages:
  * thinking: vllm-mlx ignores Anthropic's `thinking` field; it takes chat_template_kwargs.enable_thinking (Qwen3's
    chat template switch). `thinking.type` "disabled" → false, any other type → true; absent → the server's default
    (--default-chat-template-kwargs, false in the example). A client's own chat_template_kwargs.enable_thinking wins.
    vllm-mlx has no per-request thinking budget on this endpoint, so a think variant's budget_tokens is not enforced:
    max_tokens bounds thinking + answer, and the lane's #108 guard catches a turn that thinks its whole budget away.
  * model: vllm-mlx serves one model and 404s any other name. The request must name the served model (`name` and
    `name:latest` the same, as for Ollama) and is sent with the exact served name; another model is a clean 404 here,
    never silently served by the MLX model.
  * errors: FastAPI answers {"detail": ...}; the gate rewraps a non-Anthropic error body in Anthropic's error shape.

Strata (0.2.20, github.com/Niko1221/Strata) also serves the Anthropic Messages API itself (stream + tools), so the same
relay holds. What differs:
  * model: Strata serves ANY model name it is sent with its one loaded model ("any other name is still served"), so the
    gate enforces the name: the request must name strata.models.<key>.served_model_name (Strata's `aliases` entry, the
    id the provider's config gives the model), is sent with it, and another name is a clean 404, as for vllm-mlx.
  * thinking: passed through. Strata is started with "anthropic_thinking": "on_request", which maps a request without
    `thinking` to thinking off (what Claude Code's short helper calls need).
  * the model list: /v1/models lists the loaded model under the name Strata gives it, with an `unloaded` flag after its
    idle unload. The gate answers /api/tags with the served name only when one of the entry's `upstream_ids` (default:
    the served name) is listed, so the provider's probe sees exactly the configured id or nothing; `loaded` says whether
    a first turn will pay the ~3 minute load.
  * busy: Strata answers 503 "the GPU is in use by another program" (its min_free_vram_mib guard) and 429 when its
    queue times out. Both mean "not now": the gate answers its retryable 529 (STRATA_BUSY_STATUSES), which the provider
    routes elsewhere.
  * admission: Strata allocates the KV cache for its whole --max-context when it loads the model, so the 12 GB of VRAM
    is spent once at load (Strata's min_free_vram_mib guards that), not per request: the MLX governor's per-request byte
    budget does not apply and a `governor` section is refused. The gate's admission is a count, strata.max_inflight
    (default 1: Strata's --parallel is 1 on a 12 GB card), and a request whose max_tokens alone reaches the model's
    context_tokens is refused as never fitting (413). The prompt's own fit is Strata's to check (it counts tokens
    exactly; a byte bound here would refuse every Claude Code turn at 48K).
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from cortados_router import local_governor, node_policy

BACKENDS = ("ollama", "vllm-mlx", "strata")
DEFAULT_CONFIG = "~/.config/cortados/local-backend.json"
CONFIG_ENV = "CORTADOS_LOCAL_BACKEND_CONFIG"
# The upstream request each client route becomes, per backend. Nothing outside this table reaches a backend.
UPSTREAM = {
    "ollama": {("GET", "/api/tags"): ("GET", "/api/tags"), ("POST", "/v1/messages"): ("POST", "/v1/messages")},
    "vllm-mlx": {("GET", "/api/tags"): ("GET", "/v1/models"), ("POST", "/v1/messages"): ("POST", "/v1/messages")},
    "strata": {("GET", "/api/tags"): ("GET", "/v1/models"), ("POST", "/v1/messages"): ("POST", "/v1/messages")},
}
# The switch status's "models loaded" source.
LOADED = {"ollama": "/api/ps", "vllm-mlx": "/v1/models", "strata": "/v1/models"}
# Strata's "not now" answers (module docstring): the gate turns them into its retryable 529.
STRATA_BUSY_STATUSES = (429, 503)
# Strata on loopback: its own default port (`strata launch`); the gate is the only door from the tailnet.
STRATA_DEFAULT_UPSTREAM = "http://127.0.0.1:8080"
# strata.max_inflight default: Strata's --parallel on a 12 GB card ("fit to your card" picks 1 there).
STRATA_MAX_INFLIGHT = 1
STRATA_MODEL_KEYS = ("served_model_name", "context_tokens", "upstream_ids", "name", "quant", "gguf")
LAUNCH_LABEL = "com.cortados.vllm-mlx"
# The prompt guard: its source in this checkout, and its name in the venv's bin/ (install_mlx_backend.sh copies it).
GUARD_SOURCE = Path(__file__).resolve().parent.parent / "integrations" / "vllm-mlx" / "cortados_vllm_mlx_guard.py"
GUARD_NAME = "cortados-vllm-mlx-guard.py"
# The still-image checker the guard imports in vision mode (#125): this package's image_check.py, copied next to the
# guard under an importable name (the guard's directory is first on its sys.path).
IMAGE_CHECK_SOURCE = Path(__file__).resolve().parent / "image_check.py"
IMAGE_CHECK_NAME = "cortados_image_check.py"
# The prefix of the guard's refusal (cortados_vllm_mlx_guard.REFUSAL; a test keeps the two equal).
GUARD_REFUSAL = "cortados guard: prompt too long for this node's context"
# The chat_template_kwargs a request may carry to vllm-mlx, with the type each must have. Only what routing needs:
# enable_thinking, which the gate also sets from Anthropic's `thinking`. Anything else could change what the template
# renders (chat_template, tools, add_generation_prompt, ...) beyond what the input bound reads from the body.
# The server's own default (vllm_mlx.serve.default_chat_template_kwargs → --default-chat-template-kwargs) is merged
# into the same template call, so it is held to the same allowlist (check() and serve_argv()).
ALLOWED_TEMPLATE_KWARGS: dict[str, type] = {"enable_thinking": bool}
# vllm-mlx serve settings the example sets, and why (each becomes a CLI flag in serve_argv):
SERVE_DEFAULTS: dict[str, Any] = {
    "host": "127.0.0.1",            # loopback only: the gate is the one door from the tailnet (as for Ollama)
    "port": 8000,                   # vllm-mlx's default; the gate's upstream follows it
    "tool_call_parser": "auto",     # detects Qwen's XML and Hermes JSON tool calls; set the parser the bench used
    "reasoning_parser": "qwen3",    # splits <think>…</think> into Anthropic thinking blocks
    "max_tokens": 32768,            # default max_tokens when a request names none
    "max_request_tokens": 65536,    # the largest max_tokens a client may ask (Claude Code asks up to 64k)
    "timeout_s": 900,               # per request: 8 at once ran 131 s for 512 tokens; long answers need minutes
    "default_chat_template_kwargs": {"enable_thinking": False},   # no thinking unless asked (#108's rule)
}


# vllm_mlx.extra_args may add only these vllm-mlx 0.6.0 serve flags (vllm_mlx/cli.py), each matched by its exact name,
# as `--flag value` or `--flag=value` (True: takes a value) or alone (False). An allowlist, not a denylist: argparse
# keeps the LAST value of a repeated flag and expands abbreviations (`--ho` is `--host`), so an extra argument could
# otherwise undo the flags serve_argv sets for safety: --host (a backend with no authentication must stay on loopback
# behind the gate), --port, --max-num-seqs (the backend's own bound under the gate's admission), --max-tokens and
# --max-request-tokens (the reservation's default and ceiling), --timeout, the served name and the parsers. Every flag
# here changes sampling defaults, output pacing or lowers memory, never exposure, admission or the memory per request.
# Anything else (--api-key, --mcp-config, --kv-cache-quantization, --max-kv-size, ...) belongs in serve or the
# generator, with a review, not in extra_args.
EXTRA_ARGS_ALLOWED: dict[str, bool] = {
    "--default-temperature": True,
    "--default-top-p": True,
    "--default-top-k": True,
    "--default-min-p": True,
    "--default-presence-penalty": True,
    "--default-repetition-penalty": True,
    "--stream-interval": True,            # tokens per streamed chunk
    "--chunked-prefill-tokens": True,     # prefill in chunks: lowers peak memory
    "--disable-prefix-cache": False,      # no cross-request prefix cache: less memory
}


# vllm-mlx 0.6.0's serve flag that turns the prefix cache off (cli.py: enable_prefix_cache = --enable-prefix-cache,
# default on, and not --disable-prefix-cache; no flag turns it back on). The text route always carries it
# (text_argv); the guard's PREFIX_CACHE_FLAG is the same string (a test keeps the two equal).
PREFIX_CACHE_OFF = "--disable-prefix-cache"


class BackendConfigError(ValueError):
    pass


def template_kwargs_problem(kwargs: Any) -> str | None:
    """Why these chat_template_kwargs may not reach vllm-mlx's template call (ALLOWED_TEMPLATE_KWARGS), or None."""
    if not isinstance(kwargs, dict):
        return "chat_template_kwargs must be an object"
    for key, value in kwargs.items():
        kind = ALLOWED_TEMPLATE_KWARGS.get(key)
        if kind is None:
            shown = key if isinstance(key, str) and key.isidentifier() and len(key) <= 40 else "a key"
            return (f"chat_template_kwargs: {shown} is not allowed (allowed: "
                    f"{', '.join(sorted(ALLOWED_TEMPLATE_KWARGS))})")
        if type(value) is not kind:
            return f"chat_template_kwargs: {key} must be a {kind.__name__}"
    return None


def check_default_template_kwargs(value: Any) -> dict[str, Any]:
    """vllm_mlx.serve.default_chat_template_kwargs, held to the request allowlist: vllm-mlx merges the server default
    into every template call, so a `chat_template` here would render prompts no bound read from the body can see
    (BackendConfigError naming the problem). None or {} is no default."""
    if value is None:
        return {}
    why = template_kwargs_problem(value)
    if why is not None:
        raise BackendConfigError(f"vllm_mlx.serve.default_{why} (the server default reaches the same template call "
                                 "as a request's, so it has the same allowlist)")
    return dict(value)


def check_extra_args(extra: Any) -> list[str]:
    """vllm_mlx.extra_args, validated against EXTRA_ARGS_ALLOWED (BackendConfigError naming the first bad entry)."""
    if not isinstance(extra, list) or not all(isinstance(a, str) for a in extra):
        raise BackendConfigError("vllm_mlx.extra_args must be a list of strings")
    allowed = ", ".join(sorted(EXTRA_ARGS_ALLOWED))
    i = 0
    while i < len(extra):
        arg = extra[i]
        flag, eq, value = arg.partition("=")
        if flag not in EXTRA_ARGS_ALLOWED:
            what = f"flag {flag!r}" if flag.startswith("-") else f"argument {arg!r} (not a flag)"
            raise BackendConfigError(f"vllm_mlx.extra_args: {what} is not allowed (serve_argv sets host, port, "
                                     f"max-num-seqs, max-tokens and the rest itself); allowed: {allowed}")
        if EXTRA_ARGS_ALLOWED[flag]:
            if not eq:
                if i + 1 >= len(extra):
                    raise BackendConfigError(f"vllm_mlx.extra_args: {flag} needs a value")
                i += 1
                value = extra[i]
            if not value or (value.startswith("-") and not _number(value)):
                raise BackendConfigError(f"vllm_mlx.extra_args: {flag} needs a value, got {value!r}")
        elif eq:
            raise BackendConfigError(f"vllm_mlx.extra_args: {flag} takes no value")
        i += 1
    return list(extra)


def _number(v: str) -> bool:
    try:
        float(v)
    except ValueError:
        return False
    return True


def _expand(p: str) -> str:
    return os.path.expanduser(p)


def load(path: str | None = None, *, explicit: bool = False) -> dict[str, Any]:
    """The validated backend config: {"backend", "upstream", "served_model" (vllm-mlx), "model" (the model entry,
    vllm-mlx), "serve" (vllm-mlx settings), "governor" (local_governor settings, or None), "path"}.
    A missing file at the default path is Ollama with no governor; a missing file the caller named is an error."""
    p = path or os.environ.get(CONFIG_ENV) or None
    explicit = explicit or p is not None
    p = _expand(p or DEFAULT_CONFIG)
    if not os.path.exists(p):
        if explicit:
            raise BackendConfigError(f"backend config {p} not found")
        return {"backend": "ollama", "upstream": None, "served_model": None, "model": None, "serve": None,
                "governor": None, "read_timeout_s": None, "node_policy": None, "max_inflight": None, "path": None,
                "contexts": {}}
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as exc:
        raise BackendConfigError(f"backend config {p} unreadable: {type(exc).__name__}: {exc}") from None
    return check(raw, p)


def check(raw: Any, path: str | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise BackendConfigError("backend config must be a JSON object")
    backend = raw.get("backend", "ollama")
    if backend not in BACKENDS:
        raise BackendConfigError(f"backend must be one of {', '.join(BACKENDS)}, got {backend!r}")
    out: dict[str, Any] = {"backend": backend, "served_model": None, "model": None, "serve": None,
                           "max_inflight": None, "path": path}
    model = None
    if backend == "vllm-mlx":
        section = raw.get("vllm_mlx")
        if not isinstance(section, dict):
            raise BackendConfigError("backend vllm-mlx needs a `vllm_mlx` object")
        models = section.get("models")
        name = section.get("model")
        if not isinstance(models, dict) or not isinstance(name, str) or name not in models:
            raise BackendConfigError("vllm_mlx.model must name an entry of vllm_mlx.models (the model path is config)")
        model = models[name]
        if not isinstance(model, dict):
            raise BackendConfigError(f"vllm_mlx.models.{name} must be an object")
        for key in ("path", "served_model_name"):
            if not isinstance(model.get(key), str) or not model[key].strip():
                raise BackendConfigError(f"vllm_mlx.models.{name}.{key} must be a non-empty string")
        serve = dict(SERVE_DEFAULTS)
        for key, v in (section.get("serve") or {}).items():
            if key.startswith("_"):
                continue
            if key not in SERVE_DEFAULTS:
                raise BackendConfigError(f"vllm_mlx.serve: unknown key {key!r}")
            serve[key] = v
        if serve["host"] not in ("127.0.0.1", "::1", "localhost"):
            raise BackendConfigError("vllm_mlx.serve.host must be loopback: the gate is the only door to the backend")
        if isinstance(serve["port"], bool) or not isinstance(serve["port"], int) or not 0 < serve["port"] < 65536:
            raise BackendConfigError("vllm_mlx.serve.port must be a TCP port")
        serve["default_chat_template_kwargs"] = check_default_template_kwargs(serve["default_chat_template_kwargs"])
        venv = section.get("venv")
        if not isinstance(venv, str) or not venv.strip():
            raise BackendConfigError("vllm_mlx.venv must name the venv holding vllm-mlx")
        extra = check_extra_args(section.get("extra_args", []))
        out.update(served_model=model["served_model_name"].strip(), model={"key": name, **model}, serve=serve,
                   venv=venv, extra_args=extra)
    if backend == "ollama":
        # Fail closed (#183 review): without `ollama.models` no model has a known context, so fit_context refuses
        # every model request; the gate warns at startup (missing_contexts_warning). GET /api/tags still works.
        out["contexts"] = _check_ollama(raw["ollama"]) if "ollama" in raw else {}
    if backend == "strata":
        out.update(_check_strata(raw))
        model = out["model"]
    # Ollama without an `upstream` key: None, so the gate keeps its own --upstream (today's setting). vllm-mlx: the
    # address it is served on, from vllm_mlx.serve, unless `upstream` says otherwise. Strata: its loopback default.
    upstream = raw.get("upstream") or (f"http://{_host_for_url(out['serve']['host'])}:{out['serve']['port']}"
                                       if out["serve"] else STRATA_DEFAULT_UPSTREAM if backend == "strata" else None)
    if upstream is not None:
        u = urllib.parse.urlparse(upstream)
        if u.scheme != "http" or u.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise BackendConfigError(f"upstream must be http:// on loopback, got {upstream!r}")
    out["upstream"] = upstream
    # The gate's wait for each upstream read (local_gate --read-timeout, 300 s by default). A non-streaming vllm-mlx
    # answer sends nothing until it is whole, and at 8 at once a long one takes minutes, so the example sets it to the
    # server's own timeout_s. Absent: the gate's setting.
    rt = raw.get("read_timeout_s")
    if rt is not None and (isinstance(rt, bool) or not isinstance(rt, (int, float)) or not 0 < rt < 86400):
        raise BackendConfigError(f"read_timeout_s must be a positive number of seconds, got {rt!r}")
    out["read_timeout_s"] = float(rt) if rt is not None else None
    gov = raw.get("governor")
    if gov is not None and not isinstance(gov, dict):
        raise BackendConfigError("governor must be an object or absent")
    if gov is not None and backend == "strata":
        raise BackendConfigError("backend strata takes no `governor`: Strata allocates the KV cache for its whole "
                                 "context at load, so admission is strata.max_inflight (module docstring)")
    try:
        out["node_policy"] = node_policy.check_config(raw.get("node_policy"))
    except node_policy.PolicyConfigError as exc:
        raise BackendConfigError(str(exc)) from None
    if gov is not None and out["serve"] and "default_max_tokens" not in gov:
        # A request naming no max_tokens gets vllm-mlx's own default, so the governor reserves for that.
        gov = {**gov, "default_max_tokens": out["serve"]["max_tokens"]}
    try:
        out["governor"] = local_governor.check_config(gov, model) if gov is not None else None
    except local_governor.GovernorConfigError as exc:
        raise BackendConfigError(str(exc)) from None
    if model is not None and model.get("vision") not in (None, False) and out["governor"] is None:
        # Images are admitted only by the governor's reservation (image tokens, computed prefill bytes, image slots).
        raise BackendConfigError(f"vllm_mlx.models.{out['model']['key']}.vision "
                                 "needs a `governor` section: image turns are admitted by its reservation")
    return out


def _host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _check_strata(raw: dict[str, Any]) -> dict[str, Any]:
    """The `strata` section: {"model": "<key>", "models": {"<key>": {served_model_name, context_tokens, upstream_ids?,
    name?, quant?, gguf?}}, "max_inflight"?}. The model is configuration, not code (owner 2026-11-24: the PC's model is
    not final): another model is another entry and `model` names the one Strata serves."""
    section = raw.get("strata")
    if not isinstance(section, dict):
        raise BackendConfigError("backend strata needs a `strata` object")
    models, name = section.get("models"), section.get("model")
    if not isinstance(models, dict) or not isinstance(name, str) or name not in models:
        raise BackendConfigError("strata.model must name an entry of strata.models (the model is config)")
    m = models[name]
    if not isinstance(m, dict):
        raise BackendConfigError(f"strata.models.{name} must be an object")
    for key in m:
        if not key.startswith("_") and key not in STRATA_MODEL_KEYS:
            raise BackendConfigError(f"strata.models.{name}: unknown key {key!r}")
    served = m.get("served_model_name")
    if not isinstance(served, str) or not served.strip():
        raise BackendConfigError(f"strata.models.{name}.served_model_name must be a non-empty string (Strata's alias "
                                 "for the model, the id the provider's config gives it)")
    ctx = m.get("context_tokens")
    if isinstance(ctx, bool) or not isinstance(ctx, int) or ctx <= 0:
        raise BackendConfigError(f"strata.models.{name}.context_tokens must be a positive integer (the --max-context "
                                 "Strata was started with)")
    ids = m.get("upstream_ids", [served.strip()])
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i.strip() for i in ids):
        raise BackendConfigError(f"strata.models.{name}.upstream_ids must be a non-empty list of model names")
    n = section.get("max_inflight", STRATA_MAX_INFLIGHT)
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise BackendConfigError("strata.max_inflight must be a positive integer")
    for key in section:
        if not key.startswith("_") and key not in ("model", "models", "max_inflight"):
            raise BackendConfigError(f"strata: unknown key {key!r}")
    return {"served_model": served.strip(), "max_inflight": n,
            "model": {"key": name, **m, "served_model_name": served.strip(), "context_tokens": ctx,
                      "upstream_ids": [i.strip() for i in ids]}}


def strata_tags(cfg: dict[str, Any], raw: bytes) -> dict[str, Any] | None:
    """Strata's GET /v1/models as Ollama's /api/tags, naming ONLY the served model (module docstring): {"models":
    [{"name": served, "model": served, "loaded": bool}]} when one of its upstream_ids is listed, {"models": []} when
    none is, None when the answer is not a model list."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    want = {_normal(i) for i in cfg["model"]["upstream_ids"]}
    hit = [m for m in items if isinstance(m, dict) and isinstance(m.get("id"), str) and _normal(m["id"]) in want]
    if not hit:
        return {"models": []}
    served = cfg["served_model"]
    loaded = not any(m.get("unloaded") is True for m in hit)
    return {"models": [{"name": served, "model": served, "loaded": loaded}]}


def strata_loaded(cfg: dict[str, Any], raw: bytes) -> list[str] | None:
    """The switch status's loaded models on a Strata node: the served name when it is listed and not unloaded."""
    tags = strata_tags(cfg, raw)
    if tags is None:
        return None
    return [m["name"] for m in tags["models"] if m.get("loaded")]


def _normal(name: str) -> str:
    n = (name or "").strip()
    return n if not n or ":" in n.rsplit("/", 1)[-1] else n + ":latest"


TOO_DEEP = "body is nested too deeply"


class Refusal(Exception):
    """A request the gate answers itself: (status, Anthropic error type, message). Never retryable: the same body
    gets the same answer (the gate sends x-should-retry: false)."""

    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind = status, kind


def adapt_messages_body(cfg: dict[str, Any], raw: bytes) -> bytes:
    """POST /v1/messages as the backend gets it (module docstring). Ollama: the bytes unchanged. vllm-mlx: model checked
    and set to the served name, thinking mapped to chat_template_kwargs.enable_thinking. Strata: model checked and set
    to the served name, max_tokens checked against the context, everything else passed through. Refusal on a bad
    request."""
    if cfg["backend"] not in ("vllm-mlx", "strata"):
        return raw
    try:
        body = json.loads(raw)
    except RecursionError:
        raise Refusal(400, "invalid_request_error", TOO_DEEP) from None
    except ValueError:
        raise Refusal(400, "invalid_request_error", "body is not JSON") from None
    if not isinstance(body, dict):
        raise Refusal(400, "invalid_request_error", "body must be a JSON object")
    served = cfg["served_model"]
    if not isinstance(body.get("model"), str) or _normal(body["model"]) != _normal(served):
        raise Refusal(404, "not_found_error", "model not served by this node's backend")
    body["model"] = served
    if cfg["backend"] == "strata":
        mt = body.get("max_tokens")
        ctx = cfg["model"]["context_tokens"]
        if isinstance(mt, int) and not isinstance(mt, bool) and mt >= ctx:
            raise Refusal(413, "request_too_large", f"max_tokens {mt} leaves no room for a prompt in this node's "
                                                    f"{ctx}-token context")
        try:
            return json.dumps(body).encode()
        except RecursionError:
            raise Refusal(400, "invalid_request_error", TOO_DEEP) from None
    thinking = body.get("thinking")
    kwargs = body.get("chat_template_kwargs")
    kwargs = {} if kwargs is None else kwargs
    why = template_kwargs_problem(kwargs)
    if why is not None:
        raise Refusal(400, "invalid_request_error", why)
    kwargs = dict(kwargs)
    if isinstance(thinking, dict) and "enable_thinking" not in kwargs:
        kwargs["enable_thinking"] = thinking.get("type") != "disabled"
    if kwargs:
        body["chat_template_kwargs"] = kwargs
    try:
        return json.dumps(body).encode()
    except RecursionError:
        raise Refusal(400, "invalid_request_error", TOO_DEEP) from None


# The context ceiling of an Ollama node (#183). Ollama 0.40.21's /v1/messages always drops the oldest messages of a
# prompt over num_ctx and says nothing: its `truncate: false` exists on /api/chat only (MessagesRequest has no such
# field and leaves ChatRequest.Truncate unset, read as true), and it serves no token count (source at tag v0.40.21:
# anthropic/anthropic.go, server/prompt.go, server/routes.go). So the gate sizes the prompt itself, per model
# from `ollama.models.<tag>.context_tokens`, and refuses before Ollama sees it.
# The room an answer must have, whatever max_tokens asks: thinking counts against max_tokens, so less than this ends a
# low-thinking turn before its answer (local_lane.THINK_MIN_MAX_TOKENS has the same reason). It is also the least slack
# left for the estimate's error.
MIN_ANSWER_TOKENS = 4096
# The estimate, per string, in two parts (#183 review round 4: it must not read low, or Ollama truncates in silence).
# - Non-ASCII: one token per UTF-8 byte. That is the worst case, not a rate: Qwen's tokenizer is byte-level BPE, whose
#   base vocabulary has one token per byte value, and every merge only joins tokens, so no byte string takes more
#   tokens than it has bytes (a byte-fallback tokenizer has the same bound: an unknown character becomes one token per
#   byte). So 4-byte characters, emoji sequences, CJK and binary-looking text can never be undercounted. It costs CJK
#   text, which runs about 1-1.5 tokens per 3-byte character, roughly half to two thirds of its real room.
# - ASCII: a CALIBRATION, not a proof (review round 5). The only true bound without the tokenizer is one token per
#   byte, which would refuse most real requests; an exact count needs the tag's merge table shipped as data (about
#   13 MB for Qwen4), a separate owner decision. Two rules, the larger wins:
#   * one token per BYTES_PER_TOKEN bytes: prose and code run 3.5-4.5 bytes per token on Qwen4's tokenizer;
#   * the pieces Qwen4's own pre-tokenizer splits ASCII into (_PIECE, its pattern with \p{L} and \p{N} as ASCII), each
#     at least one token, priced by kind: a digit 1; punctuation one per 1.5 characters; whitespace one per 8; a
#     control character one more; letters per case hump (camelCase splits): one token for a hump of up to 10 letters
#     whose every letter pair is a common one (_COMMON_PAIRS), then one per 3 letters beyond 10 and, from 17 letters,
#     at least one per 2; a hump with an uncommon pair, or all capitals over 4 letters, one per 1.5 letters (random
#     letters run 1.5-2 per token).
#   Calibrated against Qwen4-35B-A3B's tokenizer.json (Hugging Face, 2026-12-05) on 44 texts of 52-180 KB: prose
#   (repo docs, Python's pydoc topics, man pages), code (Python, JS, TS, shell, a git diff), JSON (tables, a
#   package-lock), base64, hex, UUIDs, hash lists, UTF-16 bytes, and random letters, words of 2-20 letters in every
#   case, alphanumerics, punctuation and printable ASCII. Every one reads at or above its real count (1.0-1.5 x;
#   docs/QWEN4-183.md). Known to read low: text built to use only common letter pairs while being no words (a
#   random walk over _COMMON_PAIRS) reads 0.86-0.90 of its real count; nothing natural was found to.
BYTES_PER_TOKEN = 3
_PIECE = re.compile(r"(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\r\nA-Za-z0-9\x80-\U0010ffff]?([A-Za-z]+)|[0-9]"
                    r"| ?([^\sA-Za-z0-9\x80-\U0010ffff]+)[\r\n]*|(\s*[\r\n]+|\s+(?!\S)|\s+)")
_HUMP = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# The 200 most frequent lower-case letter pairs inside words of English prose and Python code (this repository's
# docs and provider code, 2026-12-05): about 94 % of the pairs in such text, 30 % of the pairs in random letters.
_COMMON_PAIRS = frozenset((
    "ab ac ad ag ai al am an ap ar as at au ay ba be bl bo bu by ca ce ch ck cl co cr ct da de di dl do ds ea ec ed "
    "ee ef el em en ep eq er es et ev ew ex fa fe ff fi fo fr fu ga ge gi gr ha he hi ho hr ia ic id ie if ig il im in "
    "io ir is it iv js ke ki ks la ld le lf li ll lo ls lt lu ly ma me mi mo mp na nc nd ne nf ng ni nl nn no ns nt nv "
    "ny oc od of og ok ol om on oo op or os ot ou ov ow pa pe pi pl po pp pr ps pt pu qu ra rc rd re ri rk rn ro rr rs "
    "rt ru rv ry sa sc se sh si sk so sp ss st su ta tc te th ti to tr ts tt tu ty ub ud ue ul un up ur us ut va ve vi "
    "wa we wh wi wn wo wr xc xt yp ys").split())
TEMPLATE_TOKENS = 512            # the chat template's own text, tool instructions included
IMAGE_TOKENS = 16384             # the most one image can take (a 16.7 MP image at 1,024 pixels per token)


def _hump_tokens(hump: str) -> int:
    """The letters of one case hump (above)."""
    n = len(hump)
    if n == 1:
        return 1
    low = hump.lower()
    if (hump.isupper() and n > 4) or any(low[i:i + 2] not in _COMMON_PAIRS for i in range(n - 1)):
        return -(-2 * n // 3)                        # one per 1.5 letters
    if n <= 10:
        return 1
    over = 1 + -(-(n - 10) // 3)
    return max(over, -(-n // 2)) if n >= 17 else over


def ascii_pieces(text: str) -> int:
    """The ASCII part of `text` priced by its pre-tokenizer pieces (above). Non-ASCII characters only split pieces
    here; their bytes are counted by estimate_tokens."""
    total = len(_CONTROL.findall(text))
    for m in _PIECE.finditer(text):
        letters, punct, space = m.group(1, 2, 3)
        if letters:
            total += sum(_hump_tokens(h) for h in _HUMP.findall(letters))
        elif punct:
            total += -(-2 * len(punct) // 3)
        elif space:
            total += -(-len(space) // 8)
        else:
            total += 1                               # a digit or a contraction
    return total


def estimate_tokens(body: dict[str, Any], limit: int = sys.maxsize) -> int:
    """The prompt tokens of a Messages request, estimated high (above): every non-ASCII byte at its worst case of one
    token; ASCII by the calibrated rules (a calibration, not a bound). Stops counting once over `limit`."""
    total = TEMPLATE_TOKENS
    stack: list = [body.get("system"), body.get("messages"), body.get("tools")]
    while stack and total <= limit:
        v = stack.pop()
        if isinstance(v, dict):
            if v.get("type") == "image":
                total += IMAGE_TOKENS
            total += 2 * len(v)                  # quotes, colon and comma, or the template's role and block marks
            for k, item in v.items():
                if k != "signature" or v.get("type") != "thinking":      # Ollama never renders the signature
                    stack += (k, item)
        elif isinstance(v, list):
            total += len(v)
            stack += v
        elif v is not None:
            text = v if isinstance(v, str) else str(v)
            data = text.encode("utf-8", "surrogatepass")
            narrow = len(text.encode("ascii", "ignore"))
            wide = len(data) - narrow                # non-ASCII bytes: one token each, the byte-level worst case
            size = -(-narrow // BYTES_PER_TOKEN)
            if total + size + wide <= limit:         # the pieces only matter while the prompt may still fit
                size = max(size, ascii_pieces(text))
            total += size + wide
    return total


def _check_ollama(section: Any) -> dict[str, int]:
    """The `ollama` section, {"models": {"<tag>": {"context_tokens": N}}}, as {normalised tag: N}. N is the num_ctx the
    tag is served with."""
    models = section.get("models") if isinstance(section, dict) else None
    if not isinstance(models, dict) or not models:
        raise BackendConfigError('ollama must be {"models": {"<tag>": {"context_tokens": <num_ctx>}}}')
    out = {}
    for tag, m in models.items():
        n = m.get("context_tokens") if isinstance(m, dict) else None
        if isinstance(n, bool) or not isinstance(n, int) or n <= MIN_ANSWER_TOKENS:
            raise BackendConfigError(f"ollama.models.{tag}.context_tokens must be an integer over {MIN_ANSWER_TOKENS}")
        unknown = [k for k in m if k != "context_tokens" and not k.startswith("_")]
        if unknown:
            raise BackendConfigError(f"ollama.models.{tag}: unknown key {unknown[0]!r}")
        out[_normal(tag).casefold()] = n
    return out


def fit_context(cfg: dict[str, Any], raw: bytes, body: Any) -> tuple[bytes, str | None]:
    """(the request as the backend gets it, why its prompt can never fit or None) under the Ollama context ceiling.
    `body` is `raw` parsed. A prompt that leaves less than MIN_ANSWER_TOKENS is refused; one whose max_tokens exceeds
    the room left is sent with max_tokens lowered to it. Other backends are not checked here. On Ollama it fails
    closed: a model with no `ollama.models.<tag>.context_tokens` (no section at all, or a section not naming it) is a
    404, because its num_ctx is unknown and Ollama would silently drop the oldest messages of a prompt over it."""
    if cfg.get("backend", "ollama") != "ollama":
        return raw, None
    contexts = cfg.get("contexts") or {}
    model = body.get("model") if isinstance(body, dict) else None
    context = contexts.get(_normal(model).casefold()) if isinstance(model, str) else None
    if context is None:
        raise Refusal(404, "not_found_error", MISSING_CONTEXT if not contexts else
                      "model has no ollama.models.<tag>.context_tokens in this node's backend config")
    room = context - estimate_tokens(body, context)
    if room < MIN_ANSWER_TOKENS:
        return raw, f"the prompt leaves under {MIN_ANSWER_TOKENS} tokens for an answer in the {context}-token context"
    asked = body.get("max_tokens")
    if isinstance(asked, int) and asked > room:
        return json.dumps({**body, "max_tokens": room}).encode(), None
    return raw, None


# The refusal of every model request on an Ollama node whose backend config has no `ollama.models` section, and the
# gate's startup warning for it (missing_contexts_warning).
MISSING_CONTEXT = ("this node's backend config has no ollama.models section, so no model has a context_tokens limit "
                   "and model requests are refused (set ollama.models.<tag>.context_tokens to each tag's num_ctx)")


def missing_contexts_warning(cfg: dict[str, Any]) -> str | None:
    """The gate's startup warning when an Ollama node has no context limits configured (every model request will be
    refused), or None."""
    if cfg.get("backend", "ollama") == "ollama" and not cfg.get("contexts"):
        return MISSING_CONTEXT
    return None


def guard_refusal(status: int, raw: bytes) -> str | None:
    """The backend prompt guard's refusal text (a 413 whose detail starts with GUARD_REFUSAL), or None."""
    if status != 413:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    detail = data.get("detail") if isinstance(data, dict) else None
    return detail[:300] if isinstance(detail, str) and detail.startswith(GUARD_REFUSAL) else None


def models_to_tags(raw: bytes) -> dict[str, Any] | None:
    """vllm-mlx's GET /v1/models ({"data": [{"id": ...}]}) as Ollama's /api/tags ({"models": [{"name", "model"}]}),
    or None when it is not that shape."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    names = [m.get("id") for m in items if isinstance(m, dict)]
    return {"models": [{"name": n, "model": n} for n in names if isinstance(n, str) and n]}


def anthropic_error(status: int, raw: bytes, backend: str) -> bytes:
    """An upstream error body in Anthropic's error shape: unchanged when it already is one, else the backend's
    `detail` (or text) wrapped, at most 300 characters."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("type") == "error" and isinstance(data.get("error"), dict):
        return raw
    detail = data.get("detail") if isinstance(data, dict) else None
    if detail is None and isinstance(data, dict) and isinstance(data.get("error"), dict) \
            and isinstance(data["error"].get("message"), str):
        detail = data["error"]["message"]          # an OpenAI-shaped error ({"error": {"message": ...}}): Strata's
    text = detail if isinstance(detail, str) else json.dumps(detail) if detail is not None else \
        raw[:300].decode("utf-8", "replace")
    kind = {400: "invalid_request_error", 404: "not_found_error", 413: "request_too_large",
            429: "rate_limit_error"}.get(status, "api_error")
    return json.dumps({"type": "error", "error": {"type": kind, "message": f"{backend}: {text[:300]}"}}).encode()


def install_paths(cfg: dict[str, Any]) -> dict[str, str]:
    """Where the backend runs from: the venv's python, the guard's installed copy and its source, the model directory
    (install_mlx_backend.sh reads them through --install-paths)."""
    if cfg["backend"] != "vllm-mlx":
        raise BackendConfigError("install paths need backend vllm-mlx")
    bin_dir = Path(_expand(cfg["venv"])) / "bin"
    return {"python": str(bin_dir / "python"), "guard": str(bin_dir / GUARD_NAME), "guard_source": str(GUARD_SOURCE),
            "image_check": str(bin_dir / IMAGE_CHECK_NAME), "image_check_source": str(IMAGE_CHECK_SOURCE),
            "model": _expand(cfg["model"]["path"]), "check_args": vision_argv(cfg)}


def vision_argv(cfg: dict[str, Any]) -> list[str]:
    """The guard's vision flags for the served model (#125): none for a text-only model (the guard then refuses the
    multimodal route, as before); for a model entry with a `vision` block, --vision and its image policy, which the
    guard enforces inside vllm-mlx (cortados_vllm_mlx_guard.py, "Vision mode"), plus the media prefill's chunk and
    the model dimensions the gate's image reservation was computed from (local_governor.image_prefill_bytes), which
    the guard checks against the model's config.json."""
    gov = cfg.get("governor") or local_governor.check_config({}, cfg["model"])
    v = gov.get("vision")
    if not v:
        return []
    dims = ",".join(f"{k}={v[k]}" for k in (*local_governor.VISION_DIM_KEYS, "act_bytes"))
    return ["--vision", "--max-images", str(v["max_images"]), "--image-tokens", str(v["image_tokens_max"]),
            "--image-context-tokens", str(v["image_context_tokens"]), "--max-image-bytes", str(v["max_image_bytes"]),
            "--max-image-pixels", str(v["max_image_pixels"]), "--image-prefill-tokens", str(v["prefill_chunk_tokens"]),
            "--image-dims", dims]


def text_argv(cfg: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(the guard's text flags, vllm-mlx's text flags) for a text-only model (#126), ([], []) for a vision model:
    the guard prefills one sequence at a time in chunks of the governor's text_prefill_chunk_tokens and caps MLX's
    buffer cache at buffer_cache_bytes (cortados_vllm_mlx_guard.py "Text prefill"), the sizes the gate's text
    reservation is computed from (local_governor.text_set_bytes). vllm-mlx is given the same prefill (its own
    --prefill-step-size and --prefill-batch-size); the guard enforces it on every batch generator whatever the flags.
    And vllm-mlx's prefix cache is off (PREFIX_CACHE_OFF, #126 review round 2): its pool (up to 20% of free RAM) and
    its insertion snapshots are outside the reservation, so the guard refuses to start the text route with it on."""
    gov = cfg.get("governor") or local_governor.check_config({}, cfg["model"])
    if not local_governor.text_route(gov):
        return [], []
    chunk = str(gov["text_prefill_chunk_tokens"])
    return (["--text-prefill-tokens", chunk, "--buffer-cache-bytes", str(gov["buffer_cache_bytes"])],
            ["--prefill-step-size", chunk, "--prefill-batch-size", "1", PREFIX_CACHE_OFF])


def serve_argv(cfg: dict[str, Any]) -> list[str]:
    """The vllm-mlx command line for the configured model (the LaunchAgent's ProgramArguments): vllm-mlx's own
    `serve` arguments, run through the prompt guard with the governor's context_tokens as the prompt cap."""
    if cfg["backend"] != "vllm-mlx":
        raise BackendConfigError("serve_argv needs backend vllm-mlx")
    s, m = cfg["serve"], cfg["model"]
    gov = cfg["governor"] or local_governor.check_config({}, m)
    # The backend's own bound: never more sequences than the governor could ever admit (the idle cap, bounded by how
    # many empty-context reservations fit the byte budget), so a request that slipped past the gate could not add more.
    seqs = local_governor.max_seqs(gov)
    paths = install_paths(cfg)
    guard_text, prefill = text_argv(cfg)
    argv = [paths["python"], paths["guard"], "--context-tokens", str(gov["context_tokens"]), *vision_argv(cfg),
            *guard_text, "--", "serve", paths["model"],
            "--served-model-name", cfg["served_model"], "--host", s["host"], "--port", str(s["port"]),
            "--continuous-batching", "--max-num-seqs", str(seqs), *prefill,
            "--max-tokens", str(s["max_tokens"]), "--max-request-tokens", str(s["max_request_tokens"]),
            "--timeout", str(s["timeout_s"])]
    if s["tool_call_parser"]:
        argv += ["--enable-auto-tool-choice", "--tool-call-parser", str(s["tool_call_parser"])]
    if s["reasoning_parser"]:
        argv += ["--reasoning-parser", str(s["reasoning_parser"])]
    # Re-checked here (as extra_args below): a cfg built without check() must not slip a template past the allowlist.
    defaults = check_default_template_kwargs(s.get("default_chat_template_kwargs"))
    if defaults:
        argv += ["--default-chat-template-kwargs", json.dumps(defaults)]
    # Re-checked here too: a cfg built without check() must not slip an override past the allowlist.
    return argv + check_extra_args(list(cfg.get("extra_args") or []))


def launch_agent_plist(cfg: dict[str, Any], log_dir: str) -> bytes:
    """The LaunchAgent running vllm-mlx on loopback (scripts/install_mlx_backend.sh writes and loads it)."""
    return plistlib.dumps({
        "Label": LAUNCH_LABEL,
        "ProgramArguments": serve_argv(cfg),
        "RunAtLoad": True,
        # Restart after a crash, not after a clean exit (bootout): a model server that dies mid-day comes back.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "ProcessType": "Interactive",
        "StandardOutPath": str(Path(log_dir) / "vllm-mlx.log"),
        "StandardErrorPath": str(Path(log_dir) / "vllm-mlx.log"),
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
    })


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m cortados_router.local_backend", description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=None, help=f"backend config (default ${CONFIG_ENV} or {DEFAULT_CONFIG})")
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--print-config", action="store_true", help="validate and print the resolved config")
    what.add_argument("--argv", action="store_true", help="print the vllm-mlx command line, one argument per line")
    what.add_argument("--plist", metavar="LOG_DIR", help="print the LaunchAgent plist (logs under LOG_DIR)")
    what.add_argument("--install-paths", action="store_true",
                      help="print the venv python, the guard (installed and source) and the model directory as JSON")
    a = ap.parse_args(argv)
    try:
        cfg = load(a.config, explicit=a.config is not None)
        if a.print_config:
            print(json.dumps(cfg, indent=1, default=str))
        elif a.argv:
            print("\n".join(serve_argv(cfg)))
        elif a.install_paths:
            print(json.dumps(install_paths(cfg)))
        else:
            sys.stdout.buffer.write(launch_agent_plist(cfg, a.plist))
    except BackendConfigError as exc:
        print(f"local_backend: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
