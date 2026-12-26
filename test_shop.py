import io
import os
import sqlite3
import tempfile
from contextlib import closing
from urllib.parse import urlencode

from recovery import backup
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from werkzeug.security import generate_password_hash

import sender
import store
from dashboard import app_factory


class ShopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(store, "DATA", Path(temp.name)))
        self.enterContext(patch.object(store, "today", return_value=date(2026, 12, 26)))
        self.enterContext(patch.dict(os.environ, SESSION_SECRET="test", DASHBOARD_PASSWORD_HASH=generate_password_hash("test-password")))
        store.initialize(create=True)
        app = app_factory()
        app.testing = True
        self.client = app.test_client()
        self.assertEqual(self.client.get("/").status_code, 302)
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.post("/login", password="test-password")

    def post(self, path, **data):
        with self.client.session_transaction() as session:
            data["csrf"] = session["csrf"]
        return self.client.post(path, data=data, follow_redirects=True)

    def add(self, **overrides):
        values = dict(order_id="INV-1", name="Test customer", phone="9000000000", purchase_date="2025-01-30", consent="yes")
        return self.post("/add", **(values | overrides))

    def rows(self, table):
        with store.database() as db:
            return db.execute(f"select * from {table}").fetchall()

    def test_dates(self):
        self.assertEqual(store.next_date(date(2023,10,31)), "2024-02-29")
        self.assertEqual(store.next_date(date(2024,10,31)), "2025-02-28")

    def revisions(self, cid=1):
        with store.database() as db:
            row = db.execute(store.ORDER_QUERY + " where o.id=?", (cid,)).fetchone()
            return dict(version=str(row["version"]), contact_version=str(row["contact_version"]))

    def upload(self, lines):
        body = self.client.get("/import/sample").data + lines.encode()
        return self.post("/import", file=(io.BytesIO(body), "test.csv"), water="yes")

    def test_edits_opt_out_across_orders_and_old_tabs(self):
        self.assertEqual(self.client.post("/add", data={}).status_code, 400)
        self.assertIn(b"Purchase saved",self.add().data)
        self.add(order_id="INV-2")
        original = self.revisions(2)
        values = dict(name="Test", phone="9000000000", purchase_date="2025-01-30")
        self.post("/edit/1", **values, **self.revisions())
        self.assertEqual(self.post("/edit/2", **original, **values, consent="yes").status_code,409)
        self.upload("INV-3,Test,9000000000,2025-01-30,yes\n")
        self.assertEqual(self.rows("contacts")[0]["consent"],0)
        submit = Mock()
        sender.run(submit)
        submit.assert_not_called()
        self.post("/edit/2", **values, **self.revisions(2), consent="yes",fresh="yes")
        self.assertEqual(self.rows("contacts")[0]["consent"],1)

    def test_archive_reserves_id_and_history(self):
        self.add()
        submit=Mock(return_value="wamid.test")
        sender.run(submit)
        self.post("/delete/1", confirm="yes", **self.revisions())
        self.assertIn(b"already exists",self.add(order_id=" inv-1 ").data)
        self.assertIn(b"already exists", self.upload("INV-1,Test,9000000000,2025-01-30,yes\n").data)
        sender.run(submit)
        self.assertEqual(submit.call_count,1)
        self.assertEqual(self.rows("deliveries")[0]["state"],"sent")

    def test_csv_atomic_and_id_normalization(self):
        first = "ABC-1,Test,9000000000,2025-02-01,yes\n"
        self.assertIn(b"already exists", self.upload(first + first.lower()).data)
        self.assertFalse(self.rows("orders"))
        self.assertIn(b"Imported 2", self.upload(first + first.replace("ABC-1","ABC-2")).data)
        self.assertEqual(len(self.rows("contacts")),1)
        self.assertIn(b"already exists",self.add(order_id="abc-2").data)

    def test_phone_format(self):
        for phone in ("123", "90000000000", "+919000000000", "900000000X", "5000000000"):
            self.assertIn(b"exactly 10 digits",self.add(phone=phone).data)
            self.assertIn(b"exactly 10 digits",self.upload(f"A,N,{phone},2025-01-01,yes\n").data)
        self.assertFalse(self.rows("orders"))

    def test_two_purchases_independently_due(self):
        self.add()
        self.add(order_id="INV-2",purchase_date="2026-09-01")
        self.assertIn("1 due",sender.run())
        self.assertFalse(self.rows("deliveries"))
        submit=Mock(return_value="wamid.test")
        sender.run(submit)
        sender.run(submit)
        with patch.object(store,"today",return_value=date(2027,1,1)):
            sender.run(submit)
        self.assertEqual(submit.call_count,2)
        self.assertEqual([r["due"] for r in self.rows("orders")],["2027-01-30","2027-05-01"])
        page=self.client.get("/").data
        self.assertIn(b"2026-12-26",page)
        self.assertIn(b"INV-2",page)

    def test_uncertain_first_reminder_continues_with_second_purchase(self):
        self.add()
        self.add(order_id="INV-2")
        submit = Mock(side_effect=[requests.ReadTimeout(), "wamid.second"])
        self.assertIn("1 accepted · 0 due · 1 need review",sender.run(submit))
        self.assertEqual([call.args for call in submit.call_args_list],
                         [("919000000000","INV-1"),("919000000000","INV-2")])
        self.assertIn("0 due · 1 need review",sender.run())
        submit=Mock(return_value="wamid.test")
        sender.run(submit)
        submit.assert_not_called()
        self.assertEqual(len(self.rows("runs")),2)
        self.post("/skip/1", due="2025-05-30", **self.revisions())
        self.assertEqual(self.rows("orders")[0]["due"],"2027-01-30")

    def test_definite_shared_failure_is_retried(self):
        self.add()
        self.add(order_id="INV-2")
        for error in (requests.ConnectTimeout(),sender.DeferredSend("Meta HTTP 401")):
            failed=Mock(side_effect=error)
            self.assertIn("2 due · 0 need review",sender.run(failed))
            self.assertEqual(failed.call_count,2)
        good=Mock(return_value="wamid.test")
        sender.run(good)
        self.assertEqual(good.call_count,2)

    def test_interrupted_and_overlapping(self):
        self.add()
        def interrupted(phone, order_id):
            self.assertEqual(sender.run(Mock()), "Another sender is running.")
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            sender.run(interrupted)
        submit = Mock()
        sender.run(submit)
        submit.assert_not_called()
        self.assertEqual(self.rows("deliveries")[0]["state"], "failed")

    def test_migration(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(store,"DATA",Path(folder)):
            with store.database(create=True) as db:
                db.executescript("""
                    create table customer(id,name,phone,purchase,consent,due);
                    create table attempt(customer_id,due,state,detail);
                    create table last_run(id,stamp,mode,summary);
                    insert into customer values(7,'Test','919000000000','2025-01-01',0,'2026-10-01');
                    insert into attempt values(7,'2025-05-01','sent','wamid.test');
                    insert into attempt values(7,'2026-10-01','reserved','Sending');
                    insert into last_run values(1,'old stamp','Live','1 accepted');""")
                db.execute("insert into customer values(8,'Second','919000000001','2024-10-31',1,'2025-06-28')")
                db.execute("insert into attempt values(8,'2025-02-28','sent','wamid.second')")
            store.initialize()
            store.initialize()
            self.assertEqual(self.rows("orders")[0]["order_id"],"LEGACY-7")
            self.assertEqual(self.rows("contacts")[0]["consent"],0)
            self.assertEqual(len(self.rows("deliveries")),3)
            self.assertEqual(self.rows("orders")[1]["due"],"2025-06-30")
            self.assertEqual(self.rows("orders")[1]["queued"],1)
            self.assertIsNone(self.rows("deliveries")[0]["sent_on"])
            self.assertEqual(self.rows("runs")[0]["mode"],"Live")
            self.assertEqual(len(list(Path(folder).glob("before-orders-*"))),1)

    def test_anchored_month_ends_and_late_sends(self):
        bought = date(2024,10,31)
        self.assertEqual(store.next_date(bought), "2025-02-28")
        self.assertEqual(store.next_date(bought,date(2025,3,3)), "2025-06-30")
        self.assertEqual(store.next_date(bought,date(2025,6,30)), "2025-10-31")
        self.assertEqual(store.next_date(date(2026,1,10),date(2026,5,13)), "2026-09-10")
        self.assertEqual(store.next_date(date(2020,1,10),date(2026,12,26)), "2027-01-10")

    def test_indexed_queue_insertion_and_changes(self):
        for identifier, purchased in [("B","2026-05-01"),("C","2026-12-01"),("A","2026-01-01")]:
            self.add(order_id=identifier,purchase_date=purchased)
        def due_ids():
            with store.database() as db:
                return [r["id"] for r in db.execute(sender.DUE_ORDERS,(store.today().isoformat(),))]
        self.assertEqual(due_ids(),[3,1])
        form=dict(name="Test",phone="9000000000",purchase_date="2026-12-02")
        self.post("/edit/1",**form,consent="yes",**self.revisions())
        self.assertEqual(due_ids(),[3])
        self.post("/edit/1",**form,**self.revisions())
        self.assertEqual(due_ids(),[])
        self.post("/edit/1",**form,consent="yes",fresh="yes",**self.revisions())
        self.assertEqual(due_ids(),[3])
        self.post("/delete/3",confirm="yes",**self.revisions(3))
        self.assertEqual(due_ids(),[])
        with store.database() as db:
            plan = db.execute("explain query plan "+sender.DUE_ORDERS+" limit 1",("2026-12-26",)).fetchall()
            self.assertTrue(any("SEARCH orders USING INDEX ready_by_date" in r[3] for r in plan))

    def test_page_forward_and_back_with_same_due_date(self):
        with store.database() as db:
            for i in range(55):
                store.insert_order(db, dict(order_id=f"PAGE-{i:03}", name="Test", phone="9000000000",
                                            purchase_date="2025-01-01", consent="yes"))
        first = self.client.get("/?q=PAGE").data
        self.assertIn(b"PAGE-049", first)
        self.assertNotIn(b"PAGE-050", first)
        second = self.client.get("/?" + urlencode(dict(q="PAGE", cursor="2025-05-01:50"))).data
        self.assertIn(b"PAGE-054", second)
        self.assertNotIn(b"PAGE-049", second)
        previous = self.client.get("/?direction=back&q=PAGE&cursor=2025-05-01:51").data
        self.assertIn(b"PAGE-000", previous)
        self.assertIn(b"PAGE-049", previous)
        self.assertEqual(self.client.get("/?cursor=invalid").status_code, 400)

    def test_verified_snapshot_and_missing_database(self):
        self.add()
        sender.run(Mock(return_value="wamid.synthetic"))
        with tempfile.TemporaryDirectory() as root, patch.object(store, "ROOT", Path(root)):
            path = backup(automatic=True)
            with closing(sqlite3.connect(path)) as restored:
                self.assertEqual(restored.execute("select count(*) from deliveries where state='sent'").fetchone()[0], 1)
                self.assertEqual(restored.execute("pragma integrity_check").fetchone()[0], "ok")
        with tempfile.TemporaryDirectory() as empty, patch.object(store, "DATA", Path(empty)):
            with self.assertRaises(sqlite3.OperationalError):
                store.initialize()
            self.assertFalse((Path(empty) / "shop.sqlite3").exists())

    def test_paused_service_reports_failure_after_recording_status(self):
        self.add()
        with self.assertRaises(sender.RunHadFailures):
            sender.run(Mock(side_effect=requests.ReadTimeout()), report_errors=True)
        self.assertIn("1 need review",self.rows("runs")[0]["summary"])

    def test_shared_template_rejection_preserves_queue(self):
        self.add()
        with patch.dict(os.environ, GRAPH_VERSION="v99.0", PHONE_NUMBER_ID="123", WHATSAPP_TOKEN="test",
                        TEMPLATE_NAME="test", TEMPLATE_LANGUAGE="en"), patch("sender.requests.post") as post:
            post.return_value.status_code = 400
            post.return_value.json.return_value = {"error":{"code":132001}}
            self.assertIn("1 due · 0 need review", sender.run(sender.configured_sender()))
            self.assertFalse(self.rows("deliveries"))

    def test_edits_and_preview_complete_before_provider_responds(self):
        self.add()
        self.add(order_id="INV-2")
        self.add(order_id="INV-3", phone="9000000001")
        def waiting_for_response(phone, order_id):
            self.assertEqual(phone, "919000000000")
            self.assertIn("2 due", sender.run(list_due=False))
            for cid, mobile in ((1, "9000000000"), (3, "9000000001")):
                result = self.post(f"/edit/{cid}", name="Customer", phone=mobile,
                                   purchase_date="2025-01-30", **self.revisions(cid))
                self.assertEqual(result.status_code, 200)
                self.assertIn(b"Consent off",result.data)
            return "wamid.original"
        self.assertIn("1 accepted",sender.run(waiting_for_response))
        self.assertFalse(any(r["consent"] for r in self.rows("contacts")))
        self.assertEqual(len(self.rows("deliveries")),1)

    def test_recipient_rejection_continues_and_retry_is_explicit(self):
        self.add()
        self.add(order_id="INV-2", phone="9000000001")
        self.assertIn("1 accepted",sender.run(Mock(side_effect=[
            sender.RecipientRejected("Meta rejected this recipient (code 131026)."),"wamid.other"])))
        self.assertIn(b"Queue retry",self.client.get("/").data)
        self.post("/retry/1",due="2025-05-30",**self.revisions())
        good=Mock(return_value="wamid.fixed")
        sender.run(good)
        sender.run(good)
        good.assert_called_once_with("919000000000", "INV-1")

    def test_unknown_cannot_be_requeued(self):
        self.add()
        sender.run(Mock(side_effect=requests.ReadTimeout()))
        self.assertEqual(self.post("/retry/1",due="2025-05-30",**self.revisions()).status_code,409)
        self.assertNotIn(b"Queue retry",self.client.get("/").data)

    def test_csv_blanks_and_withdrawal_confirmation(self):
        self.add()
        self.upload("B,Name,9000000000,2025-01-01,\nC,Other,9000000001,2025-01-01,\n")
        self.assertEqual([r["consent"] for r in self.rows("contacts")], [1,0])
        line="D,Name,9000000000,2025-01-01,no\n"
        self.assertIn(b"1 existing mobile",self.upload(line).data)
        self.assertEqual(len(self.rows("orders")),3)
        body=self.client.get("/import/sample").data+line.encode()
        self.post("/import",file=(io.BytesIO(body),"test.csv"),water="yes",withdraw="yes")
        self.assertEqual(self.rows("contacts")[0]["consent"],0)

    def test_same_day_orders_use_separate_template_parameters(self):
        self.add(order_id="INV-42-1")
        self.add(order_id="INV-42-2")
        with patch.dict(os.environ, GRAPH_VERSION="v99.0", PHONE_NUMBER_ID="123", WHATSAPP_TOKEN="test",
                        TEMPLATE_NAME="test", TEMPLATE_LANGUAGE="en"), patch("sender.requests.post") as post:
            post.return_value.status_code = 200
            post.return_value.json.side_effect = [{"messages":[{"id":"wamid.1"}]}, {"messages":[{"id":"wamid.2"}]}]
            self.assertIn("2 accepted", sender.run(sender.configured_sender()))
            sender.run(sender.configured_sender())
            payloads = [call.kwargs["json"] for call in post.call_args_list]
            self.assertEqual([(p["to"], p["template"]["components"][0]["parameters"][0]["text"]) for p in payloads],
                             [("919000000000","INV-42-1"),("919000000000","INV-42-2")])

    def test_meta_template(self):
        with patch.dict(os.environ, GRAPH_VERSION="v99.0", PHONE_NUMBER_ID="123",
                        WHATSAPP_TOKEN="test", TEMPLATE_NAME="test", TEMPLATE_LANGUAGE="en"), patch("sender.requests.post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"messages":[{"id":"wamid.test"}]}
            self.assertEqual(sender.configured_sender()("919000000000","INV-1"), "wamid.test")
            self.assertEqual(post.call_args.kwargs["json"]["template"], {"name":"test","language":{"code":"en"},
                             "components":[{"type":"body","parameters":[{"type":"text","text":"INV-1"}]}]})
            self.assertFalse(post.call_args.kwargs["allow_redirects"])
