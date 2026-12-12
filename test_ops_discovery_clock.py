"""An old discovery queue must never count as today's consultations."""
import json

import pytest

import build_ops as ops
import capture_common


@pytest.fixture
def render(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "STATUS", tmp_path)
    monkeypatch.setattr(ops, "ODDS", tmp_path)
    monkeypatch.setattr(capture_common, "resolve_odds_pointer", lambda *a, **kw: (None, None))

    def load(house, status, discovery):
        (tmp_path / f"{house}.json").write_text(json.dumps(status))
        (tmp_path / f"{house}_discovery.json").write_text(json.dumps(discovery))
        return next(r for r in ops.load_casa_status() if r["id"] == house)
    return load


@pytest.mark.parametrize("house,stamp,attempted", [
    ("sportingbet", "2026-10-05T21:32:49.499014-03:00", 1),
    ("betano", "2026-10-05T21:25:14.982987-03:00", 60),
    ("7k", "2026-10-06T07:13:52.977255-03:00", 120),
])
def test_failed_inventory_does_not_inherit_october_counts(render, house, stamp, attempted):
    status = {"ok": False, "attempted": True, "error": "lista não obtida", "n_events": 0,
              "attempt_started_epoch": 1797049027.8282204, "attempt_finished_epoch": 1797049034.7549772}
    row = render(house, status, {"generated_at": stamp, "metrics": {"attempted": attempted}})
    assert row["discovery"] == {}
    assert row["error"] == status["error"] and row["n_events"] == 0 and not row["ok"]


@pytest.mark.parametrize("house,count", [("estrelabet", 200), ("bet365", 120)])
def test_keeps_matching_queue_counts_across_offsets(render, house, count):
    st = {"ok": True, "attempted": True, "attempt_started_epoch": 1797049016.2841659,
          "attempt_finished_epoch": 1797049070.0673656}
    metrics = {"attempted": count}
    row = render(house, st, {"generated_at": "2026-12-12T01:16:56.598397-03:00", "metrics": metrics})
    assert row["discovery"] == metrics


@pytest.mark.parametrize("change", [
    {"attempted": False}, {"error_class": "Pending"}, {"attempt_started_epoch": True},
    {"attempt_finished_epoch": None}, {"attempt_finished_epoch": 1797049015.0},
])
def test_skip_pending_and_bad_clock_cannot_relabel_counts(render, change):
    st = {"attempted": True, "attempt_started_epoch": 1797049016.28, "attempt_finished_epoch": 1797049070.0}
    st.update(change)
    row = render("sportingbet", st, {"generated_at": "2026-12-12T04:16:56.6Z", "metrics": {"attempted": 8}})
    assert row["discovery"] == {}


def test_standalone_capture_keeps_current_counts_only(render):
    stamp = "2026-12-12T04:17:14Z"
    st = {"attempted": True, "ts_utc": stamp, "duration_sec": 6.7}
    queue = {"generated_at": "2026-12-12T01:17:07.9-03:00", "metrics": {"attempted": 12}}
    assert render("sportingbet", st, queue)["discovery"] == queue["metrics"]
    for invalid in ("2026-12-12T04:17:00Z", "2026-12-12T04:17:20Z", "bad", None):
        queue["generated_at"] = invalid
        assert render("sportingbet", st, queue)["discovery"] == {}
