"""Tests for package/contents/code/collect.py.

Run from the repo root:  python3 -m unittest discover -s tests -v
Everything runs against temp CLAUDE_CONFIG_DIR / XDG_CACHE_HOME dirs; no network
(the limits endpoint and SSH hosts are stubbed or served from cache fixtures).
"""

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
COLLECT = REPO / "package" / "contents" / "code" / "collect.py"
sys.path.insert(0, str(COLLECT.parent))

NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)


def ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def load_collector(cfg, cache):
    os.environ["CLAUDE_CONFIG_DIR"] = str(cfg)
    os.environ["XDG_CACHE_HOME"] = str(cache)
    spec = importlib.util.spec_from_file_location("collect_under_test", COLLECT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["collect_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


USAGE = {
    "input_tokens": 1000,
    "cache_creation_input_tokens": 700,
    "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 500},
    "cache_read_input_tokens": 3000,
    "output_tokens": 400,
}
OPUS = "claude-opus-4-5-20251101"
SONNET = "claude-sonnet-4-5-20250929"


def assistant(when, sid="s1", mid="m1", model=OPUS, usage=USAGE, rid=None):
    return {
        "type": "assistant",
        "timestamp": ts(when),
        "sessionId": sid,
        "requestId": rid if rid is not None else "r" + mid,
        "message": {"id": mid, "model": model, "usage": usage},
    }


def cost_state(when, sid, model, usd, it=2000, cc=1400, cr=6000, ot=800):
    return {
        "type": "cost-state",
        "timestamp": ts(when),
        "sessionId": sid,
        "modelUsage": {
            model: {
                "costUSD": usd,
                "inputTokens": it,
                "cacheCreationInputTokens": cc,
                "cacheReadInputTokens": cr,
                "outputTokens": ot,
            }
        },
    }


class EnvCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "claude"
        self.proj = self.cfg / "projects" / "-home-alice-proj"
        self.proj.mkdir(parents=True)
        self.cache_dir = self.root / "cache"
        self.cache_dir.mkdir()
        self.c = load_collector(self.cfg, self.cache_dir)
        self.file = self.proj / "sess.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def write_lines(self, lines, mode="w"):
        with self.file.open(mode) as f:
            for line in lines:
                f.write(line if isinstance(line, str) else json.dumps(line))
                if not (isinstance(line, str) and not line.endswith("\n")):
                    f.write("\n")

    def run_main(self, *args):
        """Run collect.py as a subprocess against this env; return parsed JSON."""
        import subprocess

        env = {
            **os.environ,
            "CLAUDE_CONFIG_DIR": str(self.cfg),
            "XDG_CACHE_HOME": str(self.cache_dir),
        }
        r = subprocess.run(
            [sys.executable, "-I", str(COLLECT), *args],
            capture_output=True, text=True, env=env, timeout=60,
        )
        parsed = None
        if r.returncode == 0 and r.stdout and "--text" not in args:
            parsed = json.loads(r.stdout)
        return r, parsed


class TestParseFile(EnvCase):
    def test_basic_and_dedup(self):
        self.write_lines([
            assistant(NOW - timedelta(minutes=5)),
            assistant(NOW - timedelta(minutes=5)),  # same id+requestId: dropped
            assistant(NOW - timedelta(minutes=1), mid="m2"),
        ])
        msgs, costs, end = self.c.parse_file(self.file, self.c.PROJECTS)
        self.assertEqual([m[0] for m in msgs], ["m1:r" + "m1", "m2:r" + "m2"])
        m = msgs[0]
        self.assertEqual(
            tuple(m[:10]),
            ("m1:rm1", m.ts, "s1", OPUS, "-home-alice-proj", 1000, 200, 500, 3000, 400),
        )
        self.assertEqual(list(m)[:10], list(m)[:10])  # json-serializes as the wire list
        self.assertEqual(json.loads(json.dumps(m))[:10], list(m[:10]))
        self.assertEqual(end, self.file.stat().st_size)
        self.assertEqual(costs, {})

    def test_incremental_offset_and_incomplete_last_line(self):
        self.write_lines([assistant(NOW - timedelta(minutes=5), mid="m1")])
        _, _, off = self.c.parse_file(self.file, self.c.PROJECTS)
        self.write_lines(
            [json.dumps(assistant(NOW - timedelta(minutes=1), mid="m2"))], mode="a"
        )  # no trailing newline: parsed but not consumed
        msgs, _, end = self.c.parse_file(self.file, self.c.PROJECTS, off, {"m1:rm1"})
        self.assertEqual([m[0] for m in msgs], ["m2:rm2"])
        self.assertEqual(end, off)  # incomplete line not consumed
        # completing the line re-parses it; dedup via seen keeps it single
        with self.file.open("a") as f:
            f.write("\n")
        seen = {"m1:rm1", "m2:rm2"}
        msgs2, _, end2 = self.c.parse_file(self.file, self.c.PROJECTS, off, seen)
        self.assertEqual(msgs2, [])
        self.assertGreater(end2, off)

    def test_cache_write_split_defaults_to_1h(self):
        usage = dict(USAGE)
        del usage["cache_creation"]
        self.write_lines([assistant(NOW, usage=usage)])
        msgs, _, _ = self.c.parse_file(self.file, self.c.PROJECTS)
        self.assertEqual(tuple(msgs[0][6:10]), (0, 700, 3000, 400))  # cw5m, cw1h, cr, out

    def test_skips_synthetic_and_junk(self):
        synth = assistant(NOW, mid="mx")
        synth["message"]["model"] = "<synthetic>"
        self.write_lines([synth, "not json at all\n", "[1,2,3]\n", assistant(NOW, mid="m9")])
        msgs, _, _ = self.c.parse_file(self.file, self.c.PROJECTS)
        self.assertEqual([m[0] for m in msgs], ["m9:rm9"])

    def test_cost_state_weight_and_latest_wins(self):
        big = cost_state(NOW, "s1", OPUS, 1.0)  # weight 2000+2800+600+4000 = 9400
        small = cost_state(NOW - timedelta(minutes=1), "s1", OPUS, 0.1)
        self.write_lines([small, big])  # larger arrives last
        _, costs, _ = self.c.parse_file(self.file, self.c.PROJECTS)
        self.assertEqual(costs["s1"][OPUS], [1.0, 9400.0])
        # order reversed: largest still wins
        self.write_lines([big, small])
        _, costs, _ = self.c.parse_file(self.file, self.c.PROJECTS)
        self.assertEqual(costs["s1"][OPUS], [1.0, 9400.0])

    def test_no_id_fallback_key(self):
        line = assistant(NOW, mid="mx")
        line["message"].pop("id")
        line.pop("requestId")
        line["uuid"] = "u-123"
        self.write_lines([line])
        msgs, _, _ = self.c.parse_file(self.file, self.c.PROJECTS)
        self.assertEqual(msgs[0][0], "line:u-123")


class TestLoad(EnvCase):
    def test_incremental_and_prune(self):
        self.write_lines([
            assistant(NOW - timedelta(days=40), mid="old"),
            assistant(NOW - timedelta(minutes=5), mid="new"),
        ])
        files = self.c.load()
        entry = list(files.values())[0]
        self.assertEqual([m[0] for m in entry["msgs"]], ["new:rnew"])  # 40d pruned
        # second load: unchanged signature path
        files2 = self.c.load()
        self.assertEqual(
            [list(m[:10]) for m in list(files2.values())[0]["msgs"]],
            [list(m[:10]) for m in entry["msgs"]],
        )
        # append: incremental parse picks up only the new line
        self.write_lines([assistant(NOW, mid="m3")], mode="a")
        files3 = self.c.load()
        self.assertEqual(
            [m[0] for m in list(files3.values())[0]["msgs"]], ["new:rnew", "m3:rm3"]
        )

    def test_malformed_cache_shapes(self):
        self.write_lines([assistant(NOW, mid="m1")])
        cache_file = self.cache_dir / "claude-usage-plasmoid.json"
        for bad in ['"a string"', "[1,2]", '{"v": 4, "files": 42}', '{"v": 999, "files": {}}', "{broken"]:
            cache_file.write_text(bad)
            files = self.c.load()
            self.assertEqual(len(list(files.values())[0]["msgs"]), 1, bad)


class TestSummarise(EnvCase):
    def _seed(self):
        self.write_lines([
            assistant(NOW - timedelta(minutes=10), mid="m1"),
            assistant(NOW - timedelta(minutes=20), mid="m2", usage={**USAGE, "output_tokens": 100}),
            cost_state(NOW - timedelta(minutes=9), "s1", OPUS, 1.0),
        ])

    def test_calibration_and_today(self):
        self._seed()
        out = self.c.summarise((), 5, False, False)
        # weight(msg1) = 1000 + 200*1.25 + 500*2 + 3000*.1 + 400*5 = 4550
        # weight(msg2) = 1000 + 250 + 1000 + 300 + 500 = 3050; rate = 1/9400
        # tokens: msg1 1000+700+3000+400 = 5100; msg2 1000+700+3000+100 = 4800
        self.assertTrue(out["ok"])
        self.assertEqual(out["today"]["tokens"], 5100 + 4800)
        self.assertAlmostEqual(out["today"]["cost"], 7600 / 9400, places=3)
        self.assertEqual(out["today"]["messages"], 2)
        self.assertEqual(out["today"]["sessions"], 1)
        self.assertEqual(out["today"]["models"][0]["name"], "Opus 4.5")
        self.assertEqual(out["today"]["projects"][0]["name"], "proj")
        self.assertIsNotNone(out["block"])
        self.assertTrue(out["block"]["estimated"])  # no server limits
        self.assertIsNone(out["block"]["percent"])

    def test_server_block(self):
        self._seed()
        reset = (NOW + timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        lim = {
            "ok": True, "plan": "Max", "at": time.time(), "fetched": ts(NOW),
            "stale": False, "error": "",
            "limits": [{"kind": "session", "label": "5-hour limit", "percent": 42.4, "resetsAt": reset}],
        }
        (self.cache_dir / "claude-usage-plasmoid-limits.json").write_text(json.dumps(lim))

        def fake_limits(force=False):
            return lim

        self.c.fetch_limits = fake_limits
        out = self.c.summarise((), 5, False, True)
        block = out["block"]
        self.assertFalse(block["estimated"])
        self.assertEqual(block["percent"], 42.4)
        self.assertEqual(block["tokens"], out["today"]["tokens"])
        self.assertGreater(block["minutesLeft"], 80)

    def test_top_other_grouping(self):
        lines = []
        for i in range(6):
            lines.append(assistant(NOW - timedelta(minutes=i + 1), mid=f"m{i}",
                                   model=f"claude-model{i}-1"))
        self.write_lines(lines)
        out = self.c.summarise((), 2, False, False)
        models = out["month"]["models"]
        self.assertEqual(len(models), 3)
        self.assertEqual(models[-1]["name"], "Other")
        self.assertEqual(models[-1]["count"], 4)
        # hosts are never folded
        self.assertTrue(all(not h.get("other") for h in out["month"]["hosts"]))

    def test_days_shape(self):
        self._seed()
        out = self.c.summarise((), 5, False, False)
        self.assertEqual(len(out["days"]), 7)
        self.assertEqual(out["days"][-1]["tokens"], out["today"]["tokens"])
        self.assertEqual(out["days"][-1]["date"], NOW.strftime("%a"))

    def test_empty(self):
        out = self.c.summarise((), 5, False, False)
        self.assertTrue(out["ok"])
        self.assertEqual(out["today"]["tokens"], 0)
        self.assertIsNone(out["block"])
        self.assertIsNone(out["lastActivity"])
        self.assertEqual(len(out["days"]), 7)

    def test_limits_failure_does_not_break_summary(self):
        self._seed()

        def boom(force=False):
            raise RuntimeError("nope")

        self.c.fetch_limits = boom
        out = self.c.summarise((), 5, False, True)
        self.assertTrue(out["ok"])
        self.assertIsNone(out["limits"])
        self.assertTrue(out["block"]["estimated"])


class TestFetchLimits(EnvCase):
    def test_malformed_cache_and_backoff(self):
        (self.cache_dir / "claude-usage-plasmoid-limits.json").write_text("[1,2,3]")
        out = self.c.fetch_limits(False)  # no credentials in temp cfg
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "not signed in to Claude Code")
        backoff = self.cache_dir / "claude-usage-plasmoid-limits.backoff"
        self.assertTrue(backoff.exists())
        # second call within backoff: returns cached failure without error change
        out2 = self.c.fetch_limits(False)
        self.assertFalse(out2["ok"])
        self.assertEqual(out2["error"], out["error"])

    def _good(self, age=3600):
        lim = {"ok": True, "plan": "Max", "at": time.time() - age, "stale": False,
               "error": "", "limits": [{"kind": "session", "label": "5-hour limit",
                                        "percent": 42.0, "resetsAt": None}]}
        (self.cache_dir / "claude-usage-plasmoid-limits.json").write_text(json.dumps(lim))
        return lim

    def test_failure_keeps_last_good_result_stale(self):
        good = self._good()
        for _ in range(3):  # the first failure, then calls within the backoff
            out = self.c.fetch_limits(False)
            self.assertFalse(out["ok"])
            self.assertTrue(out["stale"])
            self.assertEqual(out["limits"], good["limits"])
            self.assertEqual(out["error"], "not signed in to Claude Code")
        self.assertTrue(self.c.fetch_limits(True)["stale"])
        cached = json.loads((self.cache_dir / "claude-usage-plasmoid-limits.json").read_text())
        self.assertEqual(cached, good)

    def test_backoff_skips_fetch_until_credentials_change(self):
        creds = self.cfg / ".credentials.json"
        creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "t", "expiresAt": 1}}))
        out = self.c.fetch_limits(False)
        self.assertIn("expired", out["error"])
        calls = []
        real = self.c.urllib.request.urlopen

        def fake_urlopen(*a, **k):
            calls.append(1)
            raise self.c.urllib.error.URLError("offline")

        self.c.urllib.request.urlopen = fake_urlopen
        try:
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "t"}}))
            # a fresh sign-in ends the backoff at once
            self.c.fetch_limits(False)
            self.assertEqual(len(calls), 1)
            # a network failure doesn't back off: the next refresh retries
            self.c.fetch_limits(False)
            self.assertEqual(len(calls), 2)
        finally:
            self.c.urllib.request.urlopen = real

    def test_fresh_cache_returned(self):
        lim = {"ok": True, "plan": "Max", "at": time.time(), "limits": [], "error": ""}
        (self.cache_dir / "claude-usage-plasmoid-limits.json").write_text(json.dumps(lim))
        self.assertEqual(self.c.fetch_limits(False), lim)


class TestMsg(EnvCase):
    def test_construction_and_cache_rows(self):
        fields = ["k", ts(NOW), "s", OPUS, "-home-alice-proj", 1, 2, 3, 4, 5]
        self.assertEqual(self.c.Msg(*fields).host, "")
        self.assertEqual(self.c.Msg(*fields, "box").host, "box")
        kw = dict(zip(self.c.Msg._fields, fields))
        self.assertEqual(self.c.Msg(**kw, host="box"), self.c.Msg(*fields, "box"))
        self.assertEqual(self.c.Msg(*fields, "box").rows(), fields)
        self.write_lines([assistant(NOW - timedelta(minutes=5))])
        self.c.load()
        cache = json.loads((self.cache_dir / "claude-usage-plasmoid.json").read_text())
        rows = [r for e in cache["files"].values() for r in e["msgs"]]
        self.assertEqual([len(r) for r in rows], [10])


class TestTextLine(EnvCase):
    def test_formats(self):
        out = {"ok": True, "today": {"tokens": 2_500_000, "cost": 7.756},
               "block": {"percent": 42.4, "minutesLeft": 172}, "hosts": []}
        self.assertEqual(self.c.text_line(out, "today"), "2.5M · $7.76 · 42% · ⟳ 2h52")
        out["block"]["minutesLeft"] = 45
        del out["block"]["percent"]
        self.assertEqual(self.c.text_line(out, "today"), "2.5M · $7.76 · ⟳ 45m")
        self.assertEqual(self.c.text_line({"ok": False, "error": "boom"}, "today"),
                         "Claude usage: error (boom)")


class TestSubprocess(EnvCase):
    def test_rows_mode_and_text(self):
        self.write_lines([
            assistant(NOW - timedelta(minutes=5), mid="m1"),
            cost_state(NOW - timedelta(minutes=5), "s1", OPUS, 1.0),
        ])
        r, d = self.run_main("--rows", "--days", "31")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["msgs"]), 1)
        self.assertEqual(len(d["msgs"][0]), 10)  # wire format: no host tag
        self.assertIn("s1", d["costs"])

        r, d = self.run_main("--no-limits", "--text")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("· $", r.stdout)

    def test_short_model(self):
        c = self.c
        self.assertEqual(c.short_model("claude-opus-4-5-20251101"), "Opus 4.5")
        self.assertEqual(c.short_model("claude-sonnet-4-5"), "Sonnet 4.5")
        self.assertEqual(c.short_model("claude-haiku-4-5-20251001"), "Haiku 4.5")
        self.assertEqual(c.short_model("unknown"), "Unknown")


if __name__ == "__main__":
    unittest.main()
