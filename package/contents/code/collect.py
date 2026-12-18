#!/usr/bin/env python3
"""Summarise Claude Code usage from local transcripts as JSON for the Plasma widget.

Reads ~/.claude/projects/**/*.jsonl (main sessions and subagents). Token counts come
from each assistant message's `usage`. Cost is estimated per model from Claude Code's
own `cost-state` snapshots: their cost divided by their token weight gives a $/token
rate, applied to every message, so no prices are hard-coded and the estimate stays
current between snapshots.

Parsed files are cached in ~/.cache. Transcripts are append-only, so a file that grew is
parsed only from where the last run stopped, and messages older than RETAIN_DAYS are
dropped from the cache so it stays small no matter how long the widget runs.

Remote machines: `--remote NAME:PATH` (repeatable) runs this same script on the SSH host
NAME against its Claude config dir PATH, in `--rows` mode, which returns only compact
per-request token counts (never transcript text). The last good result per host is
cached, so an unreachable host shows as stale instead of vanishing, and an offline host
is skipped for a few minutes instead of stalling every refresh (`--force` retries now).

Plan limits: the 5-hour and weekly percentages the Claude apps show are read from the
same endpoint Claude Code's /usage view uses, with the OAuth token Claude Code keeps in
its credentials file (read only, never refreshed or sent anywhere else). They are cached
for LIMITS_TTL seconds; when the call fails the last result is shown as stale and the
5-hour block falls back to the local estimate. A missing, expired or rejected sign-in
isn't retried for a few minutes, unless Claude Code renews its credentials meanwhile.
`--no-limits` turns this off.
"""

import argparse
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict, namedtuple
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path

CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()
PROJECTS = CLAUDE_DIR / "projects"
CACHE = (
    Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    / "claude-usage-plasmoid.json"
)
CACHE_VERSION = 4
BLOCK = timedelta(hours=5)
RETAIN_DAYS = 35  # cache window; covers the 30-day view and remote --rows (31 days)
OFFLINE_BACKOFF = 300  # seconds to skip an offline remote host before trying again
MIN_BURN_WINDOW = 900  # seconds; burn rate isn't extrapolated from less than this
LIMITS_URL = "https://api.anthropic.com/api/oauth/usage"
LIMITS_TTL = 55  # seconds a fetched limits result is reused (--force skips it)
LIMITS_BACKOFF = 300  # seconds to skip re-fetching limits after a failed attempt
LIMIT_LABELS = {
    "session": "5-hour limit",
    "weekly_all": "Weekly · all models",
    "weekly_opus": "Weekly · Opus",
    "weekly_sonnet": "Weekly · Sonnet",
}

# Relative price weights shared by Claude models (input = 1). Only ratios: the absolute
# rate per model is calibrated from Claude Code's own cost snapshots.
W_IN, W_CACHE_5M, W_CACHE_1H, W_CACHE_READ, W_OUT = 1.0, 1.25, 2.0, 0.1, 5.0


class Msg(
    namedtuple(
        "Msg",
        "id ts session model project tok_in cw5m cw1h cache_read tok_out host",
        defaults=("",),
    )
):
    """One assistant message. A tuple subclass, so json.dumps() gives the compact list
    the cache and --rows formats use. `host` is set by summarise() when it tags rows;
    rows() drops it, so the cache and --rows hold the first 10 fields only. Rows from
    an older cache or remote (10 fields) load with host "" by default."""

    __slots__ = ()

    def rows(self):
        return list(self[:10])

    def weight(self):
        return (
            self.tok_in * W_IN
            + self.cw5m * W_CACHE_5M
            + self.cw1h * W_CACHE_1H
            + self.cache_read * W_CACHE_READ
            + self.tok_out * W_OUT
        )

    def tokens(self):
        return self.tok_in + self.cw5m + self.cw1h + self.cache_read + self.tok_out


def snap_cost(snap):
    return sum(c for c, _ in snap.values())


def merge_costs(dst, src):
    """Snapshots are cumulative per session; keep each session's latest (largest)."""
    for sid, snap in src.items():
        if snap_cost(snap) >= snap_cost(dst.get(sid, {})):
            dst[sid] = snap


def parse_file(path, root, start=0, seen=None):
    """Parse complete lines from byte offset `start`.

    Returns (msgs, costs, end): msgs are [id, ts, session, model, project, in, cw5m, cw1h,
    cr, out]; costs are {session: {model: [usd, weight]}}; end is the offset just past the
    last complete line, where the next incremental parse resumes."""
    msgs, costs = [], {}
    seen = set() if seen is None else seen
    project = path.relative_to(root).parts[0]
    end = start
    with open(path, "rb") as f:
        f.seek(start)
        for raw in f:
            line_at = end
            complete = raw.endswith(b"\n")
            if complete:
                end += len(raw)
            # A trailing line without a newline may still be mid-write: it is parsed but not
            # consumed, so it is read again next time (dedup and max-snapshot make that safe).
            if b'"usage"' not in raw and b'"cost-state"' not in raw:
                continue
            try:
                o = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            kind = o.get("type")
            if kind == "cost-state":
                sid, mu = o.get("sessionId"), o.get("modelUsage")
                if not sid or not isinstance(mu, dict):
                    continue
                snap = {}
                for model, v in mu.items():
                    usd = v.get("costUSD") or 0
                    # Snapshots don't split cache writes by TTL; Claude Code uses 1h caching.
                    w = (
                        (v.get("inputTokens") or 0) * W_IN
                        + (v.get("cacheCreationInputTokens") or 0) * W_CACHE_1H
                        + (v.get("cacheReadInputTokens") or 0) * W_CACHE_READ
                        + (v.get("outputTokens") or 0) * W_OUT
                    )
                    if usd > 0 and w > 0:
                        snap[model] = [float(usd), w]
                if snap:
                    merge_costs(costs, {sid: snap})
                continue
            if kind != "assistant":
                continue
            m = o.get("message") or {}
            u = m.get("usage") if isinstance(m, dict) else None
            ts = o.get("timestamp")
            if not u or not ts or m.get("model") == "<synthetic>":
                continue
            mid, rid = m.get("id"), o.get("requestId")
            # The same API response is logged once per content block; id:requestId groups
            # them. Without either, fall back to something unique to this line.
            key = (
                f"{mid}:{rid}"
                if mid or rid
                else f"line:{o.get('uuid') or f'{path.name}@{line_at}'}"
            )
            if key in seen:
                continue
            seen.add(key)
            cw = int(u.get("cache_creation_input_tokens") or 0)
            split = u.get("cache_creation") or {}
            cw1h = int(split.get("ephemeral_1h_input_tokens") or 0) if split else cw
            msgs.append(
                Msg(
                    key,
                    ts,
                    o.get("sessionId") or "",
                    m.get("model") or "unknown",
                    project,
                    int(u.get("input_tokens") or 0),
                    max(0, cw - cw1h),
                    cw1h,
                    int(u.get("cache_read_input_tokens") or 0),
                    int(u.get("output_tokens") or 0),
                )
            )
    return msgs, costs, end


def retain_cutoff():
    # Whole days, so pruning (and the cache rewrite it causes) happens at most once a day.
    return (datetime.now(timezone.utc).date() - timedelta(days=RETAIN_DAYS)).isoformat()


def load():
    try:
        cache = json.loads(CACHE.read_text())
        if (
            not isinstance(cache, dict)
            or cache.get("v") != CACHE_VERSION
            or not isinstance(cache.get("files"), dict)
        ):
            raise ValueError
    except (OSError, ValueError):
        cache = {"v": CACHE_VERSION, "files": {}}
    old_files, files, changed = cache["files"], {}, False
    cutoff = retain_cutoff()
    for p in PROJECTS.rglob("*.jsonl") if PROJECTS.is_dir() else []:
        key = str(p)
        try:
            st = p.stat()
            sig = [st.st_mtime_ns, st.st_size, st.st_ino]
            old = old_files.get(key)
            if old and old["sig"] == sig:
                entry = old
            elif old and old["sig"][2] == st.st_ino and st.st_size >= old["sig"][1]:
                # Same file, only grown: parse just the appended part.
                msgs, costs, end = parse_file(
                    p, PROJECTS, old["off"], {r[0] for r in old["msgs"] if r}
                )
                merged = dict(old["costs"])
                merge_costs(merged, costs)
                entry = {
                    "sig": sig,
                    "off": end,
                    "msgs": old["msgs"] + [m.rows() for m in msgs],
                    "costs": merged,
                }
                changed = True
            else:
                msgs, costs, end = parse_file(p, PROJECTS)
                entry = {
                    "sig": sig,
                    "off": end,
                    "msgs": [m.rows() for m in msgs],
                    "costs": costs,
                }
                changed = True
        except OSError:
            continue
        kept = [r for r in entry["msgs"] if r and r[1] >= cutoff]
        if len(kept) != len(entry["msgs"]):
            entry = {**entry, "msgs": kept}
            changed = True
        files[key] = entry
    if changed or files.keys() != old_files.keys():
        try:
            atomic_write_json(CACHE, {"v": CACHE_VERSION, "files": files})
        except OSError:
            pass
    return files


def weight(r):
    return Msg(*r).weight() if not isinstance(r, Msg) else r.weight()


def tokens(r):
    return Msg(*r).tokens() if not isinstance(r, Msg) else r.tokens()


def short_model(name):
    name = name.removeprefix("claude-")
    parts = name.split("-")
    # claude-opus-5-5 -> Opus 5.5 ; drop trailing date stamps like 20251001
    parts = [p for p in parts if not (p.isdigit() and len(p) == 8)]
    if parts and not parts[0].isdigit():
        return parts[0].capitalize() + (
            " " + ".".join(parts[1:]) if len(parts) > 1 else ""
        )
    return name


def short_project(folder):
    # "-home-alice-proj" -> "proj", "-root-app" -> "app", "-home-alice" -> "~"
    rest = re.sub(r"^-(home-[^-]+|root)(?=-|$)", "", folder).strip("-")
    return rest or "~"


def local_data():
    """All local messages (deduplicated) and each session's latest cost snapshot."""
    msgs, costs, seen = [], {}, set()
    for data in load().values():
        for r in data["msgs"]:
            if not r:
                continue
            try:
                m = r if isinstance(r, Msg) else Msg(*r)
            except TypeError:  # malformed cache row
                continue
            if m.id not in seen:
                seen.add(m.id)
                msgs.append(m)
        merge_costs(costs, data["costs"])
    return msgs, costs


def rows_mode(days):
    """Compact output for a remote caller: recent messages plus cost snapshots."""
    msgs, costs = local_data()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    json.dump(
        {"ok": True, "msgs": [r.rows() for r in msgs if r.ts >= cutoff], "costs": costs},
        sys.stdout,
        separators=(",", ":"),
    )


# ssh errors that just mean the machine is asleep, away or off: expected for laptops,
# so the widget shows "offline" quietly instead of a warning.
OFFLINE = re.compile(
    r"no route to host|timed out|connection refused|network is unreachable|"
    r"could not resolve|name or service not known|host is down|connection reset|"
    r"connection closed|temporary failure in name resolution",
    re.IGNORECASE,
)


class Skipped(Exception):
    """Host was offline recently; not retried until its backoff expires."""


def ssh_options():
    opts = [
        "-C",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        # Notice a dead connection (sleeping laptop) within ~30s instead of hanging.
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=2",
    ]
    if os.name != "nt":  # Windows OpenSSH has no connection multiplexing
        # Reuse one connection per host between refreshes instead of a new handshake each time.
        ctl = Path(os.environ.get("XDG_RUNTIME_DIR") or CACHE.parent)
        opts += [
            "-o",
            "ControlMaster=auto",
            "-o",
            "ControlPersist=10m",
            "-o",
            f"ControlPath={ctl}/claude-usage-ssh-%C",
        ]
    return opts


def fetch_remote(spec, force=False):
    """Run this script on an SSH host in --rows mode. Returns (name, msgs, costs, status)."""
    name, _, path = spec.partition(":")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    cache = CACHE.with_name(f"claude-usage-plasmoid-remote-{safe}.json")
    backoff = cache.with_suffix(".backoff")
    status = {"name": name, "ok": False, "stale": False, "offline": False, "error": ""}
    env = f"CLAUDE_CONFIG_DIR={shlex.quote(path)} " if path else ""
    cmd = ["ssh", *ssh_options(), name, f"{env}python3 -I - --rows --days 31"]
    try:
        if not force:
            try:
                until = float(backoff.read_text())
            except (OSError, ValueError):
                until = 0
            if until > time.time():
                raise Skipped(
                    f"offline, retrying in {int(until - time.time()) // 60 + 1} min"
                )
        with open(__file__, "rb") as script:
            res = subprocess.run(
                cmd, stdin=script, capture_output=True, timeout=30, check=False
            )
        data = json.loads(res.stdout or b"{}")
        if not isinstance(data, dict):
            data = {}
        if res.returncode != 0 or not data.get("ok"):
            raise RuntimeError(
                (
                    res.stderr.decode(errors="replace").strip().splitlines()
                    or [data.get("error") or f"ssh exited {res.returncode}"]
                )[-1]
            )
        status["ok"] = True
        try:
            atomic_write_json(cache, {"fetched": time.time(), **data})
            backoff.unlink(missing_ok=True)
        except OSError:
            pass
    except (OSError, ValueError, RuntimeError, Skipped, subprocess.TimeoutExpired) as e:
        status["error"] = str(e) or type(e).__name__
        status["offline"] = isinstance(e, (Skipped, subprocess.TimeoutExpired)) or bool(
            OFFLINE.search(status["error"])
        )
        if status["offline"] and not isinstance(e, Skipped):
            try:
                backoff.write_text(str(time.time() + OFFLINE_BACKOFF))
            except OSError:
                pass
        try:
            data = json.loads(cache.read_text())
            if not isinstance(data, dict):
                raise ValueError
            status["stale"] = True
            try:
                status["fetched"] = datetime.fromtimestamp(
                    data.get("fetched", 0) or 0, timezone.utc
                ).isoformat()
            except (OverflowError, OSError, TypeError, ValueError):
                status["fetched"] = ""
        except (OSError, ValueError):
            data = {"msgs": [], "costs": {}}
    return name, data.get("msgs", []), data.get("costs", {}), status


def fetch_limits(force=False):
    """Plan usage limits from Anthropic, as {ok, plan, limits: [{kind, label, percent,
    resetsAt}], stale, error, fetched}. Never raises."""
    cache = CACHE.with_name("claude-usage-plasmoid-limits.json")
    backoff = cache.with_suffix(".backoff")
    try:
        old = json.loads(cache.read_text())
    except (OSError, ValueError):
        old = None
    if not isinstance(old, dict):
        old = None
    if (
        old
        and old.get("ok")
        and not force
        and isinstance(old.get("at"), (int, float))
        and time.time() - old["at"] < LIMITS_TTL
    ):
        return old
    creds_path = CLAUDE_DIR / ".credentials.json"
    creds_sig = credentials_sig(creds_path)
    out = {"ok": False, "plan": "", "limits": [], "stale": False, "error": ""}
    if not force:
        # A dead sign-in isn't retried on every refresh, but renewing it (the
        # credentials file changes) ends the backoff at once.
        try:
            held = json.loads(backoff.read_text())
            if (
                isinstance(held, dict)
                and float(held.get("until", 0)) > time.time()
                and held.get("creds") == creds_sig
            ):
                out["error"] = str(held.get("error") or "sign-in failed")
                return limits_failure(old, out)
        except (OSError, ValueError, TypeError):
            pass
    try:
        creds = json.loads(creds_path.read_text()).get("claudeAiOauth") or {}
        token = creds.get("accessToken")
        if not token:
            raise SignInError("not signed in to Claude Code")
        if creds.get("expiresAt") and creds["expiresAt"] / 1000 < time.time():
            raise SignInError("sign-in expired; run Claude Code to renew it")
        out["plan"] = (creds.get("subscriptionType") or "").capitalize()
        req = urllib.request.Request(
            LIMITS_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "claude-usage-plasmoid",
            },
        )
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read())
        if not isinstance(data, dict):
            data = {}
        limits = []
        for e in data.get("limits") or []:
            if isinstance(e, dict) and e.get("percent") is not None:
                kind = e.get("kind") or ""
                limits.append(
                    {
                        "kind": kind,
                        "label": LIMIT_LABELS.get(
                            kind, kind.replace("_", " ").capitalize()
                        ),
                        "percent": float(e["percent"]),
                        "resetsAt": e.get("resets_at"),
                    }
                )
        if not limits:  # older response shape
            for key, kind in (
                ("five_hour", "session"),
                ("seven_day", "weekly_all"),
                ("seven_day_opus", "weekly_opus"),
                ("seven_day_sonnet", "weekly_sonnet"),
            ):
                e = data.get(key)
                if isinstance(e, dict) and e.get("utilization") is not None:
                    limits.append(
                        {
                            "kind": kind,
                            "label": LIMIT_LABELS[kind],
                            "percent": float(e["utilization"]),
                            "resetsAt": e.get("resets_at"),
                        }
                    )
        if not limits:
            raise RuntimeError("no limits in response")
        out.update(
            ok=True,
            limits=limits,
            at=time.time(),
            fetched=datetime.now(timezone.utc).isoformat(),
        )
        try:
            atomic_write_json(cache, out)
            backoff.unlink(missing_ok=True)
        except OSError:
            pass
        return out
    except urllib.error.HTTPError as e:
        signed_out = e.code in (401, 403)
        out["error"] = (
            "sign-in rejected; run Claude Code to renew it"
            if signed_out
            else f"HTTP {e.code}"
        )
    except FileNotFoundError:
        signed_out = True
        out["error"] = "not signed in to Claude Code"
    except SignInError as e:
        signed_out = True
        out["error"] = str(e)
    except (OSError, ValueError, RuntimeError, AttributeError) as e:
        # Network trouble or a bad response: retried on the next refresh.
        signed_out = False
        out["error"] = str(getattr(e, "reason", "") or e) or type(e).__name__
    # The cache keeps the last good result (shown as stale); a failure only goes to
    # the backoff file, and only sign-in failures back off.
    try:
        if signed_out:
            atomic_write_json(
                backoff,
                {
                    "until": time.time() + LIMITS_BACKOFF,
                    "error": out["error"],
                    "creds": creds_sig,
                },
            )
        else:
            backoff.unlink(missing_ok=True)
    except OSError:
        pass
    return limits_failure(old, out)


class SignInError(RuntimeError):
    """No usable Claude Code sign-in; fetching limits backs off until it changes."""


def credentials_sig(path):
    """Changes whenever Claude Code rewrites its credentials (sign-in or renewal)."""
    try:
        st = path.stat()
        return [st.st_mtime_ns, st.st_size, st.st_ino]
    except OSError:
        return None


def limits_failure(old, out):
    """A failed fetch: the last good limits marked stale, or the bare failure."""
    if old and old.get("ok") and old.get("limits"):
        return {**old, "ok": False, "stale": True, "error": out["error"]}
    return out


def parse_ts(value):
    """ISO timestamp -> aware datetime. Handles the trailing 'Z' pre-3.11 fromisoformat
    rejects, and treats a naive timestamp as UTC (transcripts are UTC)."""
    if not isinstance(value, str):
        raise ValueError(f"timestamp is not a string: {value!r}")
    ts = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def atomic_write_json(path, data):
    """Write JSON via a pid-unique temp file + rename, so concurrent runs (widget,
    statusline, remote fetches) never see a half-written cache."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    tmp.replace(path)


def local_day_start(days_ago=0):
    """Local midnight `days_ago` days back, with that day's own UTC offset (DST-safe)."""
    return datetime.combine(
        date.today() - timedelta(days=days_ago), dtime.min
    ).astimezone()


def calibrate_rates(costs):
    """$/unit-weight per model from all sessions' latest snapshots, plus a global
    fallback rate for models with no snapshot."""
    cal = defaultdict(lambda: [0.0, 0.0])
    for snap in costs.values():
        for model, (usd, w) in snap.items():
            cal[model][0] += usd
            cal[model][1] += w
    rate = {m: usd / w for m, (usd, w) in cal.items() if w}
    total_w = sum(v[1] for v in cal.values())
    any_rate = sum(v[0] for v in cal.values()) / total_w if total_w else 0.0
    return rate, any_rate


def top(d, n):
    items = sorted(d.items(), key=lambda kv: (-kv[1][1], -kv[1][0]))
    shown, rest = (items[:n], items[n:]) if n else (items, [])
    out = [{"name": k, "tokens": v[0], "cost": round(v[1], 4)} for k, v in shown]
    if rest:
        out.append(
            {
                "name": "Other",
                "other": True,
                "count": len(rest),
                "tokens": sum(v[0] for _, v in rest),
                "cost": round(sum(v[1] for _, v in rest), 4),
            }
        )
    return out


class Bucket:
    """Running totals for one reporting window; fed by the single pass in summarise()."""

    __slots__ = ("input", "cache_write", "cache_read", "output", "tokens", "cost",
                 "messages", "sessions", "models", "projects", "hosts")

    def __init__(self):
        self.input = self.cache_write = self.cache_read = self.output = 0
        self.tokens = 0
        self.cost = 0.0
        self.messages = 0
        self.sessions = set()
        self.models = defaultdict(lambda: [0, 0.0])
        self.projects = defaultdict(lambda: [0, 0.0])
        self.hosts = defaultdict(lambda: [0, 0.0])

    def add(self, row):
        self.input += row.tok_in
        self.cache_write += row.cw5m + row.cw1h
        self.cache_read += row.cache_read
        self.output += row.tok_out
        self.tokens += row.tokens
        self.cost += row.cost
        self.messages += 1
        self.sessions.add(row.session)
        m = self.models[row.model_short]
        m[0] += row.tokens
        m[1] += row.cost
        p = self.projects[row.project]
        p[0] += row.tokens
        p[1] += row.cost
        h = self.hosts[row.host]
        h[0] += row.tokens
        h[1] += row.cost

    def finish(self, top_n):
        # Hosts are never folded into "Other": the widget lists every configured host.
        return {
            "input": self.input,
            "cacheWrite": self.cache_write,
            "cacheRead": self.cache_read,
            "output": self.output,
            "tokens": self.tokens,
            "cost": round(self.cost, 4),
            "messages": self.messages,
            "sessions": len(self.sessions),
            "models": top(self.models, top_n),
            "projects": top(self.projects, top_n),
            "hosts": top(self.hosts, 0),
        }


Row = namedtuple("Row", "ts session model_short project host tok_in cw5m cw1h cache_read tok_out tokens cost")


def server_block_end(session):
    """Server-reported 5h reset, rounded to the minute (reported times jitter by
    fractions of a second between calls; the block start is used as a stable key)."""
    if not session or not session.get("resetsAt"):
        return None
    try:
        return (parse_ts(session["resetsAt"]) + timedelta(seconds=30)).replace(
            second=0, microsecond=0
        )
    except (TypeError, ValueError):
        return None


def current_block(rows, now, server_end):
    """(block_start, block_end, first_ts) for the current 5-hour block, or Nones.
    The server's reset time is authoritative; otherwise estimate from message gaps."""
    if server_end and server_end > now:
        block_end = server_end
        block_start = server_end - BLOCK
        first_ts = next((r.ts for r in rows if r.ts >= block_start), now)
        return block_start, block_end, first_ts
    block_start = block_end = first_ts = None
    for r in rows:
        if block_end is None or r.ts >= block_end:
            block_start = r.ts.replace(minute=0, second=0, microsecond=0)
            block_end = block_start + BLOCK
            first_ts = r.ts
    return block_start, block_end, first_ts


def summarise(remotes=(), top_n=5, force=False, limits=True):
    me = socket.gethostname().split(".")[0]
    # Fetch plan limits in the background while local/remote data is gathered; the
    # executor must stay alive until the result is collected below, or its shutdown
    # blocks here and the overlap is lost.
    lim_pool = ThreadPoolExecutor(max_workers=1) if limits else None
    lim_future = lim_pool.submit(fetch_limits, force) if lim_pool else None
    msgs, costs = local_data()
    sources = [
        (
            me,
            msgs,
            costs,
            {"name": me, "ok": True, "stale": False, "error": "", "local": True},
        )
    ]
    if remotes:
        with ThreadPoolExecutor(max_workers=len(remotes)) as pool:
            sources += list(pool.map(lambda s: fetch_remote(s, force), remotes))

    # Tag each message with its host; remote projects get a "host: " prefix.
    tagged, costs, seen = [], {}, set()
    for host, m_list, c_map, _ in sources:
        for r in m_list:
            if isinstance(r, Msg):
                m = r
            else:
                try:
                    m = Msg(*r)
                except TypeError:
                    continue
            if m.id not in seen:
                seen.add(m.id)
                project = m.project if host == me else f"{host}: {short_project(m.project)}"
                tagged.append(m._replace(project=project, host=host))
        merge_costs(costs, c_map)

    rate, any_rate = calibrate_rates(costs)

    now = datetime.now(timezone.utc)
    today_start = local_day_start(0)
    window = local_day_start(29)  # oldest thing shown; everything else is skipped up front
    week_start = local_day_start(6)
    day_starts = [local_day_start(i) for i in range(6, -2, -1)]  # 7 days + tomorrow sentinel

    if lim_future:
        try:
            lim = lim_future.result()
        except Exception:  # limits are best-effort; fall back to the local estimate
            lim = None
        lim_pool.shutdown(wait=False)
    else:
        lim = None
    session = next(
        (
            l
            for l in (lim or {}).get("limits", []) or []
            if isinstance(l, dict) and l.get("kind") == "session"
        ),
        None,
    )
    server_end = server_block_end(session)

    # Normalize each in-window message once: parsed ts, display names, tokens, cost.
    rows = []
    for m in tagged:
        try:
            ts = parse_ts(m.ts)
        except (TypeError, ValueError):
            continue
        if ts < window:
            continue
        project = m.project if m.host != me else short_project(m.project)
        rows.append(
            Row(
                ts, m.session, short_model(m.model), project, m.host,
                m.tok_in, m.cw5m, m.cw1h, m.cache_read, m.tok_out,
                m.tokens(), m.weight() * rate.get(m.model, any_rate),
            )
        )
    rows.sort(key=lambda r: r.ts)

    block_start, block_end, first_ts = current_block(rows, now, server_end)

    today_b, week_b, month_b = Bucket(), Bucket(), Bucket()
    block_b = Bucket() if block_end and block_end > now else None
    day_buckets = [Bucket() for _ in range(7)]  # index d = day_starts[d] .. day_starts[d+1]
    for row in rows:
        month_b.add(row)
        if row.ts >= week_start:
            week_b.add(row)
        if row.ts >= today_start:
            today_b.add(row)
        if block_b is not None and row.ts >= block_start:
            block_b.add(row)
        # Each row falls in at most one of the last 7 local days.
        for d in range(7):
            if day_starts[d] <= row.ts < day_starts[d + 1]:
                day_buckets[d].add(row)
                break

    block = None
    if block_b is not None:
        block = block_b.finish(top_n)
        block["start"] = block_start.isoformat()
        block["end"] = block_end.isoformat()
        block["minutesLeft"] = int((block_end - now).total_seconds() // 60)
        block["estimated"] = not (server_end and server_end > now)
        block["percent"] = (
            session["percent"] if session and not block["estimated"] else None
        )
        # Burn rate since the block's first request, projected to the reset if it continues.
        hours = max((now - first_ts).total_seconds(), MIN_BURN_WINDOW) / 3600
        left = (block_end - now).total_seconds() / 3600
        block["costPerHour"] = round(block["cost"] / hours, 4)
        block["tokensPerHour"] = int(block["tokens"] / hours)
        block["projectedCost"] = round(block["cost"] + block["costPerHour"] * left, 4)
        block["projectedTokens"] = int(block["tokens"] + block["tokensPerHour"] * left)

    days = [
        {"date": day_starts[d].strftime("%a"), "tokens": b.tokens, "cost": round(b.cost, 4)}
        for d, b in enumerate(day_buckets)
    ]

    return {
        "ok": True,
        "updated": now.isoformat(),
        "today": today_b.finish(top_n),
        "block": block,
        "week": week_b.finish(top_n),
        "month": month_b.finish(top_n),
        "days": days,
        "lastActivity": rows[-1].ts.isoformat() if rows else None,
        "hosts": [s for *_, s in sources],
        "limits": lim,
    }


def fmt_tokens(n):
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            return f"{n / div:.{0 if n >= div * 10 else 1}f}{unit}"
    return str(n)


def text_line(out, period):
    """One-line summary matching the panel label, e.g. '21M · $11.60 · ⟳ 2h52'."""
    if not out.get("ok"):
        return f"Claude usage: error ({out.get('error', 'unknown')})"
    b = out.get(period) or {"tokens": 0, "cost": 0.0}
    cost = b["cost"]
    parts = [fmt_tokens(b["tokens"]), f"${cost:.0f}" if cost >= 100 else f"${cost:.2f}"]
    blk = out.get("block")
    if blk and blk.get("percent") is not None:
        parts.append(f"{blk['percent']:.0f}%")
    if blk:
        m = blk["minutesLeft"]
        parts.append(f"⟳ {m // 60}h{m % 60:02d}" if m >= 60 else f"⟳ {m}m")
    bad = [
        h["name"]
        for h in out.get("hosts", [])
        if not h.get("ok", True) and not h.get("offline")
    ]
    if bad:
        parts.append("⚠ " + ", ".join(bad))
    return " · ".join(parts)




def main():
    ap = argparse.ArgumentParser(
        description="Summarise Claude Code usage as JSON, or as one line with --text."
    )
    ap.add_argument(
        "--remote",
        action="append",
        default=[],
        metavar="HOST:PATH",
        help="SSH host and its Claude config dir, e.g. server:~/.claude",
    )
    ap.add_argument(
        "--text",
        action="store_true",
        help="print a one-line summary instead of JSON (for status lines and terminals)",
    )
    ap.add_argument(
        "--period",
        choices=["block", "today", "week", "month"],
        default="today",
        help="totals shown by --text (default: today)",
    )
    ap.add_argument(
        "--top",
        type=int,
        default=5,
        metavar="N",
        help="projects/models listed before the rest are grouped as Other (0 = all)",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="contact remote hosts even if they were offline a moment ago",
    )
    ap.add_argument(
        "--no-limits",
        action="store_true",
        help="don't fetch plan usage limits from Anthropic (local estimate only)",
    )
    ap.add_argument("--rows", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--days", type=int, default=31, help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.rows:
        try:
            rows_mode(args.days)
        except Exception as e:
            json.dump({"ok": False, "error": f"{type(e).__name__}: {e}"}, sys.stdout)
        sys.exit(0)
    t0 = time.monotonic()
    try:
        out = summarise(args.remote, max(0, args.top), args.force, not args.no_limits)
    except Exception as e:  # the widget shows this instead of going blank
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    out["elapsedMs"] = int((time.monotonic() - t0) * 1000)
    if args.text:
        # Windows consoles may default to a legacy code page; ⟳ and · need UTF-8.
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print(text_line(out, args.period))
    else:
        json.dump(out, sys.stdout, separators=(",", ":"))


if __name__ == "__main__":
    main()
