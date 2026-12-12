# -*- coding: utf-8 -*-
"""fetch_odds_7k.py — captura odds do 7k (bet.br, plataforma FSSB) dos mercados de
estatística de JOGO INTEIRO, pra a Mesa de Aberturas.

Fluxo (FSSB "pulse"):
 1. host FSSB via 7k.bet.br/api/sports/anonymous-launch
 2. JWTs anônimos (authorization+session) direto do HTML da launch page do FSSB
    ('internalToken'/'sessionToken' inline no <script> do SPA — SEM browser; expiram em
    ~1 dia → frescos a cada run; Playwright virou só fallback se o HTTP puro falhar)
 3. /api/pulse/snapshot/events?lang=BR-PT -> eventos (filtra futebol+prematch+muitos mercados)
 4. por evento: /api/eventpage/events/<eid> traz o cardápio COMPLETO (formato posicional
    compacto; _eventpage_markets converte pro shape do markets/all). ⚠ O antigo
    markets/all?markets=<eid>:ALL TRUNCA ~30% (medido 25/08: 109 de 155 no Valencia×Betis
    — faltavam laterais, tiros de meta, impedimentos e chutes; achado do Diego). Ele
    ficou como FALLBACK quando o formato do eventpage mudar.
Saída: data/odds/7k_{stamp}.jsonl + 7k_latest.json (formato normalizado do board)."""
import sys, os, json, re, time, random
from pathlib import Path
from datetime import datetime, timezone, timedelta
if sys.stdout is None or not hasattr(sys.stdout, "write"): sys.stdout = open(os.devnull, "w")
if sys.stderr is None or not hasattr(sys.stderr, "write"): sys.stderr = open(os.devnull, "w")
try: sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception: pass
try:
    import ctypes; ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
except Exception: pass
import requests
from capture_common import br_proxies, playwright_proxy, odds_window, in_window
PROX = br_proxies("7k")   # PROXY_OFF=7k roda direto (ver capture_common)

ROOT = Path(__file__).resolve().parent
OUTDIR = ROOT / "data" / "odds"; OUTDIR.mkdir(parents=True, exist_ok=True)
BRT = timezone(timedelta(hours=-3))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0"
MIN_MARKETS = 60     # só jogos com muitos mercados têm os de estatística
# ^ diagnóstico 11/07/2026: NÃO baixar achando que rende mais jogos — no snapshot do dia
#   havia 290 candidatos ≥60 mkts (457 ≥40, 767 ≥20), mas mercados de estatística
#   (cartões/faltas) só existiam em jogos com 141+ mercados totais. 7-14 jogos/run é o
#   tamanho real da oferta do 7k; threshold menor = só mais probes à toa.
MAX_EVENTS = 120
MIN_EVENTS = 8    # mínimo pro finish() (abaixo = exit 2)
MIN_EFF = MIN_EVENTS  # modo close (ODDS_WINDOW_H) reduz — ver main()

# Mapa por CÓDIGO do MarketType (25/08) — via PRIMÁRIA de reconhecimento. O código é o
# nome inglês estável da plataforma FSSB ('OU121' = Shots On Target O/U) e é imune a
# renomeação PT e a homônimo: 'Chutes no gol' O/U (OU121) vs 'Chutes no Gol' prop de
# jogador (QA5402) têm o MESMO nome em lowercase — só o código separa. Todos são de
# jogo inteiro de propósito (o 1ºT tem código próprio, ex. OU5121, e fica FORA).
# Props de jogador (QA*) e 3-vias de time (ML5098/ML5099) ficam FORA de propósito.
CODE_MATCH = {
    "OU22": "Faltas",            # Total Match Fouls
    "OU10": "Cartões",           # Cards FT O/U
    "OU2083": "Finalizações",    # Total Match Shots O/U
    "OU121": "Chutes no gol",    # Shots On Target O/U
    "OU2086": "Impedimentos",    # Offside FT O/U
    "OU5115": "Laterais",        # Total Throw-ins O/U
    "OU5119": "Tiros de meta",   # Total Goal Kicks O/U
    "OU5518": "Desarmes",        # Total Tackles
}

# Jogo inteiro (sem nome de time no market) — fallback quando o código não está no mapa
def canon(nm):
    m = (nm or "").lower()
    if "tempo" in m or "jogador" in m or "primeiro" in m or "antes" in m: return None
    # "equipe" no nome de JOGO (ex. "Equipe com Mais Cartões") não é O/U de total
    if m.startswith("equipe ") or " equipe com " in m: return None
    # time no nome: "América MG: Total de …" → vai pra canon_team
    if ":" in (nm or ""): return None
    if "cart" in m and "total" in m: return "Cartões"
    if "falta" in m and ("total" in m or "partida" in m): return "Faltas"
    if ("chute" in m or "finaliza" in m or "remate" in m) and "total" in m and "gol" not in m: return "Finalizações"
    if "chute" in m and "gol" in m and "total" in m: return "Chutes no gol"
    # 'Impedimentos Mais/Menos' vem SEM a palavra 'total' (print do Diego 25/08)
    if "impedi" in m and ("total" in m or "mais/menos" in m): return "Impedimentos"
    if ("lateral" in m or "arremesso" in m) and "total" in m: return "Laterais"
    # plural: 'Total de tiroS de meta' — 'tiro de meta' não é substring dele
    if ("tiro de meta" in m or "tiros de meta" in m) and "total" in m: return "Tiros de meta"
    # "Total de Desarmes" (jogo inteiro) existia e era descartado — só o time-level tinha
    # regra (varredura 25/08: 5 jogos, ex. Valencia×Betis O/U 30.5). Exigir "total" é a
    # trava contra o falso amigo "Chutes no Gol": nome de JOGO mas Selections de JOGADOR
    # ("Fulano Acima 1.5", Points=None) — sem "total" no nome, não entra.
    if "desarme" in m and ("total" in m or "partida" in m): return "Desarmes"
    if "escanteio" in m or "canto" in m:
        if "total" in m or "mais/menos" in m or "mais" in m: return "Escanteios"
    return None

# Time: "América MG: Total de Faltas da Equipe Mais/Menos" / "Londrina: Chutes no gol"
_TEAM_PREFIX = re.compile(r"^([^:]{2,50})\s*:\s*(.+)$")
_TEAM_STAT_RX = [
    (re.compile(r"chutes?\s*no\s*gol|chutes?\s*a\s*gol", re.I), "Chutes no gol"),
    (re.compile(r"finaliza", re.I), "Finalizações"),
    (re.compile(r"total de chutes\b", re.I), "Finalizações"),
    (re.compile(r"(?<!\w)chutes?(?!\s*(no|a)\s*gol)\b", re.I), "Finalizações"),
    (re.compile(r"\bfaltas?\b", re.I), "Faltas"),
    (re.compile(r"\bcart[oõ]es?\b", re.I), "Cartões"),
    (re.compile(r"escanteio|cantos?", re.I), "Escanteios"),
    (re.compile(r"impedi", re.I), "Impedimentos"),
    (re.compile(r"lateral|arremesso", re.I), "Laterais"),
    (re.compile(r"tiros? de meta", re.I), "Tiros de meta"),
    (re.compile(r"desarme", re.I), "Desarmes"),
]

def canon_team(nm):
    """'{Time}: Total de Faltas da Equipe Mais/Menos' → ('Faltas', 'Time')."""
    if not nm: return None
    m = nm.strip()
    mo = _TEAM_PREFIX.match(m)
    if not mo: return None
    team, rest = mo.group(1).strip(), mo.group(2).strip()
    rl = rest.lower()
    if "tempo" in rl or "jogador" in rl or "1º" in rl or "2º" in rl or "primeiro" in rl:
        return None
    for rx, c in _TEAM_STAT_RX:
        if rx.search(rest):
            return c, team
    return None

def _eventpage_markets(gj, eid):
    """Converte /api/eventpage/events/{eid} (posicional compacto) pro shape de mercado do
    markets/all que o loop do main() já entende. Estrutura observada 25/08: mercado =
    [id, nome, _, nome, _, [código, nomePT, _, _, nomeEN, ...], ..., [seleções], ...];
    seleção = [id, 'Mais de 4.5', 'Mais de', ..., odd@6, ..., side@9, 'Acima'@11, ...,
    pts@16, ...]. A localização de mercados e seleções é por FORMA (maior lista de listas
    com a cara certa), não por índice fixo — e qualquer coisa fora do esperado devolve
    None pra o chamador cair no markets/all :ALL (fallback, truncado mas conhecido).
    Prop de jogador sobrevive à conversão mas morre na régua O/U do main(): Points=None
    ('Junior Firpo Acima 1.5' não tem 'Mais/Menos de X') e nunca fecha par over+under."""
    d = gj(f"/api/eventpage/events/{eid}?hideX25X75Selections=false")
    try:
        ev = (d or {}).get("data", [None])[0]
    except Exception:
        return None
    if not isinstance(ev, list):
        return None
    best = None
    for x in ev:
        if (isinstance(x, list) and len(x) >= 3
                and all(isinstance(i, list) and len(i) > 6 and isinstance(i[0], str) for i in x[:3])):
            if best is None or len(x) > len(best):
                best = x
    if not best:
        return None
    out = []
    for m in best:
        try:
            mname = (m[1] if isinstance(m[1], str) else None) or (m[3] if isinstance(m[3], str) else "") or ""
            mt = m[5] if len(m) > 5 and isinstance(m[5], list) and m[5] else []
            code = str(mt[0]) if mt and isinstance(mt[0], str) else ""
            sels_raw = next((x for x in m[6:] if isinstance(x, list) and x
                             and isinstance(x[0], list) and len(x[0]) > 12), [])
        except Exception:
            continue
        sels = []
        for s in sels_raw:
            try:
                snm = s[1] if isinstance(s[1], str) else ""
                od = s[6]
                side = s[9] if len(s) > 9 else None
                pts = s[16] if len(s) > 16 and isinstance(s[16], (int, float)) and not isinstance(s[16], bool) else None
                if pts is None:
                    mo = re.search(r"(?:mais|menos)\s+de\s+(\d+(?:[.,]\d+)?)", snm, re.I)
                    pts = float(mo.group(1).replace(",", ".")) if mo else None
                sels.append({"Name": snm, "Points": pts, "Side": side,
                             "DisplayOdds": {"Decimal": od}})
            except Exception:
                continue
        out.append({"Name": mname, "Selections": sels,
                    "MarketType": {"_id": code or mname, "Name": mname}})
    return out or None

def get_host():
    try:
        r = requests.get("https://7k.bet.br/api/sports/anonymous-launch", proxies=PROX,
                         headers={"User-Agent": UA}, timeout=20)
        m = re.search(r"https://([a-z0-9-]+\.fssb\.io)", r.json().get("url", ""))
        if m: return "https://" + m.group(1)
    except Exception: pass
    return "https://prod20350-kbet-152319626.fssb.io"

def get_jwts(host):
    """JWTs anônimos SEM browser (descoberta 11/07/2026): a launch page do FSSB — a mesma
    URL que o anonymous-launch devolve (ex.: {host}/br-pt/spbk?operatorToken=logout) —
    embute os 2 tokens no HTML inline do SPA: 'internalToken' = header authorization e
    'sessionToken' = header session (customerId=-1, expira ~1 dia). 1 GET + regex resolve.
    Validado 11/07: snapshot/events 200 (959 jogos futebol prematch) e markets/all 200 com
    os tokens (403 sem). Se o HTTP puro falhar, cai no fallback Playwright antigo."""
    launch_url = host + "/br-pt/spbk?operatorToken=logout"   # chute razoável se o launch falhar
    try:
        r = requests.get("https://7k.bet.br/api/sports/anonymous-launch", proxies=PROX,
                         headers={"User-Agent": UA, "Accept": "application/json",
                                  "Referer": "https://7k.bet.br/sports"}, timeout=20)
        u = (r.json() or {}).get("url") or ""
        if u.startswith("https://"): launch_url = u
    except Exception: pass
    hh = {"User-Agent": UA, "Accept": "text/html,*/*;q=0.8",
          "Accept-Language": "pt-BR,pt;q=0.9", "Referer": "https://7k.bet.br/"}
    html = ""
    try:
        from curl_cffi import requests as _cr
        html = _cr.get(launch_url, impersonate="chrome124", proxies=PROX, timeout=25, headers=hh).text
    except Exception:
        try: html = requests.get(launch_url, proxies=PROX, timeout=25, headers=hh).text
        except Exception: html = ""
    mi = re.search(r"[\'\"]internalToken[\'\"]\s*:\s*[\'\"](eyJ[^\'\"]+)[\'\"]", html)
    ms = re.search(r"[\'\"]sessionToken[\'\"]\s*:\s*[\'\"](eyJ[^\'\"]+)[\'\"]", html)
    if mi and ms:
        return {"authorization": mi.group(1), "session": ms.group(1), "time-area": "1"}
    print("[7k] tokens não vieram na launch page (HTTP) — tentando fallback Playwright")
    return _get_jwts_browser()

def _get_jwts_browser():
    """fallback antigo: navega o 7k via Playwright e captura authorization+session+time-area
    de qualquer request /api. Só roda se o HTTP puro falhar E o playwright estiver instalado."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return {}
    grabbed = {}
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, proxy=playwright_proxy()) if playwright_proxy() else pw.chromium.launch(headless=True)
        ctx = b.new_context(user_agent=UA, locale="pt-BR")
        page = ctx.new_page()
        def on_req(r):
            h = r.headers or {}
            if "fssb.io/api" in r.url and h.get("authorization") and h.get("session"):
                grabbed.setdefault("authorization", h["authorization"])
                grabbed.setdefault("session", h["session"])
                grabbed.setdefault("time-area", h.get("time-area", "1"))
        page.on("request", on_req)
        try:
            page.goto("https://7k.bet.br/sports?bt-path=%2Fsoccer-1", timeout=45000, wait_until="domcontentloaded")
            for _ in range(20):
                if "authorization" in grabbed: break
                page.wait_for_timeout(1000)
        except Exception: pass
        ctx.close(); b.close()
    return grabbed

# _pick_family fica no NÍVEL DO MÓDULO (era aninhada em main) pra o teste exercitar o
# código REAL: o teste antigo replicava a lógica numa cópia e por isso não teria pegado
# o bug de índice da tupla de score (15/07). Não usa nada do escopo de main.
def _pick_family(fams):
    """Escolhe uma família canônica por regra determinística.

    Ordem: 2 vias ANTES de 3 vias → mais linhas O/U válidas → nome com
    'total'/'mais/menos' → market_type_id lexicograficamente menor.

    O critério de 2-vias vem PRIMEIRO (achado 15/07): a 7k publica as duas
    famílias do mesmo mercado (ex. "Escanteios Mais/Menos (2-Vias)" com 73 linhas
    E "Escanteios 3- Vias Mais/Menos" com 42). O 3-vias tem o total EXATO como
    terceiro resultado (over e under perdem) → é inútil pro flag de valor, que o
    build_board exclui. Se ele fosse escolhido por ter mais linhas num jogo, a
    Mesa mostraria a escada pior E perderia o valor daquele jogo — foi o que
    aconteceu no Corinthians×Remo. Só sobra o 3-vias quando não há 2-vias.
    """
    if not fams:
        return None, []
    scored = []
    for fk, blob in fams.items():
        by = blob["by_line"]
        n = len(by)
        nm = (blob["meta"].get("market_type_name") or "").lower()
        flat = nm.replace(" ", "").replace("-", "")
        is3 = 1 if ("3vias" in flat or "3way" in flat or "tresvias" in flat
                    or "trêsvias" in flat) else 0
        prefer = 1 if ("total" in nm or "mais/menos" in nm or "mais menos" in nm) else 0
        # penaliza nomes ambíguos de período (já filtrados em canon, reforço)
        if any(x in nm for x in ("1º", "2º", "primeiro", "segundo", "tempo", "ht")):
            prefer -= 5
        scored.append((is3, -n, -prefer, str(fk), fk, blob))
    scored.sort()
    # tupla = (is3, -n, -prefer, str(fk), fk, blob) — índices 4 e 5
    best_fk, best = scored[0][4], scored[0][5]
    arr = [best["by_line"][L] for L in sorted(best["by_line"])]
    # anota meta na 1ª linha (board pode ignorar campos extras)
    if arr:
        arr = [{**row,
                "market_type_id": best["meta"].get("market_type_id"),
                "market_type_name": best["meta"].get("market_type_name"),
                "scope": best["meta"].get("scope"),
                } for row in arr]
    dropped = [{"family": s[4], "n_lines": -s[1],
                "name": (s[5]["meta"].get("market_type_name") or "")}
               for s in scored[1:]]
    return arr, dropped


class SevenKFailure(RuntimeError):
    """Falha de dados públicos. Nunca incluir corpo, URL ou dados de sessão."""
    public_data_failure = True


class SevenKRefused(SevenKFailure):
    pass


class SevenKEmpty(SevenKFailure):
    pass


def _public_json(stage, url, headers):
    try:
        reply = requests.get(url, headers=headers, timeout=25, proxies=PROX,
                             allow_redirects=False)
    except requests.RequestException as exc:
        reply = exc.response
        if isinstance(exc, requests.exceptions.ProxyError):
            raise SevenKRefused(f"{stage}: acesso recusado pelo intermediário") from None
        if reply is None:
            reason = "timeout" if isinstance(exc, requests.Timeout) else "falha de transporte"
            raise SevenKFailure(f"{stage}: {reason}") from None

    code = reply.status_code
    if 400 <= code < 500 and code != 408:
        raise SevenKRefused(f"{stage}: HTTP {code}")
    if reply.headers.get("cf-mitigated") == "challenge" or re.search(
            r"access denied|acesso negado|request blocked|cf-chl-|verify you are human",
            reply.text[:4096], re.I):
        raise SevenKRefused(f"{stage}: acesso recusado")
    if code != 200:
        raise SevenKFailure(f"{stage}: HTTP {code}")
    try:
        # O decodificador já aceita espaços e quebras antes do objeto ou lista.
        data = reply.json()
    except ValueError:
        raise SevenKFailure(f"{stage}: JSON inválido") from None
    if isinstance(data, dict):
        embedded = str(data.get("statusCode") or data.get("status") or data.get("code") or "")
        if embedded in {"401", "403", "407", "429", "451"}:
            raise SevenKRefused(f"{stage}: HTTP {embedded}")
        if re.search(r"forbidden|unauthori[sz]ed|too many requests|captcha|blocked",
                     str(data.get("error") or data.get("message") or ""), re.I):
            raise SevenKRefused(f"{stage}: acesso recusado")
    if stage == "detail":
        valid = isinstance(data, dict) and isinstance(data.get("data"), list)
    else:
        valid = isinstance(data, list) and all(isinstance(row, dict) for row in data)
    if not valid:
        raise SevenKFailure(f"{stage}: formato JSON inesperado")
    return data


def main():
    now = datetime.now(BRT)
    host = get_host()
    jwt = get_jwts(host)
    if "authorization" not in jwt:
        print("[7k] não consegui os JWTs (HTTP puro nem fallback Playwright) — abortando"); return
    hdr = {"User-Agent": UA, "Accept": "application/json", "Accept-Language": "pt-BR",
           "authorization": jwt["authorization"], "session": jwt["session"], "time-area": jwt.get("time-area", "1")}

    try:
        return _collect_data(now, host, hdr)
    except SevenKFailure:
        raise
    except Exception as exc:
        raise SevenKFailure(f"dados: parse ou processamento ({type(exc).__name__})") from None


def _collect_data(now, host, hdr):
    def gj(path):
        stage = ("snapshot" if "/snapshot/" in path else
                 "detail" if "/eventpage/" in path else "fallback")
        return _public_json(stage, host + path, hdr)

    evs = gj("/api/pulse/snapshot/events?lang=BR-PT")
    if not evs:
        raise SevenKEmpty("snapshot: lista vazia")
    cand = [e for e in evs if str(e.get("SportId")) == "1" and not e.get("IsLive")
            and (e.get("TotalActiveMarketsCount") or 0) > 0
            and not re.search(r'esoccer|e-?soccer|\bsrl\b|virtual|simulat', str(e.get('LeagueName') or ''), re.I)
            and in_window(e.get("StartTimeUtc") or e.get("StartDate") or e.get("StartEventDate"), 120)]
    _wh = odds_window()
    if _wh is not None:   # modo close: filtra ANTES do sort/cap e das 2 chamadas markets/all por evento
        global MIN_EFF
        _tot = len(cand)
        cand = [e for e in cand
                if in_window(e.get("StartTimeUtc") or e.get("StartDate") or e.get("StartEventDate"), _wh)]
        MIN_EFF = (min(MIN_EVENTS, 1) if cand else 0)   # janela curta: 1+ ok; lista vazia não é falha
        print(f"[7k] modo close: janela {_wh:g}h -> {len(cand)} de {_tot} eventos")
    cand.sort(key=lambda e: -(e.get("TotalActiveMarketsCount") or 0))
    from capture_discovery import DiscoveryQueue, ACTIVE_FT_FAMILIES
    queue = DiscoveryQueue(OUTDIR / "_status" / "7k_discovery.json", now)
    cand = queue.select(cand, MAX_EVENTS, id_field="_id", ignored_markets={'Escanteios'},
                        coverage_markets=ACTIVE_FT_FAMILIES)
    print(f"[7k] snapshot {len(evs)} eventos · {len(cand)} selecionados por orçamento/rotação")

    stamp = now.strftime("%Y-%m-%d_%H%M")
    out_path = OUTDIR / f"7k_{stamp}.jsonl"
    from capture_common import write_odds_latest
    def write_latest(n, promote=False):
        write_odds_latest("7k", out_path.name, n,
                          at=now.isoformat(timespec="seconds"), promote_full=promote, min_events=MIN_EFF)
    if not cand:
        raise SevenKEmpty("snapshot: sem partidas elegíveis")
    rows = []
    n_out = 0
    n_fallback = 0
    for e in cand:
        eid = e["_id"]
        observed_at = datetime.now(BRT).isoformat(timespec="seconds")
        # eventpage = cardápio completo; :ALL trunca ~30% (ver docstring do módulo)
        allm = _eventpage_markets(gj, eid)
        if allm is None:
            allm = gj(f"/api/eventlist/eu/markets/all?markets={eid}:ALL")
            n_fallback += 1
        time.sleep(random.uniform(0.15, 0.3))
        if not allm:
            queue.record(eid, success=allm is not None, useful=False)
            continue
        # Famílias por (canon, market_type_id) — NÃO mesclar MarketTypes diferentes
        # só porque canon(name) colidiu (brief §4 auditoria 2026-07-14).
        families = {}       # canon -> {family_key: {meta, lines_by_L}}
        families_t = {}     # canon -> team -> {family_key: ...}
        for m in allm:
            mt = m.get("MarketType") or {}
            mname = mt.get("Name") or m.get("Name") or ""
            mt_id = mt.get("_id") or mt.get("Id") or mt.get("id") or mname
            # código primeiro (inequívoco), nome como fallback — ver CODE_MATCH
            c = CODE_MATCH.get(str(mt_id)) or canon(mname)
            ct = None if c else canon_team(mname)
            if not c and not ct: continue
            lines = {}
            for s in (m.get("Selections") or []):
                pts = s.get("Points")
                od = ((s.get("DisplayOdds") or {}).get("Decimal")) or s.get("TrueOdds")
                if pts is None or not od: continue
                try: od = float(od)
                except Exception: continue
                if od <= 1: continue
                side = "over" if (s.get("Side") == 1 or "mais" in (s.get("Name") or "").lower()
                                  or "acima" in (s.get("Name") or "").lower()
                                  or (s.get("OutcomeType") or "").lower() in ("acima", "over")) else "under"
                lines.setdefault(float(pts), {})[side] = round(od, 2)
            arr = [{"linha": L, "over": v["over"], "under": v["under"]}
                   for L, v in sorted(lines.items()) if "over" in v and "under" in v]
            if not arr: continue
            fam_key = str(mt_id)
            meta = {
                "market_type_id": mt_id,
                "market_type_name": mname,
                "period": mt.get("Period") or m.get("Period") or "full",
                "scope": "match" if c else "team",
            }
            if c:
                slot = families.setdefault(c, {})
                prev = slot.get(fam_key)
                if prev is None:
                    slot[fam_key] = {"meta": meta, "by_line": {row["linha"]: row for row in arr}}
                else:
                    # mesma família: mescla linhas (mesmo MarketType)
                    for row in arr:
                        prev["by_line"][row["linha"]] = row
            else:
                c2, team = ct
                slot = families_t.setdefault(c2, {}).setdefault(team, {})
                prev = slot.get(fam_key)
                if prev is None:
                    slot[fam_key] = {"meta": meta, "by_line": {row["linha"]: row for row in arr}}
                else:
                    for row in arr:
                        prev["by_line"][row["linha"]] = row

        merc, merc_t = {}, {}
        fam_log = []
        for c, fams in families.items():
            arr, dropped = _pick_family(fams)
            if arr:
                merc[c] = arr
            if dropped:
                fam_log.append({"canon": c, "kept": arr[0].get("market_type_name") if arr else None,
                                "dropped": dropped})
        for c2, by_team in families_t.items():
            for team, fams in by_team.items():
                arr, dropped = _pick_family(fams)
                if arr:
                    merc_t.setdefault(c2, {})[team] = arr
        useful = (set(merc) | set(merc_t)) - {'Escanteios'}
        queue.record(eid, success=True, useful=bool(useful), markets=useful)
        if not merc and not merc_t: continue
        from bookmaker_contracts import normalize_7k_event_name
        name = normalize_7k_event_name(e.get("EventName"))
        rec = {"casa": "7k", "event_id": eid, "name": name, "league": e.get("LeagueName"),
               "start": e.get("StartEventDate"), "captured_at": observed_at,
               "mercados": merc}
        if merc_t: rec["mercados_time"] = merc_t
        if fam_log: rec["_family_choices"] = fam_log
        rows.append(json.dumps(rec, ensure_ascii=False) + "\n")
        n_out += 1
    queue.save()
    if not n_out:
        raise SevenKEmpty("mercados: nenhum par elegível")
    # Só expor o arquivo depois de concluir toda a leitura sem recusas.
    from capture_common import _atomic_write_text
    _atomic_write_text(out_path, "".join(rows))
    write_latest(n_out, promote=None)
    print(f"[7k] descoberta: {json.dumps(queue.metrics, ensure_ascii=False)}")
    print(f"[7k] {n_out} jogos com mercado de estatística salvos em {out_path.name}"
          + (f" · ⚠ {n_fallback} eventos caíram no fallback :ALL (formato do eventpage mudou?)" if n_fallback else ""))
    return n_out

def _empty_report(attempts, error):
    # A rota final não revela se a anterior estava configurada.
    label = "1 tentativa" if attempts == 1 else f"{attempts} tentativas"
    detail = f" ({type(error).__name__})" if error is not None else ""
    return f"0 eventos em {label} de captura" + detail


if __name__ == "__main__":
    import time as _t; _t0 = _t.time()
    from capture_common import finish
    try:
        # 07/08 (2ª rodada): a 1ª tentativa DIRETA pode ESTOURAR antes de devolver 0 —
        # o token HTTP leva geo-block e o fetcher cai pro fallback Playwright, que
        # quebra no runner (chromium não instalado). Exceção na 1ª tentativa também
        # aciona o fallback via proxy, senão o retry nunca roda (visto no run 17:41).
        _e1 = None
        _attempts = 1
        try:
            _n = main() or 0
        except SystemExit:
            raise
        except BaseException as _exc:
            if getattr(_exc, "public_data_failure", False):
                raise
            _e1 = _exc
            _n = 0
        if _n == 0 and PROX is not None:
            # SIMÉTRICO (10/08): proxy era a rota primária e veio 0 — Decodo morto
            # (pane 407 de 09/08) ou fonte fora; tenta DIRETO no mesmo run. Se o
            # geo-block do .bet.br segue de pé o direto também dá 0 (custa ~15s),
            # mas se a fonte relaxar a captura volta SOZINHA sem mexer em config.
            print("[7k] 0 eventos via proxy — tentando DIRETO no mesmo run")
            PROX = None
            _attempts += 1
            try:
                _n = main() or 0
            except SystemExit:
                raise
            except BaseException as _exc2:
                if getattr(_exc2, "public_data_failure", False):
                    raise
                _e1 = _e1 or _exc2
                _n = 0
        elif _n == 0 and PROX is None and os.environ.get("DECODO_USER"):
            # 07/08: PROXY_OFF incluía o 7k e a captura rodou 3 dias DIRETO da
            # Azure — geo-block do .bet.br (medido 10/07: IP estrangeiro = 403).
            # Fallback: repete a captura inteira via Decodo BR no mesmo run.
            print("[7k] 0 eventos direto — fallback via proxy BR no mesmo run")
            PROX = br_proxies("7k", force=True)
            if PROX:
                _attempts += 1
                _n = main() or 0
        if _n == 0:
            _msg = _empty_report(_attempts, _e1)
            finish("7k", 0, MIN_EFF, error=_msg, t0=_t0)
            sys.exit(2)
        sys.exit(finish("7k", _n, MIN_EFF, t0=_t0))
    except SystemExit:
        raise
    except BaseException as _e:
        finish("7k", 0, MIN_EFF, error=_e, t0=_t0)
        sys.exit(2 if getattr(_e, "public_data_failure", False) else 1)
