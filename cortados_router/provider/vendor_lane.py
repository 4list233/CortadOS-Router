"""One stateless vendor turn; adapters own CLI details, text_tools owns the reply grammar."""
from __future__ import annotations

import logging
import time
import uuid

from cortados_router.provider import vendor_sandbox
from cortados_router.provider.vendor_sandbox import LaneError

logger = logging.getLogger("cortados.provider.vendor_lane")

# A corrective retry starts only with at least this much of the turn's deadline left (R2 finding 7).
MIN_RETRY_S = 30
# Each cleanup command (agy `conversations clean`) runs with at most this timeout, after its run.
CLEANUP_TIMEOUT_S = 30


def eligible_lanes(body):
    """Pure automatic-turn capability gate; no CLI, credentials, or config reads.

    Automatic lanes are tool-light (no declared tools or tool history). Pins keep
    the full text-tool bridge. Use its renderer so selection and execution agree
    about media, server tools, malformed content and uncarriable strings.
    """
    from cortados_router.provider import text_tools
    from cortados_router.provider.cursor_lane import MAX_PROMPT_BYTES as cursor_limit
    from cortados_router.provider.agy_lane import AgyAdapter
    agy_limit = AgyAdapter.max_prompt_bytes
    if body.get("tools"):
        return frozenset()
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        choice = choice.get("type")
    if choice not in (None, "auto", "none"):
        return frozenset()
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            return frozenset()
        content = message.get("content")
        if isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") in ("tool_use", "tool_result")
                for block in content):
            return frozenset()
    try:
        size = _prompt_bytes(text_tools.render_prompt(body))
    except (LaneError, TypeError, ValueError, RecursionError):
        return frozenset()
    return frozenset(lane for lane, limit in (("cursor", cursor_limit), ("antigravity", agy_limit))
                     if size <= limit)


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


def _cleanup(adapter, workdir, output, stdout, runner, timeout_s):
    """Clean one run's saved vendor state, also when the run or its parsing failed (R2 finding 8). Never raises."""
    try:
        notes = adapter.cleanup(workdir, output)
        if notes:
            logger.info("vendor cleanup: notes")
    except Exception:
        logger.warning("vendor cleanup: failed")
    try:
        cleanup_argv = getattr(adapter, "cleanup_argv", None)
        if cleanup_argv is not None and (output is not None or stdout is not None):
            argv = cleanup_argv(output) if output is not None else cleanup_argv(None, stdout=stdout)
            if argv:
                runner(argv, spec=adapter.sandbox_spec(), env=adapter.env(),
                       timeout_s=min(timeout_s, CLEANUP_TIMEOUT_S), refusal_patterns=adapter.refusal_patterns())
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


def _prompt_bytes(prompt):
    try:
        return len(prompt.encode("utf-8"))
    except UnicodeError:                 # a lone surrogate: render_prompt refuses these; never a crash (R2 finding 5)
        raise LaneError("unsupported") from None


def _complete(body, adapter, model, *, timeout_s, runner=None) -> dict:
    """Return an Anthropic message. Exactly one corrective retry, each run cleaned independently. One deadline per
    turn (R2 finding 7): the retry gets only what is left of timeout_s and is skipped (bad-output) with less than
    MIN_RETRY_S left; each run's cleanup command adds at most CLEANUP_TIMEOUT_S. The adapter's preflight runs up
    front (before any prompt is rendered) and again on each run's actual fresh workdir, through the runner's
    `before_start` hook (#175 finding 3: agy's dotenv guard covers the turn's own directory, as its contract says)."""
    from cortados_router.provider import text_tools
    runner = runner if runner is not None else vendor_sandbox.run
    deadline = time.monotonic() + timeout_s
    adapter.preflight()
    if model not in adapter.models():
        raise LaneError("model-unavailable")

    def recheck(workdir):
        adapter.preflight(workdir=workdir)
    try:
        prompt = text_tools.render_prompt(body)
    except text_tools.Unsupported:
        raise LaneError("unsupported") from None
    usage = {"input_tokens": 0, "output_tokens": 0}
    for attempt in range(2):
        if _prompt_bytes(prompt) > adapter.max_prompt_bytes:
            raise LaneError("too-large")
        run_timeout = timeout_s
        if attempt:
            run_timeout = deadline - time.monotonic()
            if run_timeout < MIN_RETRY_S:
                raise LaneError("bad-output")
        result = output = None
        failed_workdir = None
        try:
            try:
                result = runner(adapter.argv(prompt, model, run_timeout), spec=adapter.sandbox_spec(),
                                env=adapter.env(), timeout_s=run_timeout,
                                refusal_patterns=adapter.refusal_patterns(), before_start=recheck)
            except LaneError as exc:
                failed_workdir = getattr(exc, "workdir", None)    # the runner's turn dir (already removed)
                raise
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
                _cleanup(adapter, result.workdir, output, None if output is not None else result.stdout,
                         runner, timeout_s)
            elif failed_workdir:
                _cleanup(adapter, failed_workdir, None, None, runner, timeout_s)
