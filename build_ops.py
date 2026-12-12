# -*- coding: utf-8 -*-
"""build_ops.py — painel de Operação: saúde das capturas, cobertura e avisos.

Lê:
  data/odds/_status/{casa}.json + summary.json + history.jsonl
  valor/data/board.js (se existir) / data/odds/*_latest
  data/odds_history/keys + valor/data/history.js
  data/fixtures/sofa_latest.json

Escreve: valor/data/ops.js  →  window.OPS = {...};
Roda no workflow após captura/board (e localmente antes do deploy).
"""
from __future__ import annotations
import json, sys, re, math
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import defaultdict

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT_FOR_IMPORT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_FOR_IMPORT))
from history_quality import parse_iso_flex  # noqa: E402  (parser único §10)
from capture_health import ACTIVE_HOUSES, DISABLED_HOUSES, NAMES, state as source_state, local_feed_age_min

ROOT = Path(__file__).resolve().parent
STATUS = ROOT / "data" / "odds" / "_status"
ODDS = ROOT / "data" / "odds"
OUT = ROOT / "valor" / "data" / "ops.js"
BRT = timezone(timedelta(hours=-3))

DISP = {
    "betano": "Betano", "superbet": "Superbet", "estrelabet": "EstrelaBet",
    "7k": "7k", "pinnacle": "Pinnacle", "bet365": "bet365", "betfast": "Betfast",
    "sofa": "SofaScore",
}
DISP.update(NAMES)
CASAS = list(ACTIVE_HOUSES)
MERCADOS = [
    "Cartões", "Faltas", "Finalizações", "Chutes no gol", "Escanteios",
    "Impedimentos", "Laterais", "Tiros de meta", "Desarmes",
]


def now_brt():
    return datetime.now(BRT)


def load_json(p: Path, default=None):
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_js_window(path: Path, prefix: str):
    """window.X={...}; → dict."""
    if not path.exists():
        return None
    try:
        t = path.read_text(encoding="utf-8").strip()
        if not t.startswith(prefix):
            return None
        return json.loads(t[len(prefix):].rstrip(";"))
    except Exception:
        return None


def parse_ts_brt(s):
    if not s:
        return None
    raw = str(s).strip()
    # ISO (com T / Z / offset com ou sem ':') → parser único §10 (idêntico py3.9/3.12)
    if "T" in raw or raw.endswith(("Z", "z")) or re.search(r"[+-]\d\d:?\d\d$", raw):
        dt = parse_iso_flex(raw, default_tz=BRT)
        return dt.astimezone(BRT) if dt is not None else None
    # legado "%Y-%m-%d %H:%M" (status/summary) — sem offset
    try:
        return datetime.strptime(raw[:16], "%Y-%m-%d %H:%M").replace(tzinfo=BRT)
    except Exception:
        return None

def age_mins(ts_brt_str, now=None):
    dt = parse_ts_brt(ts_brt_str)
    if not dt:
        return None
    now = now or now_brt()
    return max(0, int((now - dt).total_seconds() / 60))


def superbet_coverage(status):
    """Expose capture diagnostics without changing source health or full freshness.

    A diagnostic may belong to a previous run while the status file is already
    pending/failed for another one. Keep its own clocks and only project it into
    the existing UI when the attempt window (or unique output file) matches.
    """
    raw = load_json(STATUS / "superbet_diag.json")
    if not isinstance(raw, dict) or not raw:
        return {}
    fields = (
        "mode", "at", "updated_at", "complete", "inventory_complete",
        "n_list", "n_eligible", "n_scheduled", "n_det", "n_ok",
        "n_unavailable", "n_failed", "n_unattempted", "n_out",
        "detail_requests", "horizon_h", "budget_seconds", "budget_exhausted",
        "workers", "output_file", "first_kickoff", "last_kickoff",
        "last_kickoff_saved", "last_kickoff_processed", "error",
    )
    coverage = {key: raw[key] for key in fields if key in raw}
    coverage.update(source="superbet_diag.json", matches_status=False)
    at, updated = parse_ts_brt(raw.get("at")), parse_ts_brt(raw.get("updated_at"))
    if raw.get("mode") not in ("full", "close") or raw.get("mode") != status.get("mode"):
        coverage["status_match_reason"] = "mode_mismatch"
        return coverage
    if at is None or updated is None or updated < at:
        coverage["status_match_reason"] = "invalid_diagnostic_clock"
        return coverage
    if status.get("attempted") is False:
        coverage["status_match_reason"] = "no_new_capture"
        return coverage

    def epoch(value):
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None

    started = epoch(status.get("attempt_started_epoch"))
    if started is None:
        started = epoch(status.get("run_started_epoch"))
    ended = epoch(status.get("attempt_finished_epoch"))
    status_at = parse_ts_brt(status.get("ts_utc") or status.get("ts_brt"))
    if ended is None and status_at is not None:
        ended = now_brt().timestamp() if status.get("error_class") == "Pending" else status_at.timestamp()
    if started is None and ended is not None:
        duration = epoch(status.get("duration_sec"))
        if duration is not None and duration >= 0:
            started = ended - duration

    output = raw.get("output_file")
    pointer = status.get("pointer_file")
    if output and pointer and output != pointer:
        coverage["status_match_reason"] = "output_file_mismatch"
        return coverage
    if started is not None and ended is not None:
        # Diagnostic/status timestamps are rounded to seconds by their writers.
        if ended < started or not (started - 2 <= at.timestamp() <= updated.timestamp() <= ended + 2):
            coverage["status_match_reason"] = "outside_attempt_window"
            return coverage
        coverage.update(matches_status=True, status_match_reason="attempt_window")
    elif output and pointer and output == pointer:
        coverage.update(matches_status=True, status_match_reason="unique_output_file")
    else:
        coverage["status_match_reason"] = "unverified_attempt"
    return coverage


def superbet_discovery(coverage):
    """Reuse UI labels only when all consulted-event counts are unambiguous.

    n_det counts completed futures; on budget failure it can include events that
    never reached HTTP. detail_requests includes retries. Neither is a truthful
    consulted-event count for a partial run, whose explicit counters stay under
    coverage instead of being forced into the discovery labels.
    """
    if not coverage.get("matches_status") or coverage.get("complete") is not True:
        return {}
    keys = ("n_list", "n_eligible", "n_det", "n_ok", "n_unavailable", "n_failed", "n_unattempted")
    if any(not isinstance(coverage.get(key), int) or isinstance(coverage.get(key), bool) or coverage[key] < 0 for key in keys):
        return {}
    if (coverage["n_failed"] or coverage["n_unattempted"]
            or coverage["n_det"] != coverage["n_eligible"]
            or coverage["n_ok"] + coverage["n_unavailable"] != coverage["n_det"]
            or coverage["n_list"] < coverage["n_eligible"]):
        return {}
    return {"inventory": coverage["n_list"], "selected": coverage["n_eligible"],
            "attempted": coverage["n_det"], "not_selected": coverage["n_list"] - coverage["n_eligible"]}


def current_discovery(status, discovery):
    """The queue persists across attempts. Only show counts from this capture."""
    if not isinstance(discovery, dict) or not isinstance(discovery.get("metrics"), dict):
        return {}
    if status.get("attempted") is False or status.get("error_class") == "Pending":
        return {}
    # Compatibility with standalone legacy metrics that predate per-attempt clocks.
    if not status and "generated_at" not in discovery:
        return discovery["metrics"]
    generated = parse_ts_brt(discovery.get("generated_at"))
    if generated is None:
        return {}

    def finite(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

    if "attempt_started_epoch" in status or "attempt_finished_epoch" in status:
        start, end = status.get("attempt_started_epoch"), status.get("attempt_finished_epoch")
        if not finite(start) or not finite(end):
            return {}
    else:
        # Direct runs only record whole seconds and tenths of a second, respectively.
        finished, duration = parse_ts_brt(status.get("ts_utc")), status.get("duration_sec")
        if finished is None or not finite(duration) or duration < 0:
            return {}
        start, end = finished.timestamp() - duration - 0.1, finished.timestamp() + 1
    return discovery["metrics"] if start <= generated.timestamp() <= end else {}


def load_casa_status():
    from capture_common import resolve_odds_pointer
    rows = []
    for c in [*CASAS, *DISABLED_HOUSES]:
        st = load_json(STATUS / f"{c}.json") or {}
        # 22/09/2026 (A13a): classifica pelo FEED EFETIVO (full local fresco), não só pela
        # tentativa do Actions, que leva 429 desde 20/09 com o feeder do Windows em dia
        lf_min = local_feed_age_min(c, ODDS)
        # só passa o argumento novo quando há feed local (assinatura antiga segue válida)
        health = source_state(st, c, local_feed_min=lf_min) if lf_min is not None else source_state(st, c)
        discovery = load_json(STATUS / f"{c}_discovery.json") or {}
        full, _ = resolve_odds_pointer(c, prefer_full=True)
        if not full or full.get('_pointer') != f'{c}_latest_full.json':
            full = {}
        row = {
            "id": c,
            "nome": DISP.get(c, c),
            "ok": health == "ok",
            "source_state": health,
            "capture_ok": bool(st.get("ok")),
            "attempted": st.get("attempted"),
            "skipped_reason": st.get("skipped_reason"),
            "capture_mode": st.get("mode"),
            "full_at": full.get("at"),
            "full_age_min": age_mins(full.get("at")),
            "full_events": full.get("_actual_n"),
            "full_valid": bool(full),
            "full_source": full.get("captured_by"),
            "full_market_counts": full.get("market_counts") or {},
            "discovery": current_discovery(st, discovery),
            "n_events": st.get("n_events"),
            "n_markets": st.get("n_markets"),
            "market_counts": st.get("market_counts") or {},
            "pointer_valid": st.get("pointer_valid"),
            "min_events": st.get("min_events"),
            "duration_sec": st.get("duration_sec"),
            "ts_brt": st.get("ts_brt"),
            "error": (st.get("error") or None),
            "error_class": st.get("error_class"),
            "proxy_br": st.get("proxy_br"),
            "age_min": age_mins(st.get("ts_brt")),
            "local_feed_age_min": round(lf_min) if lf_min is not None else None,
        }
        if c == "superbet":
            row["coverage"] = superbet_coverage(st)
            row["discovery"] = superbet_discovery(row["coverage"])
        rows.append(row)
    # sofa fixture status (best-effort)
    sofa = load_json(STATUS / "sofa.json")
    if sofa:
        rows.append({
            "id": "sofa",
            "nome": "SofaScore",
            "ok": bool(sofa.get("ok")),
            "n_events": sofa.get("n_events") or sofa.get("n_fixtures"),
            "n_markets": None,
            "min_events": sofa.get("min_events"),
            "duration_sec": sofa.get("duration_sec"),
            "ts_brt": sofa.get("ts_brt"),
            "error": sofa.get("error"),
            "error_class": sofa.get("error_class"),
            "proxy_br": sofa.get("proxy_br"),
            "age_min": age_mins(sofa.get("ts_brt")),
            "kind": "fixture",
            "pointer_valid": sofa.get("pointer_valid"),
            "pointer_age_h": sofa.get("pointer_age_h"),
        })
    return rows


def _hist_agg(rows):
    """Taxa de sucesso por casa sobre as linhas do history.jsonl dadas (22/09/2026:
    uma função só pras janelas de 7 dias e de 24 h — o aviso usa a de 24 h)."""
    agg = defaultdict(lambda: {"ok": 0, "total": 0, "n_sum": 0, "n_cnt": 0, "protected": 0,
                               "legacy_unknown": 0, "local_feed": 0, "motivos": defaultdict(int)})
    for r in rows:
        for c, v in (r.get("casas") or {}).items():
            if c not in CASAS: continue
            a = agg[c]
            if v.get("attempted") is False:
                # 22/09/2026 (A13a): tentativa do Actions PULADA porque o feed local da
                # casa estava fresco — não é falha nem sucesso, mas fica visível
                if v.get("skipped_reason") == "local_feed_fresh":
                    a["local_feed"] += 1
                continue
            if v.get("source_state") == "protected_feed":
                a["protected"] += 1
                continue
            a["total"] += 1
            if not v.get("source_state") and not v.get("ok"):
                a["legacy_unknown"] += 1
            if v.get("ok"):
                a["ok"] += 1
            elif v.get("error"):
                # 22/09/2026 (A13b): motivo curto gravado pelo run_capture (antes só
                # error_class="Other" — não dava pra separar rede de orçamento)
                a["motivos"][str(v.get("error"))[:80]] += 1
            n = v.get("n")
            if isinstance(n, (int, float)) and n is not None:
                a["n_sum"] += n
                a["n_cnt"] += 1
    out = {}
    for c, a in agg.items():
        rate = round(100 * a["ok"] / a["total"], 1) if a["total"] else None
        avg_n = round(a["n_sum"] / a["n_cnt"], 1) if a["n_cnt"] else None
        row = {"ok": a["ok"], "total": a["total"], "rate": rate, "avg_n": avg_n,
               "protected": a["protected"], "legacy_unknown": a["legacy_unknown"]}
        if a["local_feed"]:
            row["local_feed"] = a["local_feed"]
        if a["motivos"]:
            row["motivos"] = dict(sorted(a["motivos"].items(), key=lambda kv: -kv[1])[:3])
        out[DISP.get(c, c)] = row
    return out


def load_runs(days=7, limit=40, hist24_out=None):
    hf = STATUS / "history.jsonl"
    if not hf.exists():
        return [], {}
    agora = now_brt()
    cut = (agora - timedelta(days=days)).strftime("%Y-%m-%d %H:%M")
    cut24 = (agora - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    runs = []
    for ln in hf.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(ln)
        except Exception:
            continue
        ts = r.get("ts") or ""
        if ts < cut:
            continue
        runs.append(r)
    runs.sort(key=lambda x: x.get("ts") or "")
    hist7 = _hist_agg(runs)
    # 22/09/2026 (A13b): a taxa de 7 dias carregava o incidente da bet365 de 16-20/09
    # (47%) dias depois de ele acabar. A de 24 h vai ao lado e é ela que dispara o aviso.
    if hist24_out is not None:
        hist24_out.update(_hist_agg([r for r in runs if (r.get("ts") or "") >= cut24]))
    # últimas N runs (mais recentes no fim do arquivo → pega o final)
    tail = runs[-limit:]
    slim = []
    for r in tail:
        slim.append({
            "ts": r.get("ts"),
            "total": r.get("total"),
            "casas": {
                DISP.get(c, c): {"ok": bool(v.get("ok")), "n": v.get("n"), "source_state":v.get("source_state")}
                for c, v in (r.get("casas") or {}).items()
            },
        })
    return slim, hist7


def coverage_from_jogos(jogos):
    """§11 — cobertura por mercado com a MESMA definição do gate (gate_board.board_coverage):
    um jogo entra num mercado se QUALQUER casa oferece linha de partida OU de time; a contagem
    por casa e o multicasa usam CONJUNTOS de índice de jogo (sem dupla contagem). Sem isso o
    painel mostrava só o total-de-partida (ex.: Escanteios 168 vs 187 do board; 7k 42 vs 88) e
    zerava mercados que só existem por linha de time (Desarmes).

    Retorna (por_mercado, houses_games) onde:
      por_mercado[m] = {jogos, linhas, multi_casa, casas:{casa:jogos}}
      houses_games[casa] = nº de jogos distintos em que a casa aparece (qualquer mercado)."""
    games_by_m = defaultdict(set)                      # m -> {idx}
    house_by_m = defaultdict(lambda: defaultdict(set))  # m -> casa -> {idx}
    lines_by_m = defaultdict(int)                       # m -> nº de linhas (ladders)
    houses_games = defaultdict(set)                     # casa -> {idx} (qualquer mercado)

    def _nlines(lines):
        return len(lines) if isinstance(lines, (list, dict)) else 0

    for idx, j in enumerate(jogos):
        for m, per_casa in (j.get("mercados") or {}).items():
            if not isinstance(per_casa, dict):
                continue
            for casa, lines in per_casa.items():
                if not lines:
                    continue
                games_by_m[m].add(idx)
                house_by_m[m][casa].add(idx)
                houses_games[casa].add(idx)
                lines_by_m[m] += _nlines(lines)
        for m, sides in (j.get("times") or {}).items():
            for side in (sides or {}).values():
                for casa, lines in ((side or {}).get("casas") or {}).items():
                    if not lines:
                        continue
                    games_by_m[m].add(idx)
                    house_by_m[m][casa].add(idx)
                    houses_games[casa].add(idx)
                    lines_by_m[m] += _nlines(lines)

    por_mercado = {}
    ordered = [m for m in MERCADOS if m in games_by_m] + \
              [m for m in games_by_m if m not in MERCADOS]
    for m in ordered:
        games = games_by_m[m]
        casas = {h: len(s) for h, s in house_by_m[m].items()}
        multi = sum(1 for g in games
                    if sum(1 for s in house_by_m[m].values() if g in s) >= 2)
        por_mercado[m] = {
            "jogos": len(games),
            "linhas": lines_by_m[m],
            "multi_casa": multi,
            "casas": casas,
        }
    return por_mercado, {h: len(s) for h, s in houses_games.items()}


def board_coverage(board):
    if not board:
        return None
    jogos = board.get("jogos") or []
    n_sofa = 0
    n_valor = 0
    casas_board = set(board.get("casas") or [])
    for j in jogos:
        if j.get("sofa_id"):
            n_sofa += 1
        if j.get("valor"):
            n_valor += len(j["valor"])

    out_m, houses_games = coverage_from_jogos(jogos)

    # próximos kickoffs (24h)
    now = now_brt()
    soon = []
    for j in jogos:
        ini = j.get("inicio") or ""
        # "dd/mm HH:MM"
        mo = re.match(r"(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})", ini)
        if not mo:
            continue
        try:
            dt = datetime(now.year, int(mo.group(2)), int(mo.group(1)),
                          int(mo.group(3)), int(mo.group(4)), tzinfo=BRT)
            # §13 — "dd/mm" sem ano só é ambíguo na virada dez→jan. Rolar pro ano seguinte
            # SÓ quando o kickoff cairia >180 dias no passado (ex.: 01/01 visto em 31/12).
            # O antigo 6h transformava um jogo de ontem em "ano que vem".
            if dt < now - timedelta(days=180):
                dt = dt.replace(year=now.year + 1)
            mins = (dt - now).total_seconds() / 60
            if 0 <= mins <= 24 * 60:
                n_casas = len(j.get("casas") or [])
                if isinstance(j.get("casas"), dict):
                    n_casas = len(j["casas"])
                # count from mercados
                cs = set()
                for per in (j.get("mercados") or {}).values():
                    if isinstance(per, dict):
                        cs.update(per.keys())
                soon.append({
                    "jogo": j.get("jogo"),
                    "inicio": ini,
                    "mins": int(mins),
                    "n_mercados": j.get("n_mercados") or len(j.get("mercados") or {}),
                    "n_casas": len(cs) or n_casas,
                    "sofa": bool(j.get("sofa_id")),
                    "tem_valor": bool(j.get("tem_valor") or j.get("valor")),
                })
        except Exception:
            continue
    soon.sort(key=lambda x: x["mins"])

    return {
        "gerado": board.get("gerado"),
        "age_min": age_mins(board.get("gerado")),
        "n_jogos": len(jogos),
        "casas": list(board.get("casas") or sorted(casas_board)),
        # jogos distintos por casa (mesma definição de conjunto do gate) — reconcilia com o board
        "houses": houses_games,
        "por_mercado": out_m,
        "sofa_matched": n_sofa,
        "sofa_pct": round(100 * n_sofa / len(jogos), 1) if jogos else 0,
        "valor_flags": n_valor,
        "proximos_24h": soon[:25],
        "fonte": board.get("fonte"),
    }


def count_line_moves(days=7):
    """Conta ticks kind=line_move nos últimos N dias."""
    ticks_dir = ROOT / "data" / "odds_history" / "ticks"
    if not ticks_dir.exists():
        return 0
    cut = (now_brt() - timedelta(days=days)).strftime("%Y-%m-%d")
    n = 0
    for f in sorted(ticks_dir.glob("*.jsonl")):
        if f.stem < cut:
            continue
        try:
            for ln in f.read_text(encoding="utf-8").splitlines():
                try:
                    t = json.loads(ln)
                except Exception:
                    continue
                if t.get("kind") == "line_move":
                    n += 1
        except Exception:
            continue
    return n


def history_health():
    hist = load_js_window(ROOT / "valor" / "data" / "history.js", "window.HIST=")
    if not hist:
        return None
    banco = hist.get("banco") or {}
    head = hist.get("head") or {}
    n_valid = banco.get("clv_validas") if banco.get("clv_validas") is not None else head.get("n_valid")
    lim = (hist.get("limiares") or {}).get("head") or 30
    return {
        "gerado": hist.get("gerado"),
        "monitoradas": banco.get("monitoradas"),
        "liquidadas": banco.get("liquidadas"),
        "clv_validas": n_valid,
        "moveu_pct": banco.get("moveu_pct"),
        "green_geral": head.get("green_geral"),
        "n_abertas": len(hist.get("abertas") or []),
        "n_liquidadas_tab": len(hist.get("liquidadas") or []),
        "quality": banco.get("quality") or {},
        "line_moves_7d": count_line_moves(7),
        "clv_em_formacao": (n_valid or 0) < lim,
        "clv_limiar": lim,
    }


def settlement_health():
    raw = load_json(
        ROOT / "data" / "odds_history" / "results" / "settlement_status.json"
    )
    if not raw:
        return None
    markets = {}
    for market, row in (raw.get("by_market") or {}).items():
        statuses = row.get("status") or {}
        pending = statuses.get("pending_result") or 0
        unavailable = statuses.get("unavailable") or 0
        if pending or unavailable:
            markets[market] = {
                "total": row.get("total") or 0,
                "pending": pending,
                "unavailable": unavailable,
                "age": row.get("pending_age") or {},
                "reasons": row.get("pending_reasons") or {},
            }
    return {
        "generated_at": raw.get("generated_at"),
        "results_rows": raw.get("results_rows"),
        "totals_by_status": raw.get("totals_by_status") or {},
        "backlog": raw.get("backlog") or {},
        "by_market": markets,
        "result_field_coverage": raw.get("result_field_coverage") or {},
    }


def fixtures_info():
    ptr = ROOT / "data" / "fixtures" / "sofa_latest.json"
    meta = load_json(ptr) or {}
    file_name = meta.get("file")
    target_valid = False
    n = 0
    if file_name:
        data = load_json(ROOT / "data" / "fixtures" / file_name) or {}
        n = len(data.get("fixtures") or [])
        target_valid = n > 0 and n == int(meta.get("n") or 0)
    ts = meta.get("at") or meta.get("ts") or meta.get("ts_brt") or meta.get("updated")
    return {
        "file": file_name,
        "n_fixtures": n,
        "ts": ts,
        "target_valid": target_valid,
        "age_min": age_mins(ts),
    }
def build_avisos(summary, casas, board_cov, hist_h, runs):
    avisos = [{"level": "info", "txt": "Betfast DESLIGADA do pool (21/08, decisão Diego) — religar em run_capture.py"}]
    fails = [c for c in casas if c["id"] in CASAS and not c["ok"] and c.get("source_state") != "protected_feed"]
    protected = [c["nome"] for c in casas if c.get("source_state") == "protected_feed"]
    if protected:
        avisos.append({"level":"info", "txt":"Feed local mais completo preservado: "+", ".join(protected)+". A proteção não confirma que todas as odds estejam atualizadas."})
    if fails:
        avisos.append({
            "level": "warn" if len(fails) <= 2 else "bad",
            "txt": "Captura parcial: " + ", ".join(
                f'{c["nome"]}' + (f' ({c["error"]})' if c.get("error") else "")
                for c in fails
            ),
        })
    old_full = [c for c in casas if c['id'] in CASAS and
                (c.get('full_age_min') is None or c['full_age_min'] > 120)]
    if old_full:
        avisos.append({'level':'warn', 'txt':'Linhas completas antigas ou sem fonte validada: ' +
                      ', '.join(c['nome'] for c in old_full) +
                      '. Uma captura close recente não renova todo o catálogo.'})
    if summary and not summary.get("deploy_allowed", True):
        avisos.append({
            "level": "bad",
            "txt": f"Deploy bloqueado na última captura: {summary.get('reason') or 'insuficiente'}",
        })
    if board_cov:
        age = board_cov.get("age_min")
        if age is not None and age > 120:
            avisos.append({
                "level": "bad",
                "txt": f"Mesa defasada: atualizada há {age} min (>2h)",
            })
        elif age is not None and age > 90:
            avisos.append({
                "level": "warn",
                "txt": f"Mesa com {age} min — pode estar desatualizada",
            })
        if board_cov.get("sofa_pct", 100) < 40 and board_cov.get("n_jogos", 0) >= 10:
            avisos.append({
                "level": "warn",
                "txt": f"Só {board_cov['sofa_pct']}% dos jogos casados com SofaScore — nomes/merge mais frágeis",
            })
        # mercado dominante
        pm = board_cov.get("por_mercado") or {}
        if pm:
            top = max(pm.items(), key=lambda x: x[1].get("jogos") or 0)
            total_j = board_cov.get("n_jogos") or 1
            if top[1].get("jogos", 0) >= total_j * 0.7 and len(pm) >= 2:
                avisos.append({
                    "level": "info",
                    "txt": f"Cobertura concentrada em {top[0]} ({top[1]['jogos']} jogos) — outros mercados mais finos",
                })
    if hist_h:
        clv = hist_h.get("clv_validas") or 0
        liq = hist_h.get("liquidadas") or 0
        if liq and clv == 0:
            avisos.append({
                "level": "info",
                "txt": f"Histórico em formação: {liq} liquidadas, 0 CLV pré-jogo válido ainda",
            })
    # casa com taxa 7d baixa
    # (passado via runs hist7 no main)
    return avisos


def model_avisos(board):
    """Avisos do MODELO e do FEED DE ÁRBITROS (22/09/2026, A01b/A01c).

    De 08/09 a 22/09 o board mostrou 16 de 16 sinais acionáveis com modelo de 24 dias
    e feed de árbitros de 07/09, e o painel não dizia nada. Estado 'unverified' também
    aparece: se a proteção de URLs do RDU for ligada, a checagem cai nele em silêncio.
    """
    model = (board or {}).get("model") or {}
    fr = model.get("freshness") or {}
    out = []
    if fr.get("state") == "behind_rdu":
        txt = ("Modelo da Mesa %s atrás do RDU (%s) há %sh" %
               (fr.get("bundle_version"), fr.get("rdu_version"), fr.get("hours_behind")))
        out.append({"level": "bad" if fr.get("block") else "warn",
                    "txt": txt + (" — sinais FORA de Acionáveis até o bundle novo chegar"
                                  if fr.get("block") else " — sinais com selo e confiança reduzida")})
    elif fr.get("state") == "unverified":
        out.append({"level": "info", "txt": "Versão do modelo não verificada contra o RDU (%s) — sinais com selo"
                    % (fr.get("reason") or "?")})
    rf = model.get("ref_feed") or {}
    if rf.get("stale"):
        out.append({"level": "warn",
                    "txt": "Feed de árbitros vencido há %sh (limite %sh): cartões/faltas com preço neutro"
                    % (rf.get("age_hours"), rf.get("max_age_hours"))})
    return out


BACKLOG_ALARME = ("universo_sem_resultado", "feed_sem_o_dia", "stat_missing", "cartoes_sem_divisao_vermelho")


def backlog_avisos(backlog):
    """Liquidação: alarme só pro que é problema; espera por desenho à parte (22/09/2026, A13c)."""
    out = []
    classes = backlog.get("classes")
    velho = lambda d: (d.get("7-30d") or 0) + (d.get("30d+") or 0)
    if classes is None:   # status antigo, sem classes: comportamento de antes
        stale = velho(backlog.get("age") or {})
        if stale:
            out.append({"level": "warn", "txt": f"Liquidação atrasada: {stale} keys aguardam resultado há 7+ dias"})
    else:
        rot = {"universo_sem_resultado": "jogo do universo RDU sem resultado (identidade ou feed)",
               "feed_sem_o_dia": "dia sem resultados no feed",
               "stat_missing": "estatística ausente no resultado",
               "cartoes_sem_divisao_vermelho": "cartões sem divisão direto/2º amarelo (R2)"}
        partes = [f"{rot[c]}: {velho(classes.get(c) or {})}" for c in BACKLOG_ALARME
                  if velho(classes.get(c) or {})]
        if partes:
            total = sum(velho(classes.get(c) or {}) for c in BACKLOG_ALARME)
            out.append({"level": "warn", "txt": f"Liquidação atrasada: {total} keys há 7+ dias — " + " · ".join(partes)})
        fora = velho(classes.get("fora_do_universo") or {})
        cron = sum((classes.get("stat_missing_cronico") or {}).values())
        if fora or cron:
            out.append({"level": "info", "txt": "Aguardando por desenho: "
                        + " · ".join(x for x in (
                            f"{fora} fora do universo RDU (viram sem-fonte aos 14 dias)" if fora else "",
                            f"{cron} com estatística ausente há +{backlog.get('stat_missing_teto_dias', 21)} dias" if cron else "")
                            if x)})
    # §10: data não parseável vira age=unknown e ESCONDE o backlog. Com o parser
    # único isso deve ser ~0; qualquer valor relevante é bug de formato, não "recente".
    unk = backlog.get("age_unknown") or (backlog.get("age") or {}).get("unknown") or 0
    total_pending = backlog.get("total") or 0
    if unk and total_pending and unk >= max(50, 0.05 * total_pending):
        out.append({"level": "bad",
                    "txt": f"{unk} pendências com data ilegível (age=unknown) — backlog pode estar "
                           f"subnotificado; conferir formato do kickoff (§10)"})
    return out


def confiabilidade_avisos(hist24, hist7, n_min=4):
    """Aviso de confiabilidade pela janela de 24 h (com n mínimo), 7 d ao lado (22/09/2026, A13b)."""
    out = []
    for nome, h in (hist24 or {}).items():
        if h.get("total", 0) >= n_min and (h.get("rate") if h.get("rate") is not None else 100) < 70:
            h7 = (hist7 or {}).get(nome) or {}
            mot = "; ".join(f"{k} ({v}x)" for k, v in (h.get("motivos") or {}).items())
            out.append({"level": "warn",
                        "txt": f"{nome}: confiabilidade 24h em {h['rate']}% ({h['ok']}/{h['total']} ok)"
                               + (f" · 7d {h7.get('rate')}%" if h7.get("rate") is not None else "")
                               + (f" · motivo: {mot}" if mot else "")})
    return out


def main():
    summary = load_json(STATUS / "summary.json") or {}
    casas = load_casa_status()
    hist24 = {}
    runs, hist7 = load_runs(days=7, limit=36, hist24_out=hist24)

    board = load_js_window(ROOT / "valor" / "data" / "board.js", "window.BOARD=")
    board_cov = board_coverage(board)
    hist_h = history_health()
    settle_h = settlement_health()
    fx = fixtures_info()

    avisos = build_avisos(summary, casas, board_cov, hist_h, runs)
    avisos += model_avisos(board)
    if settle_h:
        avisos += backlog_avisos(settle_h.get("backlog") or {})   # inclui o §10 (age=unknown)
    avisos += confiabilidade_avisos(hist24, hist7)

    # heatmap casas × rodadas (últimas 14 runs) — compacto p/ sparkline
    heat = {"casas": [DISP[c] for c in CASAS], "cols": []}
    for r in runs[-14:]:
        col = {"ts": (r.get("ts") or "")[5:16], "cells": []}  # mm-dd HH:MM
        cmap = r.get("casas") or {}
        for c in CASAS:
            nome = DISP[c]
            v = cmap.get(nome) or cmap.get(c) or {}
            # history.jsonl usa ids; slim runs usam nomes
            if not v and isinstance(r.get("casas"), dict):
                # raw runs before slim? runs from load_runs are already slim with DISP names
                pass
            ok = v.get("ok") if v else None
            n = v.get("n") if v else None
            col["cells"].append({"ok": ok, "n": n, "source_state":v.get("source_state")})
        heat["cols"].append(col)

    # contadores head
    n_ok = sum(1 for c in casas if c["id"] in CASAS and c["ok"])
    n_fail = sum(1 for c in casas if c["id"] in CASAS and not c["ok"] and c.get("source_state") != "protected_feed")
    n_protected = sum(1 for c in casas if c.get("source_state") == "protected_feed")
    total_ev = sum((c.get("n_events") or 0) for c in casas if c["id"] in CASAS and c["ok"])

    out = {
        "gerado": now_brt().strftime("%Y-%m-%d %H:%M"),
        "summary": {
            "ts_brt": summary.get("ts_brt"),
            "age_min": age_mins(summary.get("ts_brt")),
            "n_ok": n_ok,
            "n_fail": n_fail,
            "n_protected":n_protected,
            "n_active":len(CASAS),
            "total_events": summary.get("total_events", total_ev),
            "deploy_allowed": summary.get("deploy_allowed"),
            "reason": summary.get("reason"),
        },
        "casas": casas,
        "hist7": hist7,
        "hist24": hist24,
        "runs": runs[-24:],
        "heat": heat,
        "board": board_cov,
        "historico": hist_h,
        "liquidacao": settle_h,
        "fixtures": fx,
        "avisos": avisos,
    }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        "window.OPS=" + json.dumps(out, ensure_ascii=False, separators=(",", ":")) + ";",
        encoding="utf-8",
    )
    kb = OUT.stat().st_size / 1024
    print(
        f"[ops] casas {n_ok} ok / {n_fail} fail · runs7={len(runs)} · "
        f"avisos={len(avisos)} · board_jogos={(board_cov or {}).get('n_jogos')} → ops.js ({kb:.0f} KB)"
    )


if __name__ == "__main__":
    main()
