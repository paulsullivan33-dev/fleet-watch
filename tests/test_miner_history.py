"""NerdMiner drop-history tests (2026-11-23): the recorder must log a
baseline for all four miners, record a drop only once fleet-watch's
2-check debounce puts the miner in miners_down (with the start taken
from the FIRST absent check), compute hang durations on return, treat
a check where no /swarm answered as unreadable rather than a drop,
and stay silent for a one-check blip. The alert path (miners_eval) is
driven exactly as check_miners drives it; only the HTTP snapshot is
synthetic — present strings and responder lists are passed in.

Run: python3 -m unittest discover -s tests (or pytest tests/).
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fleet_watch as fw

ALL = "192.168.1.125 192.168.1.154 192.168.1.188 192.168.1.190"
MISS190 = "192.168.1.125 192.168.1.154 192.168.1.188"
RESPONDERS = ["192.168.1.125"]


def make_watcher(tmp, hist_dir=None):
    conf = os.path.join(tmp, "fleet-watch.conf")
    with open(conf, "w") as f:
        f.write('PEER_HOST="paul@192.168.1.109"\n')
        f.write('NTFY_URL="https://ntfy.example.invalid/topic"\n')
        if hist_dir is not None:
            f.write(f'MINER_HISTORY_DIR="{hist_dir}"\n')
    return fw.Watcher(beta=True, conf_path=conf, home=tmp)


class FakeClock:
    """Controllable ct_now: starts today at 12:00 CT, advances by hand."""

    def __init__(self):
        self.now = fw.ct_now().replace(hour=12, minute=0, second=0,
                                       microsecond=0)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)

    def iso(self):
        return self.now.isoformat(timespec="seconds")


def run_check(w, present, responders):
    fw.miners_eval(w, present)
    fw.miner_history_record(w, present, responders)


def read_events(hist_dir):
    path = os.path.join(hist_dir, "events.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class MinerHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hist = os.path.join(self.tmp.name, "miner-history")
        self.w = make_watcher(self.tmp.name, self.hist)
        self.clock = FakeClock()
        self.orig_now = fw.ct_now
        fw.ct_now = self.clock

    def tearDown(self):
        fw.ct_now = self.orig_now
        self.tmp.cleanup()

    def test_baseline_records_all_four_present(self):
        run_check(self.w, ALL, RESPONDERS)
        events = read_events(self.hist)
        baselines = [e for e in events if e["event"] == "baseline"]
        self.assertEqual(len(baselines), 4)
        self.assertEqual({e["miner"] for e in baselines},
                         set(ALL.split()))
        self.assertTrue(all(e["state"] == "present" for e in baselines))
        with open(os.path.join(self.hist, "state.json"),
                  encoding="utf-8") as f:
            st = json.load(f)
        self.assertTrue(st["baseline_done"])
        page = os.path.join(self.hist, "index.html")
        self.assertTrue(os.path.exists(page))
        with open(page, encoding="utf-8") as f:
            text = f.read()
        for ip in ALL.split():
            self.assertIn(ip, text)

    def test_drop_after_down_set_and_return_duration(self):
        run_check(self.w, ALL, RESPONDERS)               # 12:00 baseline
        self.clock.advance(minutes=10)
        run_check(self.w, MISS190, RESPONDERS)           # 12:10 first miss
        events = read_events(self.hist)
        self.assertEqual([e for e in events if e["event"] == "drop"], [])
        first_absent = self.clock.iso()
        self.clock.advance(minutes=10)
        run_check(self.w, MISS190, RESPONDERS)           # 12:20: down set
        drops = [e for e in read_events(self.hist)
                 if e["event"] == "drop"]
        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0]["miner"], "192.168.1.190")
        self.assertEqual(drops[0]["start"], first_absent)
        self.clock.advance(minutes=30)
        run_check(self.w, ALL, RESPONDERS)               # 12:50: back
        returns = [e for e in read_events(self.hist)
                   if e["event"] == "return"]
        self.assertEqual(len(returns), 1)
        self.assertEqual(returns[0]["start"], first_absent)
        self.assertEqual(returns[0]["duration_sec"], 40 * 60)
        with open(os.path.join(self.hist, "index.html"),
                  encoding="utf-8") as f:
            self.assertIn("40m", f.read())

    def test_unreadable_check_is_not_a_drop(self):
        run_check(self.w, ALL, RESPONDERS)
        self.clock.advance(minutes=10)
        run_check(self.w, "", [])                        # nothing answered
        self.clock.advance(minutes=10)
        run_check(self.w, ALL, RESPONDERS)
        events = read_events(self.hist)
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds.count("unreadable"), 1)
        self.assertNotIn("drop", kinds)
        self.assertNotIn("return", kinds)

    def test_one_check_blip_produces_no_events(self):
        run_check(self.w, ALL, RESPONDERS)
        self.clock.advance(minutes=10)
        run_check(self.w, MISS190, RESPONDERS)           # one miss only
        self.clock.advance(minutes=10)
        run_check(self.w, ALL, RESPONDERS)
        kinds = [e["event"] for e in read_events(self.hist)]
        self.assertEqual(kinds, ["baseline"] * 4)

    def test_history_off_by_default(self):
        w2 = make_watcher(self.tmp.name)                 # no history conf
        fw.miner_history_record(w2, ALL, RESPONDERS)
        self.assertFalse(os.path.exists(self.hist))


if __name__ == "__main__":
    unittest.main()
