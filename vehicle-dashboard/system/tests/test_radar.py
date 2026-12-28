"""Run: python3 -m unittest discover -s vehicle-dashboard/system/tests -v
Everything publishes to a throwaway local repository. Nothing reaches GitHub, Notion or Gmail."""
import copy, datetime as dt, json, pathlib, subprocess, sys, tempfile, unittest
from unittest import mock
from zoneinfo import ZoneInfo
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import radar

D = "2030-01-07"
BOARD = {"meta": {"title": "DMV Vehicle Radar", "subtitle": "s", "runDate": "2030-01-06", "asOf": "", "sourceLabel": ""},
         "notes": {"dayRule": "", "statusRule": "", "dateRule": "x", "qualityRule": "x", "thresholds": {"quietMax": 1, "normalMax": 3}, "comparisonAvailable": False},
         "metrics": [], "holds": [], "sections": [{"id": i, "title": i, "status": "Quiet", "lead": "", "source": {"label": "a", "url": "https://x"}, "rows": []} for i in radar.CFG["section_ids"]],
         "footer": {"label": "a", "url": "https://x"}}
PAGE = '<html><script type="application/json" id="board-data">' + json.dumps(BOARD) + "</script><script>render()</script></html>"


def car(i="a", **k):
    return {"id": i, "label": f"2012 Toyota RAV4 {i}", "tier": 1, "advertised": 8000, "total": 8500, "mileage": 120000, "url": f"https://example.com/{i}", "source": "Test",
            "seller": "Dealer", "location": "Alexandria, VA", "status": "verified_live", "observed": D, "score": 8.0, **k}


def find(stage="final", n=2, **k):
    return {"date": D, "stage": stage, "vehicles": [car(str(i)) for i in range(n)], "best5": ["0"] if n else [], **k}


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory(); r = pathlib.Path(self.t.name)
        self.remote, self.a, self.b = r / "remote.git", r / "a", r / "b"
        run = lambda *x: subprocess.run(x, check=True, capture_output=True)
        run("git", "init", "-q", "--bare", "-b", "main", str(self.remote)); run("git", "clone", "-q", str(self.remote), str(self.a))
        p = self.a / radar.CFG["dashboard_path"]; p.parent.mkdir(parents=True); p.write_text(PAGE)
        (self.a / radar.CFG["reports_dir"]).mkdir(); (self.a / radar.CFG["reports_dir"] / "2030-01-06.md").write_text("old report")
        g = ["git", "-C", str(self.a), "-c", "user.name=t", "-c", "user.email=t@t"]
        run(*g, "add", "."); run(*g, "commit", "-qm", "seed"); run(*g, "push", "-q", "origin", "HEAD:main"); run("git", "clone", "-q", str(self.remote), str(self.b))

    def tearDown(self): self.t.cleanup()
    def pub(self, f, repo=None): return radar.publish(f, repo or self.a, sleep=lambda s: None)
    def live(self, path):
        radar.git(self.b, "fetch", "origin", "main"); return radar.show(self.b, "FETCH_HEAD", path)
    def rp(self, d=D): return f"{radar.CFG['reports_dir']}/{d}.md"


class Publication(Base):
    def test_first_run_creates_missing_report_in_one_commit_and_keeps_history(self):
        self.assertEqual(self.pub(find())["result"], "published")
        self.assertTrue(radar.verify(self.b, D)["ok"])
        self.assertEqual(self.live(self.rp("2030-01-06")), "old report")
        files = radar.git(self.b, "show", "--name-only", "--format=", "FETCH_HEAD").stdout
        self.assertIn(self.rp(), files); self.assertIn(radar.CFG["dashboard_path"], files)

    def test_only_the_data_block_changes(self):
        self.pub(find())
        self.assertEqual(radar.BLOCK.sub("", self.live(radar.CFG["dashboard_path"])), radar.BLOCK.sub("", PAGE))

    def test_partial_then_final_then_interrupted_rerun(self):
        self.pub(find("partial")); self.pub(find("final", 3))
        self.assertEqual(self.pub(find("partial"))["result"], "skipped")
        self.assertEqual(radar.verify(self.b, D)["stage"], "final")

    def test_poorer_final_does_not_replace_richer_final(self):
        self.pub(find("final", 4)); self.assertEqual(self.pub(find("final", 1))["result"], "skipped")

    def test_republishing_the_same_findings_adds_no_commit(self):
        a = self.pub(find()); self.assertEqual(self.pub(find())["commit"], a["commit"])

    def test_concurrent_push_is_kept(self):
        real, hit = radar.git, []
        def race(repo, *x, **k):
            if x[0] == "push" and not hit:
                hit.append(1); q = self.b / "other.txt"; q.write_text("x"); real(self.b, "add", "other.txt")
                real(self.b, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "other"); real(self.b, "push", "origin", "HEAD:main")
            return real(repo, *x, **k)
        with mock.patch.object(radar, "git", race): self.assertEqual(self.pub(find())["result"], "published")
        self.assertEqual(self.live("other.txt"), "x"); self.assertTrue(radar.verify(self.b, D)["ok"])

    def test_push_failure_retries_then_reports(self):
        real, n = radar.git, []
        def broken(repo, *x, **k):
            if x[0] == "push": n.append(1); raise radar.RadarError("git push failed: offline")
            return real(repo, *x, **k)
        with mock.patch.object(radar, "git", broken), self.assertRaises(radar.RadarError): self.pub(find())
        self.assertEqual(len(n), radar.CFG["publish_attempts"]); self.assertFalse(radar.verify(self.b, D)["ok"])

    def test_malformed_dashboard_is_never_overwritten(self):
        with self.assertRaises(radar.RadarError): radar.read_board(PAGE.replace('"meta"', "meta", 1))

    def test_newer_dashboard_is_left_alone(self):
        self.pub(find()); old = find(); old["date"] = "2030-01-05"
        for v in old["vehicles"]: v["observed"] = "2030-01-05"
        self.assertEqual(self.pub(old)["result"], "skipped")


class Rules(unittest.TestCase):
    def bad(self, text, **k):
        f = find(); f["vehicles"][0].update(k)
        with self.assertRaisesRegex(radar.RadarError, text): radar.check_findings(f)
    def test_blocked_seller(self): self.bad("blocked seller", seller="Woodbridge Public Auto Auction")
    def test_over_budget(self): self.bad("over the Tier", total=10001)
    def test_stale_listing(self): self.bad("observation date", observed="2030-01-01")
    def test_unverified_score(self): self.bad("may be scored", status="search_lead")
    def test_bad_vin(self): self.bad("VIN", vin="123")
    def test_private_text(self): self.bad("private", note="write to me@example.com")
    def test_duplicate_vin(self):
        f = find(); f["vehicles"][0]["vin"] = f["vehicles"][1]["vin"] = "JTEDA41A292000656"
        with self.assertRaisesRegex(radar.RadarError, "duplicate"): radar.check_findings(f)
    def test_lease_rules(self):
        with self.assertRaisesRegex(radar.RadarError, "qualifying rules"):
            radar.check_findings(find(leases=[{"label": "x", "model": "Hyundai Kona", "class": "qualifying", "monthly": 450, "down": 0, "miles_per_month": 1000, "url": "https://x", "value": "", "detail": ""}]))
    def test_script_tag_in_text_cannot_break_the_page(self):
        f = find(); f["vehicles"][0]["note"] = "</script><b>"
        self.assertTrue(radar.read_board(radar.write_board(PAGE, radar.build_board(f, BOARD))))


class SafetyNet(Base):
    at = lambda self, h, m: dt.datetime(2030, 1, 7, h, m, tzinfo=ZoneInfo("America/New_York"))
    def test_waits_then_publishes_then_yields(self):
        self.assertEqual(radar.fallback(self.a, self.at(6, 0))["result"], "waiting")
        self.assertEqual(radar.fallback(self.a, self.at(6, 50))["result"], "published")
        self.assertEqual(radar.fallback(self.a, self.at(7, 50))["result"], "ok")
        self.assertEqual(self.pub(find("partial"))["result"], "published")
    def test_email_kinds_and_length(self):
        self.assertEqual(radar.email(self.b, D)["kind"], "delayed")
        radar.fallback(self.a, self.at(6, 50)); self.assertEqual(radar.email(self.b, D)["kind"], "delayed")
        ch = [{"label": "Price cut on a vehicle " + str(i), "value": "$9,000 to $8,000", "detail": "d", "url": "https://x", "section": "tier-1", "meaningful": True} for i in range(20)]
        self.pub(find(n=5, best5=["0", "1", "2"], changes=ch)); m = radar.email(self.b, D)
        self.assertEqual(m["kind"], "briefing"); self.assertLessEqual(len(m["body"].split()), 180)


if __name__ == "__main__":
    unittest.main()
