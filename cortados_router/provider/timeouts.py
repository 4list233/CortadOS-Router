"""Provider-owned timeout resolution; standalone shims receive these resolved values explicitly."""
import math

from cortados_router.compat import getenv


def positive(name, default):
    value = float(getenv(name) or default)
    if not 0 < value < float("inf"):
        raise ValueError(f"{name} must be positive and finite")
    return value


IDLE_S = positive("CORTADOS_PROVIDER_IDLE_S", 1800)
TOOL_WAIT_S = positive("CORTADOS_PROVIDER_TOOL_WAIT_S", 10800)
TURN_TIMEOUT_S = positive("CORTADOS_PROVIDER_TURN_TIMEOUT_S", 1800)
CALL_SLACK_S = positive("CORTADOS_PROVIDER_CALL_SLACK_S", 120)
ABORT_TIMEOUT_S = 120.0
# The CLI starts its timer before the shim: cover process startup/scheduling as well as abort completion.
CLI_SLACK_S = 120.0


def client_wait_s(tokens):
    """How long Claude Code waits for one attempt of a safety check of `tokens` input tokens, the one place this is
    derived: 60 s up to 50k tokens, 10 s more for each further 50k begun, at most 120 s (read from 2.1.336,
    docs/CODEX-BURST-LIMIT.md "What the client waits"). A moved one-shot's replacement is not kept past it: nobody is
    left to read its answer."""
    return min(120.0, 60.0 + 10.0 * max(0, math.ceil((tokens - 50_000) / 50_000)))


# The same bound for every other moved one-shot: route_task's own wait (subagent_mcp.DEFAULT_TIMEOUT_S), the shortest known.
ONE_SHOT_WAIT_S = 300.0


# #198 review: the whole start-up of a backend (every handshake request together, not each one's own HANDSHAKE_S) is
# bounded, so a lane that does not start gives the turn back in time to move it once. A conversation's start (and any
# start a request has no shorter wait for) gets START_TOTAL_S; the FIRST start of a movable one-shot gets
# START_SHARE of its client's wait (timeouts.client_wait_s for a safety check, ONE_SHOT_WAIT_S otherwise), at most
# START_TOTAL_S and at least START_MIN_S, so the rest of that wait is left for one start and answer on another lane.
START_TOTAL_S = 90.0
START_SHARE = 1 / 3
START_MIN_S = 10.0


def first_start_s(wait_left):
    """The start-up bound of a movable one-shot's first backend, given the seconds its client still waits."""
    return min(START_TOTAL_S, max(START_MIN_S, wait_left * START_SHARE))


def effective_tool_wait(idle_s, tool_wait_s):
    return max(idle_s, tool_wait_s)


# The ONE place both budgets come from. CALL_TIMEOUT_S is the shim's per-call deadline (handed to the shim verbatim as
# CORTADOS_PROVIDER_CALL_TIMEOUT_S); CLI_TOOL_TIMEOUT_S is the CLI's MCP_TOOL_TIMEOUT. The CLI must never reach its own
# timeout first: that timeout makes the CLI write a synthetic tool error and continue a paid turn unattended. The
# margin between them covers (1) the CLI starting its timer before the shim receives the call (process startup and
# scheduling), and (2) a result write that passed the shim's pre-write check just before the deadline: that is a real
# result and must finish flushing well before the CLI could time out. A pipe write of one JSON line takes
# milliseconds; 30 s is the documented floor. The shim's deadline is anchored at the instant its stdin reader thread
# read the request line; that thread does nothing but read, timestamp and enqueue (no parsing, locks, network or
# abort) and arms its deadline with the deadline thread at once, so the delay before the timestamp cannot grow while the
# transport is down, an abort hangs, workers are saturated or main() is blocked. The configured margin is
# ABORT_TIMEOUT_S + CLI_SLACK_S = 240 s.
# Threat-model boundary: the margin covers pipe latency and normal OS scheduling. A host stall of >= CLI_MARGIN_S that
# freezes the shim's reader while the CLI keeps running is out of scope: a separate userspace process cannot bound its
# own scheduling, and a host-wide stall freezes the CLI's timer equally.
CLI_MARGIN_FLOOR_S = 30.0
CLI_MARGIN_S = ABORT_TIMEOUT_S + CLI_SLACK_S
assert CLI_MARGIN_S >= CLI_MARGIN_FLOOR_S, "the CLI timeout margin fell below its documented floor"
CALL_TIMEOUT_S = TURN_TIMEOUT_S + effective_tool_wait(IDLE_S, TOOL_WAIT_S) + CALL_SLACK_S
CLI_TOOL_TIMEOUT_S = CALL_TIMEOUT_S + CLI_MARGIN_S
