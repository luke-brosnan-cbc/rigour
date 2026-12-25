"""Fast mocked unit tests for rigour (no real LLM or network calls)."""
from __future__ import annotations

import io
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import loop
import memory
import records


def _setup_records(tmp_path: Path, monkeypatch) -> Path:
    rec = tmp_path / "records"
    (rec / "ideas").mkdir(parents=True)
    (rec / "runs").mkdir(parents=True)
    (rec / "CONTEXT.md").write_text("# Context\n\n## Track: cv\nCV.\n\n## Track: oe\nOE.\n", encoding="utf-8")
    monkeypatch.setattr(loop, "RECORDS", rec)
    monkeypatch.setattr(loop, "RUNS", rec / "runs")
    monkeypatch.setattr(loop, "FRONTIER", rec / "frontier.jsonl")
    monkeypatch.setattr(loop, "KNOWLEDGE", rec / "knowledge.jsonl")
    monkeypatch.setattr(loop, "ADOPT", {"oe"})
    monkeypatch.setattr(loop, "commit", lambda msg: None)
    monkeypatch.setattr(loop, "CFG", json.loads((Path(__file__).parent / "config.example.json").read_text(encoding="utf-8")))
    return rec


def _write_idea(rec: Path, idea_id: str, title: str, status: str = "idea", tags: str = "cv", problem: str = "Test problem.") -> Path:
    p = rec / "ideas" / f"{idea_id}.md"
    p.write_text(f"---\nid: {idea_id}\ntitle: {title}\nstatus: {status}\nupdated: 2026-12-01\ntags: [{tags}]\n---\n\n## Problem\n\n{problem}\n", encoding="utf-8")
    return p


def test_tfidf_near_duplicate(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    _write_idea(rec, "gpinter-py", "Generalized Pareto interpolation in Python", problem="Tabulated income and wealth interpolation.")
    _write_idea(rec, "other-a", "Macroeconomic forecast model evaluation", problem="Quarterly GDP forecast evaluation.")
    _write_idea(rec, "other-b", "Regional input-output multiplier table", problem="Regional multiplier model.")
    cand_dup = "---\ntitle: Generalized Pareto interpolation library\n---\n\n## Problem\n\nTabulated income wealth interpolation.\n"
    cand_new = "---\ntitle: Satellite nighttime lights crop yield\n---\n\n## Problem\n\nEstimate maize yields from VIIRS.\n"
    assert loop.near_duplicate(cand_dup) == "gpinter-py"
    assert loop.near_duplicate(cand_new) is None


def test_over_budget(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    (rec / "metrics.csv").write_text(
        "date,run,role,agent,model,cost_usd,input,output,cache_read,cache_write,web_searches,seconds,error,tokens_total,five_hour_pct,seven_day_pct\n"
        "2099-01-01 00:01,r1,triage,claude-a,haiku,6.0,10,10,0,0,0,1,False,20,85,20\n", encoding="utf-8"
    )
    loop.CFG["budget"] = {"session_usd": 5, "day_usd": 10, "five_hour_pct": 80, "seven_day_pct": 60}
    assert "session budget" in loop.over_budget("2099-01-01 00:00")
    loop.CFG["budget"] = {"session_usd": None, "day_usd": None, "five_hour_pct": 80, "seven_day_pct": 60}
    assert "5-hour limit" in loop.over_budget("2099-01-01 00:00")


def _usage_row(rec: Path, agent: str, five: float, seven: float, hours_ago: float = 0) -> None:
    path = rec / "metrics.csv"
    if not path.exists():
        path.write_text(",".join(loop.METRICS) + "\n", encoding="utf-8")
    date = (datetime.now() - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M")
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{date},r1,novelty1,{agent},m,,1,1,0,0,,1,False,2,{five},{seven}\n")


def test_caps_expire_and_fall_back(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    monkeypatch.setattr(loop, "CAPPED", {})
    monkeypatch.setattr(loop.shutil, "which", lambda name, path=None: name)
    loop.CFG["budget"] = {"five_hour_pct": 80, "seven_day_pct": 60}
    loop.CFG["roles"]["novelty1"] = {"agent": "agy", "model": "gemini-4-neon", "effort": "high"}
    since = "2099-01-01 00:00"

    _usage_row(rec, "claude-a", 95, 10, hours_ago=6)  # its 5-hour window has reset
    assert loop.over_budget(since) == ""
    _usage_row(rec, "agy", 90, 10)  # over the cap, and it has a fallback
    assert loop.over_budget(since) == ""
    assert loop.role_cfg("novelty1") == {"agent": "claude-a", "model": "sonnet", "effort": "high"}
    _usage_row(rec, "claude-a", 10, 70)  # over the cap, no fallback left
    assert "weekly limit" in loop.over_budget(since)
    _usage_row(rec, "agy", 5, 10)
    loop.over_budget(since)
    assert loop.role_cfg("novelty1")["agent"] == "agy"


def test_limit_mid_run_switches_account(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    monkeypatch.setattr(loop, "CAPPED", {})
    monkeypatch.setattr(loop, "LIMITED", {})
    monkeypatch.setattr(loop.shutil, "which", lambda name, path=None: name)
    monkeypatch.setattr(loop.time, "sleep", lambda s: None)
    monkeypatch.setattr(loop, "write_session_report", lambda start: None)
    monkeypatch.setattr(loop, "synthesise", lambda *a: None)
    for i in ("a", "b", "c"):
        _write_idea(rec, i, f"Idea {i}")
    loop.CFG["fallback"] = {"claude-a": "claude-b"}
    used = []

    def fake_run(idea_id):
        agent = loop.role_cfg("builder")["agent"]
        used.append(agent)
        if agent == "claude-a" or len(used) == 3:
            raise loop.LimitReached(agent, "hit a usage limit")

    monkeypatch.setattr(loop, "run_idea", fake_run)
    loop.session(cycles=9)
    assert used == ["claude-a", "claude-b", "claude-b"]  # switches and goes on, then stops: no account is left


def test_missing_cli_falls_back_without_looping(tmp_path, monkeypatch):
    _setup_records(tmp_path, monkeypatch)
    monkeypatch.setattr(loop, "CAPPED", {})
    monkeypatch.setattr(loop.shutil, "which", lambda name, path=None: None)
    loop.CFG["fallback"] = {"agy": "codex", "codex": "agy"}
    loop.CFG["roles"]["scout"] = {"agent": "agy", "model": "gemini-4-neon"}
    assert loop.role_cfg("scout")["agent"] in ("agy", "codex")


def test_agy_call(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    ws = rec / "runs" / "r1" / "novelty-novelty1"
    ws.mkdir(parents=True)
    monkeypatch.setattr(loop.shutil, "which", lambda name, path=None: name)
    loop.CFG["roles"]["novelty1"] = {"agent": "agy", "model": "gemini-4-neon", "effort": "high"}
    result = {"status": "SUCCESS", "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 30}}
    seen = {}

    def fake_run(cmd, cwd, env, log, minutes, idle, stdin):
        seen.update(cmd=cmd, stdin=stdin, home=env["HOME"])
        return 0, json.dumps({"event": "result", "result": result}) + "\n", "", ""

    usage_reply = {"command": {"data": {"groups": [{"buckets": [
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9, "reset_time": "2026-12-30T00:12:42Z"},
        {"id": "gemini-5h", "window": "5h"},  # a used-up window may leave out the fraction
        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1}]}]}}}
    monkeypatch.setattr(loop.watch, "run_watched", fake_run)
    monkeypatch.setattr(loop.subprocess, "run", lambda *a, **k: mock.Mock(stdout=json.dumps(usage_reply)))
    loop.call("novelty1", ws)
    assert "prior-art hunter" in json.loads(seen["stdin"])["message"]["content"]
    assert seen["home"].endswith(".agy-rigour")
    denied = json.loads(seen["cmd"][seen["cmd"].index("--settings") + 1])["permissions"]["deny"]
    assert f"read_file({(rec / 'ideas').resolve().as_posix()})" in denied
    row = (rec / "metrics.csv").read_text(encoding="utf-8").splitlines()[-1].split(",")
    assert row[3:5] == ["agy", "gemini-4-neon"] and row[-4:] == ["False", "150", "100", "10.0"]

    result["status"], result["error"] = "ERROR", "Model quota reached"
    with pytest.raises(loop.Stop):
        loop.call("novelty1", ws)
    loop.CFG["roles"]["builder"] = {"agent": "agy", "model": "gemini-4-neon"}
    with pytest.raises(SystemExit):
        loop.call("builder", ws)


def test_impact_check_parks_minor_ideas(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    for i in ("minor", "major", "broken"):
        _write_idea(rec, i, f"Idea {i}")

    def fake_call(role, ws, task="", tools=None):
        text = (ws / "idea.md").read_text(encoding="utf-8")
        if "broken" not in text:
            (ws / "impact.json").write_text(json.dumps({"score": 2 if "minor" in text else 4, "reason": "r"}), encoding="utf-8")

    monkeypatch.setattr(loop, "call", fake_call)
    assert loop.drop_minor(["minor", "major", "broken"]) == ["major", "broken"]
    assert "status: parked" in (rec / "ideas" / "minor.md").read_text(encoding="utf-8")
    assert sorted(loop.untested("cv")) == ["broken", "major"]


def test_scout_scores_only_its_survivors_and_alternates(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    scored, evolved = [], []
    monkeypatch.setattr(loop, "drop_minor", lambda ids: scored.extend(ids) or ids)
    monkeypatch.setattr(loop, "parents_for", lambda track: evolved.append(track) or [])
    minute = iter(range(10, 60))
    monkeypatch.setattr(loop, "now", lambda fmt="": f"20261225-02{next(minute)}")

    def fake_call(role, ws, task="", tools=None):
        for i, status in (("good", "idea"), ("bad", "dropped")):
            (ws / "out" / f"{i}.md").write_text(f"---\nid: {i}\ntitle: {i}\nstatus: {status}\nupdated: 2026-12-25\ntags: [cv]\n---\n\n## Problem\n\n{i}\n", encoding="utf-8")

    monkeypatch.setattr(loop, "call", fake_call)
    (rec / "runs" / "20261225-0115-misc-killed-cv-scout-1").mkdir()  # an idea's run, not a scout's
    loop.scout("", "cv")
    assert scored == ["good"]
    assert evolved == []  # the first scout starts fresh
    loop.CFG["evolve_tracks"] = ["oe"]
    loop.scout("", "cv")
    assert evolved == []
    del loop.CFG["evolve_tracks"]
    loop.RUNS.joinpath("20261225-0159-scout-cv").mkdir()
    loop.scout("", "oe")
    assert evolved == ["oe"]


def test_empty_scouts_do_not_end_the_night_at_once(tmp_path, monkeypatch):
    _setup_records(tmp_path, monkeypatch)
    scouts = []
    monkeypatch.setattr(loop, "scout", lambda topic, track: scouts.append(1) or [])
    monkeypatch.setattr(loop, "canary", lambda **k: [])
    monkeypatch.setattr(loop, "write_session_report", lambda start: None)
    monkeypatch.setattr(loop, "synthesise", lambda *a: None)
    loop.session(cycles=9)
    assert len(scouts) == 3


def test_novelty_cascade_skips_novelty2(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    _write_idea(rec, "dup-idea", "Existing method port", problem="Already exists.")
    called = []
    monkeypatch.setattr(loop, "precheck", lambda run, idea: None)

    def fake_call(role, ws, task="", tools=None):
        called.append(role)
        (ws / "novelty.json").write_text(json.dumps({
            "verdict": "exists", "confidence": 0.92,
            "closest": [{"name": "pkg", "url": "https://example.com/pkg", "matches": "all", "what_it_lacks": ""}]
        }), encoding="utf-8")

    monkeypatch.setattr(loop, "call", fake_call)
    run = loop.run_idea("dup-idea")
    assert called == ["novelty1"]
    assert json.loads((run / "result.json").read_text(encoding="utf-8"))["verdict"] == "exists"


def test_judge_mvp_preruns_pytest(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    _write_idea(rec, "demo", "Demo idea")
    run = rec / "runs" / "20261208-1200-demo"
    spec = tmp_path / "sealed" / run.name
    mvp = run / "mvp"
    (spec / "tests").mkdir(parents=True)
    mvp.mkdir(parents=True)
    (spec / "tests" / "test_ok.py").write_text("def test_one():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    sealed = loop.seal(spec)
    seen_report = {}

    def fake_call(role, ws, task="", tools=None):
        seen_report["text"] = (ws / "pytest_report.txt").read_text(encoding="utf-8")
        (ws / "verdict.json").write_text(json.dumps({
            "verdict": "works", "tests_passed": 1, "tests_total": 1, "reproduced": True,
            "useful": "high", "evidence": ["ok"], "lessons": "clean", "next_steps": []
        }), encoding="utf-8")

    monkeypatch.setattr(loop, "call", fake_call)
    loop.judge_mvp("demo", run, spec, mvp, sealed, {})
    assert "exit_code: 0" in seen_report["text"]
    assert "1 passed" in seen_report["text"]


def test_openai_compat_backend(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    ws = rec / "runs" / "r1" / "triage"
    ws.mkdir(parents=True)
    (ws / "idea.md").write_text("# Idea\nTest.", encoding="utf-8")
    payload = json.dumps({
        "choices": [{"message": {"content": '```json\n{"build": true, "reason": "ok", "p_works": 0.7, "useful_if_works": "high"}\n```'}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20}
    }).encode("utf-8")

    class FakeResp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): pass

    with mock.patch("urllib.request.urlopen", return_value=FakeResp(payload)):
        loop.call_openai_compat("triage", {"agent": "local", "model": "qwen2.5:7b"},
                                {"base_url": "http://localhost:11434/v1", "api_key_env": ""}, ws, "Prompt", 5)
    assert json.loads((ws / "triage.json").read_text(encoding="utf-8"))["build"] is True
    with pytest.raises(SystemExit):
        loop.call_openai_compat("builder", {"agent": "local"}, {"base_url": "http://localhost:11434/v1"}, ws, "P", 5)


def test_canary_positive_and_negative(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    old = _write_idea(rec, "old-dup", "Old dropped idea", status="dropped", tags="cv")
    old.write_text(old.read_text(encoding="utf-8") + "\n- 2026-11-20: run `20261120-0910-old-dup`: exists. Novelty ().\n", encoding="utf-8")
    _write_idea(rec, "bad-data", "Dropped because the data is unreliable", status="dropped", tags="cv")
    assert loop.dropped_ideas() == [old]
    _write_idea(rec, "good-proto", "Genuine new prototype", status="prototype", tags="cv")
    monkeypatch.setattr(loop, "precheck", lambda run, idea: None)

    def fake_call(role, ws, task="", tools=None):
        verdict = "exists" if "Old dropped" in (ws / "idea.md").read_text(encoding="utf-8") else "novel"
        (ws / "novelty.json").write_text(json.dumps({"verdict": verdict, "confidence": 0.9, "closest": []}), encoding="utf-8")

    monkeypatch.setattr(loop, "call", fake_call)
    loop.canary(1, roles=("novelty1",), include_negative=True)
    text = (rec / "calibration.csv").read_text(encoding="utf-8")
    assert "positive" in text and "negative" in text


def test_backfill_promote_and_dashboard(tmp_path, monkeypatch):
    rec = _setup_records(tmp_path, monkeypatch)
    _write_idea(rec, "alpha", "Alpha Prototype", status="prototype", tags="cv")
    run = rec / "runs" / "20261124-1000-alpha"
    (run / "mvp").mkdir(parents=True)
    (run / "referee" / "tests").mkdir(parents=True)
    (run / "mvp" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (run / "mvp" / "REPORT.md").write_text("# Report\nAll good.\n", encoding="utf-8")
    (run / "referee" / "tests" / "test_app.py").write_text("def test_x(): assert True\n", encoding="utf-8")
    (run / "result.json").write_text(json.dumps({
        "idea_id": "alpha", "verdict": "partial", "useful": "high", "lessons": "Fix edge case in parser."
    }), encoding="utf-8")
    p = rec / "ideas" / "alpha.md"
    p.write_text(p.read_text(encoding="utf-8") + "\n- 2026-11-24: run `20261124-1000-alpha`: partial.\n", encoding="utf-8")

    steps_added, claims_added = loop.backfill()
    assert steps_added == 1 and claims_added == 1
    assert (rec / "DASHBOARD.html").is_file()
    assert "Alpha Prototype" in (rec / "DASHBOARD.html").read_text(encoding="utf-8")

    dest = tmp_path / "promoted-alpha"
    out = loop.promote("alpha", str(dest))
    assert (out / "app.py").is_file() and (out / "tests" / "test_app.py").is_file()
    assert (out / "pyproject.toml").is_file() and (out / "README.md").is_file()


def test_agent_json_with_bom(tmp_path):
    p = tmp_path / "novelty.json"
    p.write_text('{"verdict": "novel"}', encoding="utf-8-sig")
    assert loop.read_json(p) == loop.read_optional(p, {}) == {"verdict": "novel"}
