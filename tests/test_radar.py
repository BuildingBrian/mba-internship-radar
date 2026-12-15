"""Offline tests: python3 -m unittest discover tests   (no network needed)."""
import email
import email.policy
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import radar  # noqa: E402

LINKEDIN_TEXT = """Your job alert for MBA intern product
New jobs match your preferences.

Product Manager Intern (MBA), Summer 2027
Stripe
San Francisco, CA

This company is actively hiring
Apply with resume & profile
View job: https://www.linkedin.com/comm/jobs/view/4477880246/?trackingId=abc&refId=def

---------------------------------------------------------

Strategy & Operations MBA Intern
Pinterest
United States
View job: https://www.linkedin.com/comm/jobs/view/4477867202/?trackingId=ghi

---------------------------------------------------------

See all jobs on LinkedIn: https://www.linkedin.com/comm/jobs/search-results/?keywords=MBA
"""

HANDSHAKE_HTML = """<html><body><table>
<tr><td><a href="https://app.joinhandshake.com/stu/jobs/9876543?ref=email">MBA Summer Associate, Brand Management</a></td></tr>
<tr><td><a href="https://app.joinhandshake.com/stu/jobs/9876543?ref=email">View job</a></td></tr>
<tr><td><a href="https://mba-haas-berkeley.12twenty.com/jobPostings#/jobPostings/10000000000001/details">Product Management Intern</a></td></tr>
<tr><td><a href="https://example.com/unsubscribe">Unsubscribe</a></td></tr>
</table></body></html>"""


class AlertEmails(unittest.TestCase):
    def test_linkedin_text_layout(self):
        jobs = radar.parse_alert_text(LINKEDIN_TEXT, "linkedin")
        self.assertEqual([j["title"] for j in jobs], ["Product Manager Intern (MBA), Summer 2027", "Strategy & Operations MBA Intern"])
        self.assertEqual([j["company"] for j in jobs], ["Stripe", "Pinterest"])
        self.assertEqual(jobs[0]["location"], "San Francisco, CA")
        self.assertEqual(jobs[0]["url"], "https://www.linkedin.com/jobs/view/4477880246")

    def test_html_links_from_handshake_and_cmg(self):
        jobs = radar.parse_alert_html(HANDSHAKE_HTML, "handshake")
        self.assertEqual([j["title"] for j in jobs], ["MBA Summer Associate, Brand Management", "Product Management Intern"])
        self.assertEqual(jobs[0]["url"], "https://app.joinhandshake.com/jobs/9876543")
        self.assertIn("10000000000001", jobs[1]["url"])

    def test_multipart_email(self):
        msg = email.message.EmailMessage(policy=email.policy.default)
        msg["From"] = "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>"
        msg.set_content(LINKEDIN_TEXT)
        msg.add_alternative("<p>html part</p>", subtype="html")
        plain, htm = radar._body_text(email.message_from_bytes(msg.as_bytes(), policy=email.policy.default))
        self.assertIn("View job", plain)
        self.assertIn("html part", htm)


class Scoring(unittest.TestCase):
    def setUp(self):
        ind = radar.load_industries()
        self.prof = {"looking_for": "internship", "term": "Summer 2027", "degree": "MBA", "roles": ["strategy", "product management"],
                     "locations": ["San Francisco Bay Area"], "needs_sponsorship": True}
        self.ctx = {"year": "2027", "roles": radar.role_patterns(self.prof["roles"], ind), "avoid": None,
                    "locs": radar.expand_locations(self.prof["locations"], ind)}

    def s(self, title, loc="San Francisco, CA", desc="MBA students"):
        return radar.score(radar.job("1", title, loc, "u", "", desc), {"name": "X"}, self.prof, self.ctx)

    def test_good_match(self):
        self.assertGreaterEqual(self.s("MBA Intern, Corporate Strategy (Summer 2027)")[0], 85)

    def test_last_year_dropped(self):
        self.assertIsNone(self.s("Strategy MBA Intern, Summer 2026"))

    def test_full_time_role_not_an_internship(self):
        self.assertIsNone(self.s("Senior Product Manager"))

    def test_visa_flag(self):
        self.assertIn("no visa sponsorship", self.s("MBA Strategy Intern 2027", desc="MBA. We are unable to sponsor visas.")[1])

    def test_foreign_location_penalized(self):
        self.assertLess(self.s("MBA Strategy Intern 2027", loc="Tokyo, Japan")[0], 55)


class Sheets(unittest.TestCase):
    def test_rows(self):
        rows = radar.sheet_rows([{"score": 90, "company": "Stripe", "title": "MBA Intern", "url": "u", "flags": ["deadline Nov 21"]}])
        self.assertEqual(rows[0]["company"], "Stripe")
        self.assertEqual(rows[0]["flags"], "deadline Nov 21")


class DreamCompanies(unittest.TestCase):
    """Dream companies typed into the guide page arrive as hand-check links; the scan upgrades them."""

    def setUp(self):
        self.saved = (radar.online, radar.find_board)

    def tearDown(self):
        radar.online, radar.find_board = self.saved

    def prof(self):
        return {"companies": [
            {"name": "Stripe", "ats": "greenhouse", "token": "stripe"},
            {"name": "Google", "ats": "manual", "url": "https://google.com/careers"},
            {"name": "Duolingo", "ats": "manual", "url": "https://duolingo.com", "dream": True},
            {"name": "Patagonia", "ats": "manual", "url": "", "dream": True}]}

    def test_board_found_once_and_misses_remembered(self):
        calls = []

        def fake(name, domain=""):
            calls.append(name)
            if name == "Duolingo":
                return {"name": name, "ats": "greenhouse", "token": "duolingo"}
            return {"name": name, "ats": "manual", "url": "https://www.patagonia.com/careers"}

        radar.online, radar.find_board = (lambda: True), fake
        p = self.prof()
        self.assertEqual(radar.resolve_dreams(p), ["Duolingo"])
        by = {c["name"]: c for c in p["companies"]}
        self.assertEqual(by["Duolingo"], {"name": "Duolingo", "ats": "greenhouse", "token": "duolingo", "dream": True})
        self.assertEqual(by["Patagonia"]["ats"], "manual")
        self.assertEqual(by["Patagonia"]["url"], "https://www.patagonia.com/careers")
        self.assertIn("looked", by["Patagonia"])
        self.assertNotIn("looked", by["Google"])  # the starter hand-check list is left alone
        self.assertIsNone(radar.resolve_dreams(p))  # nothing left to look up
        self.assertEqual(calls, ["Duolingo", "Patagonia"])

    def test_no_internet_changes_nothing(self):
        radar.online = lambda: False
        radar.find_board = lambda *a: self.fail("must not look anything up without internet")
        p = self.prof()
        before = json.dumps(p, sort_keys=True)
        self.assertIsNone(radar.resolve_dreams(p))
        self.assertEqual(json.dumps(p, sort_keys=True), before)

    def test_looks_again_after_a_month(self):
        radar.online = lambda: True
        radar.find_board = lambda name, domain="": {"name": name, "ats": "ashby", "token": "patagonia"}
        p = {"companies": [{"name": "Patagonia", "ats": "manual", "url": "", "dream": True, "looked": "2026-11-01"}]}
        self.assertIsNone(radar.resolve_dreams(p, today=radar.datetime(2026, 11, 20)))
        self.assertEqual(radar.resolve_dreams(p, today=radar.datetime(2026, 12, 15)), ["Patagonia"])
        self.assertEqual(p["companies"][0]["ats"], "ashby")


class NoInternet(unittest.TestCase):
    """In the Claude app's sandbox no job board answers. The radar must say so, not "nothing new"."""

    def test_scan_flags_it_and_digest_says_so(self):
        saved = dict(radar.READERS)

        def blocked(c, q):
            raise OSError("blocked")

        try:
            for k in radar.READERS:
                radar.READERS[k] = blocked
            prof = {"name": "Alex", "roles": ["strategy"], "companies": [
                {"name": "Stripe", "ats": "greenhouse", "token": "stripe"},
                {"name": "Notion", "ats": "ashby", "token": "notion"}]}
            res = radar.scan(prof, {})
        finally:
            radar.READERS.update(saved)
        self.assertTrue(res["unreachable"])
        d = radar.digest(prof, res)
        self.assertIn("No job board could be reached (0 of 2)", d)
        self.assertNotIn("Nothing new", d)
        self.assertNotIn("boards checked", d)

    def test_one_board_down_is_not_no_internet(self):
        res = {"matches": [], "failed": ["Stripe (HTTPError)"], "checked": 2, "manual": [], "at": "", "emails": 0,
               "unreachable": False}
        d = radar.digest({"name": "Alex"}, res)
        self.assertIn("2 boards checked", d)
        self.assertIn("Could not read 1 of 2 boards: Stripe", d)


class December(unittest.TestCase):
    """Fixes from the 2026-12-14 check of every board and feature."""

    def test_linkedin_email_with_sections(self):
        link = "https://www.linkedin.com/comm/jobs/view/{}/?x=1"
        mail = ("Your job alert for MBA intern\n\nTop job picks for you\n\nMBA Product Intern\nAcme\nSan Francisco, CA\nView job: " + link.format(111111)
                + "\n\n---------------------------\n\nJobs similar to ones you viewed\n\nStrategy Intern, MBA\nGlobex\nNew York, NY\nView job: " + link.format(222222) + "\n")
        got = [(j["title"], j["company"], j["location"]) for j in radar.parse_alert_text(mail, "linkedin")]
        self.assertEqual(got, [("MBA Product Intern", "Acme", "San Francisco, CA"), ("Strategy Intern, MBA", "Globex", "New York, NY")])

    def test_moved_boards_are_updated_in_old_profiles(self):
        prof = {"companies": [{"name": "xAI", "ats": "greenhouse", "token": "xai"}, {"name": "Anysphere (Cursor)", "ats": "ashby", "token": "cursor", "dream": True},
                              {"name": "Shield AI", "ats": "lever", "token": "shieldai"}, {"name": "Stripe", "ats": "greenhouse", "token": "stripe"}]}
        self.assertEqual(len(radar.follow_moves(prof)), 3)
        self.assertEqual([c["token"] for c in prof["companies"]], ["spacex", "shield", "stripe"])
        self.assertEqual(radar.follow_moves(prof), [])

    def test_xai_and_cursor_are_one_spacex_entry(self):
        prof = {"companies": [{"name": "SpaceX", "ats": "greenhouse", "token": "spacex"}, {"name": "SpaceXAI (xAI and Cursor)", "ats": "greenhouse", "token": "spacex", "only": "xAI", "dream": True}]}
        self.assertEqual(radar.follow_moves(prof), ["SpaceX"])
        self.assertEqual(prof["companies"], [{"name": "SpaceX", "ats": "greenhouse", "token": "spacex", "dream": True}])
        self.assertEqual(radar.follow_moves(prof), [])
        self.assertEqual([radar.find_board(n)["name"] for n in ("xAI", "Cursor")], ["SpaceX", "SpaceX"])
        ind = radar.load_industries()["industries"]
        boards = {tuple(sorted((k, str(v)) for k, v in c.items() if k != "name")) for v in ind.values() for c in v["companies"] if c["ats"] != "manual"}
        self.assertEqual(len(boards), 165)  # the number the README and guide page give

    def test_tracker_fills_itself_and_marks_closed(self):
        m = {"new": True, "url": "https://x/1", "company": "Acme", "title": "=Intern", "flags": ["deadline 2027-01-10"], "source": "job board"}
        rows = []
        radar.update_tracker(rows, {"matches": [m], "live": {"Acme": {"https://x/1"}}}, "2026-12-14")
        radar.update_tracker(rows, {"matches": [m], "live": {"Acme": {"https://x/1"}}}, "2026-12-15")
        self.assertEqual((len(rows), rows[0]["deadline"], rows[0]["posting"]), (1, "2027-01-10", "Open"))
        self.assertEqual(len(rows), 1)
        old = [{**dict.fromkeys(radar.TRACK, ""), "company": "Acme", "role": "Added by hand", "status": "Applied"}]
        radar.update_tracker(old, {"matches": [{**m, "new": False}], "live": {}}, "2026-12-14")
        self.assertEqual([r["role"] for r in old], ["Added by hand", "=Intern"])  # someone who set up in November
        rows[0]["status"] = "Applied"
        self.assertEqual(radar.update_tracker(rows, {"matches": [], "live": {"Acme": {"https://x/2"}}}, "2026-12-16"), [])
        self.assertEqual(radar.update_tracker(rows, {"matches": [], "live": {}}, "2026-12-17"), [])  # board not read: no change
        self.assertEqual(len(radar.update_tracker(rows, {"matches": [], "live": {"Acme": {"https://x/2"}}}, "2026-12-18")), 1)
        self.assertEqual((rows[0]["posting"], rows[0]["status"]), ("Closed 2026-12-18", "Applied"))
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.csv")
            radar.save_tracker(p, rows)
            self.assertEqual(radar.load_tracker(p), rows)
            with open(p, "w") as fh:  # a tracker made by the November version
                fh.write("found,company,role,link,source,deadline,status,notes\n2026-11-12,Acme,PM Intern,https://x/9,CMG,,Applied,hi\n")
            self.assertEqual((radar.load_tracker(p)[0]["notes"], radar.load_tracker(p)[0]["posting"]), ("hi", ""))

    def test_by_hand_list_takes_turns(self):
        man = [{"name": f"C{i}", "ats": "manual"} for i in range(20)] + [{"name": "Dream", "ats": "manual", "dream": True}]
        res = {"matches": [], "failed": [f"B{i} (HTTPError)" for i in range(12)], "checked": 30, "manual": man, "at": "", "emails": 0, "unreachable": False}
        days = [radar.digest({"name": "T"}, res, today=datetime(2026, 12, 14) + timedelta(days=7 * w)) for w in range(3)]
        self.assertTrue(all("Dream" in d and "B11" in d for d in days))
        self.assertTrue(all(any(f"• C{i}:" in d for d in days) for i in range(20)))

    def test_workday_refusal_stops_quickly(self):
        calls = []

        class Server(BaseHTTPRequestHandler):
            def do_POST(self):
                calls.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                ok = "/good/" in self.path and calls.count(self.path) == 1
                body = json.dumps({"total": 40, "jobPostings": [{"title": f"MBA Intern {i}", "externalPath": f"/job/{i}"} for i in range(20)]}).encode() if ok else b""
                self.send_response(200 if ok else 429)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        real, gap, wait = radar._wd, radar.WORKDAY["gap"], radar.WORKDAY["wait"]
        radar._wd = lambda c: f"http://127.0.0.1:{srv.server_port}/myworkdayjobs.com"
        radar.WORKDAY.update(gap=0, wait=0)
        try:
            def scan(names):
                prof = {"term": "Summer 2027", "min_score": 1, "companies": [{"name": n, "ats": "workday", "tenant": n, "pod": "x", "site": "s"} for n in names]}
                return radar.scan(prof, {}, workers=1)
            res = scan(["good"])
            self.assertEqual((res["partly"], res["failed"]), (["good"], []))  # the first page is kept
            calls.clear()
            res = scan([f"bad{i}" for i in range(38)])
            self.assertEqual(len(res["failed"]), 38)
            self.assertLessEqual(len(calls), 10)  # it stops asking instead of trying all 38 boards
        finally:
            srv.shutdown()
            srv.server_close()
            radar._wd = real
            radar.WORKDAY.update(gap=gap, wait=wait, refused=0)

    def test_failed_alert_is_sent_again(self):
        job = radar.job("1", "MBA Product Management Intern, Summer 2027", "San Francisco, CA", "https://x/1", "2026-12-01")
        real, env = (radar.READERS["greenhouse"], radar.send), dict(os.environ)
        sent = []

        def broken(*a, **k):
            raise OSError("mail server said no")
        try:
            radar.READERS["greenhouse"] = lambda c, q: [dict(job)]
            os.environ["RADAR_NTFY_TOPIC"] = "t"
            with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                p = os.path.join(d, "my-radar.json")
                radar.write(p, {"name": "T", "term": "Summer 2027", "roles": ["product management"], "min_score": 1, "alerts": {"channels": [], "send_when_quiet": True},
                                "companies": [{"name": "Acme", "ats": "greenhouse", "token": "a"}]})
                radar.send = broken
                self.assertEqual(radar.main(["scan", "--send", "--profile", p]), 1)
                radar.send = lambda ch, subject, *a, **k: sent.append(subject) or "ok"
                for _ in range(3):  # sent once, then quiet for the rest of the day
                    self.assertEqual(radar.main(["scan", "--send", "--profile", p]), 0)
                self.assertEqual(sent, ["Internship Radar: 1 new"])
                self.assertEqual(len(radar.load_tracker(os.path.join(d, "my-tracker.csv"))), 1)
        finally:
            radar.READERS["greenhouse"], radar.send = real
            os.environ.clear()
            os.environ.update(env)

    def test_remote_abroad_is_not_remote(self):
        ind = radar.load_industries()
        def points(where, wanted):
            ctx = {"year": "2027", "roles": radar.role_patterns(["operations"], ind), "avoid": None, "locs": radar.expand_locations(wanted, ind)}
            r = radar.score(radar.job("1", "Operations MBA Intern, Summer 2027", where, "https://x/1"), {"name": "A"}, {"degree": "MBA"}, ctx)
            return r[0]
        mine = ["San Francisco Bay Area", "Boston", "Remote"]
        good = points("San Francisco, CA", mine)
        for where in ("Remote - US", "Cambridge, MA", "London, UK; San Francisco, CA", "Remote"):
            self.assertEqual(points(where, mine), good, where)
        for where in ("Poland, Remote", "Cambridge, UK", "Remote; India", "Maidenhead, United Kingdom"):
            self.assertLess(points(where, mine), 55, where)
        self.assertEqual(points("London, UK", ["London"]), good)  # a place abroad you asked for
        self.assertEqual(points("2 Locations", mine), good - 10)

    def test_telegram_is_gone(self):
        self.assertNotIn("telegram", radar.CHANNELS)


if __name__ == "__main__":
    unittest.main()
