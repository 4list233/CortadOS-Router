"""One stateless vendor turn; adapters own CLI details, text_tools owns the reply grammar."""
from __future__ import annotations

import logging
import uuid

from cortados_router.provider import vendor_sandbox
from cortados_router.provider.vendor_sandbox import LaneError

logger = logging.getLogger("cortados.provider.vendor_lane")


def adapter_for(lane, cfg):
    """Lazy imports let switches stay off without loading a vendor integration."""
    if lane == "cursor":
        from cortados_router.provider.cursor_lane import CursorAdapter
        adapter = CursorAdapter(cfg.get("binary"))
    elif lane == "antigravity":
        from cortados_router.provider.agy_lane import AgyAdapter
        adapter = AgyAdapter(cfg.get("binary"))
    else:
        raise LaneError("settings-refused")
    return _ConfiguredAdapter(adapter, cfg.get("models"))


class _ConfiguredAdapter:
    """Apply the owner's optional inventory subset without changing a vendor adapter's CLI contract."""

    def __init__(self, adapter, models):
        self._adapter, self._models = adapter, models

    def __getattr__(self, key):
        return getattr(self._adapter, key)

    def models(self):
        available = self._adapter.models()
        if self._models is None:
            return available
        requested = frozenset(self._models)
        if not requested <= available:
            raise LaneError("settings-refused")
        return requested


def _cleanup(adapter, result, output, runner, timeout_s):
    try:
        notes = adapter.cleanup(result.workdir, output)
        if notes:
            logger.info("vendor cleanup: notes")
    except Exception:
        logger.warning("vendor cleanup: failed")
    try:
        cleanup_argv = getattr(adapter, "cleanup_argv", None)
        if cleanup_argv is not None and output is not None:
            argv = cleanup_argv(output)
            if argv:
                runner(argv, spec=adapter.sandbox_spec(), env=adapter.env(),
                       timeout_s=min(timeout_s, 30), refusal_patterns=adapter.refusal_patterns())
    except Exception:
        logger.warning("vendor cleanup: failed")


def complete(body, adapter, model, *, timeout_s, runner=None) -> dict:
    try:
        return _complete(body, adapter, model, timeout_s=timeout_s, runner=runner)
    except LaneError:
        raise
    except Exception as exc:
        logger.warning("%s", type(exc).__name__)
        raise LaneError("vendor-error") from None


def _complete(body, adapter, model, *, timeout_s, runner=None) -> dict:
    """Return an Anthropic message. Exactly one corrective retry, each run cleaned independently."""
    from cortados_router.provider import text_tools
    runner = runner if runner is not None else vendor_sandbox.run
    adapter.preflight()
    if model not in adapter.models():
        raise LaneError("model-unavailable")
    try:
        prompt = text_tools.render_prompt(body)
    except text_tools.Unsupported:
        raise LaneError("unsupported") from None
    usage = {"input_tokens": 0, "output_tokens": 0}
    for attempt in range(2):
        if len(prompt.encode("utf-8")) > adapter.max_prompt_bytes:
            raise LaneError("too-large")
        result = output = None
        try:
            result = runner(adapter.argv(prompt, model, timeout_s), spec=adapter.sandbox_spec(),
                            env=adapter.env(), timeout_s=timeout_s,
                            refusal_patterns=adapter.refusal_patterns())
            output = adapter.parse_output(result.stdout, result.stderr, result.exit_code)
            for key in usage:
                value = output.usage.get(key, 0)
                if type(value) is int and value >= 0:
                    usage[key] += value
            try:
                blocks, stop = text_tools.parse_reply(output.text, body.get("tools") or [], body.get("tool_choice"))
            except text_tools.ReplyFormatError as err:
                if attempt:
                    raise LaneError("bad-output") from None
                prompt = text_tools.corrective_prompt(prompt, err)
                continue
            return {"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant",
                    "model": model, "content": blocks, "stop_reason": stop, "stop_sequence": None, "usage": usage}
        finally:
            if result is not None:
                _cleanup(adapter, result, output, runner, timeout_s)
