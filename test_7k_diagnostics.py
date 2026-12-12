"""Amostras sintéticas. Sem rede, conta, credenciais ou arquivos de produção."""
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import capture_common as common
import run_capture


@pytest.fixture
def capture(tmp_path, monkeypatch):
    script = tmp_path / "fetch_odds_7k.py"
    shutil.copyfile(Path(__file__).with_name(script.name), script)
    odds = tmp_path / "data" / "odds"
    monkeypatch.setattr(common, "ODDS_DIR", odds)
    monkeypatch.setattr(common, "FULL_SNAPSHOT_DIR", odds / "_snapshots")
    monkeypatch.setattr(common, "STATUS_DIR", odds / "_status")
    monkeypatch.setattr(common, "br_proxies", lambda *a, **kw: {"https": "fixture"})
    monkeypatch.delenv("ODDS_WINDOW_H", raising=False)
    monkeypatch.delenv("DECODO_USER", raising=False)
    monkeypatch.setattr("time.sleep", lambda _: None)
    start = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    inventory = json.dumps([{"_id": "11", "SportId": "1", "IsLive": False,
                             "TotalActiveMarketsCount": 77, "StartEventDate": start,
                             "LeagueName": "Teste", "EventName": "A x B"}])
    defaults = {
        "snapshot": "  \r\n" + inventory,
        "detail": '{"data":[]}',
        "fallback": "[]",
    }

    def run(success=False, **overrides):
        calls = []

        def get(url, **kwargs):
            if "/snapshot/events" in url:
                stage = "snapshot"
            elif "/eventpage/" in url:
                stage = "detail"
            elif "/markets/all" in url:
                stage = "fallback"
            else:
                pytest.fail("chamada fora dos dados públicos")
            calls.append(stage)
            reply = overrides.get(stage, (200, defaults[stage]))
            status, text = reply(calls.count(stage)) if callable(reply) else reply
            if isinstance(text, Exception):
                raise text
            return SimpleNamespace(status_code=status, text=text, headers={},
                                   json=lambda: json.loads(text))

        monkeypatch.setattr(requests, "get", get)
        # Usa o ponto de entrada real, substituindo apenas a preparação anterior
        # à agenda. Assim qualquer nova tentativa da coleta é observável.
        module, entry = script.read_text().split('if __name__ == "__main__":')
        env = {"__file__": str(script), "__name__": "fixture"}
        exec(compile(module, str(script), "exec"), env)
        env["get_host"] = lambda: "https://fixture.invalid"
        env["get_jwts"] = lambda host: {"authorization": "teste", "session": "teste"}
        with pytest.raises(SystemExit) as exc:
            exec(compile("if True:" + entry, str(script), "exec"), env)
        status = json.loads((odds / "_status" / "7k.json").read_text())
        assert exc.value.code == (0 if success else 2)
        assert "privado" not in str(status)
        return calls, status
    run.event = json.loads(inventory)[0]
    run.odds = odds
    return run


def test_whitespace_json_precedes_event_lookup(capture):
    calls, status = capture()
    assert calls == ["snapshot", "detail", "fallback"]
    assert "mercados" in status["error"]


@pytest.mark.parametrize("stage", ["snapshot", "detail", "fallback"])
@pytest.mark.parametrize("code", [401, 403, 407, 429, 451])
def test_explicit_refusal_stops_here(capture, stage, code):
    calls, status = capture(**{stage: (code, "privado")})
    order = ["snapshot", "detail", "fallback"]
    assert calls == order[:order.index(stage) + 1]
    assert str(code) in status["error"] and stage in status["error"]
    assert not run_capture.should_retry(status, "7k")


@pytest.mark.parametrize("payload,kind", [
    ("[]", "SevenKEmpty"),
    ("{}", "Parse"),
    ("{broken", "Parse"),
    ("[null]", "Parse"),
    ("null", "Parse"),
    ("<html>Access denied</html>", "SevenKRefused"),
    ('{"error":"Forbidden","status":403}', "Geo"),
])
def test_snapshot_shape(capture, payload, kind):
    calls, status = capture(snapshot=(200, payload))
    assert calls == ["snapshot"]
    assert status["error_class"] == kind
    assert "snapshot" in status["error"]
    assert not run_capture.should_retry(status, "7k")


@pytest.mark.parametrize("code,body", [(503, "privado"), (0, requests.Timeout("privado"))])
def test_transient_error(capture, code, body):
    calls, status = capture(snapshot=(code, body))
    assert calls == ["snapshot"]
    assert "snapshot" in status["error"]
    assert run_capture.should_retry(status, "7k")


def test_no_change_to_other_collectors():
    status = {"ok": False, "attempted": True, "error_class": "HTTP429"}
    assert run_capture.should_retry(status, "betano")
    assert not run_capture.should_retry(status, "7k")


@pytest.mark.parametrize("stage", ["snapshot", "detail", "fallback"])
@pytest.mark.parametrize("body", ["", "   ", "<html>não há JSON</html>"])
def test_missing_json(capture, stage, body):
    calls, status = capture(**{stage: (200, body)})
    assert calls[-1] == stage and calls.count("snapshot") == 1
    assert status["error_class"] == "Parse"
    assert not run_capture.should_retry(status, "7k")


def games_and_prices(capture):
    games = [dict(capture.event, _id=str(i)) for i in range(9)]
    prices = [{"MarketType": {"_id": "OU10", "Name": "Total de Cartões"},
               "Selections": [{"Side": 1, "Points": 3.5, "DisplayOdds": {"Decimal": 1.9}},
                              {"Side": 3, "Points": 3.5, "DisplayOdds": {"Decimal": 1.8}}]}]
    return (200, " \n" + json.dumps(games)), (200, "\t" + json.dumps(prices))


def test_complete_capture_preserves_market_and_publication(capture):
    games, prices = games_and_prices(capture)
    calls, status = capture(success=True, snapshot=games, fallback=prices)
    assert calls.count("snapshot") == 1
    assert status["ok"] is True and status["n_events"] == 9
    ptr = json.loads((capture.odds / "7k_latest_full.json").read_text())
    rows = [json.loads(r) for r in (capture.odds / ptr["file"]).read_text().splitlines()]
    assert len(rows) == 9
    assert {r["event_id"] for r in rows} == {str(i) for i in range(9)}
    assert all(r["casa"] == "7k" for r in rows)
    line = rows[0]["mercados"]["Cartões"][0]
    assert (line["linha"], line["over"], line["under"]) == (3.5, 1.9, 1.8)


def test_late_refusal_never_publishes_even_above_minimum(capture):
    games, prices = games_and_prices(capture)
    calls, status = capture(snapshot=games, fallback=lambda n: prices if n < 9 else (403, "privado"))
    assert calls.count("fallback") == 9
    assert status["ok"] is False
    assert not run_capture.should_retry(status, "7k")
    assert not list(capture.odds.glob("7k_*.json*"))
