"""Tests for the automations. No network, no Slack, no model.   python3 -m unittest discover tests

They start a desk on a free port with made-up orders and check the rules that matter most: what may enter the
book, what may not, who may be asked what, and that every write carries a reason."""
import importlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp()
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    PORT = s.getsockname()[1]
os.environ.update(BOS_DATA=TMP, DESK_URL=f"http://127.0.0.1:{PORT}", BOS_BLOCK_PATTERN="secretco")
sys.path[:0] = [str(ROOT / "automations"), str(ROOT / "server")]
NOW = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
FULL = {"id": "O-AAA111", "side": "Bid", "company": "Tamarack AI Labs", "sku": "B300", "nodes": "64", "term_months": "24",
        "region": "Europe", "availability": "February", "price": "5.00-5.40", "interconnect": "InfiniBand",
        "payment_terms": "net 30", "end_user": "own training", "status": "Indicative", "created_at": NOW, "first_quoted": NOW}


def run(*args):
    p = subprocess.run([sys.executable, "-W", "ignore", str(ROOT / "automations" / args[0]), *args[1:]], capture_output=True, text=True, timeout=60)
    return p.stdout + p.stderr


class Desk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (ROOT / "app" / "index.html").exists():
            subprocess.run([sys.executable, str(ROOT / "scripts" / "build_app.py")], check=True, capture_output=True)
        (Path(TMP) / "felix").mkdir(exist_ok=True)
        (Path(TMP) / "felix" / "inbox.json").write_text((ROOT / "examples" / "felix-inbox.json").read_text())
        cls.srv = subprocess.Popen([sys.executable, str(ROOT / "server" / "desk_server.py"), "--port", str(PORT)], stdout=subprocess.DEVNULL)
        for _ in range(50):
            try:
                urllib.request.urlopen(os.environ["DESK_URL"] + "/api/health")
                break
            except OSError:
                time.sleep(0.1)
        import desk_api
        cls.api = desk_api

        def seed(s):
            s["orders"] = [dict(FULL), {"id": "O-BBB222", "side": "Bid", "company": "Larkspur Cloud", "sku": "H200", "nodes": "8", "status": "Indicative", "created_at": NOW}]
            s["deals"] = [{"id": "D-CCC333", "dealname": "Tamarack x Fjord", "customer": "Tamarack AI Labs", "stage": "Qualification"}]
            for k in ("accounts", "brokers", "tasks"):
                s.setdefault(k, [])
            return True
        desk_api.update(seed, by="test", reason="made-up data")

    @classmethod
    def tearDownClass(cls):
        cls.srv.terminate()
        cls.srv.wait()

    def order(self, oid):
        return self.api.find(self.api.get_state(), "orders", oid)

    def test_1_gate_needs_a_confirmation(self):
        run("order_book.py", "gate")
        self.assertEqual(self.order("O-AAA111")["status"], "Indicative")
        run("order_book.py", "confirm", "O-AAA111", "--how", "direct", "--src", "test")
        run("order_book.py", "gate")
        self.assertEqual(self.order("O-AAA111")["status"], "Active")

    def test_2_incomplete_order_stays_out(self):
        run("order_book.py", "confirm", "O-BBB222", "--how", "direct", "--src", "test")
        run("order_book.py", "gate")
        self.assertEqual(self.order("O-BBB222")["status"], "Indicative")
        self.assertIn("Interconnect", run("order_book.py", "why", "O-BBB222"))

    def test_3_stage_change_keeps_its_reason(self):
        run("desk_set_stage.py", "deal", "Tamarack", "Supply Match", "--why", "they said yes", "--src", "call")
        d = self.api.find(self.api.get_state(), "deals", "D-CCC333")
        self.assertEqual(d["stage"], "Supply Match")
        self.assertIn("they said yes", json.dumps(d))

    def test_4_blocked_material_is_refused(self):
        with self.assertRaises(ValueError):
            self.api.set_fields({"id": "x"}, {"company": "SecretCo"}, why="test")

    def test_5_felix_page(self):
        u = os.environ["DESK_URL"]
        d = json.load(urllib.request.urlopen(u + "/api/felix"))
        self.assertEqual([i["ref"] for i in d["items"]], ["F12", "F13", "F14"])
        r = urllib.request.Request(u + "/api/felix/decide", data=b'{"ref":"F12; rm","action":"approve"}', headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(r)
        self.assertEqual(e.exception.code, 400)


class Parts(unittest.TestCase):
    def test_every_module_imports_without_a_config(self):
        need = {"google_client", "attachment_intake", "capacity_common", "match_ingest", "conversation_sync", "task_gate", "compute_radar", "mail_intake"}
        for f in sorted((ROOT / "automations").glob("*.py")):
            try:
                importlib.import_module(f.stem)
            except ModuleNotFoundError as e:
                if f.stem not in need or not str(e.name).startswith("google"):
                    raise

    def test_two_sides_get_different_questions(self):
        import felix_catalog as cat
        bid, offer = {q["key"] for q in cat.catalog("Bid")}, {q["key"] for q in cat.catalog("Offer")}
        self.assertIn("end_user", bid - offer)
        self.assertIn("ownership", offer - bid)


if __name__ == "__main__":
    unittest.main()
