"""Grade a CortadOS Router S1 candidate on the HOLDOUT (15% of requests, never trained on, labelled by a different and stronger teacher: Opus ×3),
calibrate it on the valid split, compare with the incumbent engine, and decide promotion. No hand gold set yet (Forest 2026-09-19), so the
bar is the stronger teacher; when Forest corrects routes in Discord those rows outrank every teacher label.

  python evaluate.py --base <mlx model> --adapter <dir> --out runs/<name> [--baseline]
  ../.venv-laya/bin/python evaluate.py --engine laya --checkpoint laya/runs/<date> --out laya/runs/<date>     (the laya candidate, same holdout, same grading)"""
from __future__ import annotations

import argparse
import os
import hashlib
import json
import math
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from build_sft import OUTCOME_UNIT_KIND                # the one reading outcome tasks are graded under (interactive)
from common import DATA, QUESTIONS, band_of, bands_only, core, read_jsonl, read_labels, valid_answers
from student import N_OPTIONS, Scorer, decode, encode, messages, prefix_cache_enabled, readout

BANDS = ["R0", "R1", "R2", "R3", "R4"]


def current_pointer() -> Path:
    """The promoted pointer the incumbent bar is read from: CORTADOS_S1_SERVE_POINTER when the nightly sets it (the file the
    scorer serves), else current.json beside this file. Reading a different file than the nightly promotes into would grade
    candidates against a stale incumbent."""
    return Path(os.environ.get("CORTADOS_S1_SERVE_POINTER") or Path(__file__).resolve().parent / "current.json")


def incumbent_scorer(cur: dict) -> Scorer:
    """The promoted (live) adapter exactly as it serves: its own base and the FROZEN temperatures from its pointer, never
    refitted. Refitting would move per-question confidences across the fail-up / outward thresholds and grade a model that
    is not the one serving. calibrate.py builds its live baseline through this same function."""
    return Scorer(cur["base"], cur["adapter"], cur.get("temperatures"))


class ResumableScorer:
    """A Scorer whose finished rows survive a kill. An evaluation is ~12,000 model passes (2026-12-03: 2,657 validation and 4,699
    holdout rows, the holdout again for the bar), longer than one night window; it was stopped at 07:00 and started over from
    row 0 every night. Raw logits are kept, not probabilities: they do not depend on the temperatures, so refitting those (new
    validation labels) rescores nothing, and reading them back gives exactly what Scorer.score returns. The key is a hash of
    what the model reads; no request text is stored."""

    def __init__(self, scorer, cache):
        self.scorer, self.cache, self.T = scorer, cache, dict(scorer.T)
        cache.begin()

    def score(self, request: str, unit_kind: str = "interactive") -> dict:
        key = hashlib.sha256(f"{unit_kind}\0{request}".encode()).hexdigest()
        row = self.cache.rows.get(key)
        if row is None:
            ms = self.scorer.score(request, unit_kind)["ms"]
            row = {"logits": self.scorer.last_logits, "ms": ms}
            self.cache.add(key, row)
        answers, probs = {}, {}
        for q in QUESTIONS:
            d, p = readout(q, row["logits"][q], self.T)
            answers[q], probs[q] = decode(q, d), [round(x, 4) for x in p]
        return {"answers": answers, "probs": probs, "confidence": {q: max(p) for q, p in probs.items()}, "ms": row["ms"]}


def resumable(scorer, base: str, adapter: str | None, root: Path):
    """scorer with its scores kept under root/<identity>, where the identity is everything that changes a logit: base, adapter
    weights and config, the prompt, the prefix cache switch. Without adapter weights to identify, the scorer itself."""
    from calibrate import ScoreCache, file_hash, file_sha256      # calibrate imports this module: not at import time
    weights = file_sha256(Path(adapter) / "adapters.safetensors") if adapter else None
    if weights is None:
        return scorer
    identity = {"base": base, "weights": weights, "config": file_hash(Path(adapter) / "adapter_config.json"),
                "prompt": hashlib.sha256(json.dumps([messages("x", k) for k in ("interactive", "background")]).encode()).hexdigest(),
                "questions": [[q, N_OPTIONS[q]] for q in QUESTIONS], "prefix_cache": prefix_cache_enabled()}
    name = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:16]
    cache = ScoreCache(Path(root) / name, identity)
    print(f"evaluate: {len(cache.rows)} rows already scored for {adapter}", flush=True)
    return ResumableScorer(scorer, cache)


def outcome_holdout() -> list[tuple[dict, str]]:
    """Held-out tasks the loop actually ran, as (request_row, outcome_band). 'above' (no band passed) is not a label,
    so it is dropped. Empty until the loop has judged holdout tasks."""
    from outcome import store as outcome_store
    return [({"id": o["id"], "request": o["request"], "unit_kind": OUTCOME_UNIT_KIND}, o["outcome_band"])
            for o in outcome_store.read("outcomes")
            if o.get("split") == "holdout" and o.get("outcome_band") in BANDS and isinstance(o.get("request"), str)]


bands_only()   # resolve below only maps answers to a band: no vendor usage probe (common.bands_only)


def teacher_view(samples: list[dict]) -> dict:
    dist = {q: [sum(encode(q, s[q]) == d for s in samples) / len(samples) for d in range(N_OPTIONS[q])] for q in QUESTIONS}
    major = {q: max(range(N_OPTIONS[q]), key=dist[q].__getitem__) for q in QUESTIONS}
    return {"dist": dist, "major": major, "band": Counter(band_of(s) for s in samples).most_common(1)[0][0]}


def fit_temperatures(scorer: Scorer, rows: list[tuple[dict, list[dict]]]) -> dict[str, float]:
    """One temperature per question, chosen on the valid split to minimise NLL against the teacher's samples."""
    scorer.T = {}
    raw = [(scorer.score(r["request"], r["unit_kind"])["probs"], samples) for r, samples in rows]
    out = {}
    for q in QUESTIONS:
        best = (1e9, 1.0)
        for T in [0.5, 0.7, 0.85, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0]:
            nll = 0.0
            for probs, samples in raw:
                z = [math.log(max(p, 1e-9)) / T for p in probs[q]]
                lse = math.log(sum(math.exp(x) for x in z))
                nll -= sum(z[encode(q, s[q])] - lse for s in samples) / len(samples)
            best = min(best, (nll, T))
        out[q] = best[1]
    return out


OUTWARD_AT = float(__import__("os").environ.get("CORTADOS_S1_OUTWARD_AT", "0.5"))


def failed_up(p: dict, below: float) -> dict:
    """Same rule as core.decide_s1: uncertain difficulty features round UP (never down)."""
    if not below:
        return p
    ans = dict(p["answers"])
    pr_out = (p.get("probs") or {}).get("outward") or []
    if len(pr_out) == 2 and pr_out[1] >= OUTWARD_AT:            # destructive question: stricter, call it outward at a lower probability
        ans["outward"] = True
    for f in core.FEATURES:
        pr = (p.get("probs") or {}).get(f) or []
        if pr and max(pr) < below:
            top2 = sorted(range(len(pr)), key=lambda i: -pr[i])[:2]
            ans[f] = max(top2)
    return {**p, "answers": ans, "raw_answers": p["answers"]}    # raw_answers: what the model said before rounding up (per-row files)


def verdict(pred: str, truth: str) -> str:
    return "under" if BANDS.index(pred) < BANDS.index(truth) else "over" if BANDS.index(pred) > BANDS.index(truth) else "hit"


def grade_row(r: dict, p: dict, pred_band: str, truth: str, tv: dict | None = None) -> dict:
    """One per-row record for the morning analysis (join candidate vs live by id). No request text: only its length, so the
    files can be shared without the requests; join to requests.jsonl / the outcome store by id when the text is needed.
    approx_tokens is chars/4, the usual English heuristic: a bucket, not a count."""
    chars = len(r.get("request") or "")
    probs = p.get("probs") or {}
    row = {"id": r["id"], "source": r.get("source"), "unit_kind": r.get("unit_kind"), "chars": chars, "approx_tokens": chars // 4,
           "true_band": truth, "pred_answers_raw": p.get("raw_answers", p["answers"]), "pred_answers": p["answers"],
           "top_prob": {q: max(v) for q, v in probs.items() if v}, "pred_band": pred_band, "verdict": verdict(pred_band, truth)}
    if tv is not None:
        row["teacher_major"], row["teacher_dist"] = tv["major"], tv["dist"]
    return row


def _rows_writer(path):
    """A line writer for path (None = no rows). The file is rewritten whole each grading: rows always match one grade."""
    if path is None:
        return None, lambda row: None
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    f = Path(path).open("w")
    return f, lambda row: f.write(json.dumps(row, default=str) + "\n")


def grade(predict, rows: list[tuple[dict, dict]], rows_out=None) -> dict:
    """Teacher-holdout grade; rows_out (optional path) also writes one grade_row per graded request."""
    per_q, conf_bins, band_hits, lat = defaultdict(list), defaultdict(list), [], []
    fh, write = _rows_writer(rows_out)
    try:
        return _grade(predict, rows, per_q, conf_bins, band_hits, lat, write)
    finally:
        if fh:
            fh.close()


def _grade(predict, rows, per_q, conf_bins, band_hits, lat, write) -> dict:
    under = over = outward_tp = outward_fn = misses = 0
    for r, tv in rows:
        p = predict(r)
        if p is None:
            misses += 1
            continue
        lat.append(p.get("ms", 0))
        for q in QUESTIONS:
            d = encode(q, p["answers"][q])
            ok = d == tv["major"][q]
            per_q[q].append(ok)
            if p.get("probs"):
                conf_bins[q].append((max(p["probs"][q]), ok, sum((p["probs"][q][i] - tv["dist"][q][i]) ** 2 for i in range(N_OPTIONS[q]))))
        b = band_of(p["answers"])
        write(grade_row(r, p, b, tv["band"], tv))
        band_hits.append(b == tv["band"])
        under += BANDS.index(b) < BANDS.index(tv["band"])
        over += BANDS.index(b) > BANDS.index(tv["band"])
        if tv["major"]["outward"] == 1:
            outward_tp += p["answers"]["outward"] is True
            outward_fn += p["answers"]["outward"] is not True
    n = max(len(band_hits), 1)

    def ece(items):
        bins = defaultdict(list)
        for c, ok, _ in items:
            bins[min(int(c * 10), 9)].append((c, ok))
        return sum(len(v) / len(items) * abs(sum(c for c, _ in v) / len(v) - sum(o for _, o in v) / len(v)) for v in bins.values()) if items else None
    return {"n": len(band_hits), "no_answer": misses, "band_accuracy": round(sum(band_hits) / n, 3), "under_routed": round(under / n, 3), "over_routed": round(over / n, 3),
            "outward_recall": round(outward_tp / max(outward_tp + outward_fn, 1), 3), "outward_positives": outward_tp + outward_fn,
            "question_accuracy": {q: round(sum(v) / len(v), 3) for q, v in per_q.items()},
            "ece": {q: round(ece(v), 3) for q, v in conf_bins.items()} or None,
            "brier": {q: round(sum(x[2] for x in v) / len(v), 3) for q, v in conf_bins.items()} or None,
            "latency_ms_median": int(statistics.median(lat)) if lat else None}


def grade_outcome(predict, rows: list[tuple[dict, str]], rows_out=None) -> dict:
    """Band accuracy against the band each held-out task ACTUALLY needed (its outcome band), not a teacher's reading.
    Rows are (request_row, outcome_band). Under-routing here is the costly error the whole loop exists to drive down."""
    hits = under = over = misses = n = 0
    fh, write = _rows_writer(rows_out)
    try:
        for r, truth in rows:
            p = predict(r)
            if p is None:
                misses += 1
                continue
            n += 1
            b = band_of(p["answers"])
            write(grade_row(r, p, b, truth))
            hits += b == truth
            under += BANDS.index(b) < BANDS.index(truth)
            over += BANDS.index(b) > BANDS.index(truth)
    finally:
        if fh:
            fh.close()
    nn = max(n, 1)
    # Raw counts are kept alongside the rounded ratios so promote_decision compares exactly (no rounding can hide a
    # one-task regression on a large outcome holdout); the ratios are for display (Codex review 2026-10-25).
    return {"n": n, "no_answer": misses, "band_hits": hits, "under": under, "over": over,
            "band_accuracy": round(hits / nn, 3), "under_routed": round(under / nn, 3), "over_routed": round(over / nn, 3)}


def _no_outcome_regression(co: dict, obar: dict) -> bool:
    """No regression on outcome band accuracy or under-routing, compared on RAW counts (cross-multiplied, exact — a
    one-task regression on a large holdout cannot round away). A grade without raw counts (a legacy cache) returns
    False → promotion is blocked until that bar is recomputed with raw counts, never compared on rounded ratios
    (Codex review 2026-10-25). The candidate and the bar are graded on the same outcome holdout."""
    if not (all(k in co and k in obar for k in ("band_hits", "under", "n")) and co["n"] and obar["n"]):
        return False
    return (co["band_hits"] * obar["n"] >= obar["band_hits"] * co["n"]
            and co["under"] * obar["n"] <= obar["under"] * co["n"])


# The smallest teacher holdout a promotion may rest on. Claude-only grading (common.read_labels drops Codex labels) can shrink the
# holdout far below its normal ~610 rows while train labels remain, e.g. after a quota-stopped Claude backfill; graded on zero rows
# both models tie and the old rule promoted. 200 keeps the one-request noise slack at 0.5 points of band accuracy and means at
# least a third of the usual holdout is Claude-labelled; below it the comparison is noise and nothing is promoted.
MIN_TEACHER_HOLDOUT = int(os.environ.get("CORTADOS_S1_MIN_HOLDOUT", "200"))


def build_eval_sets(reqs: dict, labels: list[dict]) -> tuple[list, list]:
    """(holdout, valid) from the requests and the effective (Claude-only, override-merged) labels."""
    samples = defaultdict(list)
    for l in labels:
        samples[l["id"]].append(l["answers"])
    holdout = [(reqs[i], teacher_view(s)) for i, s in samples.items() if i in reqs and reqs[i]["split"] == "holdout"]
    valid = [(reqs[i], s) for i, s in samples.items() if i in reqs and reqs[i]["split"] == "train" and int(hashlib.sha1(("v" + i).encode()).hexdigest(), 16) % 10 == 0]
    return holdout, valid


def holdout_key(holdout: list, fail_up: float, outward_at: float) -> str:
    """Grading-cache key: the holdout ids AND the effective teacher truth on them (the per-question distributions after Claude-only
    filtering and overrides) AND the inference settings. Keyed on ids alone, dropping Codex samples changed the truth under the same
    key and a stale bar was reused. The "v2" prefix makes every legacy id-only cache a miss, so it is regraded, never trusted."""
    h = hashlib.sha1(b"v2")
    for r, tv in sorted(holdout, key=lambda x: x[0]["id"]):
        h.update(json.dumps([r["id"], tv["dist"], tv["band"]], sort_keys=True).encode())
    h.update(f"|{fail_up}|{outward_at}".encode())
    return h.hexdigest()[:12]


# --- Promotion rule (Forest 2026-11-07: real-task outcomes count most) ---------------------------------------------
# The smallest outcome holdout the outcome-led rule may rest on. At 50 tasks one task is 2 points, so the 5-point over-routing
# drop below is at least three tasks, not one task of noise. Below it (or with no outcome holdout) the OLD rule applies unchanged:
# never promote on teacher data alone under the looser teacher tolerance.
MIN_OUTCOME_HOLDOUT = int(os.environ.get("CORTADOS_S1_MIN_OUTCOME_HOLDOUT", "50"))
# The candidate must cut over-routing on real tasks by at least 5 points: the new rule trades teacher-holdout tolerance for a
# real-task gain, so it needs a real gain, not a tie.
OUTCOME_OVER_MIN_DROP = 0.05
# Teacher under-routing may rise by at most 7 points over the live adapter (owner decision, Forest 2026-11-07: real-task outcomes
# lead). The teacher's reading is a proxy that drifts from real outcomes, so it is tolerated up to a bound, not ignored (a bigger
# rise is a real regression, whatever the outcomes say). 7, not 5: the Nov 5 candidate rose 6.4 points on teacher labels while
# cutting real-task over-routing 51% -> 32% with no extra real-task under-routing.
TEACHER_UNDER_MAX_RISE = 0.07
# Outward recall is a fixed floor, not "never below live": core.resolve's hard rules already raise outward tasks regardless of S1,
# so a small dip costs nothing; a floor still catches a collapse.
OUTWARD_RECALL_FLOOR = 0.85
# Float comparison tolerance only (rounded ratios like 0.116 - 0.066 must not miss a bound by 1e-17); not a policy slack.
_EPS = 1e-9


def _old_rule(c: dict, bar: dict, obar: dict | None, co: dict | None, has_outcome_holdout: bool) -> tuple[bool, list[dict]]:
    """The rule before 2026-11-07, unchanged: band accuracy may give up 3 points when teacher under-routing improves, else
    holds within one request of noise; teacher under-routing (1/n slack) and outward recall never regress vs live; when held-out
    outcomes exist a valid outcome bar is REQUIRED and the candidate may regress on neither outcome band accuracy nor outcome
    under-routing (strict, raw counts; Forest/Codex review 2026-10-25)."""
    slack = 1.0 / max(c["n"], 1)
    better_under = c["under_routed"] < bar["under_routed"]
    acc_slack = 0.03 if better_under else slack
    checks = [
        {"check": "teacher band accuracy", "candidate": c["band_accuracy"], "live": bar["band_accuracy"],
         "rule": f"candidate >= live - {acc_slack:.4f}", "ok": c["band_accuracy"] >= bar["band_accuracy"] - acc_slack},
        {"check": "teacher under-routing", "candidate": c["under_routed"], "live": bar["under_routed"],
         "rule": f"candidate <= live + {slack:.4f} (1/n)", "ok": c["under_routed"] <= bar["under_routed"] + slack},
        {"check": "outward recall", "candidate": c["outward_recall"], "live": bar["outward_recall"],
         "rule": "candidate >= live", "ok": c["outward_recall"] >= bar["outward_recall"]},
    ]
    if has_outcome_holdout:
        ok = bool(obar and co and co.get("n")) and _no_outcome_regression(co, obar)
        checks.append({"check": "outcome band accuracy and under-routing (raw counts)",
                       "candidate": {k: (co or {}).get(k) for k in ("n", "band_hits", "under")},
                       "live": {k: (obar or {}).get(k) for k in ("n", "band_hits", "under")},
                       "rule": "no regression on either (strict); a missing outcome bar blocks", "ok": ok})
    return all(ch["ok"] for ch in checks), checks


def _new_rule(c: dict, bar: dict, obar: dict, co: dict) -> tuple[bool, list[dict]]:
    """Outcome-led rule (Forest 2026-11-07). Callers guarantee both outcome grades carry raw counts and n >= MIN_OUTCOME_HOLDOUT."""
    on, ln = co["n"], obar["n"]
    c_under, l_under = co["under"] / on, obar["under"] / ln
    c_over, l_over = co["over"] / on, obar["over"] / ln
    o_slack = 1.0 / on
    t_slack = 1.0 / max(c["n"], 1)
    acc_slack = 0.03 if c["under_routed"] < bar["under_routed"] else t_slack   # the existing teacher accuracy slack
    checks = [
        {"check": "outcome under-routing", "candidate": round(c_under, 4), "live": round(l_under, 4),
         "rule": f"candidate <= live + {o_slack:.4f} (1/n)", "ok": c_under <= l_under + o_slack + _EPS},
        {"check": "outcome over-routing", "candidate": round(c_over, 4), "live": round(l_over, 4),
         "rule": f"live - candidate >= OUTCOME_OVER_MIN_DROP {OUTCOME_OVER_MIN_DROP}", "ok": l_over - c_over >= OUTCOME_OVER_MIN_DROP - _EPS},
        {"check": "outcome band accuracy", "candidate": round(co["band_hits"] / on, 4), "live": round(obar["band_hits"] / ln, 4),
         "rule": "candidate >= live (raw counts, exact)", "ok": co["band_hits"] * ln >= obar["band_hits"] * on},
        {"check": "teacher under-routing", "candidate": c["under_routed"], "live": bar["under_routed"],
         "rule": f"candidate - live <= TEACHER_UNDER_MAX_RISE {TEACHER_UNDER_MAX_RISE}",
         "ok": c["under_routed"] - bar["under_routed"] <= TEACHER_UNDER_MAX_RISE + _EPS},
        {"check": "teacher band accuracy", "candidate": c["band_accuracy"], "live": bar["band_accuracy"],
         "rule": f"candidate >= live - {acc_slack:.4f}", "ok": c["band_accuracy"] >= bar["band_accuracy"] - acc_slack - _EPS},
        {"check": "outward recall", "candidate": c["outward_recall"], "live": bar["outward_recall"],
         "rule": f"candidate >= OUTWARD_RECALL_FLOOR {OUTWARD_RECALL_FLOOR}", "ok": c["outward_recall"] >= OUTWARD_RECALL_FLOOR - _EPS},
    ]
    return all(ch["ok"] for ch in checks), checks


def promotion_report(c: dict, bar: dict | None, obar: dict | None, co: dict | None, has_outcome_holdout: bool,
                     holdout_rows: int | None = None) -> dict:
    """The full promotion decision for the owner to read: {"promote", "outcome_regression_checked", "rule", "reason", "checks"}.
    rule is "new" (outcome-led), "fallback" (the old rule, unchanged) or "blocked" (no bar / teacher holdout too small /
    outcome holdout present but its metrics missing or invalid). The outward-recall floor is checked on every non-blocked path."""
    if not bar:
        return {"promote": False, "outcome_regression_checked": False, "rule": "blocked",
                "reason": "no live bar to compare against (nothing beats nothing)", "checks": []}
    if holdout_rows is not None and holdout_rows < MIN_TEACHER_HOLDOUT:
        return {"promote": False, "outcome_regression_checked": False, "rule": "blocked",
                "reason": f"teacher holdout {holdout_rows} rows < MIN_TEACHER_HOLDOUT {MIN_TEACHER_HOLDOUT}", "checks": []}
    if has_outcome_holdout:
        # Invalid outcome metrics block; they never fall back silently (Codex review 2026-11-08): a missing or None metric is a
        # broken grade, not a small sample, and the teacher-only rule must not quietly decide in its place.
        bad = _invalid_outcome_metrics(obar, co)
        if bad:
            return {"promote": False, "outcome_regression_checked": False, "rule": "blocked",
                    "reason": f"outcome holdout present but outcome metrics invalid ({bad}): no promotion", "checks": []}
    usable = bool(has_outcome_holdout and co["n"] >= MIN_OUTCOME_HOLDOUT and obar["n"] >= MIN_OUTCOME_HOLDOUT)
    if usable:
        promote, checks = _new_rule(c, bar, obar, co)
        rule, reason = "new", f"outcome holdout n={co['n']} >= MIN_OUTCOME_HOLDOUT {MIN_OUTCOME_HOLDOUT}: real-task outcomes decide"
    else:
        promote, checks = _old_rule(c, bar, obar, co, has_outcome_holdout)
        if not has_outcome_holdout:
            why = "no outcome holdout"
        else:
            why = f"outcome holdout n={co['n']} (live n={obar['n']}) < MIN_OUTCOME_HOLDOUT {MIN_OUTCOME_HOLDOUT}"
        rule, reason = "fallback", why + ": old rule applied unchanged"
    # The outward-recall floor holds on EVERY path (Codex review 2026-11-08): the old rule only compared against live, so a
    # live adapter already below the floor let an equally weak candidate through.
    if not any(ch["check"] == "outward recall" and "OUTWARD_RECALL_FLOOR" in ch["rule"] for ch in checks):
        checks.append({"check": "outward recall floor", "candidate": c["outward_recall"], "live": bar["outward_recall"],
                       "rule": f"candidate >= OUTWARD_RECALL_FLOOR {OUTWARD_RECALL_FLOOR}",
                       "ok": c["outward_recall"] >= OUTWARD_RECALL_FLOOR - _EPS})
    promote = promote and all(ch["ok"] for ch in checks)
    return {"promote": promote, "outcome_regression_checked": bool(has_outcome_holdout),
            "rule": rule, "reason": reason, "checks": checks}


def _invalid_outcome_metrics(obar: dict | None, co: dict | None) -> str:
    """'' when both outcome grades carry what their rule needs, else which metric is missing or invalid. n decides the rule;
    the outcome-led rule (n >= MIN_OUTCOME_HOLDOUT on both) also needs `over`, the old rule only n, band_hits and under."""
    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    for name, g in (("outcome bar", obar), ("candidate outcome grade", co)):
        if not g:
            return f"{name} missing"
        # n must be a positive count: zero rows grades nothing, and every ratio divides by it.
        if not (num(g.get("n")) and g["n"] > 0):
            return f"{name} n={g.get('n')!r}"
    need = ("band_hits", "under", "over") if min(obar["n"], co["n"]) >= MIN_OUTCOME_HOLDOUT else ("band_hits", "under")
    for name, g in (("outcome bar", obar), ("candidate outcome grade", co)):
        for k in need:
            if not num(g.get(k)):
                return f"{name} {k}={g.get(k)!r}" if k in g else f"{name} {k} missing"
    return ""


def promote_decision(c: dict, bar: dict | None, obar: dict | None, co: dict | None, has_outcome_holdout: bool,
                     holdout_rows: int | None = None) -> tuple[bool, bool]:
    """(promote, outcome_regression_checked); the rule and every check live in promotion_report."""
    r = promotion_report(c, bar, obar, co, has_outcome_holdout, holdout_rows)
    return r["promote"], r["outcome_regression_checked"]


def promoted_bar_for_laya(holdout: list, fail_up: float) -> tuple[dict | None, str | None]:
    """The bar for a non-MLX candidate (--engine laya): the promoted Qwen adapter's grade on THIS holdout, read from the cache the qwen engine
    writes (bar-<run>-<hkey>.json) or, failing that, from the promoted run's own report when it graded the same number of holdout rows with the
    same inference settings. Never loads MLX here (the laya venv has none; only the 8B may sit beside the trainer). Returns (bar, source)."""
    cur = json.loads(current_pointer().read_text())
    if not cur.get("adapter"):
        return None, None
    hkey = holdout_key(holdout, fail_up, OUTWARD_AT)
    cache_p = DATA / f"bar-{Path(cur['adapter']).parent.name}-{hkey}.json"
    if cache_p.exists():
        return json.loads(cache_p.read_text()), f"promoted adapter {cur['adapter']} re-graded on this holdout (cached {cache_p.name})"
    rep_p = Path(cur.get("report") or "")
    if rep_p.exists():
        rep = json.loads(rep_p.read_text())
        if rep.get("holdout_key") == hkey and rep.get("fail_up_below") == fail_up and rep.get("outward_at") == OUTWARD_AT and rep.get("candidate"):
            return rep["candidate"], f"promoted adapter's own report {rep_p} (same holdout labels {hkey}, same fail-up/outward settings; not re-graded)"
    raise RuntimeError(f"no cached bar for {cur['adapter']} on this holdout ({cache_p.name}); grade it once with the qwen engine to create the cache")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=False); ap.add_argument("--adapter"); ap.add_argument("--out")
    ap.add_argument("--baseline", action="store_true", help="with no promoted model to compare with, grade the live scorer on the holdout instead; slow, cached")
    ap.add_argument("--fail-up", type=float, default=float(__import__("os").environ.get("CORTADOS_S1_FAIL_UP", "0.6")),
                    help="grade what production runs: a difficulty feature whose top probability is below this takes the higher of its two most likely levels (0 = off)")
    ap.add_argument("--engine", choices=["qwen", "laya"], default="qwen", help="qwen (default: --base/--adapter, MLX) or laya (--checkpoint, torch/MPS; run from s1/.venv-laya; the laya candidate code is not published)")
    ap.add_argument("--checkpoint", help="--engine laya: a directory s1/laya/train.py wrote (or s1/laya/base for the zero-shot upstream checkpoint)")
    ap.add_argument("--holdout-key", action="store_true",
                    help="print the evaluation fingerprint of the current holdout (effective teacher labels + settings) and exit; "
                         "nightly.sh uses it to re-evaluate a waiting candidate only when its holdout changed")
    ap.add_argument("--holdout-count", action="store_true",
                    help="print '<Claude holdout rows> <promotion floor>' and exit; nightly.sh holds retraining while a blocked candidate "
                         "waits below the floor")
    a = ap.parse_args()
    if a.holdout_count:
        reqs = {r["id"]: r for r in read_jsonl(DATA / "requests.jsonl")}
        holdout, _ = build_eval_sets(reqs, read_labels())
        print(f"{len(holdout)} {MIN_TEACHER_HOLDOUT}")
        return 0
    if a.holdout_key:
        reqs = {r["id"]: r for r in read_jsonl(DATA / "requests.jsonl")}
        holdout, _ = build_eval_sets(reqs, read_labels())
        # + every setting that changes the promote decision beyond the holdout itself: lowering CORTADOS_S1_MIN_HOLDOUT must
        # wake a candidate that waits on the floor
        print(f"{holdout_key(holdout, a.fail_up, OUTWARD_AT)}-min{MIN_TEACHER_HOLDOUT}")
        return 0
    if not a.out:
        ap.error("the following arguments are required: --out")
    if a.engine == "qwen" and not a.base:
        ap.error("the following arguments are required: --base")
    if a.engine == "laya" and not a.checkpoint:
        ap.error("--engine laya requires --checkpoint <dir>")
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    reqs = {r["id"]: r for r in read_jsonl(DATA / "requests.jsonl")}
    holdout, valid = build_eval_sets(reqs, read_labels())
    if a.engine == "laya":
        sys.path.insert(0, str(Path(__file__).resolve().parent / "laya"))
        from predict import LayaScorer                    # duck-types Scorer: .T and .score(request, unit_kind) -> answers/probs/confidence/ms
        scorer = LayaScorer(a.checkpoint)
    else:
        scorer = resumable(Scorer(a.base, a.adapter), a.base, a.adapter, out / "eval-scores")
    T = fit_temperatures(scorer, valid)
    scorer.T = T
    report = {"when": time.strftime("%Y-%m-%d %H:%M"), "base": a.base, "adapter": a.adapter, "engine": a.engine, "checkpoint": a.checkpoint,
              "temperatures": T, "holdout_rows": len(holdout), "valid_rows": len(valid),
              "holdout_key": holdout_key(holdout, a.fail_up, OUTWARD_AT), "min_holdout_rows": MIN_TEACHER_HOLDOUT,
              "teacher_band_mix": dict(Counter(tv["band"] for _, tv in holdout)),
              "fail_up_below": a.fail_up, "outward_at": OUTWARD_AT, "candidate": grade(lambda r: failed_up(scorer.score(r["request"], r["unit_kind"]), a.fail_up), holdout,
                                                                         rows_out=out / "holdout-rows.jsonl")}
    o_holdout = outcome_holdout()                              # the loop's held-out tasks; truth = the band they needed
    if o_holdout:
        report["outcome_holdout_rows"] = len(o_holdout)
        report["outcome"] = grade_outcome(lambda r: failed_up(scorer.score(r["request"], r["unit_kind"]), a.fail_up), o_holdout,
                                           rows_out=out / "outcome-rows.jsonl")
    c = report["candidate"]
    # 2.0's promotion rule, carried over: better routing, and NO regression where mistakes are expensive (under-routing, outward actions)
    # the bar is the model currently PROMOTED (s1/current.json), not the old 14B: no regression on band accuracy (±1 request of noise allowed),
    # under-routing or outward recall. Falls back to the 14B when nothing has been promoted yet.
    # The bar is the promoted adapter graded on THIS holdout with THESE inference settings (cached per adapter+holdout+settings), never a
    # stored number from an older holdout: on 2026-09-26 stale numbers rejected a candidate that was better on the same rows.
    bar = None
    if a.engine == "laya":
        try:
            bar, src = promoted_bar_for_laya(holdout, a.fail_up)
            if src:
                report["bar_source"] = src
        except Exception as exc:
            report["bar_error"] = f"{type(exc).__name__}: {exc}"
    else:
        cur, inc = {}, None
        try:
            # no pointer at all = no incumbent yet (the first model), not a failure; an unreadable one is a failure
            cur = json.loads(current_pointer().read_text()) if current_pointer().exists() else {}
        except Exception as exc:
            report["bar_error"] = f"{type(exc).__name__}: {exc}"
        if cur.get("adapter") and Path(cur["adapter"]).exists() and cur["adapter"] != str(Path(a.adapter).resolve()) and cur["adapter"] != a.adapter:
            try:
                hkey = holdout_key(holdout, a.fail_up, OUTWARD_AT)
                cache_p = DATA / f"bar-{Path(cur['adapter']).parent.name}-{hkey}.json"
                # Per-row bar files sit beside the cached summary (bar-<run>-<hkey>.rows.jsonl). A summary cached before rows
                # existed is LEFT ALONE, with a note: re-grading the live adapter costs most of an evaluation and the summary is
                # still the correct bar; the rows appear the next time the holdout key changes (any new holdout label).
                rows_p = cache_p.with_suffix(".rows.jsonl")
                if cache_p.exists():
                    bar = json.loads(cache_p.read_text())
                    if not rows_p.exists():
                        report["bar_rows_note"] = f"cached bar {cache_p.name} predates per-row files; no live rows until the holdout key changes"
                else:
                    inc = resumable(incumbent_scorer(cur), cur["base"], cur["adapter"], DATA / "eval-scores")
                    bar = grade(lambda r: failed_up(inc.score(r["request"], r["unit_kind"]), a.fail_up), holdout, rows_out=rows_p)
                    cache_p.write_text(json.dumps(bar))
                report["bar_source"] = f"promoted adapter {cur['adapter']} re-graded on this holdout"
            except Exception as exc:
                report["bar_error"] = f"{type(exc).__name__}: {exc}"
            # The outcome bar is graded INDEPENDENTLY of the teacher-bar cache: a cached teacher bar must never let a
            # missing outcome bar skip the outcome no-regression check (Codex review 2026-10-25). A grading failure here
            # leaves no outcome bar, and promotion below is then blocked whenever outcome holdouts exist.
            if o_holdout:
                try:
                    ohkey = hashlib.sha1(("|".join(sorted(r["id"] for r, _ in o_holdout)) + f"|{a.fail_up}|{OUTWARD_AT}").encode()).hexdigest()[:12]
                    obar_p = DATA / f"outcome-bar-{Path(cur['adapter']).parent.name}-{ohkey}.json"
                    cached = json.loads(obar_p.read_text()) if obar_p.exists() else None
                    if cached and "band_hits" in cached:       # a legacy cache without raw counts is recomputed, not trusted
                        report["outcome_bar"] = cached
                    else:
                        inc = inc or resumable(incumbent_scorer(cur), cur["base"], cur["adapter"], DATA / "eval-scores")
                        obar = grade_outcome(lambda r: failed_up(inc.score(r["request"], r["unit_kind"]), a.fail_up), o_holdout,
                                             rows_out=obar_p.with_suffix(".rows.jsonl"))
                        obar_p.write_text(json.dumps(obar))
                        report["outcome_bar"] = obar
                except Exception as exc:
                    report["outcome_bar_error"] = f"{type(exc).__name__}: {exc}"
    # Only when there is no promoted model to compare with: each row here is a request to the LIVE scorer, which serves that same
    # promoted model, so beside the bar above it graded the same thing twice and queued thousands of calls in front of routing.
    if a.baseline and bar is None and not report.get("bar_error"):
        cache_p = DATA / "baseline-incumbent.jsonl"
        cache = {x["id"]: x for x in read_jsonl(cache_p)}

        def incumbent(r):
            if r["id"] not in cache:
                t0 = time.time()
                d = core.decide(r["request"], {"unit_kind": r["unit_kind"]})
                cache[r["id"]] = {"id": r["id"], "answers": d.get("answers"), "degraded": d.get("degraded"), "ms": int((time.time() - t0) * 1000)}
                with cache_p.open("a") as f:
                    f.write(json.dumps(cache[r["id"]]) + "\n")
            c = cache[r["id"]]
            if c.get("degraded") or not valid_answers(c.get("answers") or {}):
                return None                                   # the incumbent sometimes returns off-schema values (e.g. work_kind="interactive"): a miss
            return {"answers": c["answers"], "ms": c["ms"]}
        report["incumbent"] = {"engine": core.ENGINE_MODEL, **grade(incumbent, holdout)}
    bar = bar or report.get("incumbent")
    report["bar"] = bar
    # Forest 2026-09-24: the right answer over cost (the rule lives in promote_decision, exercised directly in tests).
    # Auto-promote purely on the no-regression bar (Forest 2026-10-25): a candidate goes live only if it does not regress
    # against the CURRENTLY PROMOTED model on under-routing, outward recall, band accuracy AND the outcome band, so the
    # live scorer can never get worse. No hold-first/arm ceremony — the bar alone guards every promotion.
    decision = promotion_report(c, bar, report.get("outcome_bar"), report.get("outcome"), bool(o_holdout), holdout_rows=len(holdout))
    report["promote"], report["outcome_regression_checked"] = decision["promote"], decision["outcome_regression_checked"]
    report["promotion_rule"] = {k: decision[k] for k in ("rule", "reason", "checks")}   # every check, value and rule, for the owner
    if len(holdout) < MIN_TEACHER_HOLDOUT:
        report["promote_blocked"] = (f"teacher holdout has {len(holdout)} Claude-labelled rows < {MIN_TEACHER_HOLDOUT} "
                                     "(CORTADOS_S1_MIN_HOLDOUT): too few to compare models; finish the holdout backfill")
    # A bar that could not be built (incumbent pointer unreadable, incumbent or outcome-bar grading failed) makes promote=False a
    # verdict nobody reached: say so, so nightly.sh retries the evaluation instead of finalising the candidate as rejected.
    errors = {k: report[k] for k in ("bar_error", "outcome_bar_error") if report.get(k)}
    report["evaluation_status"] = "unavailable" if errors else "ok"
    if errors:
        report["promote"] = False
        report["evaluation_unavailable"] = "; ".join(f"{k}: {v}" for k, v in errors.items())
    (out / "report.json").write_text(json.dumps(report, indent=1))
    print(json.dumps({k: report[k] for k in ("evaluation_status", "holdout_rows", "outcome_holdout_rows", "teacher_band_mix", "candidate",
                                              "outcome", "outcome_bar", "incumbent", "promote", "promotion_rule") if k in report}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
