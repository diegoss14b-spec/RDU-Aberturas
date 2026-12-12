"""Exercita os relatórios de falha sem consultar a casa ou o Netlify."""
import ast
import os
import sys
from pathlib import Path
import urllib.error

import pytest

import capture_common
import deploy


@pytest.mark.parametrize("primary,backup,count", [(True,False,2),(False,True,2),(False,False,1)])
def test_diagnostico_captura_vazia(primary,backup,count,monkeypatch):
    # A rotina de entrada fica em __main__. Substitui apenas a função
    # que realiza a captura e as dependências externas.
    path = Path(__file__).parent / "fetch_odds_7k.py"
    tree = ast.parse(path.read_text())
    tree.body = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name == "_empty_report")
                 or (isinstance(n, ast.If) and ast.unparse(n.test) == "__name__ == '__main__'")]
    calls, reports = [], []
    def empty():
        calls.append(1)
        if len(calls)==1:
            raise ValueError("detalhe privado indisponível")
        return 0
    def route(*a, **kw):
        return {"test": "fixture"} if primary or (backup and kw.get("force")) else None
    monkeypatch.setattr(capture_common, "finish", lambda *a,**kw: reports.append(kw["error"]))
    monkeypatch.setenv("DECODO_USER","teste" if backup else "")
    with pytest.raises(SystemExit) as exc:
        env = dict(__name__="__main__", main=empty, PROX=route(), br_proxies=route,
                   MIN_EFF=5, os=os, sys=sys)
        exec(compile(tree, str(path), "exec"), env)
    assert exc.value.code == 2
    assert len(calls) == count
    assert len(reports) == 1
    assert f"{count} tentativa" in reports[0] and "ValueError" in reports[0]
    assert "credencial" not in reports[0] and "privado" not in reports[0]


def test_401_netlify_bloqueia_e_explica_sem_expor_url(monkeypatch, capsys):
    def refused():
        raise urllib.error.HTTPError("https://example.invalid/privado",401,"unauthorized",{},None)
    monkeypatch.setattr(deploy, "main", refused)
    assert deploy.run() == 1
    report = capsys.readouterr().out
    assert "HTTP 401" in report and "NETLIFY_TOKEN" in report
    assert "repete a captura" in report and "privado" not in report
