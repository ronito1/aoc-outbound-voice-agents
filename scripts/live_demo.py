"""Live, slowed-down demo of one end-to-end run, with a browser dashboard.

    .venv/bin/python scripts/live_demo.py [--scenario scenarios/public_02_incidents.yaml] [--delay 0.6]
    then open http://127.0.0.1:8711/__live  (opened automatically)

What it does (touches neither sim/ nor controller/):
  simulator (:8710)  <--  slow-motion proxy + dashboard (:8711)  <--  ./run.sh (the real controller)

The proxy forwards every controller request unchanged, records it, and holds each POST /sim/advance for
`delay` seconds (or until you press Play), so a 10-simulated-day run takes a few minutes instead of 9 s.
The dashboard reads the controller's own SQLite store read-only while it runs.
State goes to state/live_<scenario>.db, simulator output to runs/live_<scenario>/ (both gitignored).
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
PY = str(ROOT / ".venv/bin/python") if (ROOT / ".venv/bin/python").exists() else sys.executable

STAGES = {
    "boot": "Boot",
    "ingest": "1 · Ingest",
    "react": "2 · React",
    "apply": "3 · Apply",
    "think": "4 · Think",
    "govern": "5 · Govern",
    "advance": "6 · Advance",
}


def stage_of(method: str, path: str) -> str:
    p = path.split("?")[0]
    if p.startswith("/events/chunks"):
        return "ingest"
    if p.startswith("/sim/advance") or p.startswith("/sim/state"):
        return "advance"
    if p.startswith("/llm/") or p.startswith("/validation/"):
        return "think"
    if method == "POST" and p == "/approvals":
        return "govern"
    if method == "PUT" and p.endswith("/config"):
        return "govern"
    if p.startswith("/approvals") or p.endswith("/apply"):
        return "apply"
    if "/config" in p:
        return "react"
    return "boot"


class Ctl:
    def __init__(self, delay: float):
        self.paused = True
        self.delay = delay
        self.steps = 0
        self.lock = threading.Lock()
        self.log = collections.deque(maxlen=60)
        self.req_n = 0
        self.stage_hits = collections.Counter()
        self.stage_last = {}
        self.sim_minute = 0
        self.end_minute = None
        self.scenario = ""
        self.workflows = []
        self.controller = "starting"
        self.waiting_at_gate = False
        self.grade = None
        self.started_wall = None
        self.finished_wall = None
        self.db_path = None
        self.spot = 2.5
        self.seen_key = (0, 0)
        self.wf_meta = {}
        self.sent = collections.deque(maxlen=12)
        self.truth = None
        self.setup = {}
        self.run_dir = None
        self.d0 = None

    def key_moment(self) -> bool:
        """True when the controller just recorded something worth reading (an incident, a request, a win…)."""
        if not self.db_path or not self.db_path.exists():
            return False
        try:
            db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1)
            kinds = ",".join(f"'{k}'" for k in KEY_KINDS)
            d = db.execute(f"SELECT COALESCE(MAX(id),0) FROM decisions WHERE kind IN ({kinds})").fetchone()[0]
            a = db.execute("SELECT COUNT(*) FROM proposals WHERE route='approval' AND decided_minute IS NOT NULL"
                           ).fetchone()[0]
            db.close()
        except sqlite3.Error:
            return False
        new = (d, a) != self.seen_key and self.seen_key != (0, 0)
        self.seen_key = (d, a)
        return new

    def gate(self):
        self.waiting_at_gate = True
        try:
            while True:
                with self.lock:
                    if not self.paused:
                        break
                    if self.steps > 0:
                        self.steps -= 1
                        self.key_moment()
                        return
                time.sleep(0.05)
            hold = self.delay
            if self.key_moment() and self.delay > 0:
                hold += self.spot * min(1.0, self.delay / 0.6)
            time.sleep(hold)
        finally:
            self.waiting_at_gate = False


KEY_KINDS = ("incident_opened", "validation_run", "incident_fix_applied", "incident_resolved", "supervisor_edit",
             "experiment_promoted", "decay_detected", "proposal_submitted", "did_flagged", "experiment_started",
             "rollback_step", "controller_started")


def make_handler(ctl: Ctl, upstream: str, db_path: Path, ctl_log: Path):
    up = httpx.Client(base_url=upstream, timeout=120)
    up_lock = threading.Lock()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            self.route("GET")

        def do_POST(self):
            self.route("POST")

        def do_PUT(self):
            self.route("PUT")

        def _send(self, code, body: bytes, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def route(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            if self.path.startswith("/__"):
                return self.local(method, body)
            path = self.path
            if method == "POST" and path.startswith("/sim/advance"):
                if ctl.started_wall is None and not ctl.paused:
                    ctl.started_wall = time.time()
                ctl.gate()
                if ctl.started_wall is None:
                    ctl.started_wall = time.time()
            t0 = time.time()
            headers = {"content-type": self.headers.get("Content-Type", "application/json")} if body else None
            try:
                with up_lock:
                    r = up.request(method, path, content=body, headers=headers)
            except httpx.HTTPError as e:
                return self._send(502, json.dumps({"error": "proxy", "detail": str(e)}).encode())
            ms = (time.time() - t0) * 1000
            st = stage_of(method, path)
            with ctl.lock:
                ctl.req_n += 1
                ctl.stage_hits[st] += 1
                ctl.stage_last[st] = time.time()
                ctl.log.append({"n": ctl.req_n, "t": time.time(), "m": method, "p": path[:90],
                                "s": r.status_code, "ms": round(ms, 1), "stage": st,
                                "bytes": len(r.content)})
            if path.startswith("/sim/") and r.headers.get("content-type", "").startswith("application/json"):
                try:
                    j = r.json()
                    if isinstance(j, dict) and "sim_minute" in j:
                        ctl.sim_minute = j["sim_minute"]
                except ValueError:
                    pass
            if method in ("POST", "PUT") and not path.startswith("/sim/"):
                try:
                    reqj = json.loads(body) if body else None
                except ValueError:
                    reqj = None
                try:
                    respj = r.json()
                except ValueError:
                    respj = None
                with ctl.lock:
                    ctl.sent.append({"minute": ctl.sim_minute, "m": method, "p": path, "status": r.status_code,
                                     "req": reqj, "resp": respj})
            self._send(r.status_code, r.content, r.headers.get("content-type", "application/json"))

        def local(self, method, body):
            if self.path.startswith("/__live"):
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            if self.path.startswith("/__tech"):
                return self._send(200, TECH_PAGE.encode(), "text/html; charset=utf-8")
            if self.path.startswith("/__api/data"):
                return self._send(200, json.dumps(data_snapshot(ctl, db_path), default=str).encode())
            if self.path.startswith("/__api/state"):
                return self._send(200, json.dumps(snapshot(ctl, db_path, ctl_log)).encode())
            if self.path.startswith("/__api/control") and method == "POST":
                c = json.loads(body or b"{}")
                with ctl.lock:
                    if "paused" in c:
                        ctl.paused = bool(c["paused"])
                    if "delay" in c:
                        ctl.delay = max(0.0, min(5.0, float(c["delay"])))
                    if c.get("step"):
                        ctl.steps += 1
                return self._send(200, b'{"ok":true}')
            self._send(404, b'{"error":"not found"}')

    return H


def fmt(minute) -> str:
    if minute is None:
        return ""
    d, m = divmod(int(minute), 1440)
    return f"D{d} {m // 60:02d}:{m % 60:02d}"


def snapshot(ctl: Ctl, db_path: Path, ctl_log: Path) -> dict:
    now = time.time()
    with ctl.lock:
        out = {
            "scenario": ctl.scenario, "sim_minute": ctl.sim_minute, "clock": fmt(ctl.sim_minute),
            "end_minute": ctl.end_minute, "paused": ctl.paused, "delay": ctl.delay,
            "waiting_at_gate": ctl.waiting_at_gate, "controller": ctl.controller, "req_n": ctl.req_n,
            "stage_hits": dict(ctl.stage_hits),
            "stage_age": {k: now - v for k, v in ctl.stage_last.items()},
            "http": list(ctl.log)[-24:][::-1], "grade": ctl.grade,
            "elapsed": (ctl.finished_wall or now) - ctl.started_wall if ctl.started_wall else 0,
        }
    try:
        out["log_tail"] = ctl_log.read_text(errors="replace").splitlines()[-10:]
    except OSError:
        out["log_tail"] = []
    out["wf"] = []
    if not db_path.exists():
        return out
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        db.row_factory = sqlite3.Row
        out.update(read_db(db, ctl))
        db.close()
    except sqlite3.Error as e:
        out["db_error"] = str(e)
    return out


def q(db, sql, args=()):
    try:
        return db.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def read_db(db, ctl: Ctl) -> dict:
    strs = {r["i"]: r["s"] for r in q(db, "SELECT i, s FROM strs")}
    wid_by_i = {i: s for i, s in strs.items() if s in ctl.workflows}
    i_by_wid = {s: i for i, s in wid_by_i.items()}
    daily = collections.defaultdict(list)
    for r in q(db, "SELECT w, minute/1440 AS d, COUNT(*) n, SUM(conn) c, SUM(eng) e, SUM(hf) h "
                   "FROM calls WHERE hist=0 GROUP BY w, d ORDER BY d"):
        daily[r["w"]].append({"d": r["d"], "n": r["n"], "c": r["c"], "e": r["e"], "h": r["h"]})
    base = {r["w"]: dict(r) for r in q(db, "SELECT w, COUNT(*) n, SUM(conn) c, SUM(eng) e, SUM(hf) h "
                                           "FROM calls WHERE hist=1 GROUP BY w")}
    wfs = []
    for wid in ctl.workflows:
        meta = ctl.wf_meta.get(wid, {})
        i = i_by_wid.get(wid)
        cv = q(db, "SELECT version, actor, changed_dims, minute, config FROM config_versions WHERE wid=? "
                   "ORDER BY version DESC LIMIT 1", (wid,))
        cfg = {}
        ver = None
        if cv:
            r = cv[0]
            c = json.loads(r["config"] or "{}")
            alloc = (c.get("allocations") or {}).get("default", {})
            cfg = {"welcome_message": alloc.get("welcome_message"), "voice": alloc.get("voice"),
                   "caller_id": alloc.get("caller_id"), "prompt_version": c.get("prompt_version"),
                   "schedule": bool((c.get("schedule") or {}).get("hour_weights")),
                   "cohorts": len(c.get("cohorts") or [])}
            ver = {"version": r["version"], "actor": r["actor"], "dims": json.loads(r["changed_dims"] or "[]"),
                   "at": fmt(r["minute"])}
        b = base.get(i) or {}
        wfs.append({
            "wid": wid, "tenant": meta.get("tenant_id"), "use_case": meta.get("use_case"),
            "primary": (meta.get("objective") or {}).get("primary"),
            "auto": (meta.get("governance") or {}).get("auto_apply", {}),
            "daily": daily.get(i, []),
            "base": {"pickup": (b["c"] / b["n"]) if b.get("n") else None,
                     "engage": (b["e"] / b["c"]) if b.get("c") else None,
                     "halluc": (b["h"] / b["c"]) if b.get("c") else None},
            "cfg": cfg, "ver": ver,
            "experiments": [dict(r) for r in q(db, "SELECT dim, state, control, arms, champion FROM experiments "
                                                   "WHERE wid=? AND state IN ('RUNNING','PROMOTED','ROLLING_BACK',"
                                                   "'DEMOTING') ORDER BY start_minute DESC", (wid,))],
            "incidents": [dict(r) for r in q(db, "SELECT kind, state, suspect, opened_minute FROM incidents "
                                                 "WHERE wid=? ORDER BY opened_minute DESC LIMIT 2", (wid,))],
            "versions": (q(db, "SELECT COUNT(*) n FROM config_versions WHERE wid=?", (wid,)) or [{"n": 0}])[0]["n"],
            "actors": {r["actor"]: r["n"] for r in q(db, "SELECT actor, COUNT(*) n FROM config_versions "
                                                         "WHERE wid=? AND version>1 GROUP BY actor", (wid,))},
            "window": meta.get("dialling_window"),
        })

    def load(s):
        try:
            return json.loads(s or "{}")
        except ValueError:
            return {}
    decisions = [{"id": r["id"], "at": fmt(r["minute"]), "minute": r["minute"], "wid": r["wid"],
                  "kind": r["kind"], "summary": r["summary"],
                  "data": {} if r["kind"] == "cohorts_chosen" else load(r["data"])}
                 for r in q(db, "SELECT id, minute, wid, kind, summary, data FROM decisions WHERE kind NOT IN "
                                "('proposal_held','experiment_look','applied') ORDER BY id DESC LIMIT 60")]
    for r in q(db, "SELECT pid, wid, state, decided_minute FROM proposals WHERE route='approval' "
                   "AND decided_minute IS NOT NULL ORDER BY decided_minute DESC LIMIT 15"):
        decisions.append({"id": "a" + r["pid"], "at": fmt(r["decided_minute"]), "minute": r["decided_minute"],
                          "wid": r["wid"], "kind": "approval_decided", "summary": r["state"],
                          "data": {"state": r["state"]}})
    decisions.sort(key=lambda d: (d["minute"], -1 if d["kind"] == "approval_decided" else d["id"]), reverse=True)
    pending = [{"wid": r["wid"], "state": r["state"], "summary": load(r["body"]).get("change_summary", "")}
               for r in q(db, "SELECT wid, state, body FROM proposals WHERE route='approval' "
                              "AND state IN ('PENDING','APPROVED')")]
    inc = {r["kind"]: r["m"] for r in q(db, "SELECT kind, MIN(minute) m FROM decisions WHERE kind IN "
                                            "('incident_opened','incident_fix_applied','incident_resolved') "
                                            "GROUP BY kind")}
    kinds = {r["kind"]: r["n"] for r in q(db, "SELECT kind, COUNT(*) n FROM decisions GROUP BY kind")}
    props = []
    for r in q(db, "SELECT pid, wid, route, kind, state, body, created_minute, submitted_minute, decided_minute, "
                   "applied_minute, applied_version FROM proposals ORDER BY created_minute DESC, rowid DESC LIMIT 25"):
        try:
            body = json.loads(r["body"] or "{}")
        except ValueError:
            body = {}
        props.append({"pid": r["pid"].split(":")[-1], "wid": r["wid"], "route": r["route"], "kind": r["kind"],
                      "state": r["state"], "summary": body.get("change_summary", ""),
                      "leads": body.get("affected_leads"), "impact": body.get("impact_score"),
                      "created": fmt(r["created_minute"]), "submitted": fmt(r["submitted_minute"]),
                      "decided": fmt(r["decided_minute"]), "applied": fmt(r["applied_minute"]),
                      "ver": r["applied_version"]})
    pstates = {r["state"]: r["n"] for r in q(db, "SELECT state, COUNT(*) n FROM proposals GROUP BY state")}
    spent = (q(db, "SELECT COALESCE(SUM(cost),0) s FROM credits") or [{"s": 0}])[0]["s"]
    credits = [dict(r) for r in q(db, "SELECT minute, wid, kind, cost, ref FROM credits ORDER BY id DESC LIMIT 6")]
    alerts = [dict(r) | {"at": fmt(r["minute"])} for r in
              q(db, "SELECT minute, severity, wid, code, message FROM alerts ORDER BY id DESC LIMIT 6")]
    m = q(db, "SELECT * FROM metrics ORDER BY id DESC LIMIT 1")
    loops = (q(db, "SELECT COUNT(*) n FROM metrics") or [{"n": 0}])[0]["n"]
    calls = q(db, "SELECT SUM(hist=0) live, SUM(hist=1) hist FROM calls")
    return {"wf": wfs, "decisions": decisions, "kinds": kinds, "proposals": props, "pstates": pstates,
            "pending": pending, "incident_times": inc,
            "credits_spent": spent, "credit_log": credits, "alerts": alerts,
            "metrics": dict(m[0]) if m else None, "loops": loops,
            "calls_live": (calls[0]["live"] or 0) if calls else 0, "calls_hist": (calls[0]["hist"] or 0) if calls else 0}


LANG = {"hi": "Hindi", "en": "English", "ta": "Tamil", "kn": "Kannada", "te": "Telugu", "mr": "Marathi", "bn": "Bengali"}
OUTCOME = {"no_answer": "No answer", "voicemail": "Went to voicemail", "short_hangup": "Answered, hung up quickly",
           "concluded_interested": "Answered, said yes", "concluded_not_interested": "Answered, said no"}


def human(minute) -> str:
    if minute is None:
        return ""
    d, m = divmod(int(minute), 1440)
    h, mi = divmod(m, 60)
    return f"Day {d + 1}, {h % 12 or 12}:{mi:02d} {'AM' if h < 12 else 'PM'}"


def load_truth(scenario_path: str) -> dict:
    """The demo (not the controller) reads the scenario file so it can show what the agent can't see."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from sim.scenario import load_scenario
    sc = load_scenario(scenario_path)
    used = {p for t in sc["tenants"] for w in t["workflows"] for p in w["options"]["prompt_version"]}
    return {
        "file": scenario_path, "days": sc["days"], "history_days": sc["history_days"], "credits": sc["credits"],
        "effects": sc.get("effects", []),
        "incidents": [{**{k: v for k, v in i.items() if k != "at_minute"}, "minute": i["at_minute"]} for i in sc["incidents"]],
        "prompts": {p: v for p, v in sc["prompts"].items() if p in used},
    }


def _found(ctl: Ctl, db) -> dict:
    rows = q(db, "SELECT kind, wid, minute, summary, data FROM decisions WHERE kind IN ('experiment_promoted',"
                 "'experiment_arm_dropped','decay_detected','did_flagged','incident_opened','incident_resolved',"
                 "'experiment_ended_by_supervisor','supervisor_edit','incident_fix_applied')") if db else []
    t = ctl.truth
    out = {"effects": [], "incidents": []}
    done = ctl.controller in ("finished", "graded")

    def first(kind, wid, pred=lambda r: True):
        for r in rows:
            if r["kind"] == kind and r["wid"] == wid and pred(r):
                return r
        return None

    for e in t["effects"]:
        wid, val, mult = e["workflow"], e["value"], e["mult"]
        st, txt = "no", ""
        if mult > 1:
            r = first("experiment_promoted", wid, lambda r: f" {val} " in f" {r['summary']} ")
            if r:
                st, txt = "yes", f"Found it. Made {val} the main one on {human(r['minute'])}"
                if e.get("decay"):
                    d = first("decay_detected", wid, lambda r: val in r["summary"])
                    txt += f", then caught it fading on {human(d['minute'])}" if d else ""
        else:
            r = first("experiment_arm_dropped", wid, lambda r: val in r["summary"])
            if r:
                st, txt = "yes", f"Found it. Dropped {val} on {human(r['minute'])}"
        if st == "no":
            if e.get("where"):
                st = "skip" if done else "wait"
                txt = ("Not singled out: it only matters for a small group, and the agent tests whole campaigns, "
                       "not sub-groups (a deliberate choice, to avoid false winners)") if done else "Not found yet"
            else:
                st, txt = ("skip", "Not proven with enough confidence to act") if done else ("wait", "Not found yet")
        out["effects"].append({"st": st, "txt": txt})

    for i in t["incidents"]:
        wid, st, txt = i["workflow"], "wait", "Hasn't happened yet" if (ctl.sim_minute or 0) < i["minute"] else "Not noticed yet"
        if i["type"] == "did_flagged":
            r = first("did_flagged", wid, lambda r: i.get("did", "") in r["summary"])
            if r:
                st, txt = "yes", f"Noticed on {human(r['minute'])} and moved calls off it"
        elif "prompt_version" in (i.get("patch") or {}):
            r = first("incident_opened", wid)
            if r:
                f = first("incident_fix_applied", wid)
                st, txt = "yes", f"Caught it on {human(r['minute'])}" + (f"; fixed with approval by {human(f['minute'])}" if f else "")
        else:
            r = first("experiment_ended_by_supervisor", wid) or first("supervisor_edit", wid, lambda r: r["minute"] >= i["minute"])
            if r:
                st, txt = "yes", f"Noticed on {human(r['minute'])}; kept the person's change and stopped its own test"
        out["incidents"].append({"st": st, "txt": txt})
    return out


def _latest_calls(ctl: Ctl, db, n=8):
    from datetime import datetime
    files = sorted((ctl.run_dir / "events").glob("*.jsonl")) if ctl.run_dir else []
    source = "live"
    if not files:
        files = sorted((ctl.run_dir / "history").glob("*.jsonl")) if ctl.run_dir else []
        source = "history"
    calls = []
    for f in reversed(files):
        try:
            lines = f.read_text().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"type":"call"' in line or '"type": "call"' in line:
                calls.append(json.loads(line))
                if len(calls) >= n:
                    break
        if len(calls) >= n:
            break
    feats = {}
    if db and calls:
        ids = [c["lead_id"] for c in calls]
        for r in q(db, f"SELECT l.lead_id, f.lang, f.city_tier, f.age_band FROM leads l JOIN fcombos f ON f.fc=l.fc "
                       f"WHERE l.lead_id IN ({','.join('?' * len(ids))})", ids):
            feats[r["lead_id"]] = dict(r)
    rows = []
    for c in calls:
        minute = None
        if ctl.d0:
            try:
                minute = int((datetime.fromisoformat(c["ts"]) - ctl.d0).total_seconds() // 60)
            except (ValueError, KeyError):
                pass
        fe = feats.get(c["lead_id"], {})
        rows.append({"when": human(minute) if minute is not None and minute >= 0 else c["ts"][:16].replace("T", " "),
                     "wid": c["workflow_id"], "tenant": c.get("tenant_id"),
                     "who": ", ".join(x for x in [f"age {fe['age_band']}" if fe.get("age_band") else "",
                                                   LANG.get(fe.get("lang"), fe.get("lang") or ""),
                                                   f"tier-{fe['city_tier']} city" if fe.get("city_tier") else ""] if x),
                     "attempt": c.get("attempt_no"), "heard": c.get("variant", {}),
                     "outcome": OUTCOME.get(c.get("disposition"), c.get("disposition")),
                     "ok": c.get("disposition", "").startswith("concluded"), "answered": c.get("connected"),
                     "wrong": bool((c.get("qa") or {}).get("hallucination_flag")), "secs": c.get("duration_s")})
    return {"source": source, "rows": rows, "raw": calls[0] if calls else None}


def data_snapshot(ctl: Ctl, db_path: Path) -> dict:
    db = None
    if db_path.exists():
        try:
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
            db.row_factory = sqlite3.Row
        except sqlite3.Error:
            db = None
    try:
        setup = []
        for wid in ctl.workflows:
            m = ctl.wf_meta.get(wid, {})
            g = m.get("governance", {})
            setup.append({"wid": wid, "tenant": m.get("tenant_id"), "use_case": m.get("use_case"),
                          "batch": (m.get("daily_batch") or {}).get("size"), "batch_at": (m.get("daily_batch") or {}).get("at_hour"),
                          "window": m.get("dialling_window"), "dph": m.get("dials_per_hour"),
                          "langs": [LANG.get(x, x) for x in m.get("languages", [])],
                          "options": {k: len(v) for k, v in (m.get("options") or {}).items()},
                          "goal": (m.get("objective") or {}).get("primary"),
                          "auto": g.get("auto_apply", {}), "approver_hours": g.get("approver_hours"),
                          "max_req": g.get("max_requests_per_24h"), "attempts": len(m.get("cadence") or []) + 1})
        hist = (q(db, "SELECT COUNT(*) n FROM calls WHERE hist=1") or [{"n": 0}])[0]["n"] if db else 0
        with ctl.lock:
            sent = list(ctl.sent)[::-1]
        return {"setup": setup, "truth": ctl.truth, "found": _found(ctl, db) if ctl.truth else None,
                "calls": _latest_calls(ctl, db), "sent": sent, "hist_calls": hist,
                "calls_live": (q(db, "SELECT COUNT(*) n FROM calls WHERE hist=0") or [{"n": 0}])[0]["n"] if db else 0,
                "now": human(ctl.sim_minute)}
    finally:
        if db:
            db.close()


def parse_grade(md: str):
    rows = []
    sect = md.split("## Outcomes vs baseline", 1)
    if len(sect) < 2:
        return None
    for line in sect[1].splitlines()[1:]:
        if line.startswith("## "):
            break
        if line.startswith("|") and not line.startswith("|---") and "workflow" not in line:
            rows.append([c.strip() for c in line.strip("|").split("|")])
    harm = re.search(r"(\d+) applied — ([^\n]+)", md)
    return {"rows": rows, "changes": harm.group(0) if harm else ""}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", default="scenarios/public_02_incidents.yaml")
    ap.add_argument("--delay", type=float, default=0.6, help="seconds to hold each clock advance")
    ap.add_argument("--spot", type=float, default=2.5, help="extra seconds to hold on key moments")
    ap.add_argument("--sim-port", type=int, default=8710)
    ap.add_argument("--port", type=int, default=8711)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--autostart", action="store_true", help="start playing without waiting for Play")
    a = ap.parse_args()
    os.chdir(ROOT)
    name = Path(a.scenario).stem
    run_dir, db_path = ROOT / f"runs/live_{name}", ROOT / f"state/live_{name}.db"
    sim_log, ctl_log = ROOT / f"runs/live_{name}_sim.log", ROOT / f"runs/live_{name}_controller.log"
    (ROOT / "runs").mkdir(exist_ok=True)
    (ROOT / "state").mkdir(exist_ok=True)
    for f in db_path.parent.glob(db_path.name + "*"):
        f.unlink()

    ctl = Ctl(a.delay)
    ctl.db_path = db_path
    ctl.spot = a.spot
    ctl.paused = not a.autostart
    ctl.scenario = name
    procs = []

    def cleanup():
        for p in procs:
            if p.poll() is None:
                p.terminate()

    print(f"[demo] starting simulator for {name} on :{a.sim_port} …", flush=True)
    sim = subprocess.Popen([PY, "-m", "sim", "serve", "--scenario", a.scenario, "--run-dir", str(run_dir),
                            "--port", str(a.sim_port), "--force"],
                           stdout=open(sim_log, "w"), stderr=subprocess.STDOUT)
    procs.append(sim)
    upstream = f"http://127.0.0.1:{a.sim_port}"
    for _ in range(600):
        try:
            if httpx.get(upstream + "/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        if sim.poll() is not None:
            sys.exit(f"simulator exited; see {sim_log}")
        time.sleep(0.25)
    st = httpx.get(upstream + "/sim/state").json()
    from datetime import datetime, timedelta
    try:
        ctl.d0 = datetime.fromisoformat(st["ts"]) - timedelta(minutes=st.get("sim_minute", 0))
    except (KeyError, ValueError):
        ctl.d0 = None
    ctl.run_dir = run_dir
    try:
        ctl.truth = load_truth(a.scenario)
    except Exception as e:  # noqa: BLE001 — the data view is optional
        print(f"[demo] could not read scenario truth: {e}", flush=True)
    ctl.end_minute = st.get("end_minute")
    ids = [w["workflow_id"] if isinstance(w, dict) else w for w in httpx.get(upstream + "/workflows").json()]
    ctl.workflows = ids
    ctl.wf_meta = {w: httpx.get(f"{upstream}/workflows/{w}").json() for w in ids}

    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(ctl, upstream, db_path, ctl_log))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{a.port}/__live"
    print(f"[demo] dashboard: {url}", flush=True)
    if not a.no_browser:
        webbrowser.open(url)

    env = dict(os.environ, CONTROLLER_DB=str(db_path))
    ctl.controller = "running"
    print("[demo] controller started (./run.sh → proxy). Press Play in the dashboard.", flush=True)
    c = subprocess.Popen(["./run.sh", f"http://127.0.0.1:{a.port}"], env=env,
                         stdout=open(ctl_log, "w"), stderr=subprocess.STDOUT)
    procs.append(c)
    try:
        rc = c.wait()
        ctl.finished_wall = time.time()
        ctl.controller = "finished" if rc == 0 else f"exited {rc}"
        print(f"[demo] controller {ctl.controller}; grading against the no-op baseline …", flush=True)
        base = ROOT / f"runs/base_{name}"
        if not base.exists():
            subprocess.run([PY, "-m", "sim", "baseline", "--scenario", a.scenario, "--run-dir", str(base)],
                           check=False, stdout=subprocess.DEVNULL)
        out = ROOT / f"runs/live_{name}_grade.md"
        subprocess.run([PY, "-m", "sim", "grade", "--run", str(run_dir), "--baseline", str(base),
                        "--out", str(out)], check=False, stdout=subprocess.DEVNULL)
        if out.exists():
            ctl.grade = parse_grade(out.read_text())
        ctl.controller = "graded" if ctl.grade else ctl.controller
        print(f"[demo] done. Dashboard stays up at {url} — Ctrl+C to stop.", flush=True)
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()
        srv.shutdown()


TECH_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Outcome loop — technical view</title>
<style>
:root{--bg:#f6f5f2;--card:#fff;--ink:#1c1c1a;--mute:#6b6a65;--line:#e4e2dc;--soft:#efede8;
--green:#2f7d4f;--blue:#2c5fa8;--red:#b3362b;--amber:#a86a12;--violet:#6a48a8;--teal:#22767a;}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.45 ui-sans-serif,-apple-system,"Segoe UI",Inter,system-ui,sans-serif}
.mono{font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:12px}
header{display:flex;gap:24px;align-items:center;padding:16px 24px;background:var(--card);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
h1{font-size:16px;margin:0;font-weight:650}.sub{color:var(--mute);font-size:12.5px}
.clock{font:600 28px/1 ui-monospace,"SF Mono",Menlo,monospace;letter-spacing:-.5px;min-width:150px}
.prog{flex:1;min-width:160px}.bar{height:6px;background:var(--soft);border-radius:3px;overflow:hidden;margin-top:6px}
.bar>i{display:block;height:100%;background:var(--ink);width:0;transition:width .4s}
.ctl{display:flex;gap:8px;align-items:center}
button{font:inherit;border:1px solid var(--line);background:var(--card);border-radius:8px;padding:7px 14px;cursor:pointer}
button.primary{background:var(--ink);color:#fff;border-color:var(--ink);font-weight:600;min-width:96px}
button:hover{border-color:#bbb}
.pill{display:inline-block;padding:2px 9px;border-radius:99px;font-size:12px;font-weight:600;background:var(--soft);color:var(--mute)}
.pill.run{background:#e3f1e8;color:var(--green)}.pill.pause{background:#fbf0dc;color:var(--amber)}.pill.done{background:#e4ecf7;color:var(--blue)}
main{padding:20px 24px 40px;display:grid;gap:18px;max-width:1500px;margin:0 auto}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.card h2{font-size:13px;margin:0 0 12px;font-weight:650;text-transform:uppercase;letter-spacing:.06em;color:var(--mute)}
.card h2 small{text-transform:none;letter-spacing:0;font-weight:400;margin-left:6px}
/* pipeline */
.flow{display:grid;grid-template-columns:150px 1fr 150px;gap:14px;align-items:stretch}
.actor{border:1.5px solid var(--line);border-radius:10px;padding:12px;display:flex;flex-direction:column;justify-content:center;text-align:center;background:var(--soft)}
.actor b{font-size:13.5px}.actor span{font-size:11.5px;color:var(--mute)}
.stages{display:grid;grid-template-columns:repeat(6,1fr);gap:8px;position:relative}
.stage{border:1.5px solid var(--line);border-radius:10px;padding:10px 10px 9px;transition:background .25s,border-color .25s,transform .25s;background:var(--card)}
.stage .t{font-weight:650;font-size:13px}.stage .d{font-size:11.5px;color:var(--mute);margin-top:2px;min-height:32px}
.stage .n{font-size:11px;color:var(--mute);margin-top:6px}
.stage.hot{border-color:var(--ink);background:#fffbe9;transform:translateY(-2px)}
.stage.warm{border-color:#c9c6bd}
.gatenote{font-size:12px;color:var(--mute);margin-top:10px}
/* workflows */
.wfs{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:18px}
.wf h3{margin:0;font-size:15px}.wf .meta{font-size:12px;color:var(--mute);margin:2px 0 10px}
.tags{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 10px}
.tag{font-size:11.5px;padding:2px 8px;border-radius:6px;background:var(--soft);color:var(--ink)}
.tag.exp{background:#efe9f8;color:var(--violet)}.tag.inc{background:#fbe6e3;color:var(--red);font-weight:600}.tag.ok{background:#e3f1e8;color:var(--green)}
.kpis{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-bottom:10px}
.kpi{background:var(--soft);border-radius:8px;padding:8px 10px}.kpi .l{font-size:11px;color:var(--mute)}
.kpi .v{font:600 18px/1.2 ui-monospace,Menlo,monospace}.kpi .dl{font-size:11px}
.up{color:var(--green)}.down{color:var(--red)}
.alloc{display:grid;grid-template-columns:92px 1fr;gap:5px 10px;align-items:center;font-size:12px;margin-top:8px}
.stack{display:flex;height:18px;border-radius:5px;overflow:hidden;background:var(--soft)}
.stack i{display:flex;align-items:center;justify-content:center;font-style:normal;font-size:10.5px;color:#fff;transition:flex-grow .5s;white-space:nowrap;overflow:hidden;border-right:1px solid #fff}
svg.chart{width:100%;height:110px;display:block}
.legend{font-size:11px;color:var(--mute);display:flex;gap:14px;margin-top:2px}
.legend b{display:inline-block;width:14px;height:3px;vertical-align:middle;margin-right:5px;border-radius:2px}
/* lower grid */
.two{display:grid;grid-template-columns:1.25fr 1fr;gap:18px}
@media (max-width:1100px){.two{grid-template-columns:1fr}.flow{grid-template-columns:1fr}.stages{grid-template-columns:repeat(3,1fr)}}
.feed{max-height:470px;overflow:auto;margin:0 -6px}
.row{display:grid;grid-template-columns:78px 168px 1fr;gap:10px;padding:6px 6px;border-bottom:1px solid var(--soft);font-size:12.5px;align-items:start}
.row.new{animation:flash 1.6s ease-out}@keyframes flash{from{background:#fff3c4}to{background:transparent}}
.row .at{font-family:ui-monospace,Menlo,monospace;font-size:11.5px;color:var(--mute)}
.k{font-size:11px;font-weight:600;padding:1px 6px;border-radius:5px;display:inline-block;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.k.applied,.k.caller_id_live,.k.schedule_live,.k.did_recovered,.k.incident_resolved,.k.experiment_promoted,.k.incident_fix_applied{background:#e3f1e8;color:var(--green)}
.k.proposal_submitted,.k.validation_run{background:#e4ecf7;color:var(--blue)}
.k.incident_opened,.k.did_flagged,.k.apply_failed,.k.decay_detected,.k.rollback_step{background:#fbe6e3;color:var(--red)}
.k.supervisor_edit,.k.experiment_ended_by_supervisor,.k.decay_suspected,.k.demote_step{background:#fbf0dc;color:var(--amber)}
.k.experiment_started,.k.experiment_arm_dropped{background:#efe9f8;color:var(--violet)}
.wid{color:var(--mute);font-size:11.5px}
table{border-collapse:collapse;width:100%;font-size:12.5px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--soft);vertical-align:top}
th{font-size:11px;color:var(--mute);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.st{font-size:11px;font-weight:650;padding:1px 7px;border-radius:5px}
.st.APPLIED{background:#e3f1e8;color:var(--green)}.st.PENDING,.st.APPROVED,.st.PREPARED{background:#e4ecf7;color:var(--blue)}
.st.REJECTED,.st.EXPIRED,.st.LAPSED,.st.INVALID,.st.REFUSED{background:#fbe6e3;color:var(--red)}.st.STALE{background:#fbf0dc;color:var(--amber)}
.route{font-size:11px;color:var(--mute)}
.http{max-height:300px;overflow:auto}
.http div{display:grid;grid-template-columns:46px 40px 1fr 44px 58px;gap:8px;padding:2px 0;font-family:ui-monospace,Menlo,monospace;font-size:11.5px;border-bottom:1px solid var(--soft)}
.http .sg{color:var(--mute)}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}
.stat{background:var(--soft);border-radius:8px;padding:9px 11px}.stat .l{font-size:11px;color:var(--mute)}.stat .v{font:600 17px/1.25 ui-monospace,Menlo,monospace}
.log{background:#1c1c1a;color:#d9d6cc;border-radius:8px;padding:10px 12px;font-family:ui-monospace,Menlo,monospace;font-size:11.5px;white-space:pre-wrap;max-height:200px;overflow:auto}
.final{border:2px solid var(--blue)}.final td.pos{color:var(--green);font-weight:600}.final td.neg{color:var(--red);font-weight:600}
.hidden{display:none}.empty{color:var(--mute);font-size:12.5px;padding:8px 0}
</style></head><body>
<header>
  <div><h1>Outcome loop · live run</h1><div class="sub" id="scen">connecting…</div></div>
  <div class="clock" id="clock">D0 00:00</div>
  <div class="prog"><div class="sub" id="progtxt">simulated time</div><div class="bar"><i id="progbar"></i></div></div>
  <div class="ctl">
    <span class="pill" id="status">—</span>
    <button class="primary" id="play">▶ Play</button>
    <button id="step" title="advance one loop cycle">Step</button>
    <label class="sub">speed <input type="range" id="speed" min="0" max="6" step="1" value="3" style="vertical-align:middle"></label>
    <span class="sub mono" id="speedtxt"></span>
  </div>
</header>
<main>
  <section class="card final hidden" id="finalcard"><h2>Final result <small>graded by the simulator against a run where nothing was changed</small></h2><div id="final"></div></section>

  <section class="card">
    <h2>The loop <small>each cycle: the controller talks to the simulator over HTTP, stage by stage, then moves the clock</small></h2>
    <div class="flow">
      <div class="actor"><b>Controller</b><span>your code · ./run.sh<br>state in one SQLite file</span></div>
      <div class="stages" id="stages"></div>
      <div class="actor"><b>Simulator</b><span>the fake world: leads, dialler,<br>people, approvers, supervisors</span></div>
    </div>
    <div class="gatenote" id="gatenote"></div>
  </section>

  <section class="card"><h2>Health of the loop</h2><div class="stats" id="stats"></div></section>

  <section><div class="wfs" id="wfs"></div></section>

  <div class="two">
    <section class="card"><h2>Audit trail <small>every decision the controller writes to its own store · newest first</small></h2><div class="feed" id="feed"></div></section>
    <div style="display:grid;gap:18px;align-content:start">
      <section class="card"><h2>Change requests <small>auto-applied or sent to the client’s approver</small></h2><div id="props" style="max-height:330px;overflow:auto"></div></section>
      <section class="card"><h2>Alerts &amp; credits</h2><div id="alerts"></div></section>
    </div>
  </div>

  <div class="two">
    <section class="card"><h2>Wire <small>raw HTTP between controller and simulator · newest first</small></h2><div class="http" id="http"></div></section>
    <section class="card"><h2>Controller log</h2><div class="log" id="log"></div></section>
  </div>
</main>
<script>
const STAGES=[["ingest","1 · Ingest","pull new call events, save them with the read position"],
["react","2 · React","spot supervisor edits & new prompts"],
["apply","3 · Apply","check approvals, apply approved changes"],
["think","4 · Think","planners; LLM fix ideas & validation runs"],
["govern","5 · Govern","auto-apply or send one approval request"],
["advance","6 · Advance","move simulated time forward"]];
const SPEEDS=[2.5,1.5,1.0,0.6,0.3,0.12,0.0];
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const pct=(x,d=1)=>x==null||isNaN(x)?"—":(100*x).toFixed(d)+"%";
const PAL=["#2c5fa8","#22767a","#6a48a8","#a86a12","#b3362b","#2f7d4f","#555"];
let S=null,seen=new Set(),firstFeed=true;
$("stages").innerHTML=STAGES.map(([k,t,d])=>`<div class="stage" id="st_${k}"><div class="t">${t}</div><div class="d">${d}</div><div class="n" id="n_${k}">0 calls</div></div>`).join("");
async function ctl(body){await fetch("/__api/control",{method:"POST",body:JSON.stringify(body)});tick();}
$("play").onclick=()=>ctl({paused:!(S&&S.paused)});
$("step").onclick=()=>ctl({step:true});
$("speed").oninput=e=>ctl({delay:SPEEDS[+e.target.value]});
function stack(obj){if(!obj)return '<div class="stack"></div>';const ks=Object.keys(obj).sort();
 return `<div class="stack">${ks.map((k,i)=>{const v=obj[k];return v>0?`<i style="flex-grow:${v};background:${PAL[i%PAL.length]}" title="${k} ${pct(v,0)}">${v>=.08?k+" "+pct(v,0):""}</i>`:""}).join("")}</div>`}
function chart(w){const d=w.daily.filter(x=>x.n>20);const W=360,H=110,P=22;
 if(!d.length)return `<svg class="chart" viewBox="0 0 ${W} ${H}"><text x="${W/2}" y="${H/2}" text-anchor="middle" font-size="11" fill="#999">waiting for the first calls…</text></svg>`;
 const maxD=Math.max(...d.map(x=>x.d),Math.ceil((S.end_minute||14400)/1440)-1);
 const X=i=>P+(W-P-6)*(maxD?i/maxD:0),Y=v=>H-16-(H-26)*Math.min(1,v/0.8);
 const line=(f,c)=>`<polyline fill="none" stroke="${c}" stroke-width="2" points="${d.map(x=>X(x.d)+","+Y(f(x))).join(" ")}"/>`+d.map(x=>`<circle cx="${X(x.d)}" cy="${Y(f(x))}" r="2.6" fill="${c}"/>`).join("");
 const base=(v,c)=>v==null?"":`<line x1="${P}" x2="${W-6}" y1="${Y(v)}" y2="${Y(v)}" stroke="${c}" stroke-dasharray="3 4" stroke-width="1.2" opacity=".75"/>`;
 let ax="";for(let i=0;i<=maxD;i++)ax+=`<text x="${X(i)}" y="${H-3}" font-size="9.5" fill="#999" text-anchor="middle">D${i}</text>`;
 [0,.2,.4,.6].forEach(v=>ax+=`<text x="2" y="${Y(v)+3}" font-size="9" fill="#bbb">${v*100}</text>`);
 return `<svg class="chart" viewBox="0 0 ${W} ${H}">${ax}${base(w.base.pickup,"#2c5fa8")}${base(w.base.engage,"#2f7d4f")}${line(x=>x.c/x.n,"#2c5fa8")}${line(x=>x.c?x.e/x.c:0,"#2f7d4f")}</svg>`}
function wfCard(w){const t=w.daily.reduce((a,x)=>({n:a.n+x.n,c:a.c+x.c,e:a.e+x.e,h:a.h+x.h}),{n:0,c:0,e:0,h:0});
 const pk=t.n?t.c/t.n:null,en=t.c?t.e/t.c:null,hl=t.c?t.h/t.c:null;
 const dl=(v,b,inv)=>v==null||b==null?"":(()=>{const r=(v-b)/b;const good=inv?r<0:r>0;return `<span class="dl ${Math.abs(r)<.01?"":good?"up":"down"}">${r>=0?"+":""}${(100*r).toFixed(1)}% vs history</span>`})();
 const tags=[];const cfg=w.cfg||{};
 if(w.primary)tags.push(`<span class="tag">optimises <b>${w.primary.replace("_rate","")}</b></span>`);
 tags.push(`<span class="tag">auto-apply: ${w.auto&&w.auto.enabled?(w.auto.allowed_dims||[]).join(", "):"<b>off</b>"}</span>`);
 if(cfg.schedule)tags.push(`<span class="tag ok">call-time by ${cfg.cohorts} age groups</span>`);
 (w.experiments||[]).forEach(e=>tags.push(`<span class="tag exp">${e.state==="RUNNING"?"testing":e.state.toLowerCase()} ${e.dim.replace("_message","")}${e.champion?" → "+e.champion:""}</span>`));
 (w.incidents||[]).forEach(i=>tags.push(`<span class="tag ${i.state==="RESOLVED"?"ok":"inc"}">${i.state==="RESOLVED"?"resolved":"incident"}: ${i.kind}${i.suspect?" ("+i.suspect+")":""}</span>`));
 const v=w.ver;
 return `<div class="card wf"><h3>${esc(w.wid)}</h3><div class="meta">${esc(w.use_case||"")} · ${esc(w.tenant||"")}</div>
 <div class="kpis"><div class="kpi"><div class="l">pickup</div><div class="v">${pct(pk)}</div>${dl(pk,w.base.pickup)}</div>
 <div class="kpi"><div class="l">engagement</div><div class="v">${pct(en)}</div>${dl(en,w.base.engage)}</div>
 <div class="kpi"><div class="l">hallucination flags</div><div class="v">${pct(hl,2)}</div>${dl(hl,w.base.halluc,true)}</div></div>
 ${chart(w)}<div class="legend"><span><b style="background:#2c5fa8"></b>pickup / day</span><span><b style="background:#2f7d4f"></b>engagement / day</span><span>dashed = before the controller</span></div>
 <div class="tags">${tags.join("")}</div>
 <div class="sub">live config <b class="mono">v${v?v.version:"?"}</b>${v?` · last change ${v.at} by <b>${esc(v.actor)}</b> (${esc((v.dims||[]).join(", "))})`:""}</div>
 <div class="alloc"><span>welcome</span>${stack(cfg.welcome_message)}<span>voice</span>${stack(cfg.voice)}<span>caller ID</span>${stack(cfg.caller_id)}<span>prompt</span><span class="mono">${esc(cfg.prompt_version||"—")}</span></div></div>`}
function render(){const s=S;
 $("scen").textContent=`scenario ${s.scenario} · ${s.wf.length} workflows · controller unchanged, run through a slow-motion proxy`;
 $("clock").textContent=s.clock;const end=s.end_minute||1;const p=Math.min(1,s.sim_minute/end);
 $("progbar").style.width=(100*p)+"%";$("progtxt").textContent=`simulated time · ${(100*p).toFixed(0)}% of ${Math.round(end/1440)} days`+(s.elapsed?` · ${Math.round(s.elapsed)}s real time`:"");
 const done=["finished","graded"].includes(s.controller)||s.controller.startsWith("exited");
 $("status").className="pill "+(done?"done":s.paused?"pause":"run");
 $("status").textContent=done?s.controller:s.paused?"paused":"running";
 $("play").textContent=s.paused?"▶ Play":"❚❚ Pause";$("play").disabled=done;$("step").disabled=done;
 $("speedtxt").textContent=s.delay+"s/cycle";
 STAGES.forEach(([k])=>{const a=s.stage_age[k];const el=$("st_"+k);el.classList.toggle("hot",a!=null&&a<Math.max(.35,s.delay*.9));el.classList.toggle("warm",a!=null&&a<4);$("n_"+k).textContent=(s.stage_hits[k]||0)+" HTTP calls"});
 $("gatenote").textContent=done?"Run complete.":s.paused&&s.waiting_at_gate?"Paused just before step 6 — press Play to run, or Step to do one cycle at a time.":s.paused?"Controller is booting: it reads 14 days of call history first (stage 1) and plans from it. Press Play.":`Running: the proxy holds each clock move for ${s.delay}s so you can watch.`;
 const m=s.metrics||{};
 $("stats").innerHTML=[["loop cycles",s.loops||0],["simulator HTTP calls",s.req_n],["live calls ingested",(s.calls_live||0).toLocaleString()],["history calls (bootstrap)",(s.calls_hist||0).toLocaleString()],
  ["decisions recorded",Object.values(s.kinds||{}).reduce((a,b)=>a+b,0)],["config changes applied",(s.pstates||{}).APPLIED||0],["credits spent",`${(s.credits_spent||0).toFixed(0)}`],["controller memory",m.rss_mb?Math.round(m.rss_mb)+" MB":"—"]]
  .map(([l,v])=>`<div class="stat"><div class="l">${l}</div><div class="v">${v}</div></div>`).join("");
 $("wfs").innerHTML=s.wf.map(wfCard).join("");
 const feed=s.decisions||[];
 $("feed").innerHTML=feed.length?feed.map(d=>{const isNew=!firstFeed&&!seen.has(d.id);return `<div class="row ${isNew?"new":""}"><span class="at">${d.at}</span><span><span class="k ${d.kind}">${d.kind.replace(/_/g," ")}</span><div class="wid">${esc(d.wid||"all")}</div></span><span>${esc(d.summary)}</span></div>`}).join(""):'<div class="empty">nothing yet</div>';
 feed.forEach(d=>seen.add(d.id));if(feed.length)firstFeed=false;
 const pr=s.proposals||[];
 $("props").innerHTML=pr.length?`<table><tr><th>request</th><th>change</th><th>status</th></tr>${pr.map(p=>`<tr><td><b>${esc(p.wid)}</b><div class="route">${p.route==="auto"?"auto-apply (policy allows)":"→ client approver"} · ${esc(p.kind)}</div><div class="route mono">created ${p.created}</div></td><td>${esc(p.summary)||'<span class="sub">—</span>'}${p.leads!=null?`<div class="route">${p.leads.toLocaleString()} leads affected${p.impact!=null?` · impact ${p.impact}`:""}</div>`:""}</td><td><span class="st ${p.state}">${p.state}</span>${p.applied?`<div class="route mono">live ${p.applied}${p.ver?" as v"+p.ver:""}</div>`:p.decided?`<div class="route mono">decided ${p.decided}</div>`:p.submitted?`<div class="route mono">sent ${p.submitted}</div>`:""}</td></tr>`).join("")}</table>`:'<div class="empty">The controller holds requests until the approver’s working hours (10:00+).</div>';
 const al=s.alerts||[],cr=s.credit_log||[];
 $("alerts").innerHTML=(al.length?al.map(a=>`<div class="row" style="grid-template-columns:78px 60px 1fr"><span class="at">${a.at}</span><span class="k ${a.severity==="page"?"incident_opened":"supervisor_edit"}">${a.severity}</span><span>${esc(a.message)}</span></div>`).join(""):'<div class="empty">No alerts.</div>')+
  `<div class="sub" style="margin-top:10px">credits are spent only on LLM fix suggestions and prompt validation runs:</div>`+(cr.length?cr.map(c=>`<div class="row" style="grid-template-columns:78px 60px 1fr"><span class="at">${fmtm(c.minute)}</span><span class="mono">−${c.cost}</span><span>${esc(c.kind)} · ${esc(c.wid)} · ${esc(c.ref)}</span></div>`).join(""):'<div class="empty">none spent yet</div>');
 $("http").innerHTML=(s.http||[]).map(h=>`<div><span class="sg">#${h.n}</span><span>${h.m}</span><span title="${esc(h.p)}">${esc(h.p)}</span><span>${h.s}</span><span class="sg">${h.stage}</span></div>`).join("");
 $("log").textContent=(s.log_tail||[]).map(l=>l.replace(/^\S+ \S+ /,"")).join("\n");
 if(s.grade){$("finalcard").classList.remove("hidden");const g=s.grade;
  $("final").innerHTML=`<table><tr><th>workflow</th><th>leads concluded</th><th>vs nothing</th><th>pickup</th><th>vs nothing</th><th>engagement</th><th>vs nothing</th><th>gap captured</th><th>hallucinated calls (nothing)</th></tr>${g.rows.map(r=>`<tr>${r.map((c,i)=>`<td class="${[2,4,6].includes(i)?(c.startsWith("+")?"pos":c.startsWith("-")?"neg":""):""}">${i===0?"<b>"+esc(c)+"</b>":esc(c)}</td>`).join("")}</tr>`).join("")}</table><div class="sub" style="margin-top:8px">${esc(g.changes)}</div>`}}
function fmtm(m){const d=Math.floor(m/1440),r=m%1440;return `D${d} ${String(Math.floor(r/60)).padStart(2,"0")}:${String(r%60).padStart(2,"0")}`}
async function tick(){try{const r=await fetch("/__api/state");S=await r.json();render()}catch(e){$("scen").textContent="dashboard lost contact with the demo process"}}
setInterval(tick,600);tick();
</script></body></html>"""

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI calling agent · live</title>
<style>
:root{--bg:#f5f4f0;--card:#fff;--ink:#1d1d1b;--mute:#6f6e69;--line:#e6e4de;--soft:#f1f0eb;
--good:#2e7d4f;--good-bg:#e7f4ec;--bad:#c0392b;--bad-bg:#fcebe8;--warn:#b26b00;--warn-bg:#fdf3e0;
--test:#6b46b0;--test-bg:#f1ecfa;--ask:#2a5db0;--ask-bg:#e8effa;--info:#55544f;--info-bg:#f1f0eb}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Inter,system-ui,sans-serif;-webkit-font-smoothing:antialiased}
header{background:var(--card);border-bottom:1px solid var(--line);padding:14px 28px;display:flex;align-items:center;gap:28px;position:sticky;top:0;z-index:9}
.brand h1{margin:0;font-size:17px;font-weight:700;letter-spacing:-.01em}.brand p{margin:1px 0 0;color:var(--mute);font-size:13px}
.time{margin-left:auto;text-align:right}.time .c{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.days{display:flex;gap:3px;margin-top:6px;justify-content:flex-end}.days i{width:16px;height:5px;border-radius:3px;background:var(--line)}
.days i.done{background:var(--ink)}.days i.now{background:linear-gradient(90deg,var(--ink) var(--p),var(--line) 0)}
.controls{display:flex;gap:8px;align-items:center}
button{font:inherit;font-size:14px;border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:10px;padding:8px 14px;cursor:pointer}
button:disabled{opacity:.4;cursor:default}
#play{background:var(--ink);color:#fff;border-color:var(--ink);font-weight:650;min-width:104px}
.seg{display:flex;border:1px solid var(--line);border-radius:10px;overflow:hidden}.seg button{border:0;border-radius:0;padding:8px 11px;font-size:13px;color:var(--mute)}
.seg button.on{background:var(--soft);color:var(--ink);font-weight:650}
main{max-width:1320px;margin:0 auto;padding:22px 28px 48px;display:grid;gap:20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px 22px}
.label{font-size:11.5px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mute)}
/* right now */
.hero{display:flex;gap:18px;align-items:center;padding:22px 24px;border-radius:16px;border:1px solid var(--line);background:var(--card);transition:background .4s,border-color .4s}
.hero .ic{width:58px;height:58px;flex:none;border-radius:16px;display:grid;place-items:center;background:var(--soft);color:var(--tone,var(--info))}
svg.i{display:block;flex:none}.inl{display:inline-flex;align-items:center;gap:6px;vertical-align:middle}.inl svg.i{display:inline-block}
button svg.i{display:inline-block;vertical-align:-3px;margin-right:6px}
.hero .tx{font-size:21px;font-weight:650;letter-spacing:-.01em;line-height:1.35}.hero .who{font-size:13px;color:var(--mute);margin-top:3px}
.hero.pulse .ic{animation:pop .5s ease-out}@keyframes pop{0%{transform:scale(.6)}70%{transform:scale(1.12)}100%{transform:scale(1)}}
.t-good{--tone:var(--good);--tbg:var(--good-bg)}.t-bad{--tone:var(--bad);--tbg:var(--bad-bg)}.t-warn{--tone:var(--warn);--tbg:var(--warn-bg)}
.t-test{--tone:var(--test);--tbg:var(--test-bg)}.t-ask{--tone:var(--ask);--tbg:var(--ask-bg)}.t-info{--tone:var(--info);--tbg:var(--info-bg)}
.hero[class*=" t-"]{background:var(--tbg);border-color:color-mix(in srgb,var(--tone) 25%,transparent)}.hero[class*=" t-"] .ic{background:#fff}
/* loop */
.loopwrap{padding:22px 22px 16px}
.loop{display:flex;justify-content:space-between;position:relative;margin-top:16px}
.loop::before{content:"";position:absolute;top:31px;left:10%;right:10%;border-top:2px dashed var(--line)}
.loop.running::after{content:"";position:absolute;top:27px;left:10%;width:10px;height:10px;border-radius:50%;background:var(--ink);opacity:.55;animation:travel 2.2s linear infinite}
@keyframes travel{from{left:10%}to{left:90%}}
.node{flex:1;text-align:center;position:relative;z-index:1;padding:0 6px}
.node .ic{width:64px;height:64px;border-radius:50%;background:#fff;border:2px solid var(--line);display:grid;place-items:center;margin:0 auto;transition:all .3s;color:#a3a19a}
.node.on .ic{border-color:var(--tone);background:var(--tbg);color:var(--tone);box-shadow:0 0 0 7px color-mix(in srgb,var(--tone) 14%,transparent);transform:scale(1.08)}
.node .nt{font-weight:700;margin-top:10px;font-size:15px}.node .nd{font-size:12.5px;color:var(--mute);max-width:190px;margin:2px auto 0;line-height:1.4}
.node .nc{display:inline-block;font-size:12px;margin-top:8px;font-weight:650;color:var(--tone);background:var(--tbg);padding:2px 9px;border-radius:99px;font-variant-numeric:tabular-nums}
.loopnote{display:flex;justify-content:center;align-items:center;gap:6px;color:var(--mute);font-size:12.5px;margin-top:14px}
/* result */
.result{background:var(--ink);color:#fff;border-radius:16px;padding:22px 24px}
.result .label{color:#bdbbb3;display:flex;align-items:center;gap:8px}.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-top:14px}
.tile .v{font-size:34px;font-weight:750;letter-spacing:-.02em}.tile .l{font-size:13.5px;color:#d7d5cd;line-height:1.35}
/* clients */
.clients{display:grid;grid-template-columns:repeat(3,1fr);gap:20px}
.wc .client{font-size:12px;font-weight:700;color:var(--mute);letter-spacing:.04em;text-transform:uppercase}
.wc .wname{font-size:16px;font-weight:700;margin-top:1px;letter-spacing:-.01em}
.goal{display:flex;align-items:center;gap:6px;font-size:12px;margin-top:8px;color:var(--mute)}
.status{margin:12px 0 14px;padding:8px 12px;border-radius:10px;font-size:13.5px;font-weight:600;color:var(--tone);background:var(--tbg);display:flex;align-items:center;gap:8px}
.kpis{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.kpi{border:1.5px solid var(--line);border-radius:12px;padding:10px 12px}.kpi.goalk{border-color:var(--ink)}
.kpi .l{font-size:12px;color:var(--mute);display:flex;align-items:center;gap:5px}.kpi .v{font-size:26px;font-weight:750;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.kpi .b{font-size:12px;color:var(--mute)}.up{color:var(--good)!important;font-weight:650}.dn{color:var(--bad)!important;font-weight:650}
.bars{display:flex;align-items:flex-end;gap:4px;height:46px;margin:14px 0 2px;position:relative}
.bars i{flex:1;background:var(--line);border-radius:3px 3px 0 0;transition:height .4s}.bars i.g{background:var(--good)}.bars i.r{background:#e3a59c}
.bars .base{position:absolute;left:0;right:0;border-top:1.5px dashed var(--ink);opacity:.45}
.barcap{font-size:11px;color:var(--mute)}
.hear{margin-top:14px;border-top:1px solid var(--soft);padding-top:12px}
.hrow{display:grid;grid-template-columns:96px 1fr;gap:10px;align-items:center;font-size:13px;margin-top:7px}
.hrow span{color:var(--mute)}
.stack{display:flex;height:20px;border-radius:6px;overflow:hidden;background:var(--soft)}
.stack i{display:flex;align-items:center;justify-content:center;font-style:normal;font-size:11px;font-weight:600;color:#fff;transition:flex-grow .6s;white-space:nowrap;overflow:hidden;border-right:2px solid #fff}
.chip{display:inline-flex;align-items:center;gap:5px;padding:1px 9px;border-radius:6px;font-size:12px;font-weight:650;background:var(--soft)}.chip.badc{background:var(--bad-bg);color:var(--bad)}
.foot{font-size:12px;color:var(--mute);margin-top:12px}
.final{font-size:13px;font-weight:650;margin-top:10px;color:var(--good)}
/* diary + rules */
.two{display:grid;grid-template-columns:1.7fr 1fr;gap:20px;align-items:start}
.diary{margin-top:10px}
.ev{display:flex;gap:12px;padding:10px 4px;border-bottom:1px solid var(--soft);align-items:flex-start}
.ev .ei{width:34px;height:34px;flex:none;border-radius:10px;display:grid;place-items:center;background:var(--tbg);color:var(--tone)}
.ev .et{font-size:14px;line-height:1.4}.ev .em{font-size:12px;color:var(--mute);margin-top:1px}
.ev.new{animation:slide .6s ease-out}@keyframes slide{from{opacity:0;transform:translateY(-8px);background:#fff8dc}to{opacity:1;transform:none}}
.rules{margin:12px 0 0;padding:0;list-style:none}.rules li{display:flex;gap:12px;padding:8px 0;font-size:13.5px;border-bottom:1px solid var(--soft);line-height:1.4}
.rules li:last-child{border:0}.rules li>span:first-child{color:var(--mute);padding-top:1px}.rules b{font-weight:650}
.empty{color:var(--mute);font-size:13.5px;padding:10px 0}
.tech{text-align:center;font-size:12.5px}.tech a{color:var(--mute)}

/* intro */
.ov{position:fixed;inset:0;background:rgba(29,29,27,.42);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);z-index:50;display:grid;place-items:center;padding:24px;animation:fade .25s ease-out}
.ov.hide{display:none}@keyframes fade{from{opacity:0}to{opacity:1}}
.modal{background:var(--card);border-radius:20px;width:min(940px,100%);max-height:calc(100vh - 48px);overflow:auto;box-shadow:0 24px 80px rgba(0,0,0,.25);animation:rise .3s ease-out}
@keyframes rise{from{transform:translateY(14px);opacity:0}to{transform:none;opacity:1}}
.mtop{display:flex;align-items:center;gap:14px;padding:18px 24px;border-bottom:1px solid var(--soft)}
.mtop .steps{display:flex;gap:6px;flex:1}.mtop .steps button{border:0;padding:0;height:6px;flex:1;max-width:70px;border-radius:3px;background:var(--line)}
.mtop .steps button.on{background:var(--ink)}
.mtop .x{border:0;padding:6px;border-radius:8px;color:var(--mute);background:transparent}.mtop .x:hover{background:var(--soft)}
.slide{display:none;padding:28px 34px 10px}.slide.on{display:block;animation:fade .3s ease-out}
.kicker{font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mute)}
.slide h2{font-size:26px;letter-spacing:-.02em;margin:4px 0 6px;line-height:1.2}
.slide .lead{color:var(--mute);font-size:15.5px;margin:0 0 22px;max-width:700px}
.flowrow{display:flex;align-items:stretch;gap:10px;justify-content:center;flex-wrap:wrap}
.box{flex:1;min-width:150px;max-width:250px;border:1.5px solid var(--line);border-radius:14px;padding:16px;text-align:center;background:#fff}
.box .bi{width:46px;height:46px;border-radius:12px;display:grid;place-items:center;margin:0 auto 10px;background:var(--tbg);color:var(--tone)}
.box b{display:block;font-size:14.5px}.box span{display:block;font-size:12.5px;color:var(--mute);margin-top:3px;line-height:1.4}
.box.hl{border-color:var(--tone);box-shadow:0 0 0 4px color-mix(in srgb,var(--tone) 12%,transparent)}
.arrow{display:grid;place-items:center;color:#b6b3aa}
.chips{display:flex;gap:8px;flex-wrap:wrap;justify-content:center;margin-top:18px}
.chips .c{display:inline-flex;align-items:center;gap:7px;padding:7px 12px;border:1px solid var(--line);border-radius:99px;font-size:13px;background:var(--soft)}
.chips .c svg{color:var(--mute)}
.note{text-align:center;color:var(--mute);font-size:13px;margin-top:14px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.rule{display:flex;gap:12px;align-items:flex-start;padding:12px 14px;border:1px solid var(--line);border-radius:12px;font-size:13.5px;line-height:1.4}
.rule .ri{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;flex:none;background:var(--soft);color:var(--ink)}
.sub2{font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--mute);margin:20px 0 10px}
.loop5{display:flex;align-items:flex-start;justify-content:space-between;gap:4px;position:relative;padding-bottom:34px}
.loop5 .n{flex:1;text-align:center;position:relative;z-index:1}
.loop5 .n .bi{width:54px;height:54px;border-radius:50%;display:grid;place-items:center;margin:0 auto 8px;background:var(--tbg);color:var(--tone);border:2px solid color-mix(in srgb,var(--tone) 35%,transparent)}
.loop5 .n b{font-size:14px;display:block}.loop5 .n span{font-size:12px;color:var(--mute);display:block;max-width:150px;margin:2px auto 0;line-height:1.35}
.loop5 .ar{color:#b6b3aa;padding-top:16px}
.loop5::after{content:"";position:absolute;left:9%;right:9%;bottom:12px;height:16px;border:2px dashed var(--line);border-top:0;border-radius:0 0 14px 14px}
.loopback{text-align:center;color:var(--mute);font-size:12.5px;margin-top:-6px;display:flex;justify-content:center;gap:6px;align-items:center}
.tl{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:6px}
.tl .t{border-left:3px solid var(--tone);padding:6px 10px;background:var(--tbg);border-radius:0 10px 10px 0;font-size:12.5px;line-height:1.4}
.tl .t b{display:block;font-size:12px;color:var(--tone)}
.cmp{display:grid;grid-template-columns:1fr auto 1fr;gap:14px;align-items:center}
.run{border:1.5px solid var(--line);border-radius:14px;padding:16px 18px;display:flex;gap:14px;align-items:center}
.run .bi{width:44px;height:44px;border-radius:12px;display:grid;place-items:center;flex:none;background:var(--tbg);color:var(--tone)}
.run b{display:block}.run span{font-size:12.5px;color:var(--mute)}
.mt{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:18px}
.mt .m{border-radius:12px;padding:14px;background:var(--soft)}
.mt .m .v{font-size:26px;font-weight:750;letter-spacing:-.02em}.mt .m .l{font-size:12.5px;color:var(--mute);line-height:1.35;margin-top:2px}
.mt .m.done{background:var(--ink);color:#fff}.mt .m.done .l{color:#d7d5cd}
.mfoot{display:flex;align-items:center;justify-content:space-between;padding:16px 24px 20px;gap:10px}
.mfoot .cnt{color:var(--mute);font-size:13px}
.mfoot .go{background:var(--ink);color:#fff;border-color:var(--ink);font-weight:650}
.mfoot button svg.i{display:inline-block;vertical-align:-3px}
#about svg.i{display:inline-block;vertical-align:-3px;margin-right:6px}
@media (max-width:800px){.grid2,.mt,.tl{grid-template-columns:1fr 1fr}.cmp{grid-template-columns:1fr}.arrow.h{transform:rotate(90deg)}}

/* data view */
.modal.wide{width:min(1180px,100%)}
.dflow{display:flex;align-items:stretch;gap:8px;padding:18px 24px 6px}
.dtab{flex:1;border:1.5px solid var(--line);border-radius:14px;padding:12px 14px;text-align:left;display:flex;gap:12px;align-items:center;background:#fff;cursor:pointer}
.dtab .bi{width:38px;height:38px;border-radius:10px;display:grid;place-items:center;flex:none;background:var(--tbg);color:var(--tone)}
.dtab b{display:block;font-size:14px}.dtab span{display:block;font-size:12px;color:var(--mute);line-height:1.3}
.dtab.on{border-color:var(--tone);box-shadow:0 0 0 4px color-mix(in srgb,var(--tone) 12%,transparent)}
.dflow .arrow{color:#b6b3aa}
.dpane{display:none;padding:14px 24px 22px}.dpane.on{display:block;animation:fade .25s ease-out}
.dlead{color:var(--mute);font-size:14px;margin:4px 0 14px;display:flex;gap:8px;align-items:flex-start}
.dlead svg{flex:none;margin-top:2px}
.scards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.sc{border:1px solid var(--line);border-radius:12px;padding:14px}
.sc .client{font-size:11.5px;font-weight:700;color:var(--mute);letter-spacing:.05em;text-transform:uppercase}
.sc .wname{font-weight:700;font-size:14.5px;margin:1px 0 8px}
.kv{display:grid;grid-template-columns:auto 1fr;gap:5px 12px;font-size:13px}.kv span{color:var(--mute)}
.filetag{display:inline-flex;gap:6px;align-items:center;font-family:ui-monospace,Menlo,monospace;font-size:12px;background:var(--soft);padding:3px 9px;border-radius:6px}
table.dt{border-collapse:collapse;width:100%;font-size:13px}
.dt th{font-size:11px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--mute);text-align:left;padding:8px 10px;border-bottom:1px solid var(--line)}
.dt td{padding:9px 10px;border-bottom:1px solid var(--soft);vertical-align:top}
.pillr{display:inline-flex;align-items:center;gap:5px;font-size:12px;font-weight:650;padding:2px 9px;border-radius:99px;white-space:nowrap}
.pillr.yes{background:var(--good-bg);color:var(--good)}.pillr.no,.pillr.wrong{background:var(--bad-bg);color:var(--bad)}
.pillr.wait{background:var(--soft);color:var(--mute)}.pillr.skip{background:var(--warn-bg);color:var(--warn)}
.found{font-size:12.5px;color:var(--mute);margin-top:3px;max-width:360px}
.heard{display:flex;gap:4px;flex-wrap:wrap}.heard i{font-style:normal;font-size:11.5px;font-weight:600;background:var(--soft);border-radius:5px;padding:1px 6px}
.raw{background:#1d1d1b;color:#e6e3da;border-radius:12px;padding:14px 16px;font:12px/1.55 ui-monospace,"SF Mono",Menlo,monospace;white-space:pre;overflow:auto;max-height:320px;margin:0}
.raw .k{color:#9cc3ff}.raw .s{color:#b5e3a8}.raw .n{color:#ffcf8a}.raw .b{color:#f3a6c8}
.sub3{font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--mute);margin:18px 0 8px;display:flex;align-items:center;gap:8px}
.req{border:1px solid var(--line);border-radius:12px;margin-bottom:10px;overflow:hidden}
.req summary{list-style:none;cursor:pointer;display:flex;gap:12px;align-items:center;padding:11px 14px}
.req summary::-webkit-details-marker{display:none}
.req .bi{width:32px;height:32px;border-radius:9px;display:grid;place-items:center;flex:none;background:var(--tbg);color:var(--tone)}
.req .rt{font-size:13.5px;font-weight:600}.req .rm{font-size:12px;color:var(--mute)}
.req .two2{display:grid;grid-template-columns:1fr 1fr;gap:10px;padding:0 14px 14px}
.req .two2 .lab{font-size:11px;font-weight:700;color:var(--mute);letter-spacing:.05em;text-transform:uppercase;margin-bottom:5px}
.prow{display:flex;gap:10px;flex-wrap:wrap}.prow .p{border:1px solid var(--line);border-radius:10px;padding:8px 12px;font-size:12.5px;max-width:270px}
.prow .p b{display:block;font-size:13px}.prow .p.badp{border-color:var(--bad);background:var(--bad-bg)}
#dataBtn svg.i{display:inline-block;vertical-align:-3px;margin-right:6px}
@media (max-width:900px){.dflow{flex-wrap:wrap}.scards{grid-template-columns:1fr}.req .two2{grid-template-columns:1fr}}
@media (max-width:1050px){.clients,.two{grid-template-columns:1fr}.tiles{grid-template-columns:1fr 1fr}header{flex-wrap:wrap}}
</style></head><body>
<header>
  <div class="brand"><h1>AI calling agent · live</h1><p>Watch it run 3 clients’ phone campaigns for 10 days and improve them on its own.</p></div>
  <div class="time"><div class="c" id="clock">Day 1 · 12:00 AM</div><div class="days" id="days"></div></div>
  <div class="controls">
    <button id="dataBtn"><span data-i="database" data-s="16"></span>See the data</button>
    <button id="about"><span data-i="info" data-s="16"></span>How it works</button>
    <button id="play">Play</button><button id="step" title="move forward one step">Step</button>
    <div class="seg" id="speed"><button data-d="1.2">Slow</button><button data-d="0.6">Normal</button><button data-d="0.15">Fast</button></div>
  </div>
</header>
<div class="ov" id="intro" role="dialog" aria-modal="true" aria-label="How it works">
 <div class="modal">
  <div class="mtop"><div class="steps" id="introDots"></div><button class="x" id="introX" title="Close"><span data-i="x" data-s="20"></span></button></div>
  
<div class="slide on">
  <div class="kicker">1 · The platform</div>
  <h2>AI agents that phone customers for insurers and lenders</h2>
  <p class="lead">A voice-AI platform runs automated phone agents for insurers and lenders (here, demo clients): renewal reminders, KYC follow-ups, loan cancellation checks. Each kind of calling campaign is a <b>workflow</b>.</p>
  <div class="flowrow">
    <div class="box t-ask"><div class="bi"><span data-i="landmark" data-s="24"></span></div><b>Insurers & lenders</b><span>the clients, who upload customers to call</span></div><div class="arrow h"><span data-i="arrow-right" data-s="22"></span></div>
    <div class="box t-test"><div class="bi"><span data-i="bot" data-s="24"></span></div><b>AI phone agent</b><span>calls each customer and holds the conversation</span></div><div class="arrow h"><span data-i="arrow-right" data-s="22"></span></div>
    <div class="box t-good"><div class="bi"><span data-i="users" data-s="24"></span></div><b>Customers</b><span>answer or not, then say yes, no, or hang up</span></div>
  </div>
  <div class="sub2" style="text-align:center">Every agent has settings that decide how well it does</div>
  <div class="chips">
    <span class="c"><span data-i="message-square" data-s="15"></span>Greeting</span>
    <span class="c"><span data-i="mic" data-s="15"></span>Voice</span>
    <span class="c"><span data-i="phone" data-s="15"></span>Number it calls from</span>
    <span class="c"><span data-i="file-text" data-s="15"></span>Script</span>
    <span class="c"><span data-i="clock" data-s="15"></span>Time of day</span>
  </div>
  <p class="note">Today a person sets these once and rarely revisits them, so the agent never gets better.</p>
</div>

<div class="slide">
  <div class="kicker">2 · The goal</div>
  <h2>Let the agent improve itself, safely</h2>
  <p class="lead">Two numbers decide whether a campaign is working. The agent should push them up on its own, without ever breaking the clients’ rules.</p>
  <div class="grid2">
    <div class="run t-ask"><div class="bi"><span data-i="phone" data-s="22"></span></div><div><b>Do people answer?</b><span>pickup: of the calls made, how many connect</span></div></div>
    <div class="run t-good"><div class="bi"><span data-i="user-check" data-s="22"></span></div><div><b>Do they stay to a clear yes or no?</b><span>engagement: of those who answer, how many finish</span></div></div>
  </div>
  <div class="sub2">The rules, because these clients are regulated</div>
  <div class="grid2">
    <div class="rule"><div class="ri"><span data-i="lock" data-s="18"></span></div><div><b>Asks a human first</b> before changing anything a customer hears</div></div>
    <div class="rule"><div class="ri"><span data-i="zap" data-s="18"></span></div><div><b>Small background fixes are automatic</b>, but only where the client allows it</div></div>
    <div class="rule"><div class="ri"><span data-i="chart-column" data-s="18"></span></div><div><b>Acts on patterns</b> across hundreds of calls, never on one call</div></div>
    <div class="rule"><div class="ri"><span data-i="notebook-pen" data-s="18"></span></div><div><b>Writes every decision down</b>, so anyone can ask “why did this change?”</div></div>
  </div>
</div>

<div class="slide">
  <div class="kicker">3 · What the agent does</div>
  <h2>One loop, every few minutes, all day</h2>
  <p class="lead">This is the part that was built. The same five steps run again and again for every campaign.</p>
  <div class="loop5">
    <div class="n t-info"><div class="bi"><span data-i="ear" data-s="24"></span></div><b>Listen</b><span>reads the result of every call</span></div><div class="ar"><span data-i="chevron-right" data-s="20"></span></div>
    <div class="n t-warn"><div class="bi"><span data-i="scan-search" data-s="24"></span></div><b>Notice</b><span>spots a problem or a chance to do better</span></div><div class="ar"><span data-i="chevron-right" data-s="20"></span></div>
    <div class="n t-test"><div class="bi"><span data-i="flask-conical" data-s="24"></span></div><b>Try</b><span>tests ideas on a small share of calls, picks winners with statistics</span></div><div class="ar"><span data-i="chevron-right" data-s="20"></span></div>
    <div class="n t-ask"><div class="bi"><span data-i="hand" data-s="24"></span></div><b>Ask</b><span>gets the client’s OK for anything customers hear</span></div><div class="ar"><span data-i="chevron-right" data-s="20"></span></div>
    <div class="n t-good"><div class="bi"><span data-i="circle-check-big" data-s="24"></span></div><b>Apply & check</b><span>makes the change, keeps watching, rolls back if it stops working</span></div>
  </div>
  <div class="loopback"><span data-i="repeat" data-s="14"></span>then it starts again</div>
</div>

<div class="slide">
  <div class="kicker">4 · What you’re about to see</div>
  <h2>10 days of calls for 3 clients, sped up to a few minutes</h2>
  <p class="lead">There is no real phone system here. A simulator plays the outside world, and the agent talks to it exactly as it would talk to a real one.</p>
  <div class="flowrow">
    <div class="box t-info"><div class="bi"><span data-i="server" data-s="24"></span></div><b>Simulator</b><span>a realistic fake world: customers, phone numbers, busy approvers, supervisors who make their own changes</span></div><div class="arrow h"><span data-i="arrow-left-right" data-s="22"></span></div>
    <div class="box t-test hl"><div class="bi"><span data-i="bot" data-s="24"></span></div><b>The agent</b><span>the real code; it only knows what the simulator tells it</span></div><div class="arrow h"><span data-i="arrow-right" data-s="22"></span></div>
    <div class="box t-ask"><div class="bi"><span data-i="layout-dashboard" data-s="24"></span></div><b>This page</b><span>a live window into the agent’s own records</span></div>
  </div>
  <div class="sub2">Moments to watch for</div>
  <div class="tl">
    <div class="t t-good"><b>Day 1</b>calls people at better hours; starts testing greetings and voices</div>
    <div class="t t-warn"><b>Days 2–3</b>spots phone numbers people ignore and moves calls off them</div>
    <div class="t t-bad"><b>Day 4, noon</b>someone ships a bad script; the agent catches it, asks to switch back, and confirms the fix</div>
    <div class="t t-test"><b>Day 6</b>a winning greeting stops winning, so it is rolled back</div>
  </div>
</div>

<div class="slide">
  <div class="kicker">5 · How results are measured</div>
  <h2>The same 10 days, run twice</h2>
  <p class="lead">Same customers, same call volumes. The only difference is the agent, so any gap between the two runs is its effect.</p>
  <div class="cmp">
    <div class="run t-info"><div class="bi"><span data-i="phone-off" data-s="22"></span></div><div><b>Run A: no agent</b><span>settings stay as the client set them</span></div></div>
    <div class="arrow"><span data-i="git-compare" data-s="24"></span></div>
    <div class="run t-good"><div class="bi"><span data-i="bot" data-s="22"></span></div><div><b>Run B: with the agent</b><span>the run you are about to watch</span></div></div>
  </div>
  <div class="mt" id="introResults">
    <div class="m"><div class="v">?</div><div class="l">more customers reach a clear yes or no</div></div>
    <div class="m"><div class="v">?</div><div class="l">more people answer the phone</div></div>
    <div class="m"><div class="v">?</div><div class="l">changes that made things worse</div></div>
    <div class="m"><div class="v">?</div><div class="l">to catch a bad script and replace it</div></div>
  </div>
  <p class="note" id="introResNote">The numbers fill in when the run finishes.</p>
</div>

  <div class="mfoot"><button id="introPrev"><span data-i="chevron-left" data-s="16"></span> Back</button><span class="cnt" id="introCnt"></span><button class="go" id="introNext">Next <span data-i="chevron-right" data-s="16"></span></button></div>
 </div>
</div>
<div class="ov hide" id="dataOv" role="dialog" aria-modal="true" aria-label="The data">
 <div class="modal wide">
  <div class="mtop"><div style="flex:1"><div class="kicker">What is running in the background</div><div style="font-size:19px;font-weight:700;letter-spacing:-.01em">The data, from input to output <span class="sub" id="dataNow" style="font-weight:400;color:var(--mute);font-size:13px"></span></div></div><button class="x" id="dataX" title="Close"><span data-i="x" data-s="20"></span></button></div>
  <div class="dflow">
   <button class="dtab t-ask on" data-t="0"><div class="bi"><span data-i="file-cog" data-s="20"></span></div><div><b>1 · The setup</b><span>input the agent can see</span></div></button>
   <div class="arrow"><span data-i="chevron-right" data-s="18"></span></div>
   <button class="dtab t-bad" data-t="1"><div class="bi"><span data-i="eye-off" data-s="20"></span></div><div><b>2 · Secret answers</b><span>hidden from the agent</span></div></button>
   <div class="arrow"><span data-i="chevron-right" data-s="18"></span></div>
   <button class="dtab t-good" data-t="2"><div class="bi"><span data-i="phone-incoming" data-s="20"></span></div><div><b>3 · Call records</b><span>what the agent receives</span></div></button>
   <div class="arrow"><span data-i="chevron-right" data-s="18"></span></div>
   <button class="dtab t-test" data-t="3"><div class="bi"><span data-i="send" data-s="20"></span></div><div><b>4 · What it sends</b><span>the agent's requests</span></div></button>
  </div>
  <div class="dpane on" id="dp0"></div><div class="dpane" id="dp1"></div><div class="dpane" id="dp2"></div><div class="dpane" id="dp3"></div>
 </div>
</div>
<main>
  <section class="result" id="result" style="display:none"></section>
  <section class="hero" id="hero"><div class="ic"></div><div><div class="label">Right now</div><div class="tx">Connecting…</div></div></section>

  <section class="card loopwrap">
    <div class="label">How the agent works, every few minutes, all day</div>
    <div class="loop" id="loop"></div>
    <div class="loopnote"><span data-i="refresh-cw" data-s="14"></span>then it does it all again</div>
  </section>

  <section class="clients" id="clients"></section>

  <div class="two">
    <section class="card"><div class="label">What the agent did</div><div class="diary" id="diary"></div></section>
    <section class="card"><div class="label">Rules it never breaks</div>
      <ul class="rules">
        <li><span data-i="lock" data-s="18"></span><span><b>Asks first</b> before changing anything a customer hears: the greeting, voice or script.</span></li>
        <li><span data-i="zap" data-s="18"></span><span><b>Small background fixes are automatic</b>, like call timing or which number to call from, but only where the client allows it.</span></li>
        <li><span data-i="chart-column" data-s="18"></span><span><b>Acts on patterns</b> across hundreds of calls, never on a single call.</span></li>
        <li><span data-i="flask-conical" data-s="18"></span><span><b>Tests on a small slice first</b>, at most 30% of calls, and picks winners with statistics, not guesses.</span></li>
        <li><span data-i="notebook-pen" data-s="18"></span><span><b>Writes everything down</b>, so anyone can ask “why did this change, and who approved it?”</span></li>
      </ul>
    </section>
  </div>
  <div class="tech"><a href="/__tech">technical view (raw HTTP calls, logs) →</a></div>
</main>
<script>
const ICONS={"arrow-left-right": "<path d=\"M8 3 4 7l4 4\" /> <path d=\"M4 7h16\" /> <path d=\"m16 21 4-4-4-4\" /> <path d=\"M20 17H4\" />", "arrow-right": "<path d=\"M5 12h14\" /> <path d=\"m12 5 7 7-7 7\" />", "bot": "<path d=\"M12 8V4H8\" /> <rect width=\"16\" height=\"12\" x=\"4\" y=\"8\" rx=\"2\" /> <path d=\"M2 14h2\" /> <path d=\"M20 14h2\" /> <path d=\"M15 13v2\" /> <path d=\"M9 13v2\" />", "brain": "<path d=\"M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z\" /> <path d=\"M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z\" /> <path d=\"M15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4\" /> <path d=\"M17.599 6.5a3 3 0 0 0 .399-1.375\" /> <path d=\"M6.003 5.125A3 3 0 0 0 6.401 6.5\" /> <path d=\"M3.477 10.896a4 4 0 0 1 .585-.396\" /> <path d=\"M19.938 10.5a4 4 0 0 1 .585.396\" /> <path d=\"M6 18a4 4 0 0 1-1.967-.516\" /> <path d=\"M19.967 17.484A4 4 0 0 1 18 18\" />", "building-2": "<path d=\"M6 22V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v18Z\" /> <path d=\"M6 12H4a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2h2\" /> <path d=\"M18 9h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-2\" /> <path d=\"M10 6h4\" /> <path d=\"M10 10h4\" /> <path d=\"M10 14h4\" /> <path d=\"M10 18h4\" />", "calendar-clock": "<path d=\"M21 7.5V6a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h3.5\" /> <path d=\"M16 2v4\" /> <path d=\"M8 2v4\" /> <path d=\"M3 10h5\" /> <path d=\"M17.5 17.5 16 16.3V14\" /> <circle cx=\"16\" cy=\"16\" r=\"6\" />", "calendar-days": "<path d=\"M8 2v4\" /> <path d=\"M16 2v4\" /> <rect width=\"18\" height=\"18\" x=\"3\" y=\"4\" rx=\"2\" /> <path d=\"M3 10h18\" /> <path d=\"M8 14h.01\" /> <path d=\"M12 14h.01\" /> <path d=\"M16 14h.01\" /> <path d=\"M8 18h.01\" /> <path d=\"M12 18h.01\" /> <path d=\"M16 18h.01\" />", "chart-column": "<path d=\"M3 3v16a2 2 0 0 0 2 2h16\" /> <path d=\"M18 17V9\" /> <path d=\"M13 17V5\" /> <path d=\"M8 17v-3\" />", "check": "<path d=\"M20 6 9 17l-5-5\" />", "chevron-left": "<path d=\"m15 18-6-6 6-6\" />", "chevron-right": "<path d=\"m9 18 6-6-6-6\" />", "circle-check-big": "<path d=\"M21.801 10A10 10 0 1 1 17 3.335\" /> <path d=\"m9 11 3 3L22 4\" />", "circle-dashed": "<path d=\"M10.1 2.182a10 10 0 0 1 3.8 0\" /> <path d=\"M13.9 21.818a10 10 0 0 1-3.8 0\" /> <path d=\"M17.609 3.721a10 10 0 0 1 2.69 2.7\" /> <path d=\"M2.182 13.9a10 10 0 0 1 0-3.8\" /> <path d=\"M20.279 17.609a10 10 0 0 1-2.7 2.69\" /> <path d=\"M21.818 10.1a10 10 0 0 1 0 3.8\" /> <path d=\"M3.721 6.391a10 10 0 0 1 2.7-2.69\" /> <path d=\"M6.391 20.279a10 10 0 0 1-2.69-2.7\" />", "circle-help": "<circle cx=\"12\" cy=\"12\" r=\"10\" /> <path d=\"M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3\" /> <path d=\"M12 17h.01\" />", "circle-x": "<circle cx=\"12\" cy=\"12\" r=\"10\" /> <path d=\"m15 9-6 6\" /> <path d=\"m9 9 6 6\" />", "clock": "<circle cx=\"12\" cy=\"12\" r=\"10\" /> <polyline points=\"12 6 12 12 16 14\" />", "database": "<ellipse cx=\"12\" cy=\"5\" rx=\"9\" ry=\"3\" /> <path d=\"M3 5V19A9 3 0 0 0 21 19V5\" /> <path d=\"M3 12A9 3 0 0 0 21 12\" />", "ear": "<path d=\"M6 8.5a6.5 6.5 0 1 1 13 0c0 6-6 6-6 10a3.5 3.5 0 1 1-7 0\" /> <path d=\"M15 8.5a2.5 2.5 0 0 0-5 0v1a2 2 0 1 1 0 4\" />", "eye-off": "<path d=\"M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49\" /> <path d=\"M14.084 14.158a3 3 0 0 1-4.242-4.242\" /> <path d=\"M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143\" /> <path d=\"m2 2 20 20\" />", "file-cog": "<path d=\"M14 2v4a2 2 0 0 0 2 2h4\" /> <path d=\"m3.2 12.9-.9-.4\" /> <path d=\"m3.2 15.1-.9.4\" /> <path d=\"M4.677 21.5a2 2 0 0 0 1.313.5H18a2 2 0 0 0 2-2V7l-5-5H6a2 2 0 0 0-2 2v2.5\" /> <path d=\"m4.9 11.2-.4-.9\" /> <path d=\"m4.9 16.8-.4.9\" /> <path d=\"m7.5 10.3-.4.9\" /> <path d=\"m7.5 17.7-.4-.9\" /> <path d=\"m9.7 12.5-.9.4\" /> <path d=\"m9.7 15.5-.9-.4\" /> <circle cx=\"6\" cy=\"14\" r=\"3\" />", "file-text": "<path d=\"M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z\" /> <path d=\"M14 2v4a2 2 0 0 0 2 2h4\" /> <path d=\"M10 9H8\" /> <path d=\"M16 13H8\" /> <path d=\"M16 17H8\" />", "flag": "<path d=\"M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z\" /> <line x1=\"4\" x2=\"4\" y1=\"22\" y2=\"15\" />", "flask-conical": "<path d=\"M10 2v7.527a2 2 0 0 1-.211.896L4.72 20.55a1 1 0 0 0 .9 1.45h12.76a1 1 0 0 0 .9-1.45l-5.069-10.127A2 2 0 0 1 14 9.527V2\" /> <path d=\"M8.5 2h7\" /> <path d=\"M7 16h10\" />", "git-compare": "<circle cx=\"18\" cy=\"18\" r=\"3\" /> <circle cx=\"6\" cy=\"6\" r=\"3\" /> <path d=\"M13 6h3a2 2 0 0 1 2 2v7\" /> <path d=\"M11 18H8a2 2 0 0 1-2-2V9\" />", "hand": "<path d=\"M18 11V6a2 2 0 0 0-2-2a2 2 0 0 0-2 2\" /> <path d=\"M14 10V4a2 2 0 0 0-2-2a2 2 0 0 0-2 2v2\" /> <path d=\"M10 10.5V6a2 2 0 0 0-2-2a2 2 0 0 0-2 2v8\" /> <path d=\"M18 8a2 2 0 1 1 4 0v6a8 8 0 0 1-8 8h-2c-2.8 0-4.5-.86-5.99-2.34l-3.6-3.6a2 2 0 0 1 2.83-2.82L7 15\" />", "handshake": "<path d=\"m11 17 2 2a1 1 0 1 0 3-3\" /> <path d=\"m14 14 2.5 2.5a1 1 0 1 0 3-3l-3.88-3.88a3 3 0 0 0-4.24 0l-.88.88a1 1 0 1 1-3-3l2.81-2.81a5.79 5.79 0 0 1 7.06-.87l.47.28a2 2 0 0 0 1.42.25L21 4\" /> <path d=\"m21 3 1 11h-2\" /> <path d=\"M3 3 2 14l6.5 6.5a1 1 0 1 0 3-3\" /> <path d=\"M3 4h8\" />", "hourglass": "<path d=\"M5 22h14\" /> <path d=\"M5 2h14\" /> <path d=\"M17 22v-4.172a2 2 0 0 0-.586-1.414L12 12l-4.414 4.414A2 2 0 0 0 7 17.828V22\" /> <path d=\"M7 2v4.172a2 2 0 0 0 .586 1.414L12 12l4.414-4.414A2 2 0 0 0 17 6.172V2\" />", "info": "<circle cx=\"12\" cy=\"12\" r=\"10\" /> <path d=\"M12 16v-4\" /> <path d=\"M12 8h.01\" />", "landmark": "<line x1=\"3\" x2=\"21\" y1=\"22\" y2=\"22\" /> <line x1=\"6\" x2=\"6\" y1=\"18\" y2=\"11\" /> <line x1=\"10\" x2=\"10\" y1=\"18\" y2=\"11\" /> <line x1=\"14\" x2=\"14\" y1=\"18\" y2=\"11\" /> <line x1=\"18\" x2=\"18\" y1=\"18\" y2=\"11\" /> <polygon points=\"12 2 20 7 4 7\" />", "layout-dashboard": "<rect width=\"7\" height=\"9\" x=\"3\" y=\"3\" rx=\"1\" /> <rect width=\"7\" height=\"5\" x=\"14\" y=\"3\" rx=\"1\" /> <rect width=\"7\" height=\"9\" x=\"14\" y=\"12\" rx=\"1\" /> <rect width=\"7\" height=\"5\" x=\"3\" y=\"16\" rx=\"1\" />", "lock": "<rect width=\"18\" height=\"11\" x=\"3\" y=\"11\" rx=\"2\" ry=\"2\" /> <path d=\"M7 11V7a5 5 0 0 1 10 0v4\" />", "message-square": "<path d=\"M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z\" />", "mic": "<path d=\"M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z\" /> <path d=\"M19 10v2a7 7 0 0 1-14 0v-2\" /> <line x1=\"12\" x2=\"12\" y1=\"19\" y2=\"22\" />", "microscope": "<path d=\"M6 18h8\" /> <path d=\"M3 22h18\" /> <path d=\"M14 22a7 7 0 1 0 0-14h-1\" /> <path d=\"M9 14h2\" /> <path d=\"M9 12a2 2 0 0 1-2-2V6h6v4a2 2 0 0 1-2 2Z\" /> <path d=\"M12 6V3a1 1 0 0 0-1-1H9a1 1 0 0 0-1 1v3\" />", "monitor": "<rect width=\"20\" height=\"14\" x=\"2\" y=\"3\" rx=\"2\" /> <line x1=\"8\" x2=\"16\" y1=\"21\" y2=\"21\" /> <line x1=\"12\" x2=\"12\" y1=\"17\" y2=\"21\" />", "moon": "<path d=\"M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z\" />", "notebook-pen": "<path d=\"M13.4 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-7.4\" /> <path d=\"M2 6h4\" /> <path d=\"M2 10h4\" /> <path d=\"M2 14h4\" /> <path d=\"M2 18h4\" /> <path d=\"M21.378 5.626a1 1 0 1 0-3.004-3.004l-5.01 5.012a2 2 0 0 0-.506.854l-.837 2.87a.5.5 0 0 0 .62.62l2.87-.837a2 2 0 0 0 .854-.506z\" />", "pause": "<rect x=\"14\" y=\"4\" width=\"4\" height=\"16\" rx=\"1\" /> <rect x=\"6\" y=\"4\" width=\"4\" height=\"16\" rx=\"1\" />", "phone-forwarded": "<polyline points=\"18 2 22 6 18 10\" /> <line x1=\"14\" x2=\"22\" y1=\"6\" y2=\"6\" /> <path d=\"M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z\" />", "phone-incoming": "<polyline points=\"16 2 16 8 22 8\" /> <line x1=\"22\" x2=\"16\" y1=\"2\" y2=\"8\" /> <path d=\"M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z\" />", "phone-off": "<path d=\"M10.68 13.31a16 16 0 0 0 3.41 2.6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7 2 2 0 0 1 1.72 2v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.42 19.42 0 0 1-3.33-2.67m-2.67-3.34a19.79 19.79 0 0 1-3.07-8.63A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91\" /> <line x1=\"22\" x2=\"2\" y1=\"2\" y2=\"22\" />", "phone": "<path d=\"M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z\" />", "play": "<polygon points=\"6 3 20 12 6 21 6 3\" />", "radio": "<path d=\"M4.9 19.1C1 15.2 1 8.8 4.9 4.9\" /> <path d=\"M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5\" /> <circle cx=\"12\" cy=\"12\" r=\"2\" /> <path d=\"M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5\" /> <path d=\"M19.1 4.9C23 8.8 23 15.1 19.1 19\" />", "refresh-cw": "<path d=\"M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8\" /> <path d=\"M21 3v5h-5\" /> <path d=\"M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16\" /> <path d=\"M8 16H3v5\" />", "repeat": "<path d=\"m17 2 4 4-4 4\" /> <path d=\"M3 11v-1a4 4 0 0 1 4-4h14\" /> <path d=\"m7 22-4-4 4-4\" /> <path d=\"M21 13v1a4 4 0 0 1-4 4H3\" />", "rocket": "<path d=\"M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09z\" /> <path d=\"m12 15-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2z\" /> <path d=\"M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0\" /> <path d=\"M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5\" />", "scan-search": "<path d=\"M3 7V5a2 2 0 0 1 2-2h2\" /> <path d=\"M17 3h2a2 2 0 0 1 2 2v2\" /> <path d=\"M21 17v2a2 2 0 0 1-2 2h-2\" /> <path d=\"M7 21H5a2 2 0 0 1-2-2v-2\" /> <circle cx=\"12\" cy=\"12\" r=\"3\" /> <path d=\"m16 16-1.9-1.9\" />", "scissors": "<circle cx=\"6\" cy=\"6\" r=\"3\" /> <path d=\"M8.12 8.12 12 12\" /> <path d=\"M20 4 8.12 15.88\" /> <circle cx=\"6\" cy=\"18\" r=\"3\" /> <path d=\"M14.8 14.8 20 20\" />", "send": "<path d=\"M14.536 21.686a.5.5 0 0 0 .937-.024l6.5-19a.496.496 0 0 0-.635-.635l-19 6.5a.5.5 0 0 0-.024.937l7.93 3.18a2 2 0 0 1 1.112 1.11z\" /> <path d=\"m21.854 2.147-10.94 10.939\" />", "server": "<rect width=\"20\" height=\"8\" x=\"2\" y=\"2\" rx=\"2\" ry=\"2\" /> <rect width=\"20\" height=\"8\" x=\"2\" y=\"14\" rx=\"2\" ry=\"2\" /> <line x1=\"6\" x2=\"6.01\" y1=\"6\" y2=\"6\" /> <line x1=\"6\" x2=\"6.01\" y1=\"18\" y2=\"18\" />", "shield-check": "<path d=\"M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z\" /> <path d=\"m9 12 2 2 4-4\" />", "siren": "<path d=\"M7 18v-6a5 5 0 1 1 10 0v6\" /> <path d=\"M5 21a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-1a2 2 0 0 0-2-2H7a2 2 0 0 0-2 2z\" /> <path d=\"M21 12h1\" /> <path d=\"M18.5 4.5 18 5\" /> <path d=\"M2 12h1\" /> <path d=\"M12 2v1\" /> <path d=\"m4.929 4.929.707.707\" /> <path d=\"M12 12v6\" />", "sliders-horizontal": "<line x1=\"21\" x2=\"14\" y1=\"4\" y2=\"4\" /> <line x1=\"10\" x2=\"3\" y1=\"4\" y2=\"4\" /> <line x1=\"21\" x2=\"12\" y1=\"12\" y2=\"12\" /> <line x1=\"8\" x2=\"3\" y1=\"12\" y2=\"12\" /> <line x1=\"21\" x2=\"16\" y1=\"20\" y2=\"20\" /> <line x1=\"12\" x2=\"3\" y1=\"20\" y2=\"20\" /> <line x1=\"14\" x2=\"14\" y1=\"2\" y2=\"6\" /> <line x1=\"8\" x2=\"8\" y1=\"10\" y2=\"14\" /> <line x1=\"16\" x2=\"16\" y1=\"18\" y2=\"22\" />", "target": "<circle cx=\"12\" cy=\"12\" r=\"10\" /> <circle cx=\"12\" cy=\"12\" r=\"6\" /> <circle cx=\"12\" cy=\"12\" r=\"2\" />", "thumbs-down": "<path d=\"M17 14V2\" /> <path d=\"M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z\" />", "thumbs-up": "<path d=\"M7 10v12\" /> <path d=\"M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z\" />", "trending-down": "<polyline points=\"22 17 13.5 8.5 8.5 13.5 2 7\" /> <polyline points=\"16 17 22 17 22 11\" />", "trending-up": "<polyline points=\"22 7 13.5 15.5 8.5 10.5 2 17\" /> <polyline points=\"16 7 22 7 22 13\" />", "triangle-alert": "<path d=\"m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3\" /> <path d=\"M12 9v4\" /> <path d=\"M12 17h.01\" />", "trophy": "<path d=\"M6 9H4.5a2.5 2.5 0 0 1 0-5H6\" /> <path d=\"M18 9h1.5a2.5 2.5 0 0 0 0-5H18\" /> <path d=\"M4 22h16\" /> <path d=\"M10 14.66V17c0 .55-.47.98-.97 1.21C7.85 18.75 7 20.24 7 22\" /> <path d=\"M14 14.66V17c0 .55.47.98.97 1.21C16.15 18.75 17 20.24 17 22\" /> <path d=\"M18 2H6v7a6 6 0 0 0 12 0V2Z\" />", "undo-2": "<path d=\"M9 14 4 9l5-5\" /> <path d=\"M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5a5.5 5.5 0 0 1-5.5 5.5H11\" />", "user-check": "<path d=\"M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2\" /> <circle cx=\"9\" cy=\"7\" r=\"4\" /> <polyline points=\"16 11 18 13 22 9\" />", "user-pen": "<path d=\"M11.5 15H7a4 4 0 0 0-4 4v2\" /> <path d=\"M21.378 16.626a1 1 0 0 0-3.004-3.004l-4.01 4.012a2 2 0 0 0-.506.854l-.837 2.87a.5.5 0 0 0 .62.62l2.87-.837a2 2 0 0 0 .854-.506z\" /> <circle cx=\"10\" cy=\"7\" r=\"4\" />", "users": "<path d=\"M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2\" /> <circle cx=\"9\" cy=\"7\" r=\"4\" /> <path d=\"M22 21v-2a4 4 0 0 0-3-3.87\" /> <path d=\"M16 3.13a4 4 0 0 1 0 7.75\" />", "wrench": "<path d=\"M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z\" />", "x": "<path d=\"M18 6 6 18\" /> <path d=\"m6 6 12 12\" />", "zap": "<path d=\"M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z\" />"};
const ic=(n,s=20,w=2)=>`<svg class="i" width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${w}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[n]||ICONS.radio}</svg>`;
const fillIcons=root=>root.querySelectorAll('[data-i]').forEach(e=>{if(!e.firstChild)e.innerHTML=ic(e.dataset.i,+(e.dataset.s||18))});
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const cap=s=>s?s[0].toUpperCase()+s.slice(1):"";
const pretty=s=>String(s||"").split("_").map(cap).join(" ");
const DIM={welcome_message:"greeting",voice:"voice",caller_id:"phone number",prompt_version:"script",schedule:"call timing",cohorts:"customer groups"};
const dim=k=>DIM[k]||String(k||"").replace(/_/g," ");
const pct=v=>v==null||isNaN(v)?"—":Math.round(v*100)+"%";
const STEPS=[["listen","ear","Listen","Reads the result of every call","info"],
 ["notice","scan-search","Notice","Spots problems and chances to do better","warn"],
 ["try","flask-conical","Try","Tests ideas on a small share of calls","test"],
 ["ask","hand","Ask","Gets the client’s OK (small safe fixes are automatic)","ask"],
 ["apply","circle-check-big","Apply & check","Makes the change, then checks it helped","good"]];
const PAL=["#2a5db0","#2e8a8a","#6b46b0","#b26b00","#c0392b","#2e7d4f"];
let S=null,heroUntil=0,hero=null,lastKey=null,first=true,seen=new Set();

function clock(m,short){const d=Math.floor(m/1440),r=((m%1440)+1440)%1440,h=Math.floor(r/60),mi=r%60;
 const t=`${h%12||12}:${String(mi).padStart(2,"0")} ${h<12?"AM":"PM"}`;return short?`Day ${d+1}, ${t}`:`Day ${d+1} · ${t}`}
function wfOf(wid){return (S.wf||[]).find(w=>w.wid===wid)}
function client(wid){const w=wfOf(wid);return w?pretty(w.tenant):""}
function wfName(w){return cap(String(w.use_case||w.wid).replace(/\s*\(.*?\)\s*/g,"").replace(/premium /,"").trim())}
function plainChange(s){return cap(String(s||"").split(/;\s*/).map(p=>{let m;
 if(/Call each of \d+ customer groups/.test(p))return "call each age group at the hours they usually answer";
 if(m=/Test (.+) against (\w+) for (welcome message|voice) on (\d+)% of calls/.exec(p))return `test new ${m[3]==="voice"?"voices":"greetings"} against ${m[2]} on ${m[4]}% of calls`;
 if(m=/Probe unused caller ID\(s\) (.+) at (\d+)%/.exec(p))return `try spare phone numbers on ${m[2]}% of calls`;
 if(/spread calls across healthy caller IDs/.test(p))return "spread calls across the healthy numbers";
 if(m=/Move calls off unhealthy caller ID\(s\) \[(.+)\]/.exec(p))return `stop calling from number ${m[1].replace(/'/g,"")}`;
 if(m=/switch prompt (\w+) → (\w+)/.exec(p))return `switch the script back from ${m[1]} to ${m[2]} to stop the made-up answers`;
 if(m=/Make (\w+) the main (welcome message|voice) \(\+([\d.]+)%/.exec(p))return `make ${dim(m[2]==="voice"?"voice":"welcome_message")} ${m[1]} the main one (${Math.round(+m[3])}% more people stay on the call)`;
 if(m=/Stop (\w+) for (welcome message|voice)/.exec(p))return `stop using ${m[2]==="voice"?"voice":"greeting"} ${m[1]}, it is clearly worse`;
 if(m=/Halve (welcome message|voice) (\w+)/.exec(p))return `cut ${m[1]==="voice"?"voice":"greeting"} ${m[2]} to half the calls, its lead is fading`;
 if(m=/Roll back (welcome message|voice) (\w+) → (\w+)/.exec(p))return `go back from ${m[1]==="voice"?"voice":"greeting"} ${m[2]} to ${m[3]}, it stopped winning`;
 return p.replace(/welcome message/g,"greeting").replace(/caller ID\(?s?\)?/g,"phone number").replace(/prompt/g,"script")}).join(", and "))}

function tr(d){const x=d.data||{},s=d.summary||"";let m;
 switch(d.kind){
 case "controller_started":return{i:"rocket",t:`Agent started. It first studied ${(x.calls||0).toLocaleString()} past calls to learn what works`,step:"listen",tone:"info",key:1};
 case "cohorts_chosen":return{i:"brain",t:"Learned from past calls that people of different ages pick up at different hours",step:"notice",tone:"info"};
 case "did_flagged":m=/caller ID (\w+) answering at (\d+)%/.exec(s)||[];return{i:"trending-down",t:`Phone number ${m[1]} is being ignored: ${100-(+m[2]||0)}% fewer people answer it than the others`,step:"notice",tone:"bad",key:1};
 case "did_recovered":m=/\['(\w+)'/.exec(s)||[];return{i:"trending-up",t:`Phone number ${m[1]||""} is working well again`,step:"notice",tone:"good"};
 case "caller_id_live":return{i:"phone-forwarded",t:"Shifted calls toward the phone numbers people answer",step:"apply",tone:"good"};
 case "schedule_live":return{i:"clock",t:"Now calling each age group at the hours they usually answer",step:"apply",tone:"good"};
 case "experiment_started":{const n=Object.keys(x.arms||{}).length;return{i:"flask-conical",t:`Started a test: ${n} ${dim(x.dim)}s, each tried on a small share of calls`,step:"try",tone:"test",key:1}}
 case "experiment_arm_dropped":m=/(\w+): dropped \['(\w+)'/.exec(s)||[];return{i:"scissors",t:`Dropped ${dim(m[1])} ${m[2]} from the test: clearly worse`,step:"try",tone:"test"};
 case "experiment_promoted":return{i:"trophy",t:`${cap(dim(x.dim))} ${x.champion} won the test and is now used on most calls`,step:"apply",tone:"good",key:1};
 case "decay_suspected":m=/^(\w+) (\w+)/.exec(s)||[];return{i:"circle-help",t:`${cap(dim(m[1]))} ${m[2]} may have stopped working. Double-checking with a 50/50 split`,step:"notice",tone:"warn"};
 case "decay_detected":m=/^(\w+) (\w+)/.exec(s)||[];return{i:"trending-down",t:`Confirmed: ${dim(m[1])} ${m[2]} isn’t better any more, so the agent rolls it back`,step:"notice",tone:"bad",key:1};
 case "demote_step":{const k=Object.keys(x)[0];return{i:"arrow-left-right",t:`Put the ${dim(k)} on a 50/50 split while it double-checks`,step:"apply",tone:"warn"}}
 case "rollback_step":{const k=Object.keys(x)[0];return{i:"undo-2",t:`Rolled the ${dim(k)} back to ${Object.keys((x[k]||{}).to||{}).join(", ")}`,step:"apply",tone:"good",key:1}}
 case "supervisor_edit":{m=/\[(.*?)\]/.exec(s);const ds=m?m[1].replace(/'/g,"").split(", ").map(dim).join(" and "):"settings";return{i:"user-pen",t:`A person at the client changed the ${ds} by hand. The agent keeps their choice`,step:"notice",tone:"warn",key:1}}
 case "experiment_ended_by_supervisor":m=/^(\w+) experiment/.exec(s)||[];return{i:"handshake",t:`Stopped its own ${dim(m[1])} test so it doesn’t fight that person’s change`,step:"notice",tone:"info"};
 case "validation_run":{const ok=x.pass_rate>=0.97;return{i:"microscope",t:`Tested script ${x.prompt_version} on ${x.n} practice calls: ${(x.pass_rate*100).toFixed(1)}% correct, ${ok?"safe":"not safe (needs 97%)"}`,step:"try",tone:ok?"good":"bad",key:1}}
 case "incident_opened":return{i:"siren",t:`Problem! The new script ${x.prompt||""} makes things up too often`,step:"notice",tone:"bad",key:1};
 case "incident_fix_applied":m=/^(\w+)/.exec(s)||[];return{i:"wrench",t:`Switched to the safe script ${m[1]}, now checking that it works`,step:"apply",tone:"good",key:1};
 case "incident_resolved":return{i:"shield-check",t:`Fixed: made-up answers are back to normal (${((x.rate||0)*100).toFixed(1)}%) and people still stay on the call`,step:"apply",tone:"good",key:1};
 case "proposal_submitted":return{i:"hand",t:`Asked for approval: ${plainChange(s.split(": ").slice(1).join(": "))}`,step:"ask",tone:"ask",key:1};
 case "approval_decided":{const st=x.state;if(st==="REJECTED")return{i:"thumbs-down",t:"The client said no. The agent will re-plan with fresh data",step:"ask",tone:"warn",key:1};
  if(st==="EXPIRED")return{i:"hourglass",t:"No answer in time. The agent will ask again later",step:"ask",tone:"warn",key:1};
  return{i:"thumbs-up",t:"The client approved the change",step:"ask",tone:"good",key:1}}
 case "apply_failed":return{i:"triangle-alert",t:"Couldn’t apply: someone changed the settings in the meantime. The agent re-plans",step:"apply",tone:"warn"};
 case "controller_finished":return{i:"flag",t:"The 10 days are over",step:null,tone:"info"};
 default:return{i:"radio",t:s,step:null,tone:"info"}}}

document.querySelectorAll("#speed button").forEach(b=>b.onclick=()=>ctl({delay:+b.dataset.d}));
$("play").onclick=()=>ctl({paused:!(S&&S.paused)});$("step").onclick=()=>ctl({step:true});
async function ctl(body){await fetch("/__api/control",{method:"POST",body:JSON.stringify(body)});tick()}

function isNight(){const h=Math.floor((((S.sim_minute%1440)+1440)%1440)/60);const ws=(S.wf||[]).map(w=>w.window).filter(Boolean);
 const a=ws.length?Math.min(...ws.map(w=>w[0])):9,b=ws.length?Math.max(...ws.map(w=>w[1])):21;return h<a||h>=b}
function done(){return ["finished","graded"].includes(S.controller)||String(S.controller).startsWith("exited")}

function render(){
 const now=Date.now(),evs=(S.decisions||[]).map(d=>({d,t:tr(d)}));
 // header
 $("clock").textContent=done()&&S.end_minute&&S.sim_minute>=S.end_minute?`Day ${Math.round(S.end_minute/1440)} · finished`:clock(S.sim_minute);
 const nd=Math.round((S.end_minute||14400)/1440),cur=S.sim_minute/1440;
 $("days").innerHTML=Array.from({length:nd},(_,i)=>i+1<=cur?'<i class="done"></i>':i<cur?`<i class="now" style="--p:${((cur-i)*100).toFixed(0)}%"></i>`:"<i></i>").join("");
 {const pl=done()?"done":S.paused?"play":"pause";if($("play").dataset.st!==pl){$("play").dataset.st=pl;$("play").innerHTML=pl==="done"?ic("circle-check-big",16)+"Done":pl==="play"?ic("play",16)+"Play":ic("pause",16)+"Pause"}}$("play").disabled=$("step").disabled=done();
 document.querySelectorAll("#speed button").forEach(b=>b.classList.toggle("on",Math.abs(+b.dataset.d-S.delay)<.01));
 // right now
 const k=evs.find(e=>e.t.key);
 if(k&&k.d.id!==lastKey){if(!first){hero={...k.t,wid:k.d.wid,at:k.d.minute,pulse:1};heroUntil=now+(S.paused?6000:4200)}lastKey=k.d.id}
 let h;
 if(done())h={i:"flag",t:"Finished. The results are at the top of the page",tone:"good"};
 else if(hero&&now<heroUntil)h=hero;
 else if(!S.loops&&!(S.sim_minute>0))h=S.calls_hist?{i:"play",t:`Ready. The agent has studied ${S.calls_hist.toLocaleString()} past calls. Press Play to start.`,tone:"info"}:{i:"hourglass",t:"Starting up: the agent is reading two weeks of past calls…",tone:"info"};
 else if(S.paused)h={i:"pause",t:`Paused at ${clock(S.sim_minute,1)}. Press Play to continue, or Step to go one move at a time.`,tone:"info"};
 else if((S.pending||[]).length){const p=S.pending[0];h={i:"hourglass",t:`Waiting for ${client(p.wid)} to approve: ${plainChange(p.summary).replace(/^./,c=>c.toLowerCase())}`,tone:"ask",wid:p.wid}}
 else if(isNight())h={i:"moon",t:"Night time: no calls are made. The agent waits for the morning.",tone:"info"};
 else{const today=(S.wf||[]).reduce((a,w)=>a+((w.daily.find(x=>x.d===Math.floor(S.sim_minute/1440))||{}).n||0),0);
  h={i:"ear",t:`Listening to calls (${today.toLocaleString()} so far today). Nothing needs changing right now.`,tone:"info"}}
 const hw=h.wid?wfOf(h.wid):null;
 const heroEl=$("hero");const sig=h.t;
 if(heroEl.dataset.sig!==sig){heroEl.className=`hero t-${h.tone}${h.pulse?" pulse":""}`;heroEl.dataset.sig=sig;
  heroEl.innerHTML=`<div class="ic">${ic(h.i,28,1.75)}</div><div><div class="label">Right now</div><div class="tx">${esc(h.t)}</div>${hw?`<div class="who">${esc(pretty(hw.tenant))} · ${esc(wfName(hw))}${h.at!=null?" · "+clock(h.at,1):""}</div>`:""}</div>`}
 // loop
 const active=new Set(evs.filter(e=>e.d.minute>=S.sim_minute-60&&e.d.minute<=S.sim_minute&&e.t.step).map(e=>e.t.step));
 if(hero&&now<heroUntil&&hero.step)active.add(hero.step);
 const running=!S.paused&&!done();if(running&&!isNight())active.add("listen");
 const K=S.kinds||{},cnt=(...ks)=>ks.reduce((a,k)=>a+(K[k]||0),0);
 const counts={listen:`${(S.calls_live||0).toLocaleString()} calls`,notice:`${cnt("did_flagged","incident_opened","supervisor_edit","decay_detected","decay_suspected")} spotted`,
  try:`${cnt("experiment_started","validation_run")} tests`,ask:`${cnt("proposal_submitted")} requests`,apply:`${(S.pstates||{}).APPLIED||0} changes`};
 $("loop").className="loop"+(running?" running":"");
 $("loop").innerHTML=STEPS.map(([k,i,t,d,tone])=>`<div class="node t-${tone} ${active.has(k)?"on":""}"><div class="ic">${ic(i,28,1.75)}</div><div class="nt">${t}</div><div class="nd">${d}</div><div class="nc">${counts[k]}</div></div>`).join("");
 // clients
 const g=S.grade,gRow=wid=>g&&g.rows.find(r=>r[0]===wid);
 $("clients").innerHTML=(S.wf||[]).map(w=>{
  const t=w.daily.reduce((a,x)=>({n:a.n+x.n,c:a.c+x.c,e:a.e+x.e}),{n:0,c:0,e:0});
  const pk=t.n?t.c/t.n:null,en=t.c?t.e/t.c:null,goalP=w.primary==="pickup_rate";
  const inc=(w.incidents||[]).find(i=>i.state!=="RESOLVED"),pend=(S.pending||[]).find(p=>p.wid===w.wid),exps=(w.experiments||[]).filter(e=>e.state==="RUNNING");
  const st=inc&&inc.state==="VERIFYING"?{i:"wrench",t:"Script fixed, checking that it works",tone:"warn"}:inc?{i:"siren",t:"Problem with the script, fixing it",tone:"bad"}:pend?{i:"hourglass",t:"Waiting for the client’s OK",tone:"ask"}:
   exps.length?{i:"flask-conical",t:`Testing ${exps.map(e=>dim(e.dim)+"s").join(" and ")}`,tone:"test"}:t.n?{i:"circle-check-big",t:"Running smoothly",tone:"good"}:{i:"pause",t:"Not calling yet",tone:"info"};
  const kpi=(l,v,b,isG)=>`<div class="kpi ${isG?"goalk":""}"><div class="l">${l}${isG?ic("target",13):""}</div><div class="v">${pct(v)}</div><div class="b">before the agent: ${pct(b)} ${v!=null&&b!=null?(v>b+.005?'<span class="up">▲</span>':v<b-.005?'<span class="dn">▼</span>':""):""}</div></div>`;
  const gv=x=>x.n<20?null:goalP?x.c/x.n:(x.c?x.e/x.c:null),bv=goalP?w.base.pickup:w.base.engage;
  const top=Math.max(.7,...w.daily.map(gv).filter(v=>v!=null),bv||0)*1.1,days=Math.round((S.end_minute||14400)/1440);
  const bars=Array.from({length:days},(_,i)=>{const x=w.daily.find(y=>y.d===i),v=x?gv(x):null;return `<i class="${v==null?"":v>=bv?"g":"r"}" style="height:${v==null?3:Math.max(4,v/top*46)}px" title="Day ${i+1}: ${pct(v)}"></i>`}).join("");
  const c=w.cfg||{},stk=o=>{if(!o)return"";const ks=Object.keys(o).sort();return `<div class="stack">${ks.map((k,i)=>o[k]>0?`<i style="flex-grow:${o[k]};background:${PAL[i%PAL.length]}" title="${k}: ${pct(o[k])}">${o[k]>=.1?k+" "+pct(o[k]):""}</i>`:"").join("")}</div>`};
  const A=w.actors||{},auto=A.controller_auto||0,appr=A.controller_approved||0,other=Object.entries(A).filter(([k])=>!k.startsWith("controller")).reduce((a,[,v])=>a+v,0);
  const gr=gRow(w.wid);
  return `<div class="card wc"><div class="client">${esc(pretty(w.tenant))}</div><div class="wname">${esc(wfName(w))}</div>
   <div class="goal">${ic("target",14)}Goal: ${goalP?"more people answer the call":"more people stay on the call to the end"}</div>
   <div class="status t-${st.tone}">${ic(st.i,16)}${st.t}</div>
   <div class="kpis">${kpi("Answered the call",pk,w.base.pickup,goalP)}${kpi("Stayed to the end",en,w.base.engage,!goalP)}</div>
   <div class="bars">${bars}${bv?`<div class="base" style="bottom:${bv/top*46}px"></div>`:""}</div>
   <div class="barcap">Goal metric, one bar per day · dashed line = before the agent</div>
   <div class="hear"><div class="label" style="font-size:10.5px">What customers get now</div>
    <div class="hrow"><span>Greeting</span>${stk(c.welcome_message)}</div>
    <div class="hrow"><span>Voice</span>${stk(c.voice)}</div>
    <div class="hrow"><span>Calls from</span>${stk(c.caller_id)}</div>
    <div class="hrow"><span>Script</span><div><span class="chip ${inc&&inc.state==="OPEN"?"badc":""}">${esc(c.prompt_version||"—")}${inc&&inc.state==="OPEN"?ic("triangle-alert",13):""}</span>${c.schedule?' <span class="chip">'+ic("clock",13)+'timed per age group</span>':""}</div></div></div>
   <div class="foot">${auto+appr+other} changes so far: ${auto} automatic, ${appr} approved by the client${other?`, ${other} by client staff`:""}</div>
   ${gr?`<div class="final">Final: ${gr[2]} more customers reached a clear answer than with no agent</div>`:""}</div>`}).join("");
 // diary
 const list=evs.filter(e=>e.t.t).slice(0,14);
 $("diary").innerHTML=list.length?list.map(e=>{const n=!first&&!seen.has(e.d.id);return `<div class="ev t-${e.t.tone} ${n?"new":""}"><div class="ei">${ic(e.t.i,18)}</div><div><div class="et">${esc(e.t.t)}</div><div class="em">${clock(e.d.minute,1)}${e.d.wid?" · "+esc(client(e.d.wid))+" · "+esc(wfName(wfOf(e.d.wid)||{wid:e.d.wid})):""}</div></div></div>`}).join(""):'<div class="empty">Nothing yet. Press Play.</div>';
 list.forEach(e=>seen.add(e.d.id));
 // result
 if(g){const all=g.rows.find(r=>r[0]==="ALL")||[];const m=/(\d+) applied — (.*)/.exec(g.changes||"")||[];const tot=+m[1]||0;
  const parts=Object.fromEntries((m[2]||"").split(",").map(p=>p.trim().split(": ")).filter(p=>p.length==2).map(([a,b])=>[a,+b]));
  const harm=parts.harmful!=null?parts.harmful:tot-(parts.neutral||0)-(parts.beneficial||0);
  const it=S.incident_times||{},fix=it.incident_fix_applied!=null&&it.incident_opened!=null?(it.incident_fix_applied-it.incident_opened)/60:null;
  introResults([all[2]||"—",all[4]||"—",`${harm} of ${tot}`,fix!=null?(fix%1?fix.toFixed(1):fix)+" h":"—"]);
  $("result").style.display="";
  $("result").innerHTML=`<div class="label">${ic("flag",14)}Result after ${nd} days, compared with running the same calls with no agent</div><div class="tiles">
   <div class="tile"><div class="v">${all[2]||"—"}</div><div class="l">more customers reached a clear yes or no</div></div>
   <div class="tile"><div class="v">${all[4]||"—"}</div><div class="l">more people answered the phone</div></div>
   <div class="tile"><div class="v">${harm} of ${tot}</div><div class="l">changes made things worse</div></div>
   <div class="tile"><div class="v">${fix!=null?(fix%1?fix.toFixed(1):fix)+" h":"—"}</div><div class="l">to catch a bad script and get it replaced${S.credits_spent?`, using ${Math.round(S.credits_spent)} of 200 credits`:""}</div></div></div>`}
 if(list.length||S.loops)first=false}
async function tick(){try{S=await (await fetch("/__api/state")).json();render()}catch(e){console.error(e)}}

// ---- intro walkthrough: opens on every page load
let slide=0;const slides=[...document.querySelectorAll(".slide")];
function showSlide(i){slide=Math.max(0,Math.min(slides.length-1,i));slides.forEach((s,j)=>s.classList.toggle("on",j===slide));
 $("introDots").innerHTML=slides.map((_,j)=>`<button class="${j<=slide?"on":""}" data-j="${j}" aria-label="step ${j+1}"></button>`).join("");
 $("introDots").querySelectorAll("button").forEach(b=>b.onclick=()=>showSlide(+b.dataset.j));
 $("introCnt").textContent=`${slide+1} of ${slides.length}`;$("introPrev").disabled=slide===0;
 const last=slide===slides.length-1;$("introNext").innerHTML=last?ic("play",16)+" Watch it run":"Next "+ic("chevron-right",16)}
function openIntro(){$("intro").classList.remove("hide");showSlide(0)}
function closeIntro(){$("intro").classList.add("hide")}
$("introNext").onclick=()=>slide===slides.length-1?closeIntro():showSlide(slide+1);
$("introPrev").onclick=()=>showSlide(slide-1);$("introX").onclick=closeIntro;$("about").onclick=openIntro;
$("intro").onclick=e=>{if(e.target.id==="intro")closeIntro()};
document.addEventListener("keydown",e=>{if($("intro").classList.contains("hide"))return;
 if(e.key==="Escape")closeIntro();if(e.key==="ArrowRight")$("introNext").click();if(e.key==="ArrowLeft")showSlide(slide-1)});
function introResults(vals){const ms=$("introResults").querySelectorAll(".m");vals.forEach((v,i)=>{ms[i].querySelector(".v").textContent=v;ms[i].classList.add("done")});
 $("introResNote").textContent="These are the results of this run."}

// ---- data view
let D=null,dTab=0,dTimer=null;const openReq=new Set(["0"]);
const LANGN={hi:"Hindi",en:"English",ta:"Tamil",kn:"Kannada"};
function hm(m){if(m==null)return"";const d=Math.floor(m/1440),r=m%1440,h=Math.floor(r/60),mi=r%60;return `Day ${d+1}, ${h%12||12}:${String(mi).padStart(2,"0")} ${h<12?"AM":"PM"}`}
const hr=h=>`${h%12||12} ${h<12?"AM":"PM"}`;
function jsonHtml(o){return esc(JSON.stringify(o,null,2)).replace(/(&quot;[^&]*?&quot;)(\s*:)?|\b(true|false|null)\b|(-?\d+\.?\d*(e[+-]?\d+)?)/g,(m,s,colon,b,n)=>s?`<span class="${colon?"k":"s"}">${s}</span>${colon||""}`:b?`<span class="b">${b}</span>`:`<span class="n">${n}</span>`)}
function trimJson(o,depth=0){if(Array.isArray(o))return o.length>6?[...o.slice(0,6).map(x=>trimJson(x,depth+1)),`… ${o.length-6} more`]:o.map(x=>trimJson(x,depth+1));
 if(o&&typeof o==="object"){const ks=Object.keys(o);if(depth>=3&&ks.length>4){const r={};ks.slice(0,4).forEach(k=>r[k]=trimJson(o[k],depth+1));r["…"]=`${ks.length-4} more`;return r}
  const r={};ks.forEach(k=>r[k]=trimJson(o[k],depth+1));return r}return o}
function dimN(d){return {welcome_message:"Greeting",voice:"Voice",caller_id:"Phone number",prompt_version:"Script"}[d]||d}
function whereTxt(w){if(!w)return"for everyone";return "only for "+Object.entries(w).map(([k,v])=>k==="lang"?v.map(x=>LANGN[x]||x).join("/")+" speakers":k==="age_band"?"ages "+v.join(", "):k+" "+v.join(", ")).join(", ")}
function stPill(st){const t={yes:["check","Found"],wait:["circle-dashed","Not yet"],skip:["circle-x","Not acted on"]}[st]||["circle-dashed",st];return `<span class="pillr ${st}">${ic(t[0],13)}${t[1]}</span>`}
function renderData(){if(!D)return;$("dataNow").textContent=D.now?"· live at "+D.now:"";const T=D.truth||{};
 // 1 setup
 $("dp0").innerHTML=`<div class="dlead">${ic("info",16)}<div>This is the half of the scenario file <span class="filetag">${ic("file-text",13)}${esc(T.file||"")}</span> that the agent is allowed to see. It reads it through the simulator’s API, the same way it would read a real client’s settings.</div></div>
 <div class="scards">${(D.setup||[]).map(s=>`<div class="sc"><div class="client">${esc(pretty(s.tenant))}</div><div class="wname">${esc(cap(String(s.use_case||"").replace(/\s*\(.*?\)/,"")))}</div><div class="kv">
  <span>New customers</span><div>${(s.batch||0).toLocaleString()} a day, uploaded at ${hr(s.batch_at||8)}</div>
  <span>Calling hours</span><div>${s.window?hr(s.window[0])+" to "+hr(s.window[1]):"—"}, up to ${s.dph} calls an hour</div>
  <span>Tries per person</span><div>up to ${s.attempts}</div>
  <span>Languages</span><div>${esc(s.langs.join(", "))}</div>
  <span>Choices</span><div>${s.options.welcome_message} greetings, ${s.options.voice} voices, ${s.options.caller_id} phone numbers, ${s.options.prompt_version} scripts</div>
  <span>Goal</span><div>${s.goal==="pickup_rate"?"more people answer":"more people stay to the end"}</div>
  <span>Automatic changes</span><div>${s.auto&&s.auto.enabled?"allowed for "+s.auto.allowed_dims.map(x=>({schedule:"call timing",caller_id:"phone numbers",welcome_message:"greeting",voice:"voice"}[x]||x)).join(", "):"<b>none</b>, everything needs approval"}</div>
  <span>Approver</span><div>works ${s.approver_hours?hr(s.approver_hours[0])+" to "+hr(s.approver_hours[1]):""}, at most ${s.max_req} requests a day</div></div></div>`).join("")}</div>
 <div class="note" style="text-align:left">Also given to the agent at the start: ${T.history_days||14} days of past call records (${(D.hist_calls||0).toLocaleString()} calls) and ${T.credits||0} credits for testing scripts.</div>`;
 // 2 truth
 const F=D.found||{effects:[],incidents:[]};
 $("dp1").innerHTML=`<div class="dlead">${ic("eye-off",16)}<div>The bottom half of the same file. The simulator uses it to decide how each customer reacts. <b>The agent never sees any of this</b>; it has to discover it from the calls. The right-hand column updates live as it does.</div></div>
 <div class="sub3">${ic("flask-conical",14)}What really works</div>
 <table class="dt"><tr><th>Client</th><th>Option</th><th>True effect on people staying</th><th>Did the agent find it?</th></tr>
 ${(T.effects||[]).map((e,i)=>{const f=F.effects[i]||{};const pc=Math.round((e.mult-1)*100);return `<tr><td>${esc(client(e.workflow)||e.workflow)}</td><td><b>${dimN(e.dim)} ${esc(e.value)}</b></td>
  <td><span class="${pc>0?"up":"dn"}">${pc>0?"+":""}${pc}%</span> ${whereTxt(e.where)}${e.decay?`, <b>but fades</b> after ${e.decay.after_exposure_days} days`:""}</td><td>${stPill(f.st)}<div class="found">${esc(f.txt||"")}</div></td></tr>`}).join("")}</table>
 <div class="sub3">${ic("calendar-clock",14)}Surprises scheduled to happen</div>
 <table class="dt"><tr><th>When</th><th>Client</th><th>What happens</th><th>How the agent responded</th></tr>
 ${(T.incidents||[]).map((x,i)=>{const f=F.incidents[i]||{};const what=x.type==="did_flagged"?`Phone number <b>${esc(x.did)}</b> starts being flagged as spam, so far fewer people answer it`:x.patch&&x.patch.prompt_version?`A supervisor switches to script <b>${esc(x.patch.prompt_version)}</b>: ${esc(x.note||"")}`:`A supervisor changes the ${x.patch&&x.patch.allocations?"voice":"settings"} by hand: ${esc(x.note||"")}`;
  return `<tr><td style="white-space:nowrap">${hm(x.minute)}</td><td>${esc(client(x.workflow)||x.workflow)}</td><td>${what}</td><td>${stPill(f.st)}<div class="found">${esc(f.txt||"")}</div></td></tr>`}).join("")}</table>
 <div class="sub3">${ic("file-text",14)}Scripts: how often each one says something wrong</div>
 <div class="prow">${Object.entries(T.prompts||{}).map(([k,p])=>`<div class="p ${p.halluc>0.02?"badp":""}"><b>${k} · ${(p.halluc*100).toFixed(1)}% wrong answers</b>${esc(p.summary)}</div>`).join("")}</div>`;
 // 3 calls
 const C=D.calls||{rows:[]};
 $("dp2").innerHTML=`<div class="dlead">${ic("info",16)}<div>${C.source==="history"?"The run hasn’t started, so these are from the past calls the agent learned from. Press Play to see live ones.":`The simulator sends the result of every call to the agent as a data record. These are the latest ${C.rows.length} (out of ${(D.calls_live||0).toLocaleString()} so far), refreshing live.`}</div></div>
 <table class="dt"><tr><th>When</th><th>Client</th><th>Customer</th><th>What they heard</th><th>Result</th></tr>
 ${C.rows.map(r=>`<tr><td style="white-space:nowrap">${esc(r.when)}</td><td>${esc(pretty(r.tenant))}</td><td>${esc(r.who||"—")}<div class="found">try ${r.attempt}</div></td>
  <td><div class="heard">${Object.entries(r.heard||{}).map(([k,v])=>`<i title="${dimN(k)}">${esc(v)}</i>`).join("")}</div></td>
  <td><span class="pillr ${r.ok?"yes":r.answered?"skip":"wait"}">${esc(r.outcome)}</span>${r.wrong?` <span class="pillr wrong">${ic("triangle-alert",12)}said something wrong</span>`:""}${r.secs?`<div class="found">${r.secs}s call</div>`:""}</td></tr>`).join("")}</table>
 <div class="sub3">${ic("database",14)}One record, exactly as the agent receives it</div><pre class="raw">${C.raw?jsonHtml(C.raw):"—"}</pre>`;
 // 4 sent
 const S2=D.sent||[];
 const title=s=>{const p=s.p,rq=s.req||{};if(p==="/approvals")return["hand","ask",`Asked ${client(rq.workflow_id)||"the client"} for approval`,rq.change_summary||""];
  if(/\/config$/.test(p))return["zap","good",`Changed ${client(p.split("/")[2])}’s settings automatically (allowed by its rules)`,String(rq.rationale||"").slice(0,170)];
  if(/\/apply$/.test(p))return["circle-check-big","good",`Applied an approved change for ${client(p.split("/")[2])}`,""];
  if(p.startsWith("/validation"))return["microscope","bad",`Asked the simulator to test script ${rq.prompt_version||""} on practice calls`,s.resp&&s.resp.pass_rate!=null?`result: ${(s.resp.pass_rate*100).toFixed(1)}% correct`:""];
  if(p.startsWith("/llm"))return["bot","test","Asked the AI for script fix ideas",""];return["send","info",`${s.m} ${p}`,""]};
 $("dp3").innerHTML=`<div class="dlead">${ic("info",16)}<div>Everything the agent sends back to the simulator: approval requests, automatic changes, and script tests. Click one to see the exact request and the reply.</div></div>
 ${S2.length?S2.map((s,i)=>{const [icn,tone,t,sub]=title(s);const key=String(i);return `<details class="req t-${tone}" data-k="${key}" ${openReq.has(key)?"open":""}><summary><div class="bi">${ic(icn,17)}</div><div style="flex:1"><div class="rt">${esc(t)}</div><div class="rm">${hm(s.minute)}${sub?" · "+esc(sub):""} · <span class="mono">${s.m} ${esc(s.p)} → ${s.status}</span></div></div>${ic("chevron-right",16)}</summary>
  <div class="two2"><div><div class="lab">Request the agent sent</div><pre class="raw">${s.req?jsonHtml(trimJson(s.req)):"(no body)"}</pre></div><div><div class="lab">Reply from the simulator</div><pre class="raw">${s.resp?jsonHtml(trimJson(s.resp)):"—"}</pre></div></div></details>`}).join(""):'<div class="empty">Nothing sent yet. Press Play; the first requests go out on Day 1 in the morning.</div>'}`;
 $("dp3").querySelectorAll("details").forEach(d=>d.ontoggle=()=>{d.open?openReq.add(d.dataset.k):openReq.delete(d.dataset.k)})}
function dataTab(i){dTab=i;document.querySelectorAll(".dtab").forEach(b=>b.classList.toggle("on",+b.dataset.t===i));[0,1,2,3].forEach(j=>$("dp"+j).classList.toggle("on",j===i))}
async function dataTick(){try{D=await (await fetch("/__api/data")).json();const sc=$("dp"+dTab).scrollTop;renderData()}catch(e){console.error(e)}}
function openData(i=0){$("dataOv").classList.remove("hide");closeIntro();dataTab(i);dataTick();clearInterval(dTimer);dTimer=setInterval(dataTick,2000)}
function closeData(){$("dataOv").classList.add("hide");clearInterval(dTimer)}
document.querySelectorAll(".dtab").forEach(b=>b.onclick=()=>dataTab(+b.dataset.t));
$("dataBtn").onclick=()=>openData(0);$("dataX").onclick=closeData;$("dataOv").onclick=e=>{if(e.target.id==="dataOv")closeData()};
document.addEventListener("keydown",e=>{if(e.key==="Escape"&&!$("dataOv").classList.contains("hide"))closeData()});
fillIcons(document);if(/data=(\d+)/.test(location.hash))setTimeout(()=>openData((+/data=(\d+)/.exec(location.hash)[1])-1),50);{const m=/slide=(\d+)/.exec(location.hash);showSlide(m?(+m[1])-1:0);if(/data=/.test(location.hash))closeIntro()}setInterval(tick,500);tick();
</script></body></html>"""

if __name__ == "__main__":
    main()
