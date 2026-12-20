#!/usr/bin/env python3
"""Live web dashboard for js-mutator fuzzing runs.

Usage:
  dashboard.py [options] serve     run in the foreground
  dashboard.py [options] start     run in the background
  dashboard.py [options] stop | status

Options:
  --run-dir DIR   the fuzzing run directory (default: current directory)
  --v8 DIR        the V8 checkout (the directory with include/ and src/)
  --out DIR       directory with the v8_js_mutator_*_fuzzer binaries
                  (default: V8/out/js-mutator)
  --groups FILE   the group list (default: RUN_DIR/groups)
  --listen ADDR   address to listen on; repeat for more (default: 127.0.0.1)
  --port N        port (default: 8765)
  --no-coverage   do not measure coverage

Pages:
  /                 status, coverage changes, crashes, fuzz groups, edges over
                    time and CPU temperature; updates itself every 3 seconds
  /cov              coverage per V8 source file
  /cov/file?f=PATH  the functions of one file and its source, with covered,
                    newly covered and uncovered lines

docs/DASHBOARD.md describes the run directory layout and how coverage is
measured. Only the Python standard library is needed; lm-sensors (`sensors`)
adds the CPU temperature.
"""
import argparse
import glob
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

TARGETS = ("parser", "compile", "diff", "streaming")
FOCUS = ("src/parsing", "src/ast", "src/interpreter", "src/regexp")
COVERAGE_PERIOD = 600   # seconds between coverage passes
PROGRESS_PERIOD = 600   # seconds between progress samples
HEALTH_PERIOD = 30      # seconds between machine samples
KEEP = 7 * 86400        # history kept, seconds
MAX_PER_PASS = 4000     # inputs per flag set and coverage pass
WORKERS = 2             # coverage replays at a time

FUNC = re.compile(r"^(UN)?COVERED_FUNC: hits: (\d+) edges: (\d+)/(\d+) (.*) (\S+?):(\d+)$")
PC = re.compile(r"^\s+UNCOVERED_PC: (\S+?):(\d+)")


class Config:
    def __init__(self, args):
        self.run = os.path.abspath(args.run_dir)
        self.v8 = os.path.abspath(args.v8) if args.v8 else None
        self.out = os.path.abspath(args.out) if args.out else (
            os.path.join(self.v8, "out", "js-mutator") if self.v8 else None)
        self.groups_file = os.path.abspath(args.groups) if args.groups else os.path.join(self.run, "groups")
        self.listen = args.listen or ["127.0.0.1"]
        self.port = args.port
        self.coverage = not args.no_coverage and bool(self.out)
        self.state = os.path.join(self.run, "dashboard")
        os.makedirs(self.state, exist_ok=True)

    def path(self, name):
        return os.path.join(self.state, name)


C = None  # the Config


def log(msg):
    with open(C.path("dashboard.log"), "a") as f:
        f.write(time.strftime("%F %T ") + msg + "\n")


# ------------------------------------------------------------------ groups ----

def groups():
    """[{group, target, procs, flags}] from the group list.

    One group per line: `name target processes [V8 flags]`; # starts a comment.
    A shell script works too: its GROUPS_LIST=( "..." "..." ) entries are read.
    """
    try:
        text = open(C.groups_file).read()
    except OSError:
        return []
    m = re.search(r"GROUPS_LIST=\((.*?)\n\)", text, re.S)
    lines = re.findall(r'^\s*"([^"]*)"', m.group(1), re.M) if m else text.split("\n")
    out = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        parts = line.split(None, 3)
        if len(parts) >= 3 and parts[2].isdigit():
            out.append({"group": parts[0], "target": parts[1], "procs": int(parts[2]),
                        "flags": parts[3].strip() if len(parts) > 3 else ""})
    return out


def process_lines():
    """Command lines of all processes (read once per refresh)."""
    out = []
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as f:
                out.append(f.read().replace(b"\0", b" ").decode("utf-8", "replace"))
        except OSError:
            pass
    return out


_logs = {}  # path -> [offset, last progress line, restarts]


def scan_log(path):
    """The last libFuzzer progress line and the restart count, reading only new output."""
    st = _logs.setdefault(path, [0, None, 0])
    try:
        size = os.path.getsize(path)
    except OSError:
        return st
    if size < st[0]:
        st[:] = [0, None, 0]
    with open(path, "rb") as f:
        f.seek(st[0])
        data = f.read()
    end = data.rfind(b"\n") + 1
    for raw in data[:end].split(b"\n"):
        line = raw.decode("utf-8", "replace")
        if line.startswith("#") and "\t" in line[:12]:
            st[1] = line
        elif line.startswith("=== exit"):
            st[2] += 1
    st[0] += end
    return st


def group_progress(g, procs):
    execs = rate = edges = restarts = 0
    # Only the logs of the current processes (w1..wN): those of retired ones are stale.
    for i in range(1, g["procs"] + 1):
        _, last, r = scan_log(os.path.join(C.run, g["group"], "logs", f"w{i}.log"))
        restarts += r
        m = re.match(r"#(\d+)\s.*?cov: (\d+).*?exec/s: (\d+)", last or "")
        if m:
            execs += int(m.group(1))
            edges = max(edges, int(m.group(2)))
            rate += int(m.group(3))
    marker = f"-artifact_prefix={C.run}/{g['group']}/crashes/"
    running = sum(1 for p in procs if marker in p and "_fuzzer " in p and "-runs=0" not in p
                  and not p.startswith(("bash", "sh ", "/bin/")))
    corpus = os.path.join(C.run, g["group"], "corpus")
    if not os.path.isdir(corpus):
        corpus = os.path.join(C.run, g["target"], "corpus")
    try:
        size = len(os.listdir(corpus))
    except OSError:
        size = 0
    return {"execs": execs, "rate": rate, "edges": edges, "restarts": restarts,
            "running": running, "corpus": size}


# ----------------------------------------------------------------- crashes ----

def known_crashes():
    """Optional RUN_DIR/known-crashes: `signature-substring  note` per line."""
    out = []
    try:
        for line in open(os.path.join(C.run, "known-crashes")):
            line = line.strip()
            if line and not line.startswith("#"):
                key, _, note = line.partition(" ")
                out.append((key, note.strip() or "known"))
    except OSError:
        pass
    return out


def crashes():
    known = known_crashes()
    rows = []
    for d in sorted(glob.glob(os.path.join(C.run, "*", "triaged", "*"))):
        files = [f for f in os.listdir(d) if not f.endswith(".txt")] if os.path.isdir(d) else []
        if not files:
            continue
        sig = os.path.basename(d)
        times = [os.path.getmtime(os.path.join(d, f)) for f in files]
        excerpt = ""
        reports = sorted(glob.glob(os.path.join(d, "*.txt")))
        if reports:
            with open(reports[0], errors="replace") as f:
                keep = [l.rstrip() for l in f if re.search(
                    r"Fatal error|Debug check|Check failed|SUMMARY|ERROR: |mismatch|^flags:", l)]
            excerpt = "\n".join(keep[:8])
        if sig == "no-repro":
            status = "no-repro"
        else:
            status = next((f"known: {n}" for k, n in known if k in sig), "NEW")
        rows.append({"group": d.split("/")[-3], "sig": sig, "count": len(files), "first": min(times),
                     "last": max(times), "status": status, "dir": d, "report": excerpt})
    pending = [(d.split("/")[-2], f) for d in glob.glob(os.path.join(C.run, "*", "crashes"))
               for f in os.listdir(d)]
    noise = defaultdict(int)
    noise_dir = os.path.join(C.run, "noise")
    for f in os.listdir(noise_dir) if os.path.isdir(noise_dir) else []:
        kind = re.sub(r"^.*--", "", f).split("-")[0]
        if kind in ("oom", "slow", "timeout", "crash", "leak"):
            noise[{"slow": "slow-unit"}.get(kind, kind)] += 1
    return rows, pending, dict(noise)


# ----------------------------------------------------------------- machine ----

_live = {"t": 0, "v": {}}


def machine_now():
    """CPU temperature (°C), free RAM and disk (GB) and load, cached for 2 seconds."""
    if time.time() - _live["t"] < 2:
        return _live["v"]
    v = {}
    try:
        out = subprocess.run(["sensors", "-j"], capture_output=True, text=True, timeout=5).stdout
        for chip, d in json.loads(out).items():
            if chip.startswith("k10temp"):            # AMD
                v["cpu"] = int(d["Tctl"]["temp1_input"])
            elif chip.startswith("coretemp") and "cpu" not in v:   # Intel
                pkg = next((x for k, x in d.items() if k.startswith("Package")), None)
                if pkg:
                    v["cpu"] = int(next(val for key, val in pkg.items() if key.endswith("_input")))
    except Exception:
        pass
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable"):
                v["mem"] = int(line.split()[1]) // 1048576
        st = os.statvfs(C.run)
        v["disk"] = st.f_bavail * st.f_frsize // 2 ** 30
        v["load"] = float(open("/proc/loadavg").read().split()[0])
    except (OSError, ValueError):
        pass
    _live.update(t=time.time(), v=v)
    return v


def read_jsonl(name, since):
    out = []
    try:
        with open(C.path(name)) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("t", 0) >= since:
                    out.append(e)
    except OSError:
        pass
    return out


def append_jsonl(name, entries):
    with open(C.path(name), "a") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def trim_jsonl(name):
    keep = read_jsonl(name, time.time() - KEEP)
    tmp = C.path(name + ".tmp")
    with open(tmp, "w") as f:
        for e in keep:
            f.write(json.dumps(e) + "\n")
    os.replace(tmp, C.path(name))


def watchdog_events(since):
    """Pauses and stops from RUN_DIR/watchdog-events.log, if a watchdog writes one."""
    out = []
    try:
        with open(os.path.join(C.run, "watchdog-events.log"), errors="replace") as f:
            for line in f:
                if re.search(r"PAUSE|STOP fuzzers|RESUME", line):
                    t = time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S"))
                    if t >= since:
                        out.append((t, line[20:].strip()))
    except (OSError, ValueError):
        pass
    return out


def sampler():
    """Records machine health every 30 s and fuzzing progress every 10 min."""
    last_progress = last_trim = 0
    while True:
        try:
            now = time.time()
            m = machine_now()
            if m:
                append_jsonl("health.jsonl", [dict(m, t=now)])
            if now - last_progress >= PROGRESS_PERIOD:
                procs = process_lines()
                rows = []
                for g in groups():
                    p = group_progress(g, procs)
                    if p["running"]:
                        rows.append({"t": now, "group": g["group"], "edges": p["edges"],
                                     "rate": p["rate"], "corpus": p["corpus"]})
                append_jsonl("progress.jsonl", rows)
                last_progress = now
            if now - last_trim >= 3600:
                for name in ("health.jsonl", "progress.jsonl"):
                    trim_jsonl(name)
                last_trim = now
        except Exception as e:
            log(f"sampler: {e!r}")
        time.sleep(HEALTH_PERIOD)


# ---------------------------------------------------------------- coverage ----

class Coverage:
    """Union of the coverage of every fuzz input, per target and V8 flag set.

    funcs: "src\\tline\\tname" -> [covered, total, hits, {line: uncovered branches}, unlined]

    Replays are combined line by line: per source line, the number of uncovered
    branches is the smallest any replay that reached the function left there;
    `unlined` is the same minimum for uncovered branches reported without a line.
    covered = total - both. Each group's inputs are replayed with its V8 flags.
    Until the first full measurement (the baseline) is done, no gains are recorded.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.funcs, self.done = {}, {}
        self.ready, self.updated, self.inputs, self.pending = False, 0, 0, 0
        self.status = "starting"
        self.procs, self.tmps = set(), set()
        self.recent = read_jsonl("changes.jsonl", time.time() - KEEP)
        self.totals = read_jsonl("totals.jsonl", time.time() - KEEP)
        if os.path.exists(C.path("coverage.json")):
            with open(C.path("coverage.json")) as f:
                s = json.load(f)
            self.funcs = {k: [v[0], v[1], v[2], {int(l): n for l, n in v[3].items()}, v[4]]
                          for k, v in s["funcs"].items()}
            self.done = {k: set(v) for k, v in s["done"].items()}
            self.ready, self.updated, self.inputs = s["ready"], s["updated"], s["inputs"]

    def save(self):
        with self.lock:
            data = {"funcs": {k: [v[0], v[1], v[2], {str(l): n for l, n in v[3].items()}, v[4]]
                              for k, v in self.funcs.items()},
                    "done": {k: sorted(v) for k, v in self.done.items()},
                    "ready": self.ready, "updated": self.updated, "inputs": self.inputs}
        tmp = C.path("coverage.json.tmp")
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, C.path("coverage.json"))

    def shutdown(self):
        for p in list(self.procs):
            if p.poll() is None:
                p.kill()
        for t in list(self.tmps):
            shutil.rmtree(t, ignore_errors=True)

    @staticmethod
    def corpus_dirs(target):
        dirs = [os.path.join(C.run, target, "corpus")]
        dirs += [os.path.join(C.run, g["group"], "corpus") for g in groups() if g["target"] == target]
        return [d for d in dirs if os.path.isdir(d)]

    @staticmethod
    def flagsets():
        out = {}
        for g in groups():
            if g["target"] in TARGETS:
                key = f"{g['target']}|{g['flags']}"
                out[key] = (key, g["target"], g["flags"])
        return list(out.values())

    def pending_inputs(self, key, target):
        done = self.done.setdefault(key, set())
        new, seen = [], set()
        for d in self.corpus_dirs(target):
            for name in os.listdir(d):
                # The same input can be in two corpora (same SHA-1 name): replay it once.
                if name not in done and name not in seen:
                    seen.add(name)
                    new.append(os.path.join(d, name))
        return new

    @staticmethod
    def parse(lines):
        new, cur = {}, None
        for raw in lines:
            m = FUNC.match(raw.rstrip("\n"))
            if m:
                _, hits, c, t, name, src, ln = m.groups()
                cur = f"{src}\t{ln}\t{name}" if src.startswith("src/") else None
                if cur:
                    new[cur] = [int(c), int(t), int(hits), {}]
                continue
            m = PC.match(raw)
            if m and cur:
                l = int(m.group(2))
                new[cur][3][l] = new[cur][3].get(l, 0) + 1
        return new

    def merge(self, new):
        """Adds one replay to the union; returns [(key, edges before, after, newly covered lines)]."""
        changes = []
        with self.lock:
            for k, (c, t, h, u) in new.items():
                unlined = max(t - c - sum(u.values()), 0)
                old = self.funcs.get(k)
                if old is None:
                    self.funcs[k] = [c, t, h, u if c else {}, unlined if c else 0]
                    if c:
                        changes.append((k, 0, c, []))
                    continue
                old[2] = min(old[2] + h, 10 ** 9)
                if not c:
                    continue
                before_c, before_u = old[0], old[3]
                if not before_c:
                    old[0], old[3], old[4] = c, u, unlined
                    changes.append((k, 0, c, []))
                    continue
                merged = {l: n for l in set(before_u) | set(u)
                          if (n := min(before_u.get(l, 0), u.get(l, 0)))}
                old[3], old[4] = merged, min(old[4], unlined)
                old[0] = max(t - sum(merged.values()) - old[4], before_c, c)
                gained = sorted(l for l in before_u if merged.get(l, 0) < before_u[l])
                if old[0] > before_c or gained:
                    changes.append((k, before_c, old[0], gained))
        return changes

    def record(self, label, changes):
        now = time.time()
        entries = []
        for k, before, after, gained in changes:
            src, ln, name = k.split("\t", 2)
            # Inlined code can be reported at lines before the function: those are not where it gained.
            entries.append({"t": now, "target": label, "src": src, "ln": int(ln), "func": name,
                            "before": before, "after": after, "lines": [l for l in gained if l >= int(ln)]})
        append_jsonl("changes.jsonl", entries)
        self.recent = [e for e in self.recent + entries if e["t"] >= now - KEEP]

    def snapshot(self):
        with self.lock:
            items = list(self.funcs.items())
        tot = {"t": time.time(), "c": 0, "e": 0, "hit": 0, "dirs": {}}
        for k, v in items:
            d = "/".join(k.split("/")[:2])
            tot["c"] += v[0]
            tot["e"] += v[1]
            tot["hit"] += 1 if v[0] else 0
            if d in FOCUS:
                tot["dirs"][d] = tot["dirs"].get(d, 0) + v[0]
        append_jsonl("totals.jsonl", [tot])
        self.totals.append(tot)

    def replay(self, key, target, flags, batch):
        tmp = tempfile.mkdtemp(prefix=f"replay-{target}-", dir=C.state)
        self.tmps.add(tmp)
        try:
            for p in batch:
                os.symlink(p, os.path.join(tmp, os.path.basename(p)))
            cmd = ["nice", "-n", "15", os.path.join(C.out, f"v8_js_mutator_{target}_fuzzer"), "-runs=0",
                   "-print_coverage=1", "-max_len=2048", "-timeout=25", tmp] + flags.split()
            env = dict(os.environ, ASAN_OPTIONS="malloc_context_size=4")
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace", env=env)
            self.procs.add(proc)
            out, _ = proc.communicate(timeout=3 * 3600)
            self.procs.discard(proc)
            changes = self.merge(self.parse(out.splitlines()))
            if self.ready:
                self.record(f"{target}{' ' + flags if flags else ''}", changes)
            with self.lock:
                self.done[key].update(os.path.basename(p) for p in batch)
                self.inputs += len(batch)
            gained = sum(a - b for _, b, a, _ in changes)
            log(f"{key}: replayed {len(batch)}, {len(changes)} functions changed, {gained:+} edges"
                f"{'' if self.ready else ' (baseline)'}")
        except Exception as e:
            log(f"{key}: replay failed: {e!r}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            self.tmps.discard(tmp)

    def pass_once(self):
        jobs = []
        for key, target, flags in self.flagsets():
            new = self.pending_inputs(key, target)
            if new:
                jobs.append((key, target, flags, new[:MAX_PER_PASS]))
        self.pending = sum(len(self.pending_inputs(k, t)) for k, t, _ in self.flagsets())
        caught_up = all(len(b) < MAX_PER_PASS for *_, b in jobs)
        self.status = (f"replaying {sum(len(b) for *_, b in jobs):,} inputs in {len(jobs)} flag sets"
                       + ("" if self.ready else f" (baseline, {self.pending:,} pending)"))
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            list(ex.map(lambda j: self.replay(*j), jobs))
        with self.lock:
            self.updated = time.time()
        if not self.ready and caught_up:
            self.ready = True
            log("baseline complete; recording coverage gains from now on")
        self.save()
        if self.ready:
            self.snapshot()
        self.pending = sum(len(self.pending_inputs(k, t)) for k, t, _ in self.flagsets())
        self.status = "idle" if self.ready else f"measuring the baseline, {self.pending:,} inputs pending"
        return caught_up

    def run(self):
        while True:
            try:
                caught_up = self.pass_once()
            except Exception as e:
                log(f"coverage pass failed: {e!r}")
                self.status, caught_up = f"error: {e}", True
            time.sleep(COVERAGE_PERIOD if caught_up else 5)

    def files(self):
        with self.lock:
            items = list(self.funcs.items())
        files = {}
        for k, v in items:
            e = files.setdefault(k.split("\t", 1)[0], [0, 0, 0, 0])
            e[0] += v[0]
            e[1] += v[1]
            e[2] += 1 if v[0] else 0
            e[3] += 1
        return files

    def file_funcs(self, src):
        with self.lock:
            out = [(int(ln), name, [v[0], v[1], v[2], sorted(l for l, n in v[3].items() if n)])
                   for k, v in self.funcs.items()
                   for s, ln, name in [k.split("\t", 2)] if s == src]
        return sorted(out)


COV = None


# ------------------------------------------------------------------- views ----

def esc(s):
    return html.escape(str(s))


def ago(t):
    d = time.time() - t
    if d < 3600:
        return f"{int(d // 60)} min ago"
    if d < 86400:
        return f"{d / 3600:.1f} h ago"
    return f"{d / 86400:.1f} d ago"


def stamp(t):
    return time.strftime("%d %b %H:%M", time.localtime(t))


def short_func(f):
    f = re.sub(r"<[^<>]*(<[^<>]*(<[^<>]*>[^<>]*)*>[^<>]*)*>", "<>", f)
    return re.sub(r"\(.*", "()", f).replace("v8::internal::", "")


def bar(cov, tot):
    pct = 100 * cov / tot if tot else 0
    return (f'<div class="bar" title="{cov:,} of {tot:,}"><span class="b-cov" style="width:{pct:.2f}%"></span>'
            f'<span class="b-gap" style="width:{100 - pct:.2f}%"></span></div>')


def line_chart(series, w=640, h=170, ymin=None, ymax=None, marks=(), unit=""):
    """Inline SVG for {name: [(t, y)]}."""
    pts = [p for s in series.values() for p in s]
    if len(pts) < 2:
        return '<p class="muted">Not enough data yet.</p>'
    t0, t1 = min(p[0] for p in pts), max(p[0] for p in pts)
    y0 = ymin if ymin is not None else min(p[1] for p in pts)
    y1 = ymax if ymax is not None else max(p[1] for p in pts)
    if y1 == y0:
        y1 = y0 + 1
    pad_l, pad_b = 46, 22

    def x(t):
        return pad_l + (w - pad_l - 8) * (t - t0) / max(t1 - t0, 1)

    def y(v):
        return 6 + (h - pad_b - 6) * (1 - (v - y0) / (y1 - y0))

    out = [f'<svg viewBox="0 0 {w} {h}" class="chart" role="img">']
    for frac in (0, 0.5, 1):
        v = y0 + (y1 - y0) * frac
        out.append(f'<line x1="{pad_l}" x2="{w - 8}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="grid"/>'
                   f'<text x="{pad_l - 4}" y="{y(v) + 4:.1f}" class="ax" text-anchor="end">{v:,.0f}{unit}</text>')
        t = t0 + (t1 - t0) * frac
        out.append(f'<text x="{x(t):.1f}" y="{h - 6}" class="ax" text-anchor="middle">{stamp(t)}</text>')
    for t, label in marks:
        out.append(f'<line x1="{x(t):.1f}" x2="{x(t):.1f}" y1="6" y2="{h - pad_b}" class="mark">'
                   f'<title>{esc(time.strftime("%H:%M:%S", time.localtime(t)))} {esc(label)}</title></line>')
    for name, s in series.items():
        path = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in sorted(s))
        out.append(f'<polyline points="{path}" fill="none" stroke="var(--c1)" stroke-width="1.6"/>')
    return "".join(out) + "</svg>"


CSS = """
:root { --bg:#fff; --fg:#1d1d1f; --muted:#6e6e73; --line:#e3e3e6; --card:#f6f6f8;
  --cov:#2e9d5b; --gap:#e8a33d; --bad:#d23c3c; --ok:#2e9d5b; --c1:#3b6fd8;
  --hit:#dff3e6; --miss:#fbe3e1; --new:#cfe3ff; }
@media (prefers-color-scheme: dark) { :root { --bg:#151517; --fg:#ececf0; --muted:#9a9aa2;
  --line:#2c2c31; --card:#1e1e22; --hit:#173323; --miss:#3d1d1c; --new:#1d2f52; } }
body { background:var(--bg); color:var(--fg); font:14px/1.45 -apple-system, system-ui, sans-serif;
  max-width:1100px; margin:0 auto; padding:20px 16px 60px; }
a { color:var(--c1); text-decoration:none; } a:hover { text-decoration:underline; }
h1 { font-size:20px; margin:0 0 4px; } h2 { font-size:16px; margin:28px 0 8px; } h3 { font-size:14px; margin:18px 0 6px; }
.muted { color:var(--muted); } .bad { color:var(--bad); } .ok { color:var(--ok); }
table { border-collapse:collapse; width:100%; }
td, th { padding:5px 8px; border-bottom:1px solid var(--line); text-align:left; vertical-align:top; }
th { font-weight:600; color:var(--muted); font-size:12px; } td.n { text-align:right; font-variant-numeric:tabular-nums; }
.tiles { display:grid; grid-template-columns:repeat(auto-fit, minmax(140px, 1fr)); gap:8px; margin:14px 0; }
.tile { background:var(--card); border-radius:8px; padding:10px 12px; }
.tile b { display:block; font-size:20px; } .tile span { color:var(--muted); font-size:12px; }
.bar { display:flex; height:10px; border-radius:3px; overflow:hidden; min-width:160px; background:var(--line); }
.b-cov { background:var(--cov); } .b-gap { background:var(--gap); opacity:.55; }
.key i { display:inline-block; width:10px; height:10px; border-radius:2px; margin:0 4px 0 12px; vertical-align:-1px; }
details summary { cursor:pointer; }
pre { white-space:pre-wrap; font-size:12px; background:var(--card); padding:8px; border-radius:6px; margin:6px 0; }
.chart { width:100%; height:auto; } .chart .grid { stroke:var(--line); } .chart .ax { fill:var(--muted); font-size:10px; }
.chart .mark { stroke:var(--bad); stroke-dasharray:2 3; }
.multi { display:grid; grid-template-columns:repeat(auto-fit, minmax(300px, 1fr)); gap:4px 18px; }
code { font-size:12px; } .tag { font-size:11px; padding:1px 6px; border-radius:9px; background:var(--card); }
.nav { margin:6px 0 0; } .nav a { margin-right:14px; }
.live { display:inline-block; width:8px; height:8px; border-radius:50%; background:var(--ok); margin-right:6px; }
.live.off { background:var(--bad); }
.src { font:12px/1.5 ui-monospace, Menlo, monospace; white-space:pre; overflow-x:auto;
  border:1px solid var(--line); border-radius:6px; }
.src div { padding:0 8px; } .src .ln { display:inline-block; width:52px; color:var(--muted); user-select:none; }
.src .hit { background:var(--hit); } .src .miss { background:var(--miss); } .src .fn { font-weight:600; }
.src .new { background:var(--new); box-shadow:inset 3px 0 0 var(--c1); }
input.filter { box-sizing:border-box; width:100%; padding:6px 8px; border:1px solid var(--line); border-radius:6px;
  background:var(--card); color:var(--fg); margin:4px 0 8px; }
.hide { display:none; }
@media (max-width: 640px) {
  body { padding:12px 10px 40px; font-size:13px; } h1 { font-size:18px; } h2 { font-size:15px; }
  .tiles { grid-template-columns:repeat(2, 1fr); } .tile b { font-size:18px; }
  table { display:block; overflow-x:auto; white-space:nowrap; -webkit-overflow-scrolling:touch; }
  td, th { padding:4px 6px; } .bar { min-width:70px; } .src { font-size:11px; } .multi { grid-template-columns:1fr; }
}
"""

ICON = ("data:image/svg+xml," + quote('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
                                      '<rect width="16" height="16" rx="3" fill="#3b6fd8"/>'
                                      '<path d="M3 12l3-4 3 2 4-6" stroke="#fff" stroke-width="1.8" fill="none"/></svg>'))


def v8_version():
    try:
        ver = dict(re.findall(r"#define V8_(MAJOR_VERSION|MINOR_VERSION|BUILD_NUMBER|PATCH_LEVEL) (\d+)",
                              open(os.path.join(C.v8, "include", "v8-version.h")).read()))
        return "V8 {MAJOR_VERSION}.{MINOR_VERSION}.{BUILD_NUMBER}.{PATCH_LEVEL}".format(**ver)
    except (OSError, KeyError, TypeError):
        return "V8"


def cov_note():
    if not COV:
        return "coverage is off"
    return (f"collected from {COV.inputs:,} input replays, last pass {ago(COV.updated) if COV.updated else 'never'}, "
            f"collector {esc(COV.status)}")


def sec_tiles(ctx):
    rows, pending = ctx["crashes"][0], ctx["crashes"][1]
    new = [r for r in rows if r["status"] == "NEW"]
    known = [r for r in rows if r["status"].startswith("known")]
    procs = sum(p["running"] for p in ctx["prog"].values())
    rate = sum(p["rate"] for p in ctx["prog"].values())
    m = ctx["machine"]
    paused = os.path.exists(os.path.join(C.run, "watchdog.paused"))
    cpu = f"{m['cpu']}°C" if "cpu" in m else "—"
    return f"""<div class="tiles">
 <div class="tile"><b class="{'bad' if new else 'ok'}">{len(new)}</b><span>new crash signatures</span></div>
 <div class="tile"><b>{len(known)}</b><span>known signatures</span></div>
 <div class="tile"><b class="{'bad' if pending else ''}">{len(pending)}</b><span>crash files not triaged</span></div>
 <div class="tile"><b>{procs}{' <span class="tag bad">paused</span>' if paused else ''}</b><span>fuzzer processes</span></div>
 <div class="tile"><b>{rate:,}</b><span>inputs / second</span></div>
 <div class="tile"><b>{cpu}</b><span>CPU now · {len([e for e in ctx['events'] if e[1].startswith('PAUSE')])} pauses in 24 h</span></div>
 <div class="tile"><b>{m.get('mem', '—')} GB</b><span>RAM free · {m.get('disk', '—')} GB disk</span></div>
</div>"""


def sec_covchanges(ctx):
    if not COV:
        return '<p class="muted">Coverage is off (no fuzzer binaries given).</p>'
    now = time.time()
    recent, totals = list(COV.recent), list(COV.totals)
    g1 = sum(c["after"] - c["before"] for c in recent if c["t"] >= now - 3600)
    g24 = sum(c["after"] - c["before"] for c in recent if c["t"] >= now - 86400)
    last = max((c["t"] for c in recent), default=None)
    if not COV.ready:
        state = (f"<b>measuring the baseline</b> · {COV.pending:,} input replays to go; "
                 "gains are recorded once it is complete")
    elif last is None:
        state = "<b>flat</b> · no gains recorded yet"
    elif now - last > 3 * 3600:
        state = f"<b>flat</b> since {stamp(last)} ({ago(last)})"
    else:
        state = f"<b class='ok'>growing</b> · last gain {ago(last)}"
    cur = totals[-1] if totals else None
    h = ["<div class='tiles'>",
         f"<div class='tile'><b class='{'ok' if g1 else ''}'>{g1:+,}</b><span>edges gained, last hour</span></div>",
         f"<div class='tile'><b class='{'ok' if g24 else ''}'>{g24:+,}</b><span>edges gained, last 24 h</span></div>"]
    if cur:
        h.append(f"<div class='tile'><b>{cur['c']:,}</b><span>edges covered in src/ ({cur['hit']:,} functions)</span></div>")
    h.append(f"</div><p>{state}. <span class='muted'>New inputs are replayed every 10 minutes with each "
             "group's V8 flags.</span></p>")
    if len(totals) >= 2:
        h.append("<div class='multi'>")
        series = [("all of src/", [(t["t"], t["c"]) for t in totals])]
        series += [(d, [(t["t"], t["dirs"].get(d, 0)) for t in totals]) for d in FOCUS]
        for name, s in series:
            h.append(f"<div><b>{esc(name)}</b> <span class='muted'>{s[-1][1]:,} edges, {s[-1][1] - s[0][1]:+,} "
                     f"since {stamp(s[0][0])}</span>{line_chart({name: s}, w=460, h=110)}</div>")
        h.append("</div>")
    by_file = {}
    for c in recent:
        if c["t"] >= now - 86400:
            f = by_file.setdefault(c["src"], [0, set(), 0])
            f[0] += c["after"] - c["before"]
            f[1].add(c["func"])
            f[2] += len(c["lines"])
    if by_file:
        h.append("<h3>Where coverage grew (last 24 h)</h3><table><tr><th>file</th><th class='n'>edges</th>"
                 "<th class='n'>functions</th><th class='n'>new lines</th></tr>")
        for src, (g, funcs, nl) in sorted(by_file.items(), key=lambda kv: -kv[1][0])[:20]:
            h.append(f"<tr><td><a href='/cov/file?f={quote(src)}'>{esc(src)}</a></td><td class='n ok'>{g:+,}</td>"
                     f"<td class='n'>{len(funcs)}</td><td class='n'>{nl}</td></tr>")
        h.append("</table>")
    if recent:
        h.append("<h3>Latest gains</h3><table><tr><th>when</th><th>target</th><th>function</th>"
                 "<th class='n'>edges</th><th>where</th></tr>")
        for c in sorted(recent, key=lambda c: -c["t"])[:25]:
            what = "newly hit" if c["before"] == 0 else f"{c['before']} → {c['after']}"
            first = c["lines"][0] if c["lines"] else c["ln"]
            more = f" <span class='muted'>+{len(c['lines'])} lines</span>" if c["lines"] else ""
            h.append(f"<tr><td>{ago(c['t'])}</td><td>{esc(c['target'])}</td><td><code>{esc(short_func(c['func']))}</code>"
                     f"</td><td class='n'>{what}</td><td><a href='/cov/file?f={quote(c['src'])}#L{first}'>"
                     f"{esc(c['src'].split('/')[-1])}:{first}</a>{more}</td></tr>")
        h.append("</table>")
    return "\n".join(h)


def sec_crashes(ctx):
    rows, pending, noise = ctx["crashes"]
    h = []
    if not rows and not pending:
        h.append('<p class="muted">No crashes yet.</p>')
    if rows:
        h.append("<table><tr><th>status</th><th>signature</th><th>group</th><th class='n'>files</th>"
                 "<th>first seen</th><th>last seen</th></tr>")
        for r in sorted(rows, key=lambda r: (r["status"] != "NEW", -r["last"])):
            h.append(f"<tr><td class='{'bad' if r['status'] == 'NEW' else 'muted'}'>{esc(r['status'])}</td>"
                     f"<td><details data-k='{esc(r['dir'])}'><summary><code>{esc(r['sig'])}</code></summary>"
                     f"<pre>{esc(r['report'])}</pre><div class='muted'><code>{esc(r['dir'])}</code></div></details></td>"
                     f"<td>{esc(r['group'])}</td><td class='n'>{r['count']}</td><td>{ago(r['first'])}</td>"
                     f"<td>{ago(r['last'])}</td></tr>")
        h.append("</table>")
    if pending:
        h.append(f"<p class='bad'>{len(pending)} crash file(s) not triaged yet: "
                 + ", ".join(esc(f"{g}/{f}") for g, f in pending[:10]) + "</p>")
    if noise:
        h.append('<p class="muted">Set aside as false positives: '
                 + ", ".join(f"{v} {esc(k)}" for k, v in sorted(noise.items())) + ".</p>")
    return "\n".join(h)


def sec_groups(ctx):
    h = ["<table><tr><th>group</th><th>target</th><th>V8 flags</th><th class='n'>processes</th>"
         "<th class='n'>inputs/s</th><th class='n'>edges</th><th class='n'>corpus</th><th class='n'>restarts</th></tr>"]
    for g in ctx["groups"]:
        p = ctx["prog"][g["group"]]
        state = "" if p["running"] else " <span class='tag bad'>stopped</span>"
        h.append(f"<tr><td>{esc(g['group'])}{state}</td><td>{esc(g['target'])}</td>"
                 f"<td><code>{esc(g['flags']) or '—'}</code></td><td class='n'>{p['running']} / {g['procs']}</td>"
                 f"<td class='n'>{p['rate']:,}</td><td class='n'>{p['edges']:,}</td>"
                 f"<td class='n'>{p['corpus']:,}</td><td class='n'>{p['restarts']}</td></tr>")
    if not ctx["groups"]:
        h.append(f"<tr><td colspan='8' class='muted'>No groups found in {esc(C.groups_file)}.</td></tr>")
    h.append("</table><p class='muted'>Edges: the highest count of one process in the group, from its "
             "libFuzzer log.</p>")
    return "\n".join(h)


def sec_history(ctx):
    series = defaultdict(list)
    for e in read_jsonl("progress.jsonl", time.time() - KEEP):
        series[e["group"]].append((e["t"], e["edges"]))
    now = time.time()
    for g in ctx["groups"]:
        p = ctx["prog"][g["group"]]
        if p["running"] and p["edges"]:
            series[g["group"]].append((now, p["edges"]))
    h = ['<p class="muted">Per group, own scale per chart; a flat line means no new code is being reached. '
         'A point every 10 minutes.</p><div class="multi">']
    shown = 0
    for g in ctx["groups"]:
        s = sorted(series.get(g["group"], []))
        if len(s) >= 2:
            h.append(f"<div><b>{esc(g['group'])}</b> <span class='muted'>{s[-1][1]:,} edges, "
                     f"{s[-1][1] - s[0][1]:+,} since {stamp(s[0][0])}</span>{line_chart({g['group']: s}, w=460, h=120)}</div>")
            shown += 1
    h.append("</div>")
    if not shown:
        h.append('<p class="muted">Not enough history yet.</p>')
    return "\n".join(h)


def sec_machine(ctx):
    pts = [(e["t"], e["cpu"]) for e in read_jsonl("health.jsonl", time.time() - 86400) if "cpu" in e]
    if not pts:
        return '<p class="muted">No CPU temperature (needs lm-sensors).</p>'
    marks = [(t, e) for t, e in ctx["events"] if e.startswith(("PAUSE", "STOP"))]
    note = "<p class='muted'>Dashed red lines: watchdog pauses.</p>" if marks else ""
    return line_chart({"CPU °C": pts}, ymin=30, ymax=100, marks=marks, unit="°") + note


SECTIONS = [("tiles", None, sec_tiles), ("covchanges", "Coverage changes", sec_covchanges),
            ("crashes", "Crashes", sec_crashes), ("groups", "Fuzz groups", sec_groups),
            ("history", "Edges over time", sec_history), ("machine", "CPU temperature (24 h)", sec_machine)]


def context():
    gs = groups()
    procs = process_lines()
    return {"groups": gs, "prog": {g["group"]: group_progress(g, procs) for g in gs},
            "crashes": crashes(), "machine": machine_now(), "events": watchdog_events(time.time() - 86400)}


def shell(title, body, script=""):
    return (f"<!doctype html><html><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>{esc(title)}</title><link rel='icon' href=\"{ICON}\"><style>{CSS}</style></head><body>"
            f"<h1>{esc(title)}</h1><div class='muted'>{esc(v8_version())} · "
            f"<span id='dot' class='live'></span><span id='stamp'>live</span></div>"
            f"<div class='nav'><a href='/'>Dashboard</a><a href='/cov'>Coverage</a></div>{body}{script}</body></html>")


LIVE_JS = """<script>
const ids = %s;
async function tick() {
  try {
    const j = await (await fetch('/api/sections', {cache: 'no-store'})).json();
    for (const id of ids) {
      const el = document.getElementById(id);
      if (!el || !(id in j)) continue;
      const open = [...el.querySelectorAll('details[open]')].map(d => d.dataset.k);
      el.innerHTML = j[id];
      for (const d of el.querySelectorAll('details')) if (open.includes(d.dataset.k)) d.open = true;
    }
    document.getElementById('dot').className = 'live';
    document.getElementById('stamp').textContent = 'live · updated ' + new Date().toLocaleTimeString();
  } catch (e) {
    document.getElementById('dot').className = 'live off';
    document.getElementById('stamp').textContent = 'disconnected · retrying';
  }
}
tick(); setInterval(tick, 3000);
</script>"""


def page_dashboard():
    body = []
    for sid, title, _ in SECTIONS:
        if title:
            body.append(f"<h2>{title}</h2>")
        body.append(f"<div id='{sid}'><p class='muted'>loading…</p></div>")
    body.append(f"<h2>Coverage</h2><p><a href='/cov'>Per file and per function →</a> "
                f"<span class='muted'>({cov_note()})</span></p>")
    return shell("Fuzzing dashboard", "".join(body), LIVE_JS % json.dumps([s for s, _, _ in SECTIONS]))


def page_cov():
    if not COV:
        return shell("Coverage", "<p class='muted'>Coverage is off.</p>")
    files = COV.files()
    dirs = {}
    for src, v in files.items():
        e = dirs.setdefault("/".join(src.split("/")[:2]), [0, 0, 0, 0])
        for i in range(4):
            e[i] += v[i]
    order = lambda kv: (FOCUS.index(kv[0]) if kv[0] in FOCUS else len(FOCUS), -kv[1][1])  # noqa: E731
    rows = []
    for d, (c, t, fh, ft) in sorted(dirs.items(), key=order):
        rows.append(f"<tr class='dir' data-n='{esc(d)}'><td><b>{esc(d)}</b></td><td class='n'>{fh:,} / {ft:,}</td>"
                    f"<td class='n'>{c:,} / {t:,}</td><td>{bar(c, t)}</td><td class='n'>{100 * c / max(t, 1):.1f}</td></tr>")
        for src, (c2, t2, fh2, ft2) in sorted(((s, v) for s, v in files.items() if s.startswith(d + "/")),
                                               key=lambda kv: -kv[1][1]):
            rows.append(f"<tr class='f{'' if d in FOCUS else ' hide'}' data-d='{esc(d)}' data-n='{esc(src)}'>"
                        f"<td>&nbsp;&nbsp;<a href='/cov/file?f={quote(src)}'>{esc(src.split('/', 2)[-1])}</a></td>"
                        f"<td class='n'>{fh2:,} / {ft2:,}</td><td class='n'>{c2:,} / {t2:,}</td>"
                        f"<td>{bar(c2, t2)}</td><td class='n'>{100 * c2 / max(t2, 1):.1f}</td></tr>")
    body = (f"<h2>Coverage by file</h2><p class='muted'>{cov_note()}. Edges are the branches libFuzzer "
            "instruments. Click a directory to show its files.</p>"
            "<input class='filter' id='q' placeholder='filter files, e.g. parser or scopes'>"
            "<table id='t'><tr><th>file</th><th class='n'>functions hit</th><th class='n'>edges</th><th></th>"
            "<th class='n'>%</th></tr>" + "".join(rows) + "</table>")
    script = """<script>
const q = document.getElementById('q');
const files = [...document.querySelectorAll('#t tr.f')];
for (const r of files) if (!r.classList.contains('hide')) r.dataset.shown = 1;
q.addEventListener('input', () => {
  const s = q.value.toLowerCase();
  for (const r of files) r.classList.toggle('hide', s ? !r.dataset.n.toLowerCase().includes(s) : !r.dataset.shown);
});
for (const r of document.querySelectorAll('#t tr.dir')) r.addEventListener('click', () => {
  for (const f of files) if (f.dataset.d === r.dataset.n) {
    f.classList.toggle('hide'); f.dataset.shown = f.classList.contains('hide') ? '' : 1; }
});
</script>"""
    return shell("Coverage", body, script)


def page_file(src):
    funcs = COV.file_funcs(src) if COV else []
    if not funcs:
        return None
    lines = []
    path = os.path.realpath(os.path.join(C.v8 or "/nonexistent", src))
    if C.v8 and path.startswith(os.path.realpath(C.v8) + os.sep) and os.path.isfile(path):
        with open(path, errors="replace") as f:
            lines = f.read().split("\n")
    # A function's lines: from its first line to the next function's first line.
    cls, by_line = {}, defaultdict(list)
    for ln, _, v in funcs:
        by_line[ln].append(v)
    starts = sorted(by_line)
    for i, ln in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else min(ln + 200, len(lines) + 1)
        reached = [v for v in by_line[ln] if v[0] > 0]
        for l in range(ln, end):
            cls[l] = "hit" if reached else "miss"
        if reached:
            for l in set.intersection(*[set(v[3]) for v in reached]):
                if ln <= l < end:
                    cls[l] = "miss"
    now = time.time()
    gain, new_lines = defaultdict(int), set()
    for ch in COV.recent:
        if ch["src"] == src and ch["t"] >= now - 86400:
            gain[(ch["ln"], ch["func"])] += ch["after"] - ch["before"]
            new_lines.update(ch["lines"] if ch["before"] else [ch["ln"]])
    for l in new_lines:
        if cls.get(l) == "hit":
            cls[l] = "hit new"
    c = sum(v[0] for _, _, v in funcs)
    t = sum(v[1] for _, _, v in funcs)
    rows = []
    for ln, name, (fc, ft, fh, _) in funcs:
        label, st = ("full", "ok") if fc == ft else (("partial", "") if fc else ("not hit", "bad"))
        g = gain.get((ln, name), 0)
        rows.append(f"<tr><td class='n'><a href='#L{ln}'>{ln}</a></td><td><code>{esc(short_func(name))}</code></td>"
                    f"<td class='n'>{fh:,}</td><td class='n'>{fc}/{ft}</td><td>{bar(fc, ft)}</td>"
                    f"<td class='{st}'>{label}</td><td class='n ok'>{f'+{g}' if g else ''}</td></tr>")
    source = "".join(f"<div id='L{i}' class='{cls.get(i, '')}{' fn' if i in by_line else ''}'>"
                     f"<span class='ln'>{i}</span>{esc(text) or ' '}</div>" for i, text in enumerate(lines, 1))
    body = (f"<h2>{esc(src)}</h2><p class='muted'>{sum(1 for _, _, v in funcs if v[0])} of {len(funcs)} functions hit · "
            f"{c:,} of {t:,} edges ({100 * c / max(t, 1):.1f}%) · {sum(gain.values()):+,} edges in the last 24 h · "
            f"{cov_note()}</p><p class='muted'><span class='key'><i style='background:var(--hit)'></i>covered"
            "<i style='background:var(--new)'></i>newly covered (24 h)<i style='background:var(--miss)'></i>"
            "not covered</span> · Templates appear once per instantiation. Line colors are approximate: "
            "inlined code can be reported at another line.</p>"
            "<input class='filter' id='q' placeholder='filter functions'>"
            "<table id='t'><tr><th class='n'>line</th><th>function</th><th class='n'>hits</th><th class='n'>edges</th>"
            "<th></th><th>status</th><th class='n'>24 h</th></tr>" + "".join(rows) + "</table><h2>Source</h2>"
            + (f"<div class='src'>{source}</div>" if source else "<p class='muted'>Source not found (pass --v8).</p>"))
    script = """<script>
const q = document.getElementById('q');
q.addEventListener('input', () => { const s = q.value.toLowerCase();
  for (const r of document.querySelectorAll('#t tr:not(:first-child)'))
    r.style.display = r.textContent.toLowerCase().includes(s) ? '' : 'none'; });
</script>"""
    return shell(src.split("/")[-1], body, script)


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        try:
            u = urlparse(self.path)
            if u.path == "/":
                self.send(200, page_dashboard())
            elif u.path == "/api/sections":
                ctx = context()
                self.send(200, json.dumps({sid: fn(ctx) for sid, _, fn in SECTIONS}), "application/json")
            elif u.path == "/cov":
                self.send(200, page_cov())
            elif u.path == "/cov/file":
                src = parse_qs(u.query).get("f", [""])[0]
                page = page_file(src) if src.startswith("src/") and ".." not in src else None
                self.send(200, page) if page else self.send(404, "unknown file")
            else:
                self.send(404, "not found")
        except BrokenPipeError:
            pass
        except Exception as e:
            log(f"{self.path}: {e!r}")
            self.send(500, "error: " + esc(repr(e)))

    def log_message(self, *args):
        pass


# ------------------------------------------------------------------- main ----

def serve():
    global COV
    with open(C.path("dashboard.pid"), "w") as f:
        f.write(str(os.getpid()))
    if C.coverage:
        COV = Coverage()

    def stop(*_):
        if COV:
            COV.shutdown()
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=sampler, daemon=True).start()
    if COV:
        threading.Thread(target=COV.run, daemon=True).start()
    servers = [ThreadingHTTPServer((a, C.port), Handler) for a in C.listen]
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    log(f"serving {C.run} on {', '.join(C.listen)} port {C.port}")
    print(f"dashboard on " + ", ".join(f"http://{a}:{C.port}/" for a in C.listen), flush=True)
    servers[0].serve_forever()


def running_pid():
    try:
        pid = int(open(C.path("dashboard.pid")).read())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def main():
    global C
    ap = argparse.ArgumentParser(description="Live web dashboard for js-mutator fuzzing runs.")
    ap.add_argument("command", nargs="?", default="serve", choices=["serve", "start", "stop", "status"])
    ap.add_argument("--run-dir", default=".", help="the fuzzing run directory (default: .)")
    ap.add_argument("--v8", help="the V8 checkout (the directory with include/ and src/)")
    ap.add_argument("--out", help="directory with the v8_js_mutator_*_fuzzer binaries (default: V8/out/js-mutator)")
    ap.add_argument("--groups", help="the group list (default: RUN_DIR/groups)")
    ap.add_argument("--listen", action="append", help="address to listen on; repeat for more (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-coverage", action="store_true", help="do not measure coverage")
    args = ap.parse_args()
    C = Config(args)

    if args.command == "serve":
        serve()
    elif args.command == "start":
        if running_pid():
            print(f"already running (pid {running_pid()})")
            return
        argv = [a for a in sys.argv[1:] if a != "start"] + ["serve"]
        subprocess.Popen(["setsid", sys.executable, os.path.abspath(__file__)] + argv,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=open(C.path("dashboard.log"), "a"))
        time.sleep(1)
        print("started on " + ", ".join(f"http://{a}:{C.port}/" for a in C.listen))
    elif args.command == "stop":
        pid = running_pid()
        if pid:
            os.kill(pid, signal.SIGTERM)
        print("stopped" if pid else "not running")
    else:
        pid = running_pid()
        print(f"running (pid {pid})" if pid else "not running")


if __name__ == "__main__":
    main()
