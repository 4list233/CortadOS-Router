import re
P = "cortados_router/child_tasks.py"
s = open(P).read()


def sub(old, new, n=1):
    global s
    assert s.count(old) == n, (s.count(old), old)
    s = s.replace(old, new)


sub("from cortados_router import exec_hosts, paths, redact, session, stack, steer as steer_notes, workspaces  # noqa: E402\n",
    "from cortados_router import cost_controls, exec_hosts, paths, redact, session, stack, steer as steer_notes  # noqa: E402\n"
    "from cortados_router import workspaces  # noqa: E402\n")
sub("LOG_TAIL_CHARS = 2_000 ", """# The partial result kept of a child that did not succeed (#137): its own newest answers. As large as a result, because
# it goes through the same MCP tool result and stands in for one.
PARTIAL_CHARS = RESULT_CHARS
LOG_TAIL_CHARS = 2_000 """)

# start gate
sub("""    if ws_spec is not None:
        try:
            workspaces.ensure_root(target.root)
""", """    spend_cap = _spend_gate(root, task_id, stack_plan, chrome, provider_url, token_file, red)
    if ws_spec is not None:
        try:
            workspaces.ensure_root(target.root)
""")
sub("""        spec["event"] = _event_fields(meta)
        _write_json(cmd_path, spec)
""", """        spec["event"] = _event_fields(meta)
        if spend_cap is not None:
            # what the task runs under, fixed at its start: the runner keeps its own copy in memory
            meta["spend_cap"] = spend_cap
            spec["spend"] = {"cap": spend_cap, "check_s": cost_controls.CHECK_S,
                             "unreadable_max_s": cost_controls.UNREADABLE_MAX_S,
                             "safe_point_max_s": cost_controls.SAFE_POINT_MAX_S}
        _write_json(cmd_path, spec)
""")
sub("""def _origin_arg(o: dict):
""", '''def _spend_gate(root: str, task_id: str, stack_plan, chrome, provider_url, token_file, red):
    """The spend cap a Stack task starts under (#137, cost_controls), or None. Refused before anything about the task
    exists: the profile's day is spent, its spend cannot be read (nothing is lost by waiting, and nothing is spent), a
    login-mode task (never in the ledger, so it cannot be metered), or a caps table that cannot be used. A task
    without a Stack profile never reads the table."""
    if stack_plan is None:
        return None
    profile = stack_plan["record"].get("profile")
    try:
        cap = cost_controls.cap_for(profile)
    except cost_controls.CapError as exc:
        log_event("refused", reason="spend_caps_table")
        raise TaskError(f"start_task refused: {exc}") from None
    if cap is None:
        return None
    if chrome:
        log_event("refused", reason="spend_unmetered")
        raise TaskError(f"start_task refused: Stack profile {quoted(str(profile))} has a spend cap, and a chrome: true "
                        "task runs on the login (unrouted), so its spend is not recorded and cannot be capped")
    asked = []
    token = next(iter(_spend_tokens(token_file, red)), "")
    ask = cost_controls.fetcher(provider_url, token, _urlopen)

    def fetch(ids, since):
        asked.append(True)
        return ask(ids, since)
    now = time.time()
    try:
        t = cost_controls.totals(root, None, cap["profile"], fetch, now, canonical=cost_controls.canonical)
        if not asked:
            ask([task_id], now)             # the day's first task: prove the ledger answers before spending anything
    except (cost_controls.SpendUnreadable, cost_controls.CapError, OSError) as exc:
        log_event("refused", reason="spend_unreadable")
        why = str(exc) if not isinstance(exc, OSError) else type(exc).__name__
        raise TaskError(f"start_task refused: the recorded spend of Stack profile {cap['profile']} could not be read "
                        f"({why}), so its cap cannot be kept; start it again when the provider answers") from None
    over = cost_controls.judge({**cap, "per_item_usd": None}, 0.0, t["day_usd"])
    if over:
        log_event("refused", reason=over["reason"])
        raise TaskError(f"start_task refused: {over['message']}")
    return cap


def _spend_tokens(token_file, red) -> list:
    """The credentials the child itself will run with, for the start gate's one reading: the named token file first."""
    toks = []
    try:
        toks.append(session.read_token(token_file or session.DEFAULT_TOKEN_FILE))
    except session.SessionError:
        pass
    return [t for t in toks + _host_tokens() + list(getattr(red, "raw", ()) or ()) if t]


def _origin_arg(o: dict):
''')

# runner
sub("""                deadline = time.monotonic() + max_s
                cancelled_marker""", """                deadline = time.monotonic() + max_s
                monitor = _spend_monitor(d, spec)
                cancelled_marker""")
sub("""                        _stop_group(proc, pgid, grace)
                        break
                    time.sleep(0.1)
""", """                        _stop_group(proc, pgid, grace)
                        break
                    if monitor is not None and monitor.due() and proc.poll() is None:
                        # #137: stopped, never silently: the reason is the task's error and its stop_reason, and what
                        # it did is kept (the logs, the partial result, the workspace settles as for any failed task)
                        result["stop_reason"] = monitor.verdict["reason"]
                        result["error"] = monitor.stop_message()
                        _stop_group(proc, pgid, grace)
                        break
                    time.sleep(0.1)
""")
sub("""    chrome_fd = None
    push_url = None                             # the Stack""", """    chrome_fd = None
    monitor = None                              # cost_controls.Monitor of a capped task (#137)
    push_url = None                             # the Stack""")
sub("""            result["cancelled"] = flag["term"]
            _log_deliveries(d, steer_seen)""", """            result["cancelled"] = flag["term"]
            if flag["term"] and result.pop("stop_reason", None):
                result.pop("error", None)       # a cancel that arrived during the stop: the owner's answer stands
            _log_deliveries(d, steer_seen)""")
sub("""    if err:
        result["output_error"] = err
    try:
        result["activity"], n = red.deep""", """    if err and not result.get("stop_reason"):
        result["output_error"] = err            # a child stopped at its cap prints no record: that is not a fault
    if monitor is not None:
        result["spend"] = monitor.finish(bool(result.get("stop_reason")), result.get("output"))
    try:
        result["activity"], n = red.deep""")
sub("""    result["ended_at"] = time.time()
    final = classify(result)
""", """    result["ended_at"] = time.time()
    final = classify(result)
    if final != "succeeded" and result["logs_redacted"]:
        _keep_partial(d, result, red)
""")
sub("""        timed_out=bool(result.get("timed_out")),
        workspace_state=""", """        timed_out=bool(result.get("timed_out")),
        **({"stop_reason": result["stop_reason"]} if result.get("stop_reason") else {}),
        workspace_state=""")
sub("""STEER_POLL_S = 1.0 """, '''def _spend_monitor(d: str, spec: dict):
    """The running spend monitor of a capped task, or None. Its readings use the child's own provider and token."""
    sp = spec.get("spend")
    if not isinstance(sp, dict):
        return None
    m = cost_controls.Monitor(
        d, sp["cap"], cost_controls.fetcher(os.environ.get("ANTHROPIC_BASE_URL") or "",
                                            os.environ.get("ANTHROPIC_AUTH_TOKEN") or ""),
        check_s=sp["check_s"], unreadable_max_s=sp["unreadable_max_s"], safe_point_max_s=sp["safe_point_max_s"],
        write=_write_json, canonical=cost_controls.canonical)
    m.start()
    return m


STEER_POLL_S = 1.0 ''')
sub("""class _CancelledBeforeSpawn(Exception):
""", '''def collect_partial(path: str, red: "Redactor") -> dict:
    """What a child that did not succeed had answered (#137): the text of its OWN assistant messages (subagents' and the
    CLI's synthetic error messages excluded), the newest PARTIAL_CHARS of it in order, from an already redacted
    stdout.log, with the run export's rules on top (redact_for_export: known credentials, secret shapes). The text a
    model was still writing is not in the stream and is lost. {"text", "messages", "omitted", "truncated", "complete"}."""
    texts = []
    with open(path, encoding="utf-8", errors="replace", newline="\\n") as f:
        for line in f:
            if '"assistant"' not in line:
                continue                        # a cheap pre-check: tool results are most of a long log
            try:
                ev = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(ev, dict) or ev.get("type") != "assistant" or ev.get("parent_tool_use_id"):
                continue
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            if msg.get("model") == SYNTHETIC_MODEL or not isinstance(msg.get("content"), list):
                continue
            t = "\\n".join(b["text"] for b in msg["content"] if isinstance(b, dict) and b.get("type") == "text"
                          and isinstance(b.get("text"), str)).strip()
            if t:
                texts.append(t)
    kept, room, truncated = [], PARTIAL_CHARS, False
    for t in reversed(texts):
        if room <= 0:
            break
        clean, _, _, cut = redact_for_export(red, t, limit=room, prose=True)   # redacted BEFORE it is cut
        kept.append(clean)
        truncated = truncated or bool(cut)
        room -= len(clean) + 2
    return {"text": "\\n\\n".join(reversed(kept)), "messages": len(kept), "omitted": len(texts) - len(kept),
            "truncated": truncated or len(kept) < len(texts), "complete": False}


def _keep_partial(d: str, res: dict, red: "Redactor") -> None:
    """Record collect_partial in a result (a failure to is recorded too: the task's own outcome stands)."""
    try:
        res["partial_result"] = collect_partial(os.path.join(d, "stdout.log"), red)
    except Exception as exc:
        res["partial_result"] = {"error": f"could not read the child's answers: {type(exc).__name__}"}


class _CancelledBeforeSpawn(Exception):
''')

# recovery
sub("""        res["logs_unredacted"] = True           # the runner""", """        spent = cost_controls.read_record(d)
        if meta.get("spend_cap") and spent is not None:
            # #137: what the dead runner last read; the ledger itself still counts it for the day
            res["spend"] = {**{k: v for k, v in spent.items() if k != "stopping"},
                            "source": "ledger (last reading)" if spent.get("own_usd") is not None else "unknown"}
        res["logs_unredacted"] = True           # the runner""")
sub("""    res["logs_unredacted"] = False
    res["logs_redacted"] = True
""", """    res["logs_unredacted"] = False
    res["logs_redacted"] = True
    _keep_partial(d, res, red)                  # a recovered task never succeeded
""")

# status, watch, list
sub("""    if state == "running":
        out["last_output_at"] =""", """    spent = cost_controls.read_record(d) if state == "running" and meta.get("spend_cap") else (res or {}).get("spend")
    if isinstance(spent, dict):
        out["spend"] = spent                    # #137: the capped task's recorded spend, its caps and where it is from
    if (res or {}).get("stop_reason"):
        out["stop_reason"] = res["stop_reason"]
    partial = (res or {}).get("partial_result")
    if state == "running":
        out["last_output_at"] =""")
sub("""    result = out.pop("result", None)
    out = red.deep(out)
    if result is not None and isinstance(out, dict):
        out["result"] = result
""", """    result = out.pop("result", None)
    out = red.deep(out)
    if result is not None and isinstance(out, dict):
        out["result"] = result
    if isinstance(partial, dict) and not withheld and state != "succeeded" and isinstance(out, dict):
        # prose, like the result: redacted as text (a finding may start with "[" and is not JSON to walk)
        out["partial_result"] = {k: _text_result(red, v)[0] if isinstance(v, str) else v for k, v in partial.items()}
""")
sub("""    for k in ("exit_code", "timed_out", "error", "output_error", "provider_refusal", "lane", "model"):""",
    """    for k in ("exit_code", "timed_out", "stop_reason", "error", "output_error", "provider_refusal", "lane", "model"):""")
sub("""                     **({"tombstone": True} if (res or {}).get("tombstone") is True else {}),
                     "task_preview\"""", """                     **({"tombstone": True} if (res or {}).get("tombstone") is True else {}),
                     **({"stop_reason": res["stop_reason"]} if (res or {}).get("stop_reason") else {}),
                     "task_preview\"""")
sub("""        "timed_out": bool(res.get("timed_out")),
        "started_at": started""", """        "timed_out": bool(res.get("timed_out")),
        **({"stop_reason": res["stop_reason"]} if res.get("stop_reason") else {}),
        "started_at": started""")
open(P, "w").write(s)

P = "cortados_router/provider/server.py"
s = open(P).read()
sub("""    if p == BOUNDARY_CHECK_PATH:
        return "boundary_check"
""", """    if p == BOUNDARY_CHECK_PATH:
        return "boundary_check"
    if p == SPEND_PATH:
        return "spend"
""")
sub("""_TOOL_USE_ID_RE = re.compile""", """SPEND_PATH = "/v1/cortados/spend"          # recorded $-eq per run (provider/spend.py, #137): owner token only
_TOOL_USE_ID_RE = re.compile""")
sub("""            return self._boundary_check(body)
        if path == "/v1/messages/count""", """            return self._boundary_check(body)
        if path == SPEND_PATH:
            return self._spend(body)
        if path == "/v1/messages/count""")
sub("""    def _boundary_hook(self) -> bool:
""", '''    def _spend(self, body: dict[str, Any]) -> None:
        """POST /v1/cortados/spend (provider/spend.py): owner token only (checked by do_POST before the body is read).
        An unreadable ledger is a 503, never a zero: a runner keeping a cap must see that it cannot."""
        from cortados_router.provider import spend
        req = spend.parse(body)
        if req is None:
            return self._error(400, "invalid_request_error", "cortados: spend needs runs (1 to "
                               f"{spend.RUNS_MAX} run ids) and since (epoch seconds)")
        try:
            out = spend.collect(*req, self.server.registry.runs)
        except Exception as exc:
            logger.warning("spend: ledger unreadable: %s", type(exc).__name__)
            return self._error(503, "api_error", "cortados: recorded spend unavailable (see provider log)",
                               reason="the spend ledger could not be read")
        return self._json(200, out)

    def _boundary_hook(self) -> bool:
''')
open(P, "w").write(s)
