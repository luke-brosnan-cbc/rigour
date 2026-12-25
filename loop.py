"""rigour: scout ideas, check novelty twice, test them with sealed referee tests, record everything.

    py loop.py init                     # create the records folder (ideas/, runs/, CONTEXT.md, TEMPLATE.md)
    py loop.py scout "<topic>"          # new ideas into the records (status idea, or dropped with the prior art)
    py loop.py run <idea-id>            # novelty x2 (+ tie-break) -> triage -> referee tests -> build -> judge -> record
    py loop.py resume <idea-id>          # advance the latest works or partial run one step (repair) and judge it again
    py loop.py stats [days]              # reward per USD, verdicts, canaries, slow or stopped roles, prediction error
    py loop.py canary [n]               # plant n known (dropped) + 1 known-novel idea, check novelty agents
    py loop.py calibration              # canary recall (existing) and specificity (novel) per agent
    py loop.py backfill                 # seed frontier.jsonl and knowledge.jsonl from existing runs
    py loop.py promote <idea-id> [dir]  # export latest working MVP + sealed tests to a standalone repo
    py loop.py usage [now]              # 5-hour and weekly subscription usage per agent (now = live reading)
    py loop.py auto [cycles] [topic]    # a fixed number of cycles, then a session report
    py loop.py night [minutes] [topic]  # start work until the time is up, then write a session report
    py loop.py synthesise               # journal, links and combined ideas from tonight's runs
    py loop.py schedule HH:MM [minutes] # run `night` every day at HH:MM (Windows Task Scheduler, or prints a cron line)
    py loop.py unschedule

Settings: config.example.json (defaults) < config.json (needs only `records`: a folder, git URL or gh:owner/repo)
< rigour.json in the records folder (your roles, agents, budgets and adoption_tracks).
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import memory
import records
import search
import watch

HERE = Path(__file__).resolve().parent
CFG_FILE = Path(os.environ.get("RIGOUR_CONFIG") or HERE / "config.json")
CFG = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))  # defaults
if CFG_FILE.exists():
    CFG |= json.loads(CFG_FILE.read_text(encoding="utf-8-sig"))  # -sig: PowerShell 5.1 writes a BOM


def merge(cfg: dict, over: dict) -> dict:
    """Override settings; dict values (roles, agents, budget) merge one level deep."""
    return {**cfg, **{k: {**cfg[k], **v} if isinstance(v, dict) and isinstance(cfg.get(k), dict) else v
                      for k, v in over.items()}}


def locate(spec: str) -> Path:
    """The records folder: a local path, or a git remote (URL or gh:owner/repo) cloned to ~/.rigour/<name> and pulled."""
    if spec.startswith("gh:"):
        spec = f"https://github.com/{spec[3:]}.git"
    if not re.match(r"(https?|ssh)://|git@", spec):
        return Path(os.path.expanduser(spec))
    local = Path.home() / ".rigour" / spec.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    if (local / ".git").exists():
        subprocess.run(["git", "pull", "-q", "--ff-only"], cwd=local, check=False)
    else:
        subprocess.run(["git", "clone", "-q", spec, str(local)], check=True)
    return local


RECORDS = locate(os.environ.get("RECORDS") or CFG["records"])
if (RECORDS / "rigour.json").exists():  # your own settings travel with your records
    CFG = merge(CFG, json.loads((RECORDS / "rigour.json").read_text(encoding="utf-8-sig")))
TASK = CFG.get("task_name", "rigour-night")
ADOPT = {t.lower() for t in CFG.get("adoption_tracks", [])}  # tracks where novelty is optional
RUNS = RECORDS / "runs"
SHELL = "PowerShell" if os.name == "nt" else "Bash"
WEB = ["WebSearch", "WebFetch"]
PY = [f"{SHELL}(python *)", f"{SHELL}(py *)", f"{SHELL}(pytest *)"]
R = [f"{SHELL}(Rscript *)", f"{SHELL}(Rscript.exe *)"]
ROLE_FILES = {"novelty1": "novelty.md", "novelty2": "novelty.md", "tiebreak": "novelty.md", "scout": "scout.md", "triage": "triage.md", "impact": "impact.md", "precheck": "precheck.md",
              "referee_spec": "referee-spec.md", "builder": "builder.md", "referee_judge": "referee-judge.md", "synth": "synth.md"}
METRICS = ["date", "run", "role", "agent", "model", "cost_usd", "input", "output", "cache_read", "cache_write",
           "web_searches", "seconds", "error", "tokens_total", "five_hour_pct", "seven_day_pct"]
now = lambda fmt="%Y%m%d-%H%M": datetime.now().strftime(fmt)  # noqa: E731
FRONTIER = RECORDS / "frontier.jsonl"
KNOWLEDGE = RECORDS / "knowledge.jsonl"
# (minutes, max_usd) per role, about twice the largest call seen so far. A role's own "minutes" and "max_usd"
# settings override these. max_call_minutes stays the ceiling. Codex reports no cost, so it gets the time limit only.
ROLE_LIMITS = {"precheck": (5, 0.20), "triage": (5, 0.20), "impact": (5, 0.50), "synth": (15, 0.30),
               "novelty1": (15, 0.80), "novelty2": (15, 0.80), "tiebreak": (15, 0.80),
               "scout": (20, 2.50), "referee_spec": (20, 2.00), "referee_judge": (20, 1.50), "builder": (30, 1.50)}
CLI = {"claude": "claude", "codex": "codex", "agy": "agy"}  # agent kind -> command
AGY_ROLES = {"scout", "novelty1", "novelty2", "tiebreak", "triage", "impact", "synth"}  # no shell: agy's sandbox cannot see Python
CAPPED: dict[str, str] = {}  # agent -> why; refreshed only before new work, so an agent cannot change in the middle of a run
LIMITED: dict[str, float] = {}  # agent -> when it refused a call because of its usage limit
IMPACT_BAR = 4  # out of 5; the scale is in roles/impact.md
IDLE_MINUTES = 8  # no output for this long: a hung download, install or test run


class Stop(Exception):
    """End the session cleanly (usage limit or budget), without blaming the idea in progress."""


class LimitReached(Stop):
    """An account refused a call. A session goes on if a fallback can take over."""

    def __init__(self, agent: str, why: str):
        super().__init__(f"{agent} {why}")
        LIMITED[agent] = time.time()


def spent(since: str) -> float:
    """USD-equivalent logged in metrics.csv since a 'YYYY-MM-DD HH:MM' stamp."""
    if not (RECORDS / "metrics.csv").exists():
        return 0.0
    return sum(float(r["cost_usd"] or 0) for r in csv.DictReader(open(RECORDS / "metrics.csv", encoding="utf-8")) if r["date"] >= since)


def latest_usage() -> dict:
    """Latest subscription usage per agent from metrics.csv: {agent: (five_hour_pct, seven_day_pct, date)}."""
    out = {}
    if (RECORDS / "metrics.csv").exists():
        for r in csv.DictReader(open(RECORDS / "metrics.csv", encoding="utf-8")):
            if r.get("five_hour_pct") or r.get("seven_day_pct"):
                out[r["agent"]] = (r.get("five_hour_pct"), r.get("seven_day_pct"), r["date"])
    return out


def over_budget(session_start: str) -> str:
    b = CFG.get("budget", {})
    if b.get("session_usd") and spent(session_start) >= b["session_usd"]:
        return f"session budget of {b['session_usd']} USD reached"
    if b.get("day_usd") and spent(now("%Y-%m-%d")) >= b["day_usd"]:
        return f"daily budget of {b['day_usd']} USD reached"
    CAPPED.clear()
    for agent, (five, seven, date) in latest_usage().items():
        for pct, key, label, hours in ((five, "five_hour_pct", "5-hour", 5), (seven, "seven_day_pct", "weekly", 7 * 24)):
            fresh = date >= (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")  # older: the window has reset
            if b.get(key) and pct and float(pct) >= b[key] and fresh:
                CAPPED[agent] = f"{agent} is at {pct}% of its {label} limit (cap {b[key]}%)"
    CAPPED.update({agent: f"{agent} reached its usage limit" for agent, t in LIMITED.items() if time.time() - t < 5 * 3600})
    return next((CAPPED[agent] for agent in usage_accounts() if agent in CAPPED), "")  # only if no fallback took over


def parse_claude(stdout: str) -> dict:
    """Read Claude's stream-json events: the final result and the latest subscription usage."""
    res, status, windows = {}, "allowed", {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "result":
            res = event
        elif event.get("type") == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            status = info.get("status", status)
            windows.update({k: v for k, v in (info.get("unifiedWindows") or {}).items()
                            if v and v.get("utilization") is not None})
            if info.get("rateLimitType") and info.get("utilization") is not None:
                windows[info["rateLimitType"]] = info
    pct = lambda name: round(100 * windows[name]["utilization"], 1) if name in windows else ""
    return {"result": res, "five": pct("five_hour"), "seven": pct("seven_day"), "status": status,
            "resets": {name: window.get("resetsAt") for name, window in windows.items()}}


def codex_usage(codex_home: str, since: float, output: str = "") -> dict:
    session = re.search(r"(?im)^session id:\s*([0-9a-f-]{36})\s*$", output)
    files = Path(codex_home).glob(f"sessions/**/*{session[1]}.jsonl" if session else "sessions/**/*.jsonl")
    recent = [(mtime, path) for path in files if (mtime := path.stat().st_mtime) >= since - 5]
    for _, path in sorted(recent, reverse=True):
        windows = {}
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") != "event_msg":
                    continue
                payload = event.get("payload") or {}
                limits = payload.get("rate_limits") or {}
                if payload.get("type") != "token_count" or limits.get("limit_id") not in (None, "codex"):
                    continue
                for key, default_minutes in (("primary", 300), ("secondary", 10080)):
                    window = limits.get(key) or {}
                    if window.get("used_percent") is not None:
                        windows[window.get("window_minutes") or default_minutes] = window
        if 300 in windows or 10080 in windows:
            return {"five": windows.get(300, {}).get("used_percent", ""),
                    "seven": windows.get(10080, {}).get("used_percent", ""),
                    "resets": {"five_hour": windows.get(300, {}).get("resets_at"),
                               "seven_day": windows.get(10080, {}).get("resets_at")}}
    return {"five": "", "seven": "", "resets": {}}


def parse_agy(stdout: str) -> dict:
    """The final result of Antigravity's stream-json events, with Claude's field names. It reports tokens but no cost."""
    res = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event") == "result":
            res = event.get("result") or {}
    us = res.get("usage") or {}
    return {"is_error": res.get("status") != "SUCCESS",
            "usage": {"input_tokens": us.get("input_tokens"), "output_tokens": us.get("output_tokens"),
                      "cache_read_input_tokens": us.get("cache_read_tokens")}}


def agy_usage(env: dict, model: str = "gemini") -> dict:
    """Subscription usage from `agy usage`, which makes no model call. Gemini and third-party models have separate limits."""
    try:
        p = subprocess.run([shutil.which("agy") or "agy", "usage", "--output-format", "json"], env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL)
        groups = json.loads(p.stdout)["command"]["data"]["groups"]
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError, TypeError):
        return {"five": "", "seven": "", "resets": {}}
    prefix = "gemini-" if model.startswith("gemini") else "3p-"
    buckets = {b["window"]: b for g in groups for b in g["buckets"] if b["id"].startswith(prefix)}
    pct = lambda w: round(100 * (1 - buckets[w].get("remaining_fraction", 0)), 1) if w in buckets else ""  # noqa: E731
    return {"five": pct("5h"), "seven": pct("weekly"),
            "resets": {name: datetime.fromisoformat(buckets[w]["reset_time"]).timestamp()
                       for name, w in (("five_hour", "5h"), ("seven_day", "weekly")) if buckets.get(w, {}).get("reset_time")}}


def role_cfg(role: str) -> dict:
    """The role's settings. If its agent is not installed or is over a usage cap, `fallback` replaces the agent:
    either an agent name, or settings such as {"agent": "claude-a", "model": "sonnet"}."""
    r, tried = dict(CFG["roles"][role]), set()
    while r["agent"] not in tried and (fallback := CFG.get("fallback", {}).get(r["agent"])):
        cli = CLI.get(CFG["agents"][r["agent"]]["kind"])
        if r["agent"] not in CAPPED and (not cli or shutil.which(cli)):
            break
        tried.add(r["agent"])
        r |= {"agent": fallback} if isinstance(fallback, str) else fallback
    return r


def usage_accounts() -> dict:
    active = {role_cfg(role)["agent"] for role in CFG["roles"]}
    return {name: agent for name, agent in CFG["agents"].items() if name in active}


def usage_text(five, seven) -> str:
    pct = lambda value: f"{float(value):g}%" if value not in ("", None) else "unavailable"
    return f"5-hour {pct(five)} | weekly {pct(seven)}"


def print_usage() -> None:
    rows = latest_usage()
    for name in usage_accounts():
        five, seven, date = rows.get(name, ("", "", ""))
        stamp = f" (last reported {date})" if date else ""
        print(f"  {name} | {usage_text(five, seven)}{stamp}", flush=True)


def add_r_to_path(env: dict[str, str]) -> None:
    path = env.get("PATH", os.defpath)
    if os.name != "nt" or shutil.which("Rscript", path=path):
        return
    import winreg

    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, r"Software\R-core\R") as key:
                install_path, _ = winreg.QueryValueEx(key, "InstallPath")
        except OSError:
            continue
        r_bin = Path(install_path) / "bin"
        if (r_bin / "Rscript.exe").is_file():
            env["PATH"] = str(r_bin) + os.pathsep + path
            return


OPENAI_COMPAT_ROLES = {"precheck": "novelty.json", "triage": "triage.json", "synth": "bundle"}


def call_openai_compat(role: str, r: dict, a: dict, cwd: Path, prompt: str, minutes: float) -> None:
    """Optional $0 local (Ollama/vLLM) or cheap-API OpenAI-compatible backend for non-tool roles."""
    target = OPENAI_COMPAT_ROLES.get(role)
    if not target:
        raise SystemExit(f"{role}: openai_compat supports only {sorted(OPENAI_COMPAT_ROLES)} (no shell/web tools)")
    files, budget = [], 40000
    for p in sorted(cwd.iterdir()):
        if p.is_file() and p.suffix in (".md", ".json") and not p.name.startswith("_") and budget > 0:
            chunk = p.read_text(encoding="utf-8", errors="replace")[:budget]
            files.append(f"### {p.name}\n\n{chunk}")
            budget -= len(chunk)
    fmt = ('Return ONLY a JSON object mapping filenames to contents, e.g. '
           '{"journal.md": "...", "links.json": [], "knowledge_ops.json": [], "merges.json": []}.'
           if target == "bundle" else f"Return ONLY valid JSON for `{target}` with no markdown fences.")
    body = {"model": r.get("model") or a.get("model") or "qwen2.5:7b",
            "messages": [{"role": "system", "content": prompt},
                         {"role": "user", "content": "\n\n".join(files) + "\n\n" + fmt}],
            "temperature": 0.2}
    headers = {"Content-Type": "application/json", "User-Agent": "rigour-openai-compat"}
    if key := os.environ.get(a.get("api_key_env", "")):
        headers["Authorization"] = f"Bearer {key}"
    url = a["base_url"].rstrip("/") + "/chat/completions"
    print(f"  [{role}: {r['agent']}/{body['model']}] in {cwd.name}", flush=True)
    t0 = time.time()
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=min(int(minutes * 60), 300)) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    (cwd / f"_{role}.log").write_text(text, encoding="utf-8")
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    parsed = json.loads(m.group(1) if m else text)
    if target == "bundle":
        for name, val in parsed.items():
            if Path(name).name == name and name.endswith((".md", ".json")):
                (cwd / name).write_text(val if isinstance(val, str) else json.dumps(val, indent=1), encoding="utf-8")
    else:
        (cwd / target).write_text(json.dumps(parsed, indent=1), encoding="utf-8")
    us = data.get("usage") or {}
    in_tok, out_tok = int(us.get("prompt_tokens") or 0), int(us.get("completion_tokens") or 0)
    cost = in_tok * float(a.get("cost_per_1m_in", 0)) / 1e6 + out_tok * float(a.get("cost_per_1m_out", 0)) / 1e6
    u = {"result": {"total_cost_usd": cost, "is_error": False,
                    "usage": {"input_tokens": in_tok, "output_tokens": out_tok}}, "five": "", "seven": ""}
    log_metrics(cwd, role, r, u, time.time() - t0)
    print(f"  [{role} complete] {r['agent']} | USD-equivalent ${cost:.4f}", flush=True)


def call(role: str, cwd: Path, task: str = "", tools: list[str] | None = None) -> None:
    """One fresh, isolated agent session in cwd. Results come back as files; cost and tokens go to metrics.csv."""
    r = role_cfg(role)
    a = CFG["agents"][r["agent"]]
    skills = "".join(f"\n\n## Skill: {s}\n\n" + (HERE / "plugin" / "skills" / s / "SKILL.md").read_text(encoding="utf-8")
                     for s in r.get("skills", []))
    prompt = (HERE / "roles" / ROLE_FILES[role]).read_text(encoding="utf-8") + skills + (f"\n\n## Task\n\n{task}" if task else "")
    limit_minutes, max_usd = ROLE_LIMITS.get(role, (60, None))
    minutes = min(r.get("minutes", limit_minutes), CFG.get("max_call_minutes", 60))
    if a["kind"] == "openai_compat":
        call_openai_compat(role, r, a, cwd, prompt, minutes)
        return
    env = {**os.environ, **{k: os.path.expanduser(v) for k, v in a.get("env", {}).items()}}
    tools = tools or ["Read", "Write", "Glob", "Grep", *WEB]
    if any(tool in R for tool in tools):
        add_r_to_path(env)
    max_usd = r.get("max_usd", max_usd)
    stdin = None
    if a["kind"] == "agy":
        # Antigravity: a separate home folder in config.json keeps your rules, skills and hooks out of the session.
        # The deny rules hold for its file tools and its terminal: a checker must not read the answers in the records.
        if role not in AGY_ROLES:
            raise SystemExit(f"{role}: agy supports only {sorted(AGY_ROLES)} (its sandbox cannot run Python)")
        private = [RECORDS / "ideas", RECORDS / "journal", RECORDS / "DIGEST.md", RECORDS / "INDEX.md", HERE / ".sealed"]
        settings = {"allowNonWorkspaceAccess": False,
                    "permissions": {"deny": [f"read_file({p.resolve().as_posix()})" for p in private]}}
        cmd = [shutil.which("agy") or "agy", "--mode", "auto", "--disable-slash-commands", "--settings", json.dumps(settings),
               "--model", r["model"], "--effort", r.get("effort", "medium"),
               "--input-format", "stream-json", "--output-format", "stream-json"]
        stdin = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    elif a["kind"] == "claude":
        # --safe-mode: no CLAUDE.md, memory, hooks or plugins. --restricted: file tools stay inside cwd.
        cmd = ["claude", "-p", "Do the task in your instructions. Work in the current folder.",
               "--append-system-prompt", prompt, "--no-session-persistence", "--safe-mode", "--restricted",
               "--permission-mode", "acceptEdits", "--output-format", "stream-json", "--verbose",
               "--model", r["model"], "--effort", r.get("effort", "medium"),
               "--tools", ",".join(sorted({t.split("(")[0] for t in tools})), "--allowed-tools", *tools]
        if r.get("fallback_model"):
            cmd += ["--fallback-model", r["fallback_model"]]
        if max_usd:
            cmd += ["--max-budget-usd", str(max_usd)]
    else:
        # Codex: these flags keep out your config, hooks, plugins and skills. Only its own CODEX_HOME in config.json keeps
        # out your AGENTS.md. Sessions are saved (no --ephemeral) because that is where Codex records its usage limits.
        # workspace-write limits writes to cwd; reads are not confined. The prompt goes in on stdin ("-").
        cmd = [shutil.which("codex") or "codex", "exec", "--skip-git-repo-check", "--ignore-rules",
               "--ignore-user-config", "--disable", "hooks", "--disable", "plugins", "-c", "skills.include_instructions=false",
               "-s", "workspace-write", "-C", str(cwd),
               "-c", 'web_search="live"' if any(t in WEB for t in tools) else 'web_search="disabled"',
               "-c", f'model_reasoning_effort="{r.get("effort", "medium")}"']
        if os.name == "nt":
            cmd += ["-c", 'windows.sandbox="unelevated"']
        if r.get("model") not in (None, "", "default"):
            cmd += ["-m", r["model"]]
        cmd.append("-")
        stdin = prompt
    print(f"  [{role}: {r['agent']}/{r['model']}] in {cwd.name}", flush=True)
    t0 = time.time()
    log = cwd / f"_{role}.log"  # written as the call runs, so a killed call still leaves its transcript
    code, out, err, killed = watch.run_watched(cmd, cwd, env, log, minutes, IDLE_MINUTES, stdin)
    if a["kind"] == "claude":
        u = parse_claude(out)
    elif a["kind"] == "agy":
        u = {"result": parse_agy(out), **agy_usage(env, r["model"])}
    else:
        u = codex_usage(env.get("CODEX_HOME") or os.path.expanduser("~/.codex"), t0, err + "\n" + out)
    log_metrics(cwd, role, r, u, time.time() - t0, out + err, error=killed)
    cost = (u.get("result") or {}).get("total_cost_usd")
    price = f"USD-equivalent ${cost:.3f}" if cost is not None else "USD-equivalent unavailable"
    print(f"  [{role} {'stopped: ' + killed if killed else 'complete'}] {r['agent']} | {usage_text(u['five'], u['seven'])} | {price}", flush=True)
    if u.get("status", "allowed") not in ("allowed", "allowed_warning"):  # warning = near the limit, still usable
        raise LimitReached(r["agent"], f"reports its usage limit as '{u['status']}' during {role}")
    if killed:
        why = f"no output for {IDLE_MINUTES} minutes" if killed == "idle" else f"over its {minutes}-minute limit"
        raise SystemExit(f"{role} ({r['agent']}) stopped: {why}; see {log}")
    # shortcut: matches the limit message text, which the CLIs may change; check _<role>.log if a stop looks wrong
    failed = code != 0 or u.get("result", {}).get("is_error")
    if failed and re.search(r"usage limit|rate limit|limit reached|quota|out of (extra )?usage", out[-2000:] + err[-2000:], re.I):
        raise LimitReached(r["agent"], f"hit a usage limit during {role}")
    if code:
        raise SystemExit(f"{role} ({r['agent']}) failed (exit {code}; a max_usd of {max_usd} can end a call early); see {log}")


def log_metrics(cwd: Path, role: str, r: dict, u: dict, seconds: float, raw: str = "", error: str = "") -> None:
    d = u.get("result") or {}
    us = d.get("usage", {})
    if d:
        vals = [d.get("total_cost_usd"), us.get("input_tokens"), us.get("output_tokens"), us.get("cache_read_input_tokens"),
                us.get("cache_creation_input_tokens"), us.get("server_tool_use", {}).get("web_search_requests"), d.get("is_error")]
        total = sum(int(us.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    else:
        vals = [""] * 7
        m = re.search(r"tokens used\s*([\d,]+)", raw)  # Codex prints its total; it reports no cost
        total = int(m.group(1).replace(",", "")) if m else ""
    run = cwd.relative_to(RUNS).parts[0] if RUNS in cwd.parents else cwd.name
    path = RECORDS / "metrics.csv"
    if path.exists() and path.read_text(encoding="utf-8").split("\n", 1)[0].strip() != ",".join(METRICS):
        old = list(csv.DictReader(open(path, encoding="utf-8")))  # files from older versions: add the new columns
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, METRICS, extrasaction="ignore")
            w.writeheader()
            w.writerows(old)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(METRICS)
        w.writerow([now("%Y-%m-%d %H:%M"), run, role, r["agent"], r["model"], *vals[:6], round(seconds), error or vals[6], total,
                    u.get("five", ""), u.get("seven", "")])


def usage(probe: bool = False) -> None:
    """Show each agent's 5-hour and weekly usage. With `now`, make one tiny call per agent for fresh numbers."""
    if probe:
        for name, a in usage_accounts().items():
            env = {**os.environ, **{k: os.path.expanduser(v) for k, v in a.get("env", {}).items()}}
            t0 = time.time()
            if a["kind"] == "claude":
                p = subprocess.run(["claude", "-p", "Reply with the single word ok.", "--model", "haiku", "--effort", "low",
                                    "--no-session-persistence", "--safe-mode", "--output-format", "stream-json", "--verbose"],
                                   env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
                u = parse_claude(p.stdout)
            elif a["kind"] == "agy":
                u = agy_usage(env)
            else:
                cmd = [shutil.which("codex") or "codex", "exec", "--skip-git-repo-check", "--ignore-rules", "-s", "read-only", "-"]
                p = subprocess.run(cmd, input="Reply with the single word ok.", env=env, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=300, cwd=HERE)
                u = codex_usage(env.get("CODEX_HOME") or os.path.expanduser("~/.codex"), t0, p.stderr + "\n" + p.stdout)
            resets = u["resets"]
            windows = ", ".join(f"{label} resets {datetime.fromtimestamp(resets[key]).strftime('%a %H:%M')}"
                                for key, label in (("five_hour", "5-hour"), ("seven_day", "weekly")) if resets.get(key))
            print(f"{name} | {usage_text(u['five'], u['seven'])}" + (f" ({windows})" if windows else ""), flush=True)
        return
    print_usage()


def read_json(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"Expected {path} but the agent did not write it")
    return json.loads(path.read_text(encoding="utf-8-sig"))  # -sig: agents on Windows can write a BOM)


def seal(folder: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and not p.name.startswith("_"):
            h.update(p.relative_to(folder).as_posix().encode() + p.read_bytes())
    return h.hexdigest()


def rebuild() -> None:
    records.build(RECORDS)


def commit(message: str) -> None:
    """Commit and push the records repo, if it is one. Plain git, so no tool attribution."""
    if not (RECORDS / ".git").exists() or not CFG.get("auto_commit", True):
        return
    subprocess.run(["git", "-c", "core.safecrlf=false", "add", "-A"], cwd=RECORDS, check=True)
    staged = subprocess.run(["git", "diff", "--cached", "--name-only", "-z"], cwd=RECORDS, capture_output=True,
                            text=True, encoding="utf-8").stdout.split("\0")
    big = [f for f in staged if f and (RECORDS / f).is_file() and (RECORDS / f).stat().st_size > watch.BIG_MB * 2**20]
    if big:  # GitHub refuses files over 100 MB, and one stuck push blocks every later one
        subprocess.run(["git", "reset", "-q", "--", *big], cwd=RECORDS, check=True)
        with open(RECORDS / ".gitignore", "a", encoding="utf-8") as f:
            f.write("".join(f"/{name}\n" for name in big))
        subprocess.run(["git", "add", ".gitignore"], cwd=RECORDS, check=True)
        print(f"  not committed, over {watch.BIG_MB} MB (now in .gitignore): {', '.join(big)}")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=RECORDS).returncode:
        subprocess.run(["git", "commit", "-q", "-m", message], cwd=RECORDS, check=True)
        subprocess.run(["git", "push", "-q"], cwd=RECORDS, check=False)


def related(ws: Path, query: str, copy_mvps: int = 0) -> None:
    """Give the agent RELATED.md (top BM25 hits, about 1,500 characters) and, optionally, copies of related earlier MVPs."""
    hits = records.search(RECORDS, query)
    # spreading activation: personalized PageRank from the idea hits over shared problems, data, repos and links
    extra = ""
    if (RECORDS / "graph.json").exists() and (RECORDS / "DIGEST.md").exists():
        top = list(dict.fromkeys(re.findall(r"ideas/([^.\s]+)\.md", hits)))
        digest = {ln.split(" | ")[0]: ln for ln in (RECORDS / "DIGEST.md").read_text(encoding="utf-8").splitlines() if " | " in ln}
        act = memory.ppr(json.loads((RECORDS / "graph.json").read_text(encoding="utf-8")),
                         {i: 1 / (n + 1) for n, i in enumerate(top)}) if top else {}
        linked = [i for i, _ in sorted(act.items(), key=lambda kv: -kv[1]) if i in digest and i not in top][:5]
        extra = "".join(f"- linked: {digest[i][:240]}\n" for i in linked)
    (ws / "RELATED.md").write_text("# Related earlier records\n\n" + (hits or "None found.\n") + extra, encoding="utf-8")
    for n, run in enumerate(dict.fromkeys(re.findall(r"runs/([^/\s]+)/", hits))):
        if n >= copy_mvps:
            break
        src = RUNS / run / "mvp"
        if src.exists():
            dst = ws / "related" / run
            dst.mkdir(parents=True, exist_ok=True)
            if (src / "REPORT.md").is_file():
                shutil.copy2(src / "REPORT.md", dst / "REPORT.md")
            files = sorted(p.relative_to(src).as_posix() for p in src.rglob("*")
                           if p.is_file() and "__pycache__" not in p.parts and not p.name.startswith("_"))
            (dst / "FILES.txt").write_text("\n".join(files) + "\n", encoding="utf-8")


def knowledge_pack(ws: Path, role: str, text: str) -> None:
    """KNOWLEDGE.md: the strongest claims for this role, at most about 1,200 characters."""
    claims = memory.pack(memory.read_jsonl(KNOWLEDGE), role, text)
    if claims:
        (ws / "KNOWLEDGE.md").write_text("# Lessons from earlier runs\n\n" + claims, encoding="utf-8")


def read_optional(path: Path, default):
    """An agent's optional JSON output. Missing or malformed files give the default."""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def update_knowledge(ops, log_dir: Path | None = None) -> None:
    claims, rejected = memory.apply_ops(memory.read_jsonl(KNOWLEDGE), ops, lambda r: (RUNS / r).is_dir())
    if claims:
        memory.write_jsonl(KNOWLEDGE, claims)
    if rejected and log_dir:
        (log_dir / "knowledge_rejected.json").write_text(json.dumps(rejected, indent=1), encoding="utf-8")


def precheck(run: Path, idea_text: str) -> dict | None:
    """Free API search (no LLM), then one cheap call that judges the hits. None if turned off or nothing found."""
    if "precheck" not in CFG["roles"]:
        return None
    title = re.search(r"^(?:title: |# )(.*)$", idea_text, re.M)
    opts = CFG.get("prior_art", {})
    hits = search.search(title.group(1) if title else idea_text[:200], opts.get("sources"), opts.get("per_source", 5))
    print(f"   precheck: {len(hits)} hits from the search APIs")
    if not hits:
        return None
    ws = run / "precheck"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "idea.md").write_text(idea_text, encoding="utf-8")
    (ws / "hits.json").write_text(json.dumps(hits, indent=1), encoding="utf-8")
    shutil.copy(HERE / "search.py", ws)  # the agent reruns the free search with better queries; no paid web search
    call("precheck", ws, tools=["Read", "Write", f"{SHELL}(py search.py *)", f"{SHELL}(python search.py *)"])
    return read_json(ws / "novelty.json")


def found(check: dict | None) -> bool:
    """A check that says 'exists' and names a matching source with a URL."""
    return bool(check) and check.get("verdict") == "exists" and any(
        c.get("matches") and c.get("url") for c in check.get("closest", []))


def novelty(run: Path, idea_text: str, roles=("novelty1", "novelty2"), task: str = "") -> dict:
    def one(role: str) -> tuple[str, dict]:
        ws = run / f"novelty-{role}"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "idea.md").write_text(idea_text, encoding="utf-8")
        if (run / "precheck" / "hits.json").exists():  # a head start from the free search
            shutil.copy(run / "precheck" / "hits.json", ws)
        call(role, ws, task=task)
        return role, read_json(ws / "novelty.json")
    if len(roles) <= 1:
        return dict([one(roles[0])]) if roles else {}
    with ThreadPoolExecutor(max_workers=len(roles)) as pool:
        return dict(pool.map(one, roles))


def check_independence() -> None:
    """Every role is always a separate, fresh, isolated session. `independence` can demand more: a different model or account.
    Raises Stop, not SystemExit: a fallback can cause this, and that must not park the idea."""
    level = CFG.get("independence", "session")
    b, j = role_cfg("builder"), role_cfg("referee_judge")
    if level == "account" and b["agent"] == j["agent"]:
        raise Stop("independence=account: builder and referee must use different accounts")
    if level == "model" and (b["agent"], b["model"]) == (j["agent"], j["model"]):
        raise Stop("independence=model: builder and referee must differ in model or account")


def run_idea(idea_id: str) -> Path:
    idea = (RECORDS / "ideas" / f"{idea_id}.md").read_text(encoding="utf-8")
    track = track_of(idea)
    check_independence()
    run = RUNS / f"{now()}-{idea_id}"
    run.mkdir(parents=True)

    nov = {}
    if track in ADOPT:  # novelty does not gate an adoption track, and the scout already searched prior art
        print(f"1/5 novelty: skipped, {track} is an adoption track")
    else:
        pre = precheck(run, idea)
        if found(pre):
            return record(idea_id, run, {"verdict": "exists", "novelty": {"precheck": pre}})
        cascade = CFG.get("novelty_cascade_confidence", 0.85)
        if cascade is not None:
            print(f"1/5 novelty: check 1 on {idea_id} (cascade at confidence >= {cascade})")
            nov = novelty(run, idea, ("novelty1",))
            n1 = nov["novelty1"]
            if found(n1) and float(n1.get("confidence") or 0) >= float(cascade):
                return record(idea_id, run, {"verdict": "exists", "novelty": nov})
            print(f"1/5 novelty: check 2 on {idea_id}")
            nov.update(novelty(run, idea, ("novelty2",)))
        else:
            print(f"1/5 novelty: two independent checks on {idea_id}")
            nov = novelty(run, idea)
        verdicts = {v["verdict"] for v in nov.values()}
        decisive = list(nov.values())
        if len(verdicts) > 1:
            print("    the checks disagree: tie-break")
            task = ("Assess both earlier checks below. Open the decisive sources yourself. "
                    "Explain which core feature they already deliver and what gap remains.\n"
                    + json.dumps(nov, indent=2))
            nov.update(novelty(run, idea, ("tiebreak",), task=task))
            decisive = [nov["tiebreak"]]
        verdict = decisive[0]["verdict"]
        matches = [hit for check in decisive for hit in check.get("closest", [])
                   if hit.get("matches") and hit.get("url")]
        if verdict == "exists" and matches:
            return record(idea_id, run, {"verdict": "exists", "novelty": nov})
        if verdict != "novel":
            return record(idea_id, run, {"verdict": "review", "novelty": nov,
                                         "lessons": "Review the cited prior art before building or dropping this idea."})

    if "triage" in CFG["roles"]:  # one cheap call before the referee and builder, the expensive steps
        print("   triage: is it worth a build?")
        ws = run / "triage"
        ws.mkdir()
        (ws / "idea.md").write_text(idea, encoding="utf-8")
        (ws / "novelty.json").write_text(json.dumps(nov, indent=1), encoding="utf-8")
        write_context(ws, track)
        knowledge_pack(ws, "triage", idea)
        call("triage", ws, tools=["Read", "Write"])
        t = read_json(ws / "triage.json")
        try:  # the forecast that the run's outcome is scored against
            (run / "prediction.json").write_text(json.dumps({"p_works": float(t["p_works"]), "predicted": memory.predicted(t)}),
                                                 encoding="utf-8")
        except (KeyError, TypeError, ValueError):
            pass
        if not t.get("build"):
            return record(idea_id, run, {"verdict": "skip", "novelty": nov, "lessons": f"Triage: {t.get('reason', '')}"})

    print("2/5 referee writes criteria and sealed tests")
    spec = HERE / ".sealed" / run.name  # outside the records tree; the builder's file tools cannot reach it
    spec.mkdir(parents=True)
    (spec / "idea.md").write_text(idea, encoding="utf-8")
    write_context(spec, track)
    related(spec, idea)
    knowledge_pack(spec, "referee", idea)
    call("referee_spec", spec, tools=["Read", "Write", "Edit", "Glob", "Grep", *WEB, *PY, *R])
    criteria = (spec / "criteria.md").read_text(encoding="utf-8")
    if criteria.startswith("UNTESTABLE"):
        return record(idea_id, run, {"verdict": "untestable", "novelty": nov, "evidence": [criteria]})
    sealed = seal(spec)

    print("3/5 builder makes the MVP without seeing the tests")
    mvp = run / "mvp"
    mvp.mkdir()
    (mvp / "idea.md").write_text(idea, encoding="utf-8")
    (mvp / "criteria.md").write_text(criteria, encoding="utf-8")
    related(mvp, idea, copy_mvps=2)
    knowledge_pack(mvp, "builder", idea)
    call("builder", mvp, tools=["Read", "Write", "Edit", "Glob", "Grep", *WEB, *PY])

    return judge_mvp(idea_id, run, spec, mvp, sealed, nov)


def advance(idea_id: str, step: dict | None = None) -> Path:
    """Take an idea one step further from its latest works or partial run. Without a step, repair the reported defects.
    Every earlier sealed test stays, so a step cannot lose what earlier runs proved."""
    if Path(idea_id).name != idea_id:
        raise SystemExit("Use an idea ID from the records.")
    path = RECORDS / "ideas" / f"{idea_id}.md"
    if not path.is_file():
        raise SystemExit(f"Unknown idea: {idea_id}")
    idea = path.read_text(encoding="utf-8")
    history = re.findall(r"^- \d{4}-\d{2}-\d{2}: run `([^/\\`]+)`:", idea, re.M)
    previous = next((RUNS / h for h in reversed(history) if (RUNS / h / "referee").is_dir()
                     and read_optional(RUNS / h / "result.json", {}).get("verdict") in ("works", "partial")), None)
    if not previous:
        raise SystemExit(f"No works or partial run with sealed tests for {idea_id}")
    result = read_json(previous / "result.json")
    check_independence()
    run = RUNS / f"{now()}-{'step' if step else 'repair'}-{uuid4().hex[:8]}-{idea_id}"
    run.mkdir()
    spec = HERE / ".sealed" / run.name
    shutil.copytree(previous / "referee", spec)
    index = 1
    while (spec / "tests" / f"test_step_{index}.py").exists() or (spec / "tests" / f"test_repair_{index}.py").exists():
        index += 1
    regression = spec.with_name(f"{run.name}-regressions")
    regression.mkdir()
    shutil.copy2(spec / "criteria.md", regression / "criteria.md")
    shutil.copy2(spec / "idea.md", regression / "idea.md")
    (regression / "RELATED.md").write_text("\n".join(result.get("evidence", []) + [result.get("lessons", "")]),
                                           encoding="utf-8")
    if step:
        task = ("This is a next-step test plan. Keep the existing acceptance criteria and tests. "
                f"The next step: {step['step']}\n"
                "Write criteria_step.md: numbered, checkable statements for this step only. The builder sees this file. "
                "Write tests/test_repair.py with tests for this step only. RELATED.md holds the prior verdict. "
                "Import the MVP from the sibling mvp directory of the judge workspace. Check real results with known answers.")
    else:
        task = ("This is a repair test plan. Keep the existing acceptance criteria. Use RELATED.md for the prior verdict. "
                "Write only tests/test_repair.py covering concrete failures from that verdict. "
                "Import the MVP from the sibling mvp directory of the judge workspace. "
                "Cover defects with known answers. Leave broader product work for later.")
    call("referee_spec", regression, task=task, tools=["Read", "Write", "Edit", "Glob", "Grep", *PY, *R])
    tests = regression / "tests" / "test_repair.py"
    if not tests.is_file() or not tests.stat().st_size:
        raise SystemExit("The referee did not produce repair tests.")
    shutil.copy2(tests, spec / "tests" / f"test_{'step' if step else 'repair'}_{index}.py")
    step_criteria = (regression / "criteria_step.md").read_text(encoding="utf-8") if (regression / "criteria_step.md").exists() else ""
    if step:
        with open(spec / "criteria.md", "a", encoding="utf-8") as f:
            f.write(f"\n\n## Step {index}: {step['step']}\n\n{step_criteria}\n")
    sealed = seal(spec)

    mvp = run / "mvp"
    shutil.copytree(previous / "mvp", mvp, ignore=watch.skip_big)
    shutil.copy2(spec / "criteria.md", mvp / "criteria.md")
    knowledge_pack(mvp, "builder", idea)
    if step:
        (mvp / "REPAIR.md").write_text(f"# Next step\n\n{step['step']}\n\n## Criteria for this step\n\n{step_criteria}\n\n"
                                       f"## The referee's feedback on the last run\n\n{result.get('lessons', '')}\n", encoding="utf-8")
        builder_task = ("Extend the existing MVP in place. Read REPAIR.md: the next step, its criteria and the referee's last "
                        "feedback. Keep everything that already works, because the earlier tests still run. Update REPORT.md.")
    else:
        (mvp / "REPAIR.md").write_text(result.get("lessons", ""), encoding="utf-8")
        builder_task = ("Repair the existing MVP in place. Read REPAIR.md for the referee's feedback. "
                        "Fix the defects within the original acceptance criteria and update REPORT.md.")
    call("builder", mvp, task=builder_task, tools=["Read", "Write", "Edit", "Glob", "Grep", *PY])
    return judge_mvp(idea_id, run, spec, mvp, sealed, result.get("novelty", {}), previous.name)


def judge_mvp(idea_id: str, run: Path, spec: Path, mvp: Path, sealed: str,
              novelty_checks: dict, previous: str | None = None) -> Path:
    print("4/5 referee checks the seal, runs its tests and judges")
    if seal(spec) != sealed:
        raise SystemExit("The referee's sealed tests changed during the build. Run stopped.")
    judge = run / "judge"
    shutil.copytree(spec, judge)
    shutil.copytree(spec, run / "referee")
    shutil.copytree(mvp, judge / "mvp", ignore=watch.skip_big)
    if (judge / "tests").is_dir():  # run pytest in Python first so Opus does not burn turns running it
        try:
            p = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "tests", "-q"],
                               cwd=judge, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
            report = f"exit_code: {p.returncode}\n\n{p.stdout}\n{p.stderr}".strip() + "\n"
        except subprocess.TimeoutExpired as e:
            report = f"exit_code: timeout (120s)\n\n{e.stdout or ''}\n{e.stderr or ''}".strip() + "\n"
        (judge / "pytest_report.txt").write_text(report, encoding="utf-8")
    call("referee_judge", judge, tools=["Read", "Write", "Glob", "Grep", *PY, *R])
    v = read_json(judge / "verdict.json")
    claims = v.get("claims") if isinstance(v.get("claims"), dict) else {}
    ids = lambda key: [i for i in claims.get(key) or [] if isinstance(i, str)] if isinstance(claims.get(key), list) else []  # noqa: E731
    update_knowledge([{"op": "support", "id": i, "evidence": [run.name]} for i in ids("held")]
                     + [{"op": "contra", "id": i, "evidence": [run.name]} for i in ids("failed")])
    v.update(novelty=novelty_checks, builder=role_cfg("builder")["agent"], referee=role_cfg("referee_judge")["agent"], seal=sealed)
    if previous:
        v["previous_run"] = previous
    print("5/5 record")
    return record(idea_id, run, v)


def record(idea_id: str, run: Path, v: dict) -> Path:
    (run / "result.json").write_text(json.dumps(dict(v, idea_id=idea_id), indent=1), encoding="utf-8")
    nov = ", ".join(f"{a}: {n['verdict']}" for a, n in v.get("novelty", {}).items())
    tests = f", tests {v['tests_passed']}/{v['tests_total']}, reproduced {v['reproduced']}" if "tests_total" in v else ""
    line = f"- {now('%Y-%m-%d')}: run `{run.name}`: {v['verdict']}{tests}. Novelty ({nov}). {v.get('lessons', '')}".rstrip() + "\n"
    path = RECORDS / "ideas" / f"{idea_id}.md"
    text = re.sub(r"^updated: .*$", f"updated: {now('%Y-%m-%d')}", path.read_text(encoding="utf-8"), count=1, flags=re.M)
    status = {"works": "prototype", "exists": "dropped", "review": "parked", "error": "parked", "skip": "parked"}.get(v["verdict"])
    if v["verdict"] == "error" and not re.search(r"^status: idea", text, re.M):
        status = None  # a failed step must not park an idea that already has a working prototype
    if status:
        text = re.sub(r"^status: .*$", f"status: {status}", text, count=1, flags=re.M)
    path.write_text(text.rstrip("\n") + "\n" + line, encoding="utf-8")
    if (run / "prediction.json").exists():
        memory.log_prediction(RECORDS / "predictions.csv", run.name, idea_id, read_optional(run / "prediction.json", {}), v)
    if v["verdict"] in ("works", "partial"):
        memory.add_steps(FRONTIER, idea_id, run.name, v.get("next_steps"))
    rebuild()
    commit(f"{idea_id}: {v['verdict']}")
    print(line.strip())
    return run


def word_counts(idea_text: str) -> Counter:
    """Content-word counts of an idea's title and problem, for TF-IDF duplicate detection."""
    title = re.search(r"^title: (.*)$", idea_text, re.M)
    problem = idea_text.split("## Problem", 1)[1].split("\n## ", 1)[0] if "## Problem" in idea_text else ""
    return Counter(w for w in re.findall(r"[a-z0-9]+", ((title.group(1) if title else "") + " " + problem).lower()) if len(w) > 3)


def words(idea_text: str) -> set[str]:
    """Content words of an idea's title and problem."""
    return set(word_counts(idea_text))


def near_duplicate(idea_text: str, threshold: float | None = None) -> str | None:
    """The existing idea with highest TF-IDF cosine similarity, if it reaches threshold. No LLM."""
    threshold = CFG.get("duplicate_threshold", 0.45) if threshold is None else threshold
    mine = word_counts(idea_text)
    if not mine:
        return None
    docs = [(p.stem, word_counts(p.read_text(encoding="utf-8"))) for p in (RECORDS / "ideas").glob("*.md")]
    docs = [(name, c) for name, c in docs if c]
    if not docs:
        return None
    n_docs = len(docs) + 1
    df = Counter(w for _, c in docs for w in c)
    df.update(mine.keys())
    idf = {w: math.log((n_docs + 1) / (cnt + 1)) + 1.0 for w, cnt in df.items()}
    norm = lambda v: math.sqrt(sum((c * idf[w]) ** 2 for w, c in v.items()))  # noqa: E731
    mine_norm = norm(mine)
    best = (0.0, None)
    for name, other in docs:
        dot = sum(mine[w] * other[w] * idf[w] ** 2 for w in mine.keys() & other.keys())
        denom = mine_norm * norm(other)
        if denom:
            best = max(best, (dot / denom, name), key=lambda b: b[0])
    return best[1] if best[0] >= threshold else None


def add_ideas(folder: Path, tag: str | None = None) -> list[str]:
    added = []
    for p in sorted(folder.glob("*.md")):
        if (RECORDS / "ideas" / p.name).exists():
            print(f"  skip {p.name}: already in the records")
            continue
        text = p.read_text(encoding="utf-8")
        if tag:  # e.g. "evolved", so stats can compare evolved ideas with fresh ones
            text = re.sub(r"^tags: \[(.*)\]", lambda m: f"tags: [{m.group(1) + ', ' if m.group(1).strip() else ''}{tag}]",
                          text, count=1, flags=re.M)
        dup = near_duplicate(text) if re.search(r"^status: idea", text, re.M) else None
        if dup:  # caught before any agent spends on it
            print(f"  {p.stem}: near-duplicate of {dup}, recorded as dropped")
            text = re.sub(r"^status: .*$", "status: dropped", text, count=1, flags=re.M)
            text = text.rstrip("\n") + f"\n- {now('%Y-%m-%d')}: dropped before testing, near-duplicate of `{dup}`.\n"
        (RECORDS / "ideas" / p.name).write_text(text, encoding="utf-8")
        added.append(p.stem)
    return added


def tracks() -> list[str]:
    """Track names, from `## Track: <name>` headings in CONTEXT.md."""
    ctx = RECORDS / "CONTEXT.md"
    return [t.lower() for t in re.findall(r"^## Track: (\S+)", ctx.read_text(encoding="utf-8"), re.M)] if ctx.exists() else []


def split_track(text: str) -> tuple[str | None, str]:
    """'work', 'Work idea' or 'portfolio ideas about X' -> (track, rest of the topic)."""
    words = text.split()
    if not words or words[0].lower() not in tracks():
        return None, text
    rest = words[1:]
    if rest and rest[0].lower() in ("idea", "ideas"):
        rest = rest[1:]
    if rest and rest[0].lower() in ("about", "on", "for"):
        rest = rest[1:]
    return words[0].lower(), " ".join(rest)


def track_of(idea_text: str) -> str | None:
    m = re.search(r"^tags: \[(.*)\]", idea_text, re.M)
    tags = {t.strip().lower() for t in m.group(1).split(",")} if m else set()
    return next((t for t in tracks() if t in tags), None)


def write_context(ws: Path, track: str | None) -> None:
    """Copy CONTEXT.md with the shared sections and only the chosen track's section (all tracks if None)."""
    ctx = RECORDS / "CONTEXT.md"
    if not ctx.exists():
        return
    parts = re.split(r"(?m)^(?=## )", ctx.read_text(encoding="utf-8"))
    head = lambda p: p.split("\n", 1)[0].strip().lower()  # noqa: E731
    keep = [p for p in parts if track is None or not head(p).startswith("## track: ") or head(p) == f"## track: {track}"]
    (ws / "CONTEXT.md").write_text("".join(keep), encoding="utf-8")


def parents_for(track: str | None) -> list[str]:
    """Parent ideas for an evolve scout: elites (best latest reward per track and problem), sampled by reward."""
    niche = {}
    for p in (RECORDS / "ideas").glob("*.md"):
        try:
            meta = records.parse(p)
        except ValueError:
            continue
        t = track_of(p.read_text(encoding="utf-8"))
        if meta["status"] not in ("dropped", "parked") and (track is None or t == track):
            niche[p.stem] = (t, (meta["problems"] or [""])[0])
    return memory.sample_parents(memory.elites(niche, memory.history(RUNS)))


def impact(run: Path, idea_text: str) -> dict:
    """Would anyone care if this worked? One call, before any search or build."""
    ws = run / "impact"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "idea.md").write_text(idea_text, encoding="utf-8")
    write_context(ws, track_of(idea_text))
    call("impact", ws, tools=["Read", "Write"])
    return read_json(ws / "impact.json")


def drop_minor(ids: list[str]) -> list[str]:
    """Park the ideas that score below the impact bar. Returns the rest."""
    if "impact" not in CFG["roles"]:
        return ids
    kept = []
    for i in ids:
        run = RUNS / f"{now()}-{i}"
        try:
            res = impact(run, (RECORDS / "ideas" / f"{i}.md").read_text(encoding="utf-8"))
            score = float(res["score"])
        except (SystemExit, KeyError, TypeError, ValueError) as e:  # a broken check must not lose an idea
            print(f"  impact check failed for {i}, so it stays in the queue: {e}")
            kept.append(i)
            continue
        if score >= IMPACT_BAR:
            print(f"  impact {score:g}/5: {i}")
            kept.append(i)
        else:
            record(i, run, {"verdict": "skip", "impact": res,
                            "lessons": f"Impact {score:g}/5: {res.get('reason', '')} Objection: {res.get('objection', '')}"})
    return kept


def scout(topic: str, track: str | None = None) -> list[str]:
    # every second scout call evolves the best earlier ideas (crossover and mutation), the others start fresh
    odd = len(list(RUNS.glob("????????-????-scout*"))) % 2  # not "*-scout*": idea names can contain "scout"
    parents = parents_for(track) if odd and track in CFG.get("evolve_tracks", [track]) else []
    evolve = len(parents) >= 2
    ws = RUNS / (f"{now()}-scout" + ("-evolve" if evolve else "") + (f"-{track}" if track else ""))
    (ws / "out").mkdir(parents=True)
    if evolve:
        (ws / "parents").mkdir()
        for pid in parents:
            shutil.copy(RECORDS / "ideas" / f"{pid}.md", ws / "parents")
    for f in ("DIGEST.md", "TEMPLATE.md"):
        if (RECORDS / f).exists():
            shutil.copy(RECORDS / f, ws)
    write_context(ws, track)
    if track:
        task = (f"Track: {track}. Generate ideas only for the 'Track: {track}' section of CONTEXT.md, and put `{track}` "
                f"in each idea's tags." + (f" Topic: {topic}" if topic else ""))
    else:
        task = (topic or "Use the topics in CONTEXT.md.") + (
            f" Put the matching track name ({', '.join(tracks())}) in each idea's tags." if tracks() else "")
    adopt = sorted({track} & ADOPT if track else ADOPT & set(tracks()))
    if adopt:
        task += (f"\nFor {', '.join(adopt)} ideas novelty is optional. Use the search steps in the vetted-idea-generation "
                 "skill, then apply that track's adoption criteria in CONTEXT.md when deciding what survives. "
                 "An existing tool or method can support a proposal with a useful, testable adoption plan.")
    task += f"\nWrite at most {CFG.get('scout_survivors', 3)} survivors. None is a good answer: do not lower the bar to fill the list."
    if evolve:
        task += ("\nEvolve mode. `parents/` holds the best earlier ideas, with their run results in Progress. "
                 "Try a crossover that combines two parents, a mutation that changes one thing about "
                 "one parent (its user, its data or its method), and a fresh idea. Keep only those that clear the bar. List each child's parents in `related`.")
    related(ws, task)
    knowledge_pack(ws, "scout", task)
    call("scout", ws, task=task)
    added = add_ideas(ws / "out", tag="evolved" if evolve else None)
    rebuild()
    commit(f"scout: {len(added)} ideas")
    print(f"added {len(added)} ideas: {', '.join(added)}")
    queued = set(untested())  # the scout also writes the ideas it dropped: nothing to score there
    return drop_minor([i for i in added if i in queued])


CALIBRATION_FIELDS = ["date", "canary", "agent", "verdict", "caught", "confidence", "kind"]


def dropped_ideas() -> list[Path]:
    """Dropped ideas that a run found to exist already. Others were dropped for cost, data or overlap: "novel" is right there."""
    return [p for p in (RECORDS / "ideas").glob("*.md") if re.search(r"^status: dropped$", text := p.read_text(encoding="utf-8"), re.M)
            and re.search(r"^- \d{4}-\d{2}-\d{2}: run `[^`]+`: exists\b", text, re.M)]


def novel_ideas() -> list[Path]:
    """Known-novel ideas (prototype or in-use, outside adoption tracks) for negative canary checks."""
    out = []
    for p in (RECORDS / "ideas").glob("*.md"):
        text = p.read_text(encoding="utf-8")
        if re.search(r"^status: (prototype|in-use)$", text, re.M) and track_of(text) not in ADOPT:
            out.append(p)
    return out


def canary(n: int = 1, roles=("novelty1", "novelty2"), candidates: list[Path] | None = None,
           include_negative: bool = True) -> list[Path]:
    dropped = dropped_ideas() if candidates is None else candidates
    pos = random.sample(dropped, min(n, len(dropped)))
    neg = random.sample(novel_ideas(), 1) if include_negative and novel_ideas() else []
    selected = [(p, "positive") for p in pos] + [(p, "negative") for p in neg]
    if not selected:
        print("No eligible ideas for calibration.")
        return []
    log = RECORDS / "calibration.csv"
    if log.exists() and log.read_text(encoding="utf-8").split("\n", 1)[0].strip() != ",".join(CALIBRATION_FIELDS):
        old = list(csv.DictReader(open(log, encoding="utf-8")))
        for row in old:
            row.setdefault("kind", "positive")
        with open(log, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, CALIBRATION_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(old)
    new = not log.exists()
    with open(log, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(CALIBRATION_FIELDS)
        for p, kind in selected:
            text = p.read_text(encoding="utf-8")
            title = re.search(r"^title: (.*)$", text, re.M).group(1)
            problem = text.split("## Problem", 1)[1].split("##", 1)[0].strip() if "## Problem" in text else ""
            blind = f"# {title}\n\n{problem}\n"  # no status, prior art or lessons: the agent must find them
            run = RUNS / f"{now()}-canary-{p.stem}"
            pre = precheck(run, blind)
            if pre:  # the cheap tier gets a catch rate too
                agent = f"precheck/{role_cfg('precheck')['model']}"
                ok = found(pre) if kind == "positive" else not found(pre)
                w.writerow([now("%Y-%m-%d"), p.stem, agent, pre["verdict"], ok, pre.get("confidence"), kind])
                print(f"  {p.stem} ({kind}) / {agent}: {pre['verdict']}")
            for role, res in novelty(run, blind, roles).items():
                agent = f"{role_cfg(role)['agent']}/{role_cfg(role)['model']}"
                ok = (res["verdict"] == "exists") if kind == "positive" else (res["verdict"] != "exists")
                w.writerow([now("%Y-%m-%d"), p.stem, agent, res["verdict"], ok, res.get("confidence"), kind])
                print(f"  {p.stem} ({kind}) / {agent}: {res['verdict']}")
    commit(f"canary x{len(selected)}")
    return pos


def calibration() -> None:
    rows = list(csv.DictReader(open(RECORDS / "calibration.csv", encoding="utf-8")))
    for agent in sorted({r["agent"] for r in rows}):
        mine = [r for r in rows if r["agent"] == agent]
        pos = [r for r in mine if (r.get("kind") or "positive") == "positive"]
        neg = [r for r in mine if r.get("kind") == "negative"]
        pos_s = f"existing caught {sum(r['caught'] == 'True' for r in pos)}/{len(pos)}" if pos else "existing -"
        neg_s = f", novel spared {sum(r['caught'] == 'True' for r in neg)}/{len(neg)}" if neg else ""
        print(f"{agent}: {pos_s}{neg_s}")


def untested(track: str | None = None) -> list[str]:
    """Ideas with status 'idea', no run yet and (if given) the track's tag, oldest first."""
    out = []
    for p in sorted((RECORDS / "ideas").glob("*.md"), key=lambda p: p.stat().st_mtime):
        text = p.read_text(encoding="utf-8")
        if (re.search(r"^status: idea\s*(#.*)?$", text, re.M) and not re.search(r"run `\d{8}-\d{4}-", text)
                and (track is None or track_of(text) == track)):
            out.append(p.stem)
    return out


def open_steps(track: str | None) -> list[dict]:
    """Open frontier items whose idea still exists, is not dropped and (if given) belongs to the track."""
    out = []
    for s in memory.read_jsonl(FRONTIER):
        path = RECORDS / "ideas" / f"{s['idea']}.md"
        if s["status"] != "open" or not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        if not re.search(r"^status: dropped", text, re.M) and (track is None or track_of(text) == track):
            out.append(s)
    return out


def mark_plateau(idea_id: str) -> None:
    memory.close_steps(FRONTIER, "plateau", idea=idea_id)
    path = RECORDS / "ideas" / f"{idea_id}.md"
    path.write_text(path.read_text(encoding="utf-8").rstrip("\n") + f"\n- {now('%Y-%m-%d')}: plateau: the last two steps "
                    "did not raise the reward. Ready for a human decision.\n", encoding="utf-8")
    print(f"   {idea_id}: plateau, open steps closed")


def session(topic: str = "", cycles: int | None = None, minutes: float | None = None) -> None:
    """The unattended loop. A new idea starts only before the deadline; the one in progress always finishes."""
    track, topic = split_track(topic)
    print(f"Track: {track or 'all'}" + (f", topic: {topic}" if topic else ""))
    start = datetime.now()
    stamp = start.strftime("%Y-%m-%d %H:%M")
    deadline = time.time() + 60 * minutes if minutes else float("inf")
    go = lambda: time.time() < deadline and not over_budget(stamp)  # noqa: E731  checked before anything new starts
    rebuild()  # orient: fresh digest and search index before any agent runs
    canary_pool = dropped_ideas()
    steps_done: Counter = Counter()  # advance steps per idea this session, so one idea cannot take the whole night
    c = empty = 0
    try:
        while go() and (cycles is None or c < cycles):
            c += 1
            try:
                print(f"=== cycle {c}" + (f", {round((deadline - time.time()) / 60)} min left" if minutes else "")
                      + f", ${spent(stamp):.2f} Claude USD-equivalent so far", flush=True)
                print_usage()
                if c % 3 == 0:
                    for case in canary(candidates=canary_pool):
                        canary_pool.remove(case)
                queue = untested(track)
                if len(queue) < 2 and go():
                    scout(topic, track)
                    queue = untested(track)
                hist = memory.history(RUNS)
                items = [{"id": i, "idea": i, "kind": "test"} for i in queue]
                items += [s for s in open_steps(track) if steps_done[s["idea"]] < memory.MAX_STEPS_PER_SESSION]
                if not go():
                    break
                if not items:
                    empty += 1
                    if empty == 3:
                        print("Three scouts in a row found nothing worth a build.")
                        break
                    continue
                empty = 0
                item = memory.choose(items, hist, sum(len(memory.judged(hist, i)) for i in hist))
                print(f"   next: {item['id']} ({item['kind']})" + (f": {item['step'][:120]}" if item["kind"] != "test" else ""))
                try:
                    if item["kind"] == "test":
                        run_idea(item["idea"])
                    else:
                        steps_done[item["idea"]] += 1
                        done = advance(item["idea"], item)
                        memory.close_steps(FRONTIER, "done", item_id=item["id"], run=done.name,
                                           value=memory.reward(read_json(done / "result.json")))
                        if memory.plateau(memory.history(RUNS), item["idea"]):
                            mark_plateau(item["idea"])
                except (SystemExit, subprocess.TimeoutExpired) as e:  # one failed run must not stop the night
                    print(f"  run failed: {e}")
                    failed = RUNS / f"{now()}-{item['idea']}-error"
                    failed.mkdir(parents=True, exist_ok=True)
                    record(item["idea"], failed, {"verdict": "error", "lessons": f"Run error: {e}"})
                    if item["kind"] != "test":  # not retried automatically: a human looks at the log first
                        memory.close_steps(FRONTIER, "error", item_id=item["id"], run=failed.name)
            except LimitReached as e:
                if over_budget(stamp):  # no fallback left
                    raise
                print(f"  {e}. Its fallback takes over; interrupted work starts again.", flush=True)
                time.sleep(60)  # run folders are named by the minute, so a retry needs a new one
    except Stop as e:
        print(f"Stopping early: {e}. The idea in progress stays untested and goes first next time.")
        write_session_report(start)
        commit(f"session stopped: {e}")
        return  # no synthesis call when the account is out of usage
    print(f"Session ends: {over_budget(stamp) or 'time or cycles used up'}")
    write_session_report(start)
    commit("session report")  # before the synthesis, which can fail
    if CFG.get("auto_synthesis", False):
        synthesise(start)


def write_session_report(since: datetime) -> None:
    report = RECORDS / "journal" / f"{now('%Y-%m-%d-%H%M%S')}-session.md"
    report.parent.mkdir(exist_ok=True)
    summary = tonight_summary(since)
    report.write_text("# Session report\n\n" + summary, encoding="utf-8")
    print(summary, end="", flush=True)
    print(f"Session report: {report}", flush=True)


def tonight_summary(since: datetime) -> str:
    out = []
    for f in sorted(RUNS.glob("*/result.json")):
        if datetime.fromtimestamp(f.stat().st_mtime) < since:
            continue
        v = json.loads(f.read_text(encoding="utf-8"))
        nov = ", ".join(f"{role}={check['verdict']}" for role, check in v.get("novelty", {}).items())
        out.append(f"- {f.parent.name}: **{v['verdict']}** ([result](../runs/{f.parent.name}/result.json))")
        if "tests_total" in v:
            out.append(f"  - Tests {v['tests_passed']}/{v['tests_total']}. Reproduced: {v.get('reproduced')}.")
        if nov:
            out.append(f"  - Novelty: {nov}.")
        for evidence in v.get("evidence", []):
            out.append(f"  - {evidence}")
        checks = v.get("novelty", {})
        if "tiebreak" in checks:
            checks = {"tiebreak": checks["tiebreak"]}
        for check in checks.values():
            for hit in check.get("closest", []):
                if hit.get("matches") and hit.get("url") and check["verdict"] == "exists":
                    item = f"  - Prior art: {hit['name']} ({hit['url']}) matches {hit['matches']}"
                    if item not in out:
                        out.append(item)
        if v.get("lessons"):
            out.append(f"  - {v['lessons']}")
        if v["verdict"] == "partial":
            idea_id = v.get("idea_id") or f.parent.name.split("-", 2)[2]
            out.append(f"  - Continue with `py loop.py resume {idea_id}`.")
    if not out:
        out.append("- No completed idea runs.")
    if (RECORDS / "calibration.csv").exists():
        with (RECORDS / "calibration.csv").open(encoding="utf-8") as stream:
            checks = [f"- {row['canary']} / {row['agent']}: {row['verdict']} (caught: {row['caught']})"
                      for row in csv.DictReader(stream) if row["date"] == since.strftime("%Y-%m-%d")]
        if checks:
            out.extend(["", "Canary checks logged today", "", *checks])
    rows = []
    if (RECORDS / "metrics.csv").exists():
        with (RECORDS / "metrics.csv").open(encoding="utf-8") as stream:
            rows = [row for row in csv.DictReader(stream) if row["date"] >= since.strftime("%Y-%m-%d %H:%M")]
    priced = [float(row["cost_usd"]) for row in rows if row["cost_usd"]]
    out.extend(["", f"Agent calls: {len(rows)}. Claude USD-equivalent: ${sum(priced):.2f} "
                    f"({len(priced)} priced, {len(rows) - len(priced)} unpriced)."])
    for name, (five, seven, date) in latest_usage().items():
        out.append(f"- {name} | {usage_text(five, seven)} (last reported {date})")
    return "\n".join(out) + "\n"


def synthesise(since: datetime | None = None) -> None:
    """End of session: journal entry, new links between ideas, and combined ideas. One cheap-model call."""
    since = since or datetime.now().replace(hour=0, minute=0)
    ws = RUNS / f"{now()}-synthesis"
    (ws / "out").mkdir(parents=True)
    for f in ("CONTEXT.md", "DIGEST.md", "TEMPLATE.md"):
        if (RECORDS / f).exists():
            shutil.copy(RECORDS / f, ws)
    summary = tonight_summary(since)
    (ws / "TONIGHT.md").write_text("# Tonight\n\n" + summary, encoding="utf-8")
    # prioritized replay: the runs whose outcome surprised triage most come first
    surprise = memory.surprises(RECORDS / "predictions.csv")
    tonight = [f.parent.name for f in RUNS.glob("*/result.json") if datetime.fromtimestamp(f.stat().st_mtime) >= since]
    ranked = sorted(tonight, key=lambda r: -abs(surprise.get(r, 0)))[:6]
    (ws / "REPLAY.md").write_text("# Runs to learn from, most surprising first\n\n" + "".join(
        f"- {r}: surprise {surprise[r]:+.2f} (actual reward minus predicted)\n" if r in surprise else f"- {r}: no prediction\n"
        for r in ranked), encoding="utf-8")
    (ws / "CLAIMS.md").write_text(memory.render_knowledge(memory.read_jsonl(KNOWLEDGE)), encoding="utf-8")
    related(ws, summary)
    call("synth", ws, tools=["Read", "Write", "Glob", "Grep"])
    (RECORDS / "journal").mkdir(exist_ok=True)
    if (ws / "journal.md").exists():
        shutil.copy(ws / "journal.md", RECORDS / "journal" / f"{now('%Y-%m-%d-%H%M')}.md")
    links = read_optional(ws / "links.json", [])
    for link in links if isinstance(links, list) else []:
        if isinstance(link, dict):
            add_link(link.get("from", ""), link.get("to", ""), link.get("type", "related"))
    update_knowledge(read_optional(ws / "knowledge_ops.json", []), ws)
    merges = read_optional(ws / "merges.json", [])
    merged = sum(merge_ideas(m.get("keep", ""), m.get("drop", "")) for m in merges if isinstance(m, dict)) \
        if isinstance(merges, list) else 0
    added = add_ideas(ws / "out")
    rebuild()
    msg = f"synthesis: {len(links)} links, {len(added)} combined ideas, {merged} merges"
    commit(msg)
    print(msg)


def section(text: str, name: str) -> str:
    m = re.search(rf"^## {re.escape(name)}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def set_list(text: str, field: str, items: list[str]) -> str:
    """Set a `field: [a, b]` front-matter line, adding it if missing."""
    new = f"{field}: [{', '.join(items)}]"
    m = re.search(rf"^{field}: \[.*\]$", text, re.M)
    return text.replace(m.group(0), new, 1) if m else text.replace("\n---\n", f"\n{new}\n---\n", 1)


def merge_ideas(keep: str, drop: str) -> bool:
    """Join two ideas that are the same idea. Ideas with runs that worked are never merged automatically."""
    kp, dp = RECORDS / "ideas" / f"{keep}.md", RECORDS / "ideas" / f"{drop}.md"
    if keep == drop or Path(keep).name != keep or Path(drop).name != drop or not kp.exists() or not dp.exists():
        return False
    kt, dt = kp.read_text(encoding="utf-8"), dp.read_text(encoding="utf-8")
    if any(re.search(r"^status: (prototype|in-use)", t, re.M) for t in (kt, dt)):
        return False
    a, b = words(kt), words(dt)
    if not a or not b or len(a & b) / len(a | b) < 0.2:
        return False
    km, dm = records.parse(kp), records.parse(dp)
    for field in ("problems", "data", "related", "helps"):
        kt = set_list(kt, field, [x for x in dict.fromkeys(km[field] + dm[field]) if x not in (keep, drop)])
    moved = "".join(f"\n### {name}\n\n{body}\n" for name in ("Problem", "Idea", "Prior art checked") if (body := section(dt, name)))
    kp.write_text(kt.rstrip("\n") + f"\n\n## Merged from {drop}\n{moved}", encoding="utf-8")
    dt = re.sub(r"^status: .*$", "status: dropped", dt, count=1, flags=re.M)
    dp.write_text(dt.rstrip("\n") + f"\n- {now('%Y-%m-%d')}: merged into `{keep}`.\n", encoding="utf-8")
    for p in (RECORDS / "ideas").glob("*.md"):  # links to the dropped idea now point at the kept one
        if p in (kp, dp):
            continue
        text, meta = p.read_text(encoding="utf-8"), records.parse(p)
        for field in ("helps", "related", "blocked_by"):
            if drop in meta[field]:
                text = set_list(text, field, [x for x in dict.fromkeys(keep if x == drop else x for x in meta[field]) if x != p.stem])
        p.write_text(text, encoding="utf-8")
    print(f"  merged {drop} into {keep}")
    return True


def stats(days: int = 30) -> None:
    """Is the loop getting better? Reward per USD by day, canaries, slow or stopped roles, prediction error."""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    day = lambda name: f"{name[:4]}-{name[4:6]}-{name[6:8]}"  # noqa: E731  run folders start YYYYMMDD
    rows: dict[str, dict] = {}
    blank = lambda: {"verdicts": Counter(), "reward": 0.0, "usd": 0.0, "caught": 0, "canaries": 0, "dups": 0}  # noqa: E731
    for f in RUNS.glob("*/result.json"):
        d = day(f.parent.name)
        v = read_optional(f, {})
        if d >= since and v.get("verdict"):
            r = rows.setdefault(d, blank())
            r["verdicts"][v["verdict"]] += 1
            r["reward"] += memory.reward(v) or 0
    metric_rows = list(csv.DictReader(open(RECORDS / "metrics.csv", encoding="utf-8"))) if (RECORDS / "metrics.csv").exists() else []
    for m in metric_rows:
        if m["date"][:10] >= since:
            rows.setdefault(m["date"][:10], blank())["usd"] += float(m["cost_usd"] or 0)
    if (RECORDS / "calibration.csv").exists():
        for c in csv.DictReader(open(RECORDS / "calibration.csv", encoding="utf-8")):
            if c["date"] >= since:
                r = rows.setdefault(c["date"], blank())
                r["canaries"] += 1
                r["caught"] += c["caught"] == "True"
    for p in (RECORDS / "ideas").glob("*.md"):
        for d in re.findall(r"^- (\d{4}-\d{2}-\d{2}): dropped before testing, near-duplicate", p.read_text(encoding="utf-8"), re.M):
            if d >= since:
                rows.setdefault(d, blank())["dups"] += 1
    print("day        | verdicts                         | reward |   USD | reward/USD | canaries | dups")
    for d, r in sorted(rows.items()):
        verdicts = ", ".join(f"{k} {n}" for k, n in r["verdicts"].most_common())
        per = f"{r['reward'] / r['usd']:.2f}" if r["usd"] else "-"
        canaries = f"{r['caught']}/{r['canaries']}" if r["canaries"] else "-"
        print(f"{d} | {verdicts[:32]:32} | {r['reward']:6.2f} | {r['usd']:5.2f} | {per:>10} | {canaries:>8} | {r['dups']:>4}")
    print("\nrole           | calls | median s | max s | mean tokens | stopped")
    by_role: dict[str, list[dict]] = {}
    for m in metric_rows:
        if m["date"][:10] >= since:
            by_role.setdefault(m["role"], []).append(m)
    for role, ms in sorted(by_role.items()):
        secs = sorted(int(m["seconds"] or 0) for m in ms)
        toks = [int(m["tokens_total"]) for m in ms if (m.get("tokens_total") or "").isdigit()]
        stopped = sum(m["error"] in ("timeout", "idle") for m in ms)
        print(f"{role:14} | {len(ms):5} | {secs[len(secs) // 2]:8} | {secs[-1]:5} | {sum(toks) // len(toks) if toks else 0:11} | {stopped:7}")
    scores = memory.prediction_scores(RECORDS / "predictions.csv")
    if scores:
        print(f"\nTriage predictions (last {scores[2]}): mean absolute error {scores[0]:.2f}, Brier score {scores[1]:.2f}")
    hist = memory.history(RUNS)
    first = {"evolved": [], "fresh": []}
    for p in (RECORDS / "ideas").glob("*.md"):
        runs = memory.judged(hist, p.stem)
        if runs:
            first["evolved" if re.search(r"^tags: \[.*\bevolved\b", p.read_text(encoding="utf-8"), re.M) else "fresh"].append(runs[0]["reward"])
    if first["evolved"]:
        mean = lambda xs: sum(xs) / len(xs) if xs else 0  # noqa: E731
        print(f"First-run reward: evolved {mean(first['evolved']):.2f} (n={len(first['evolved'])}), "
              f"fresh {mean(first['fresh']):.2f} (n={len(first['fresh'])})")
    steps = memory.read_jsonl(FRONTIER)
    if steps:
        print("Frontier: " + ", ".join(f"{k} {n}" for k, n in Counter(s["status"] for s in steps).most_common()))


def add_link(src: str, dst: str, kind: str) -> None:
    path = RECORDS / "ideas" / f"{src}.md"
    if kind not in ("related", "helps") or not path.exists() or not (RECORDS / "ideas" / f"{dst}.md").exists():
        return
    text = path.read_text(encoding="utf-8")
    m = re.search(rf"^{kind}: \[(.*)\]$", text, re.M)
    items = [x.strip() for x in m.group(1).split(",") if x.strip()] if m else []
    if dst not in items and dst != src:
        path.write_text(set_list(text, kind, items + [dst]), encoding="utf-8")


def schedule(at: str, minutes: str = "60") -> None:
    cmd_file = HERE / f"{TASK}.cmd"
    (HERE / "logs").mkdir(exist_ok=True)
    log = HERE / "logs" / f"{TASK}.log"
    cmd_file.write_text(f'@echo off\ncd /d "{HERE}"\nset RIGOUR_CONFIG={CFG_FILE}\n'
                        f'"{sys.executable}" loop.py night {minutes} >> "{log}" 2>&1\n', encoding="utf-8")
    if os.name != "nt":
        return print(f"Add this line with `crontab -e`:\n{at[3:5]} {at[:2]} * * * cd {HERE} && "
                     f"RIGOUR_CONFIG={CFG_FILE} {sys.executable} loop.py night {minutes} >> {log} 2>&1")
    subprocess.run(["schtasks", "/Create", "/F", "/SC", "DAILY", "/ST", at, "/TN", TASK, "/TR", f'"{cmd_file}"'], check=True)
    print(f"Scheduled {TASK}: every day at {at}, {minutes} minutes. Log: {log}. The computer must be on, awake and logged in.")


def unschedule() -> None:
    if os.name == "nt":
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK], check=False)
    else:
        print("Remove the line with `crontab -e`.")


def init() -> None:
    for d in ("ideas", "runs", "journal"):
        (RECORDS / d).mkdir(parents=True, exist_ok=True)
    for name in ("TEMPLATE.md", "CONTEXT.md"):
        if not (RECORDS / name).exists():
            shutil.copy(HERE / "templates" / name, RECORDS / name)
    gi = RECORDS / ".gitignore"
    if not gi.exists():
        gi.write_text("search.sqlite\n__pycache__/\n*.pyc\n_data/\n_download/\n*.parquet\n.venv/\n", encoding="utf-8")
    rebuild()
    print(f"Records folder ready: {RECORDS}. Edit CONTEXT.md first.")


def backfill() -> tuple[int, int]:
    """Seed frontier.jsonl and knowledge.jsonl from existing runs so v2 memory does not start cold."""
    existing_frontier = {r["idea"] for r in memory.read_jsonl(FRONTIER)}
    claims = memory.read_jsonl(KNOWLEDGE)
    seen_runs = {ev for c in claims for ev in c.get("evidence", [])}
    latest: dict[str, tuple[str, dict]] = {}
    for f in sorted(RUNS.glob("*/result.json"), key=lambda p: p.parent.name):
        v = read_optional(f, {})
        if v.get("idea_id") and v.get("verdict") in memory.JUDGED:
            latest[v["idea_id"]] = (f.parent.name, v)
    steps_added, claims_added = 0, 0
    for idea_id, (run_name, v) in sorted(latest.items()):
        if idea_id not in existing_frontier:
            steps = v.get("next_steps")
            if not steps and v["verdict"] == "partial" and v.get("lessons"):
                steps = [{"kind": "repair", "step": v["lessons"].strip()[:300], "size": "M"}]
            if steps:
                steps_added += memory.add_steps(FRONTIER, idea_id, run_name, steps)
        if run_name not in seen_runs and v.get("lessons"):
            text = " ".join(v["lessons"].split())[:memory.CLAIM_CHARS]
            claims, _ = memory.apply_ops(claims, [{"op": "add", "role": "all", "text": text, "evidence": [run_name]}],
                                         lambda r: (RUNS / r).is_dir())
            claims_added += 1
    if claims:
        memory.write_jsonl(KNOWLEDGE, claims)
    rebuild()
    print(f"backfill: added {steps_added} frontier steps, {claims_added} knowledge claims")
    return steps_added, claims_added


def promote(idea_id: str, dest: str = "") -> Path:
    """Export the latest working or partial MVP and its sealed tests to a standalone repo folder."""
    if Path(idea_id).name != idea_id:
        raise SystemExit("Use an idea ID from the records.")
    path = RECORDS / "ideas" / f"{idea_id}.md"
    if not path.is_file():
        raise SystemExit(f"Unknown idea: {idea_id}")
    idea = path.read_text(encoding="utf-8")
    history = re.findall(r"^- \d{4}-\d{2}-\d{2}: run `([^/\\`]+)`:", idea, re.M)
    previous = next((RUNS / h for h in reversed(history) if (RUNS / h / "mvp").is_dir()
                     and read_optional(RUNS / h / "result.json", {}).get("verdict") in ("works", "partial")), None)
    if not previous:
        raise SystemExit(f"No works or partial run found for {idea_id}")
    out = Path(os.path.expanduser(dest)) if dest else HERE.parent / idea_id
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"Destination already exists and is not empty: {out}")
    skip = shutil.ignore_patterns("_*", "__pycache__", "*.pyc", ".venv", "_download", "_data", "build")
    shutil.copytree(previous / "mvp", out, ignore=lambda d, names: skip(d, names) | watch.skip_big(d, names), dirs_exist_ok=True)
    if (previous / "referee" / "tests").is_dir():
        shutil.copytree(previous / "referee" / "tests", out / "tests",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"), dirs_exist_ok=True)
    if not (out / "README.md").exists():
        title = (re.search(r"^title: (.*)$", idea, re.M) or [None, idea_id])[1]
        body = (out / "REPORT.md").read_text(encoding="utf-8") if (out / "REPORT.md").exists() else idea
        (out / "README.md").write_text(f"# {title}\n\nPromoted from rigour run `{previous.name}`.\n\n{body}", encoding="utf-8")
    if not (out / "pyproject.toml").exists():
        (out / "pyproject.toml").write_text(
            f'[project]\nname = "{idea_id}"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n', encoding="utf-8")
    if not (out / ".git").exists():
        subprocess.run(["git", "init", "-q"], cwd=out, check=False)
    path.write_text(idea.rstrip("\n") + f"\n- {now('%Y-%m-%d')}: promoted `{previous.name}` to `{out}`.\n", encoding="utf-8")
    rebuild()
    print(f"Promoted {idea_id} ({previous.name}) -> {out}")
    return out


if __name__ == "__main__":
    cmd, *args = sys.argv[1:] or ["help"]
    num = lambda i, d: float(args[i]) if len(args) > i else d  # noqa: E731
    t, rest = split_track(" ".join(args if cmd == "scout" else args[1:]))
    commands = {"init": init, "scout": lambda: scout(rest, t), "run": lambda: run_idea(args[0]),
                "resume": lambda: advance(args[0]), "stats": lambda: stats(int(num(0, 30))),
                "canary": lambda: canary(int(num(0, 1))), "calibration": calibration, "usage": lambda: usage(args[:1] == ["now"]),
                "backfill": backfill, "promote": lambda: promote(args[0], args[1] if len(args) > 1 else ""),
                "auto": lambda: session(" ".join(args[1:]), cycles=int(num(0, 3))),
                "night": lambda: session(" ".join(args[1:]), minutes=num(0, 60)),
                "synthesise": lambda: synthesise(), "schedule": lambda: schedule(args[0], args[1] if len(args) > 1 else "60"),
                "unschedule": unschedule}
    try:
        commands.get(cmd, lambda: print(__doc__))()
    except Stop as e:
        sys.exit(f"Stopped: {e}")
