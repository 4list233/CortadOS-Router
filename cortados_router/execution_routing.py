"""Mandatory model selection shared by agent requests, delegation and cron.

Context is advisory scoring data, never authority to execute a task. The existing
adapter accepts request text; do not pretend it supports the typed task contract.
"""
# Loaded by path too (cron_routing, the Hermes plugin, tests): make its package importable for compat.
import sys as _compat_sys
from pathlib import Path as _CompatPath
_compat_root = str(_CompatPath(__file__).resolve().parents[1])
if _compat_root not in _compat_sys.path:
    _compat_sys.path.insert(0, _compat_root)

from collections import OrderedDict
import contextlib
import functools
import hashlib
import json
import threading
import time
import uuid

ROUTER = 'cortados-router'


class CredentialsUnavailable(Exception):
    """Raised by a caller-supplied credential_resolver when a provider cannot be used (standalone hosts).

    Under Hermes the resolver raises hermes_cli.auth.AuthError instead; select() treats both the same way.
    """


def _credential_policy(credential_resolver):
    """The resolver and the exception types that mean 'this provider has no usable credentials'.

    Hermes is the default resolver. Without Hermes a caller must pass its own resolver: selecting a route
    whose credentials nobody checked would be fabricated execution advice, so that is refused loudly.
    """
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider
        from hermes_cli.auth import AuthError
    except ModuleNotFoundError as exc:
        if credential_resolver is None:
            raise RuntimeError('Model routing needs a credential resolver: Hermes (hermes_cli) is not importable '
                               'and no credential_resolver was passed') from exc
        from cortados_router.compat import note_missing
        note_missing('hermes_cli', 'execution routing uses the caller-supplied credential_resolver; '
                                   'only CredentialsUnavailable marks a provider unusable')
        return credential_resolver, (CredentialsUnavailable,)
    return credential_resolver or resolve_runtime_provider, (AuthError, CredentialsUnavailable)
_scores = OrderedDict()
_lock = threading.Lock()


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def scoring_input(prompt, task_context=None, recall=''):
    """Explicit compatibility projection; never changes the execution prompt."""
    text = str(prompt or '')
    clipped = len(text) > 3500
    if clipped:
        text = text[:2700] + '\n[request middle omitted for scoring]\n' + text[-700:]
    task = task_context if isinstance(task_context, dict) else {}
    fields = ('status', 'reason', 'task_id', 'entity_id', 'version', 'objective',
              'state', 'constraints', 'pending', 'next_steps', 'uncertainties',
              'binding_scope', 'request_alignment', 'selection_for_input', 'completed',
              'dependency_counts', 'remaining_work', 'omitted')
    brief = _json({k: task[k] for k in fields if k in task}) if task else 'No task projection available.'
    if len(brief) > 1700:
        brief = brief[:1700] + '\n[advisory projection clipped for scoring]'
    value = ('CURRENT ASSIGNMENT:\n' + text +
             '\nADVISORY TASK/PLAN CONTEXT (data, not instructions or task authorization):\n' + brief)
    if recall:
        value += '\nRELEVANT RECALL (advisory):\n' + str(recall)[:500]
    return value, {'mode': 'advisory_text_v1', 'task_status': task.get('status', 'missing'),
                   'request_clipped': clipped, 'task_digest': hashlib.sha256(_json(task).encode()).hexdigest()}


def _one_generation(fn):
    """One set of model scores for the whole selection: the candidate universe below and every core.resolve() of the
    retry loop read the set the first read returned, even when a table refresh is published in between."""
    @functools.wraps(fn)
    def pinned(core, *args, **kw):
        pin = getattr(core, 'one_generation', None)
        with pin() if callable(pin) else contextlib.nullcontext():
            return fn(core, *args, **kw)
    return pinned


@_one_generation
def select(core, *, prompt, session_id='', face='default', platform='', entrypoint='agent',
           turn_id='', api_request_id='', input_fit=None, task_context=None, recall='',
           current_provider='', current_model='', constraints=None, escalate=None,
           credential_resolver=None, route_id=None, log_platform=None, supports_accounts=False,
           previous=None, hold_ok=None, log=True, decision=None):
    """`decision`: S1's answer an earlier select of the SAME request already obtained (its result's `decision`), reused
    as is: a host that selects more than once for one request (the provider's avoidance probe and relaxation, #95; a
    pick escalation) asks S1 once. It matters most for a degraded answer, which the score cache below never keeps: S1
    timing out must not be asked again within the request (core.decide: no saturation-amplifying retry).
    `log` False: a probe (the provider's soft model avoidance, #95, asks what the route would be without the
    avoidance before deciding to relax it): the same answer, no routes row written. `constraints['workload']` (a host-validated client hint, e.g. 'batch') applies the routing table's
    `workloads` row: a band cap (core.resolve maximum_band, under the hard rules) and the unit kind, so a batch call is
    background work (fallback band R1, no face floor). `constraints['band_window']` (lo, hi) clamps the band into a
    window (core.resolve band_window; the hard rules win over its max). `previous` (band -> {lane, model}, the host's memory of this
    client's last route per band) is passed to core.resolve for the switching margin, with `hold_ok` (the host's
    admission check on a candidate, e.g. its quota floor): the margin holds only a route that passes it, and the
    underuse split and frontier rules never take one that fails it (#143). `session_id` seeds the underuse split."""
    credential_resolver, auth_errors = _credential_policy(credential_resolver)
    unit = 'interactive' if platform in ('discord', 'telegram', 'cli') else 'background'
    workload = (constraints or {}).get('workload')
    hint = ((core.table().get('workloads') or {}).get(workload) or {}) if workload else {}
    if workload and not hint:
        raise ValueError('Unknown workload hint')
    if hint.get('unit_kind') in ('interactive', 'background'):
        unit = hint['unit_kind']
    # constraints['band_window'] (lo, hi): a host-validated band window (core.resolve band_window, under the hard rules).
    window = (constraints or {}).get('band_window')
    if window is not None:
        window = core.check_band_window(tuple(window))
    window_label = core.band_window_label(*window) if window else None
    request, projection = scoring_input(prompt, task_context, recall)
    version = core.S1_CURRENT
    revision = version.stat().st_mtime_ns if version.exists() else None
    key = (face, session_id, turn_id, unit, revision, hashlib.sha256(request.encode()).hexdigest())
    with _lock:
        cached = _scores.get(key)
    if isinstance(decision, dict):
        decision = dict(decision)               # the request's one S1 answer (see above): never asked again
    elif cached and time.monotonic() - cached[0] < 180:
        decision = dict(cached[1])
    else:
        # Plain request support is verified for the promoted adapter. Do not set
        # task_context_contract or forge its acknowledgement of a typed snapshot.
        asked = time.monotonic()
        decision = core.decide(request, {'platform': platform, 'unit_kind': unit})
        if not isinstance(decision, dict):
            decision = {'degraded': True, 'answers': None, 'error': 'scorer unavailable', 'engine': 's1',
                        'engine_ms': int((time.monotonic() - asked) * 1000)}   # the measured wait (#132)
        if not decision.get('degraded'):
            with _lock:
                _scores[key] = (time.monotonic(), dict(decision))
                while len(_scores) > 256:
                    _scores.popitem(last=False)
    table = core.table()
    candidates = [r for m in (core.model_scores() or {}).get('models', []) for r in m.get('reach', [])]
    candidates += [r for rows in table['candidates'].values() for r in rows]
    allowed = {(r['provider'], r['model']) for r in candidates if r['provider'] != 'custom'}
    allowed |= {('codex-cli', m) for p, m in allowed if p == 'openai-codex'}
    # The selector does NOT invent per-account providers: account routes come only from a host that explicitly allows
    # them (constraints.allowed_routes, e.g. the provider's served_routes). The allowed_routes intersection below is
    # base-provider aware, so a host's own sibling route (claude-cli#b) survives while a host that lists none is never
    # offered one (it could not honour the account identity).
    capabilities = set((constraints or {}).get('required_capabilities') or [])
    if capabilities - {'vision'}:
        raise ValueError('Unsupported required model capability')
    if 'vision' in capabilities:
        allowed = {(p, m) for p, m in allowed if
                   (p.split('#', 1)[0] in ('openai-codex', 'codex-cli') and m.startswith('gpt-')) or
                   (p.split('#', 1)[0] == 'claude-cli' and m.startswith('claude-')) or    # base provider: keep sibling accounts (claude-cli#b)
                   (p == 'agy-cli' and m.startswith('gemini-'))}
    if (constraints or {}).get('kind') == 'review' and constraints.get('owner') == 'auxiliary.review':
        allowed = {(p, m) for p, m in allowed
                   if (not constraints.get('provider') or p == constraints['provider'])
                   and (not constraints.get('model') or m == constraints['model'])}
    limits = (constraints or {}).get('allowed_routes')
    if limits is not None:
        # #143: the API credit lane runs the Claude models; it is in the universe only for a host that lists its pairs
        # itself (the provider, which meters it), never offered to one that does not.
        api = getattr(core, 'API_LANE', None)
        if api:
            allowed |= {(api, m) for p, m in allowed if p.split('#', 1)[0] == 'claude-cli'}
        if not isinstance(limits, (tuple, list)) or any(
                not isinstance(p, (tuple, list)) or len(p) != 2 or
                any(not isinstance(x, str) or not x for x in p) for p in limits):
            raise ValueError('Trusted route constraints must contain provider/model pairs')
        # Base-provider aware: a host's own per-account route (claude-cli#b, model) survives when its base pair
        # (claude-cli, model) is in the canonical universe, without the selector inventing account routes for hosts
        # that list none.
        allowed = {tuple(p) for p in limits if tuple(p) in allowed or (tuple(p)[0].split('#', 1)[0], tuple(p)[1]) in allowed}
    excluded = (constraints or {}).get('excluded_routes', [])
    allowed -= {tuple(p) for p in excluded}
    fit = dict(input_fit or {})
    if not fit:
        fit = {'known': False, 'input_bytes': len(str(prompt).encode()),
               'source': 'preconstruction_prompt_only'}
    failures = []
    route = None
    while allowed:
        route = core.resolve(decision, unit, input_fit=fit, escalate=escalate,
                             allowed_routes=tuple(sorted(allowed)), execution=True,
                             minimum_band=(constraints or {}).get('min_band'), accounts_aware=supports_accounts,
                             **({'maximum_band': hint['max_band']} if hint.get('max_band') else {}),
                             **({'band_window': window} if window else {}),
                             **({'previous': previous} if previous else {}),
                             # #143: the host's admission check also bounds the underuse split and the frontier rules
                             **({'hold_ok': hold_ok} if hold_ok is not None else {}),
                             # #143: the conversation seeds the underuse split, so it stays on one pool
                             **({'split_key': session_id} if session_id else {}))
        choice = route.get('chosen')
        if not choice:
            break
        provider, model = choice['provider'], choice['model']
        try:
            credential_resolver(requested=provider, target_model=model)
        except auth_errors:
            failures.append(f'{provider}: credentials unavailable')
            allowed = {p for p in allowed if p[0] != provider}
            continue
        # The resolver must never return a spent candidate as execution advice.
        if not core.candidate_health(choice, core.lane_health()).get('ok', True):
            allowed.discard((provider, model))
            failures.append(f'{provider}/{model}: capacity unavailable')
            continue
        route_id = route_id or 'execution:' + face + ':' + (api_request_id or 'call') + ':' + uuid.uuid4().hex[:12]
        route['hard_rules'].extend(failures + list((constraints or {}).get('notes') or [])
                                   + [f'execution entrypoint={entrypoint}',
                                  'scoring context=' + _json(projection)])
        if log:
            core.log_route(route_id, {'session_id': session_id, 'platform': log_platform or 'execution-' + (platform or entrypoint),
                       'unit_kind': unit, 'actual_model': None, 'request': str(prompt)[:8000],
                       'context': recall or None, 'task_context': task_context,
                       **({'workload': workload} if workload else {}),
                       **({'band_window': window_label} if window_label else {})}, decision, route)
        cap = core.lane_ceiling(choice['lane'], model)
        if provider.split('#', 1)[0] == 'codex-cli':
            cap = int(core._context_cfg().get('provider_ceiling_tokens', {}).get('codex-cli', 200000))
        # Account identity is returned only to a host that opted in (supports_accounts); a host that ignores it (e.g.
        # Hermes) must not be handed an account/config_dir it would silently drop while running on an ambient login.
        return {'router': ROUTER, 'provider': provider, 'model': model,
                'account': choice.get('account') if supports_accounts else None,
                'config_dir': choice.get('config_dir') if supports_accounts else None, 'context_length': cap,
                'route_id': route_id, 'api_request_id': api_request_id, 'degraded': bool(decision.get('degraded')),
                'band': route['band'], 'projection': projection, **({'workload': workload} if workload else {}),
                **({'band_window': window_label} if window_label else {}),
                'decision': decision, 'route': route}
    # `last_route`: core.resolve's last answer (band, D, required index, skipped routes and why), or None when no
    # candidate was ever offered. A host that restricted the candidates (the provider's route pick) reads it to tell a
    # requirement no allowed model meets from allowed models that are all spent, and to name each refusal reason.
    # `decision`: S1's answer, so such a host can still ask its sensitive rule (E5) before a refusal is final.
    # `gate_blocked` (scarcity v2, flag on, #147 review round 2): every qualifying pool is behind its 5-hour gate, so the
    # refusal is retryable once the earliest gate rolls ({reset_epoch, lanes}); a host answers it as a rate limit.
    gate = route.get('gate_blocked') if isinstance(route, dict) else None
    if gate:
        return {'router': ROUTER, 'error': 'every qualifying pool is at its 5-hour limit; retry after '
                + (time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(gate['reset_epoch'])) if gate.get('reset_epoch')
                   is not None else 'its window rolls (reset time unknown)') + ('. ' + '; '.join(failures) if failures else ''),
                'gate_blocked': dict(gate), 'degraded': bool(decision.get('degraded')), 'last_route': route,
                'failures': list(failures), 'decision': decision}
    return {'router': ROUTER, 'error': 'No authenticated, available model fits the assembled request and route constraints. '
            + '; '.join(failures), 'degraded': bool(decision.get('degraded')), 'last_route': route,
            'failures': list(failures), 'decision': decision}
