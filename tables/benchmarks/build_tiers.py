"""Benchmarks → tiers. No human tier list: a model's band comes from public benchmark scores (scores.csv, fetched by fetch_benchmarks.py).

Method (all knobs live in routing-table.json → "tiering"):
 1. Names: every published model name is normalised to a FAMILY (effort/thinking/date suffixes stripped; mini/nano/lite/pro/instant kept:
    they are different models). A family's score on a benchmark = its best published configuration.
 2. Ability: benchmarks differ in scale and difficulty and no model is tested everywhere, so each score is min-max scaled inside its benchmark,
    put on a logit scale, and one ability θ per family + one difficulty per benchmark are fitted over ALL ~1,100 published models
    (y = θ_family − d_benchmark, ridge-shrunk so a family seen on 2 benchmarks cannot outrank one seen on 40 by luck). One θ overall and one per
    skill (code, agentic, reasoning, chat).
 3. Bands: the floor of a band is the midpoint between the abilities of the reference models of that band and the band below. The references
    are the models the 2.0 table already ruled into each band (haiku / sonnet / opus / fable class), so "R3" keeps meaning "Opus-class or better"
    while WHICH models are Opus-class is decided by the numbers, and changes when the numbers change. A band's reference INDEX per use
    case is the lowest of its references' indexes, so adding a reference can only lower a band's bar (#143: gpt-6.1-sol joined R3 so its
    code index 66.2 is the R3 code bar, not gpt-5.6-sol's 67.0; routing-table.json `tiering._band_references` says why).
 4. Reach: a ranked family becomes candidates only through subscriptions that can actually run it (tables/inventory/*).
 Families with no public score stay unranked (never routed by this file); Cursor-branded Grok borrows plain Grok's score, flagged proxy.
 5. Local models (tables/local-models.json → index_proxies): a model on the owner's Ollama node has no published scores of its own, so each
    variant borrows the index of its PUBLISHED base model's family, minus a stated deduction (quantisation, abliteration), flagged proxy with
    its provenance. They go to "local_models" (never "models": no cloud consumer sees them); provider/routing.py places them.

 --keep-sentiment: rebuild from the committed community-sentiment.json instead of re-folding claims.jsonl. Reason: the fold keeps only
 the last 30 days of claims by the CLOCK, so a rebuild on a later day changes cloud indexes although no input changed; a change that
 only adds local entries must not carry that drift (local-published-index, 2026-11-13)."""
from __future__ import annotations

import csv
import json
import math
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROUTER = HERE.parent                         # the tables directory: hand-written inputs (routing-table.json, use-cases.json)
sys.path.insert(0, str(ROUTER.parent))       # the repo root, for cortados_router.paths (this file runs as a plain script)
from cortados_router.paths import generated_dir, generated_table  # noqa: E402
from cortados_router import index_scale
# Refreshed inputs (scores.csv, inventory/*) are read from the generated-tables dir when present, else the committed seed; the
# outputs go only to the generated-tables dir, so a refresh never dirties the checkout (#80, AGENTS.md "tables/").


def _write_atomic(path: Path, text: str) -> None:
    """The router hot-reads these files by mtime: it must never see a half-written one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


EFFORT = r"(?:low|medium|med|high|xhigh|max|promax|none|minimal|unknown|effort|thinking|reasoning|preview|fast|nothink|latest|\d+k)"
WORK_KIND_SKILLS = {"code": {"code": 0.6, "agentic": 0.4}, "ops": {"agentic": 0.7, "code": 0.3}, "research": {"reasoning": 0.7, "chat": 0.3},
                    "planning": {"reasoning": 0.6, "agentic": 0.4}, "writing": {"chat": 0.8, "reasoning": 0.2}, "conversation": {"chat": 0.7, "reasoning": 0.3},
                    "capture/log": {"chat": 0.5, "agentic": 0.5}}


def _load_aliases() -> dict[str, str]:
    """routing-table.json tiering.family_aliases: {normalised family: canonical family}. One model published or offered under two
    spellings (Cursor's "claude-4.6-sonnet" vs every benchmark's "claude-sonnet-4-6") must be ONE family, or its scores split and
    its reach misses them. Unreadable table → no aliases (the build itself then fails on the table read in main())."""
    try:
        raw = (json.loads((ROUTER / "routing-table.json").read_text()).get("tiering") or {}).get("family_aliases") or {}
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in raw.items() if not str(k).startswith("_")}


FAMILY_ALIASES = _load_aliases()


def family(name: str) -> str:
    n = _normalise(name)
    return FAMILY_ALIASES.get(n, n)


def _normalise(name: str) -> str:
    n = name.lower().strip()
    n = re.sub(r"\([^)]*\)", " ", n)                       # "(Max)", "(codex-harness)"
    n = n.split("/")[-1]                                   # "chutes/Qwen3-8B"
    n = re.sub(r"[ _.:]+", "-", n)
    n = re.sub(r"-20\d{2}-?\d{2}-?\d{2}", "", n)           # date stamps
    n = re.sub(r"^hf-co-[a-z0-9]+-", "", n).replace("-gguf", "").replace("-128k", "").replace("-q4-k-m", "")   # ollama/hf tags
    prev = None
    while prev != n:
        prev = n
        n = re.sub(rf"-{EFFORT}$", "", n).strip("-")
    return n


def load_scores() -> dict[tuple[str, str], dict[str, float]]:
    """{(benchmark, skill): {family: best unit-interval score}}"""
    raw = defaultdict(lambda: defaultdict(list))
    for r in csv.DictReader(generated_table("benchmarks/scores.csv", seed=ROUTER).open()):
        if r["skill"] in ("speed", "price"):
            continue
        try:
            raw[(r["source_id"] + ":" + r["benchmark"], r["skill"])][family(r["model_name_as_published"])].append(float(r["score"]))
        except ValueError:
            pass
    out = {}
    for key, fams in raw.items():
        best = {f: max(v) for f, v in fams.items()}
        lo, hi = min(best.values()), max(best.values())
        if len(best) >= 8 and hi > lo:
            out[key] = {f: min(0.98, max(0.02, (s - lo) / (hi - lo))) for f, s in best.items()}
    return out


def price_and_speed() -> dict[str, dict[str, float]]:
    """Per family, from Artificial Analysis: blended $/1M tokens (3:1) and output tokens/s. Several published variants → the median."""
    import statistics
    acc = defaultdict(lambda: defaultdict(list))
    for r in csv.DictReader(generated_table("benchmarks/scores.csv", seed=ROUTER).open()):
        if r["source_id"] == "artificial_analysis" and r["benchmark"] in ("price_1m_blended_3_to_1_usd", "output_tokens_per_second", "time_to_first_token_s"):
            try:
                v = float(r["score"])
            except ValueError:
                continue
            if v > 0:
                acc[family(r["model_name_as_published"])][r["benchmark"]].append(v)
    out = {f: {k: round(statistics.median(v), 3) for k, v in d.items()} for f, d in acc.items()}
    # Reviewed primary-source Standard rates supersede carried AA prices.
    published = json.loads((Path(__file__).parent / "published-prices.json").read_text())
    for f, row in published["models"].items():
        inp, output = index_scale._positive(row["input"]), index_scale._positive(row["output"])
        out.setdefault(f, {}).update(price_1m_blended_3_to_1_usd=(3 * inp + output) / 4,
                                     price_source=row.get("source", published["source"]), price_checked=row.get("checked", published["checked"]))
        long = row.get("long_prompt")
        if long:                                           # a published higher rate for prompts over a length
            li, lo = index_scale._positive(long["input"]), index_scale._positive(long["output"])
            out[f].update(price_1m_blended_long_usd=(3 * li + lo) / 4,
                          price_long_above_input_tokens=int(index_scale._positive(long["above_input_tokens"])))
    return out


def fit(benchmarks: dict, ridge: float = 1.5, with_difficulty: bool = False):
    y = {b: {f: math.log(s / (1 - s)) for f, s in fams.items()} for b, fams in benchmarks.items()}
    theta, diff = defaultdict(float), defaultdict(float)
    by_fam = defaultdict(list)
    for b, fams in y.items():
        for f in fams:
            by_fam[f].append(b)
    for _ in range(60):
        for b, fams in y.items():
            diff[b] = sum(theta[f] - v for f, v in fams.items()) / len(fams)
        for f, bs in by_fam.items():
            theta[f] = sum(y[b][f] + diff[b] for b in bs) / (len(bs) + ridge)      # ridge: pulled toward 0 (the average model) when evidence is thin
    if with_difficulty:
        return dict(theta), {f: len(bs) for f, bs in by_fam.items()}, dict(diff), y
    return dict(theta), {f: len(bs) for f, bs in by_fam.items()}


def reach() -> dict[str, list[dict]]:
    """family → the ways we can actually run it, native subscription first."""
    out = defaultdict(list)
    inv_file = lambda name: generated_table(f"inventory/{name}", seed=ROUTER)
    native = json.loads((ROUTER / "routing-table.json").read_text())["tiering"]["native_claude_models"]
    for row in native:
        if row.get("enabled") is True:
            m = row["model"]
            out[family(m)].append({"lane": "claude", "provider": "claude-cli", "model": m})
    for m in inv_file("codex.txt").read_text().split():
        if m not in ("codex-auto-review", "gpt-reserve"):
            out[family(m)].append({"lane": "codex", "provider": "openai-codex", "model": m})
    best: dict[str, tuple[int, str]] = {}
    for line in inv_file("cursor.txt").read_text().splitlines():
        mid = line.split(" - ")[0].strip()
        if " - " not in line or "fable" in mid or mid == "auto" or mid.endswith("-fast"):      # Cursor's Fable ids are NO-ZDR; -fast is a price tier, same model
            continue
        rank = next((i for i, suf in enumerate(("-thinking-high", "-high", "-medium", "")) if mid.endswith(suf)), 9)
        f = family(mid)
        if f not in best or rank < best[f][0]:
            best[f] = (rank, mid)
    for f, (_, mid) in best.items():
        pool = "cursor-models" if re.search(r"grok|composer", mid) else "other-models"
        out[re.sub(r"^cursor-", "", f) if f.startswith("cursor-grok") else f].append(
            {"lane": "cursor", "provider": "cursor-cli", "model": mid, "pool": pool, **({"proxy_for": f} if f.startswith("cursor-grok") else {})})
    seen = set()
    agy_text = inv_file("agy.txt").read_text()
    for line in agy_text.splitlines():
        if "\t" in line:
            mid, name = line.split("\t")[:2]
            f = family(mid)
            # The -medium variant when the family has one; xhigh/max count as efforts too (Gemini 4, agy 1.5.16), else
            # gemini-4-neon-xhigh, listed before -medium, became the family's antigravity route (2026-12-04 refresh).
            if f not in seen and (mid.endswith("-medium") or not re.search(AGY_EFFORT, mid)
                                  or not re.search(rf"^{re.escape(mid[:mid.rindex('-')])}-medium\t", agy_text, re.M)):
                seen.add(f)
                out[f].append({"lane": "antigravity", "provider": "agy-cli", "model": mid.strip(), "display": name.strip(), "pool": "gemini" if "gemini" in mid else "claude-gpt"})
    # Forest 2026-09-28: local models are OUT of routing (if a route cannot use the local models, leave them out); the 8B serves only
    # as the context engine's extractor. ollama.txt is still listed in the inventory for the record, but no local route is offered.
    return out


AGY_EFFORT = r"-(minimal|low|medium|high|xhigh|max)$"
LOCAL_THINKING = ("off", "on")


def local_proxies(overall: dict, n_obs: dict, index, use_cases: list[str], min_benchmarks: int) -> tuple[list[dict], list[dict]]:
    """(ranked, unranked) local model variants from tables/local-models.json's index_proxies. A variant's index on every use case is its
    published base family's index × (1 − deduct). A variant whose base is not in the fit (or has too few benchmarks), or whose entry is
    malformed, is never given a made-up index: it is listed in `unranked` with the reason and printed, and the cloud build goes on."""
    try:
        cfg = (json.loads((ROUTER / "local-models.json").read_text()).get("index_proxies") or {})
    except (OSError, ValueError) as exc:
        print("local index proxies unavailable:", exc, file=sys.stderr)
        return [], [{"family": None, "why": f"tables/local-models.json unreadable: {exc}"}]
    ranked, unranked, seen = [], [], set()
    for v in cfg.get("variants") or []:
        name, mid = str(v.get("variant") or "").strip(), str(v.get("id") or "").strip()
        pub, thinking, deduct = str(v.get("published") or "").strip(), v.get("thinking"), v.get("deduct")
        why = None
        if not name or not mid or not pub:
            why = "a variant needs `variant`, `id` (the Ollama tag) and `published` (the base model's name in scores.csv)"
        elif name in seen:
            why = f"variant {name!r} is listed twice"
        elif thinking not in LOCAL_THINKING:
            why = f"thinking must be one of {LOCAL_THINKING}, got {thinking!r}"
        elif isinstance(deduct, bool) or not isinstance(deduct, (int, float)) or not 0 <= deduct < 1:
            why = f"deduct must be a fraction in [0, 1), got {deduct!r}"
        elif family(pub) not in overall:
            why = f"published base model {pub!r} (family {family(pub)!r}) has no benchmark scores in scores.csv"
        elif n_obs[family(pub)] < min_benchmarks:
            why = f"published base model {pub!r} has {n_obs[family(pub)]} benchmarks (< {min_benchmarks})"
        if why:
            print(f"local variant {name or mid or '?'} unranked: {why}", file=sys.stderr)
            unranked.append({"family": name or None, "local_id": mid or None, "why": why})
            continue
        seen.add(name)
        fam = family(pub)
        base = {u: index(u, fam) for u in use_cases}
        ranked.append({"family": name, "local_id": mid, "thinking": thinking, "proxy": True,
                       "provenance": f"proxy: published base model, \u2212{round(100 * deduct, 1):g}%",
                       "published": pub, "published_family": fam, "deduct": deduct, "benchmarks": n_obs[fam], "ceiling": False,
                       "base_index": base, "index": {u: round(x * (1 - deduct), 1) for u, x in base.items()},
                       "reach": [{"lane": "local", "provider": "ollama", "model": mid}]})
    return ranked, unranked


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    keep_sentiment = "--keep-sentiment" in argv
    table = json.loads((ROUTER / "routing-table.json").read_text())
    cfg = table.get("tiering") or {}
    refs = cfg.get("band_references") or {}
    bm = load_scores()
    overall, n_obs, diff, y = fit(bm, cfg.get("ridge", 1.5), with_difficulty=True)
    # ---- per-use-case ability: weighted mean of (result + benchmark difficulty) on the benchmarks that resemble OUR work, shrunk toward general ability
    uc = json.loads((ROUTER / "use-cases.json").read_text())
    by_name = {k[0]: k for k in bm}
    unknown = sorted({b for u in uc["use_cases"].values() for b in u["benchmarks"] if b not in by_name})
    ability = {"general": dict(overall)}
    evidence = defaultdict(dict)
    for u, spec in uc["use_cases"].items():
        ability[u] = {}
        for f, gen in overall.items():
            num, den, n = uc["shrink"] * gen, uc["shrink"], 0
            for b, w in spec["benchmarks"].items():
                k = by_name.get(b)
                if k and f in y[k]:
                    num += w * (y[k][f] + diff[k]); den += w; n += 1
            ability[u][f] = num / den
            evidence[u][f] = n
    top = {u: max(v.values()) for u, v in ability.items()}
    try:
        policy_scale = index_scale.calibrate(cfg["policy_index_anchor"], ability, top)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # community sentiment (tables/community/SPEC.md): a bounded nudge per (family, use case), applied to the use-case index only
    if keep_sentiment:
        try:
            sentiment = json.loads((ROUTER / "community-sentiment.json").read_text()).get("adjustments") or {}
        except (OSError, ValueError) as exc:
            print("--keep-sentiment: community-sentiment.json unreadable:", exc, file=sys.stderr)
            return 1
    else:
        try:
            import importlib.util as _ilu
            _sp = _ilu.spec_from_file_location("fold_sentiment", str(ROUTER / "community/fold_sentiment.py")); _fs = _ilu.module_from_spec(_sp); _sp.loader.exec_module(_fs)
            sentiment = _fs.fold().get("adjustments") or {}
        except Exception as exc:
            print("community sentiment unavailable:", exc, file=sys.stderr); sentiment = {}
    def index(u, f):
        raw = 100.0 * ability[u][f] / top[u]
        nudge = ((sentiment.get(f) or {}).get(u) or {}).get("points", 0.0) if u != "general" else 0.0
        return round(min(100.0, max(0.0, raw + nudge * policy_scale[u])), 1)                     # 100 = the best model anyone has published results for, on this use case
    skills = {s: fit({k: v for k, v in bm.items() if k[1] == s}, cfg.get("ridge", 1.5))[0] for s in ("code", "agentic", "reasoning", "chat")}
    # Never fall back to the band labels: they move with the line-up, the quality cohort must not.
    quality_refs = cfg.get("quality_references")
    if not isinstance(quality_refs, dict) or not all(quality_refs.get(b) for b in ("R1", "R2", "R3", "R4")):
        print("tier build refused:", index_scale.QUALITY_REFERENCES_HELP, file=sys.stderr)
        return 1
    missing = [m for ms in list(refs.values()) + list(quality_refs.values())
               for m in ms if family(m) not in overall]
    if missing:
        bands = [b for b, ms in quality_refs.items() if any(family(m) not in overall for m in ms)]
        print("reference models without benchmark data:", missing,
              "; quality reference bands:", ", ".join(bands), file=sys.stderr)
        return 1
    order = ["R1", "R2", "R3", "R4"]
    anchor = {b: min(overall[family(m)] for m in refs[b]) for b in order}
    floors = {"R1": -1e9, **{b: round((anchor[order[i - 1]] + anchor[b]) / 2, 3) for i, b in enumerate(order) if i}}
    ways = reach()
    fams = []
    for f, routes in ways.items():
        if f not in overall or n_obs[f] < cfg.get("min_benchmarks", 3):
            fams.append({"family": f, "band": None, "why": "no or too few public benchmark scores: unranked, never routed by benchmarks", "reach": routes})
            continue
        th = overall[f]
        band = [b for b in order if th >= floors[b]][-1]
        fams.append({"family": f, "theta": round(th, 3), "by_skill": {s: round(v[f], 3) for s, v in skills.items() if f in v}, "benchmarks": n_obs[f], "band": band,
                     "proxy": any("proxy_for" in r for r in routes), "reach": routes})

    def kind_score(x: dict, kind: str | None) -> float:
        w = WORK_KIND_SKILLS.get(kind or "", {})
        have = {s: wt for s, wt in w.items() if s in x.get("by_skill", {})}
        return sum(x["by_skill"][s] * wt for s, wt in have.items()) / sum(have.values()) if have else x["theta"]
    cap = int(cfg.get("max_candidates_per_band", 6))

    def pick(band: str, kind: str | None) -> list[dict]:
        """Own-band families ranked for the work kind. First the best model of EVERY subscription pool (so no subscription sits idle in a band and
        scarcity always has somewhere to move work), then the best of the rest; then the band above as the fail-up tail (never the ceiling)."""
        def entries(bb: str) -> list[dict]:
            members = sorted([x for x in fams if x["band"] == bb], key=lambda x: -kind_score(x, kind))
            return [{"family": x["family"], "score": round(kind_score(x, kind), 3), "tier_band": bb, **r} for x in members for r in x["reach"]]
        own, chosen, pools = entries(band), [], set()
        for e in own:
            key = (e["lane"], e.get("pool"))
            if key not in pools:
                pools.add(key); chosen.append(e)
        chosen += [e for e in own if e not in chosen][:max(0, cap - len(chosen))]
        chosen.sort(key=lambda e: -e["score"])
        up = order[order.index(band) + 1] if band != "R4" and order[order.index(band) + 1] != "R4" else None
        tail, seen = [], set()
        for e in (entries(up) if up else []):
            if (e["lane"], e.get("pool")) not in seen:
                seen.add((e["lane"], e.get("pool"))); tail.append({**e, "fail_up": True})
        return chosen + tail[:3]
    bands = {b: {k or "default": pick(b, k) for k in [None, *WORK_KIND_SKILLS]} for b in order}
    ceiling_floor = min(overall[family(m)] for m in quality_refs["R4"])
    ps = price_and_speed()
    scored = []
    for x in fams:
        f = x["family"]
        if x.get("band") is None:
            continue
        pf = ps.get(f) or {}
        scored.append({"family": f, "benchmarks": n_obs[f], "proxy": x.get("proxy", False), "ceiling": overall[f] >= ceiling_floor,
                       "price_1m_blended_usd": pf.get("price_1m_blended_3_to_1_usd"),
                       **({k: pf[k] for k in ("price_source", "price_checked")} if pf.get("price_source") else {}),
                       **({k: pf[k] for k in ("price_1m_blended_long_usd", "price_long_above_input_tokens")} if pf.get("price_1m_blended_long_usd") else {}), "tokens_per_s": pf.get("output_tokens_per_second"), "ttft_s": pf.get("time_to_first_token_s"),
                       "index": {u: index(u, f) for u in ability}, "use_case_benchmarks": {u: evidence[u][f] for u in evidence}, "reach": x["reach"]})
    scored.sort(key=lambda m: -m["index"]["general"])
    refs_index = {b: {u: min(index(u, family(m)) for m in ms) for u in ability} for b, ms in refs.items()}
    cohort_error = index_scale.quality_cohort_error(table, scored)
    if cohort_error:
        print("tier build refused:", cohort_error, file=sys.stderr)
        return 1
    quality_index = {b: {u: min(index(u, family(m)) for m in ms) for u in ability}
                     for b, ms in quality_refs.items()}
    local_ranked, local_unranked = local_proxies(overall, n_obs, index, list(ability), cfg.get("min_benchmarks", 3))
    _write_atomic(generated_dir() / "model-scores.generated.json", json.dumps({
        "generated": time.strftime("%Y-%m-%d %H:%M"), "scale": "index 100 = best published model on that use case (any vendor, reachable or not); from public benchmarks only",
        "use_cases": {u: v["what"] for u, v in uc["use_cases"].items()}, "use_case_benchmarks_missing_from_data": unknown,
        "policy_face_cohort": [{"family": f, "baseline": v, "current": index("general", f)}
                               for f, v in cfg.get("policy_face_cohort", {}).items() if f in ability["general"]],
        "policy_index_scale": policy_scale, "reference_index": refs_index, "quality_reference_index": quality_index, "models": scored, "unranked": [{"family": x["family"], "reach": x["reach"]} for x in fams if x.get("band") is None],
        "local_models": local_ranked, "local_unranked": local_unranked}, indent=1))
    cols = ["general", *uc["use_cases"]]
    print("index per use case (100 = best published model) · price $/1M blended · tok/s:\n  " + "family".ljust(24) + "".join(c[:8].rjust(9) for c in cols) + "    $/1M   tok/s   lanes")
    for m in scored:
        print("  " + m["family"].ljust(24) + "".join(str(m["index"][c]).rjust(9) for c in cols) + f"  {m['price_1m_blended_usd'] if m['price_1m_blended_usd'] is not None else '?':>6} {m['tokens_per_s'] if m['tokens_per_s'] is not None else '?':>6}   "
              + ",".join(sorted({r["lane"] for r in m["reach"]})) + ("  ceiling" if m["ceiling"] else "") + ("  proxy" if m["proxy"] else ""))
    for m in local_ranked:
        print("  " + m["family"].ljust(24) + "".join(str(m["index"][c]).rjust(9) for c in cols) + f"  {'0':>6} {'?':>6}   local  proxy "
              + f"({m['published']} {m['provenance'].split(', ')[-1]})")
    if unknown:
        print("use-case benchmarks not in the data:", unknown)
    out = {"generated": time.strftime("%Y-%m-%d %H:%M"), "method": "per-benchmark min-max → logit → additive ability/difficulty fit over all published models, ridge-shrunk; floors = midpoints between band reference abilities",
           "benchmarks_used": len(bm), "families_fitted": len(overall), "band_references": refs, "reference_abilities": {b: round(a, 3) for b, a in anchor.items()}, "floors": floors,
           "families": sorted(fams, key=lambda x: -(x.get("theta") or -9)), "bands": bands}
    _write_atomic(generated_dir() / "tiers.generated.json", json.dumps(out, indent=1))
    print(f"{len(bm)} benchmarks, {len(overall)} families fitted; floors {floors}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
