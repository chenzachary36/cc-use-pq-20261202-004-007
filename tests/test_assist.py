"""核对助办点许可的受众、类别、用途、重试、撤回与结果复核。"""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from marketdesk.contracts import Refusal
from support import CASE, REPLACEMENT, Scenario


class Assist(Scenario):
    def test_handoff_reveals_only_approved_categories_and_conclusion(self):
        certificate = self.certified()
        permit = self.handoff(categories=["household", "drawing"])
        self.assertEqual(permit["state"], "open")
        self.assertEqual(permit["categories"], ["drawing", "household"])
        self.assertNotIn("case", str(self.action("assist-a", "list-assists", {})))
        checked = self.assist_check(categories=["household"])
        result = checked["result"]
        self.assertEqual(result["categories"], ["household"])
        self.assertEqual(result["conclusion"], "verified")
        self.assertEqual(result["certificate"], certificate["payload"]["certificate"])
        self.assertNotIn(CASE, str(checked))
        self.assertNotIn("digest", str(checked))
        self.assertNotIn("safety", str(result))
        self.assertEqual(self.desk.verify(certificate)["status"], "current")
        self.assertTrue(self.desk.inspect()["ok"])
        self.assertTrue(self.action("resident-alpha", "list-assists", {})["items"])

    def test_unapproved_category_other_point_and_other_resident_are_refused(self):
        self.certified()
        self.error("not_found", self.handoff, cid=CASE + "-missing")
        self.error("not_found", self.action, "resident-beta", "grant-assist", {
            "case": CASE, "certificate": "cert-first", "assist": "beta-permit",
            "office": "demo-stall", "purpose": "subsidy", "categories": ["household"],
            "expires": self.clock() + 3600,
        })
        self.error("forbidden", self.handoff, office="neighbor-stall")
        self.handoff(categories=["household"])
        self.error("forbidden", self.assist_check, categories=["household", "drawing"])
        self.error("not_found", self.assist_check, who="assist-b")
        self.error("not_found", self.assist_check, who="assist-outsider")
        self.error("assist_purpose", self.action, "assist-a", "assist-check", {
            "assist": "assist-permit", "purpose": "housing", "categories": ["household"],
        })
        self.error("not_found", self.action, "assist-b", "view-assist",
                   {"assist": "assist-permit", "purpose": "subsidy"})
        self.error("not_found", self.action, "resident-beta", "view-assist",
                   {"assist": "assist-permit"})
        self.assertEqual(self.action("assist-a", "view-assist", {
            "assist": "assist-permit", "purpose": "subsidy",
        })["categories"], ["household"])
        self.assertEqual(self.action("resident-alpha", "list-assists", {})["items"][0]["assist"],
                         "assist-permit")
        self.assertEqual(self.action("assist-a", "list-assists", {})["items"][0]["assist"],
                         "assist-permit")
        self.assertEqual(self.action("assist-b", "list-assists", {})["items"], [])
        events = self.action("resident-alpha", "case-timeline", {"case": CASE})["items"]
        self.assertIn("assist_granted", [event["action"] for event in events])

    def test_permit_is_bound_to_one_certificate_not_the_residents_other_records(self):
        first = self.certified()
        self.handoff(permit="permit-one", categories=["household"])
        self.error("assist_open", self.handoff, permit="permit-two")
        self.action("resident-alpha", "reopen-case", {
            "case": CASE, "version": self.state()["version"],
        })
        self.complete("drawing", "drawing-reviewer", permit="permit-redo", doc=REPLACEMENT)
        second = self.release("cert-now")
        self.assertNotEqual(first["payload"]["certificate"], second["payload"]["certificate"])
        self.error("certificate_not_current", self.handoff, permit="permit-two", certificate="cert-first")
        fresh = self.handoff(permit="permit-two", certificate="cert-now", categories=["safety"])
        self.assertEqual(fresh["certificate"], "cert-now")
        self.error("not_found", self.action, "resident-beta", "view-certificate",
                   {"certificate": "cert-now"})

    def test_retry_returns_the_same_result_even_after_state_changes(self):
        self.certified()
        self.handoff(categories=["household", "drawing"])
        first = self.assist_check(categories=["household"])
        self.assertEqual(self.assist_check(categories=["household"]), first)
        self.assertEqual(self.action("assist-a", "assist-check", {
            "assist": "assist-permit", "purpose": "subsidy", "categories": ["household"],
        }, "retry-fixed"), first)
        self.action("resident-alpha", "reopen-case", {
            "case": CASE, "version": self.state()["version"],
        })
        self.assertEqual(self.assist_check(categories=["household"]), first)
        self.error("assist_scope_changed", self.assist_check, categories=["drawing"])
        self.assertEqual(self.action("assist-a", "view-assist", {
            "assist": "assist-permit", "purpose": "subsidy",
        })["result"], first["result"])
        replay = self.action("assist-a", "assist-check", {
            "assist": "assist-permit", "purpose": "subsidy", "categories": ["household"],
        }, "retry-fixed")
        self.assertEqual(replay, first)

    def test_withdrawal_ends_new_queries_but_keeps_granted_result_reviewable(self):
        self.certified()
        self.handoff()
        self.error("not_found", self.action, "resident-beta", "revoke-assist",
                   {"assist": "assist-permit"})
        self.assertEqual(self.action("resident-alpha", "revoke-assist",
                                     {"assist": "assist-permit"})["state"], "withdrawn")
        self.error("assist_unavailable", self.assist_check)
        self.assertEqual(self.action("assist-a", "view-assist", {
            "assist": "assist-permit", "purpose": "subsidy",
        })["state"], "withdrawn")
        restarted = self.handoff(permit="fresh-permit")
        self.assertEqual(restarted["state"], "open")
        self.assertEqual(self.assist_check(permit="fresh-permit")["result"]["conclusion"], "verified")

    def test_granted_result_is_reviewable_against_frozen_content_only(self):
        self.certified()
        self.handoff(categories=["household", "drawing"])
        checked = self.assist_check(categories=["household"])
        wire = {"assist": "assist-permit", "purpose": "subsidy",
                "result": checked["result"], "signature": checked["signature"]}
        verified = self.action("assist-a", "verify-assist", wire, "review-fixed")
        self.assertTrue(verified["valid"])
        self.assertEqual(verified["categories"], ["household"])
        self.assertEqual(self.action("assist-a", "verify-assist", wire, "review-fixed"), verified)
        self.error("not_found", self.action, "assist-b", "verify-assist", wire)
        self.error("not_found", self.action, "resident-alpha", "verify-assist", wire)
        tampered = deepcopy(wire)
        tampered["result"]["categories"] = ["household", "drawing"]
        self.assertEqual(self.action("assist-a", "verify-assist", tampered)["reason"], "result")
        tampered = deepcopy(wire)
        tampered["result"]["conclusion"] = "historical"
        self.assertFalse(self.action("assist-a", "verify-assist", tampered)["valid"])
        self.error("assist_purpose", self.action, "assist-a", "verify-assist",
                   wire | {"purpose": "housing"})
        self.action("resident-alpha", "reopen-case", {
            "case": CASE, "version": self.state()["version"],
        })
        again = self.action("assist-a", "verify-assist", wire)
        self.assertTrue(again["valid"])
        self.assertEqual(again["checked"], checked["result"]["checked"])
        self.error("assist_purpose", self.action, "assist-a", "assist-check", {
            "assist": "assist-permit", "purpose": "housing", "categories": ["household"],
        })
        self.error("assist_scope_changed", self.action, "assist-a", "assist-check", {
            "assist": "assist-permit", "purpose": "subsidy", "categories": ["drawing"],
        })

    def test_permit_stops_working_when_the_office_is_disabled(self):
        self.certified()
        self.handoff()
        ended = self.desk.status("office", "demo-stall", False)
        self.assertEqual(ended["ended_assists"], ["assist-permit"])
        report = self.desk.registry_report("outages", {"office": "demo-stall"})
        self.assertTrue(report["active"] is False)

    def test_permit_ends_with_the_case_and_cannot_be_regranted_on_old_certificate(self):
        certificate = self.certified()
        self.handoff()
        self.action("resident-alpha", "close-case", {
            "case": CASE, "version": self.state()["version"],
        })
        self.error("assist_unavailable", self.assist_check)
        self.error("certificate_not_current", self.handoff, permit="second-permit",
                   certificate=certificate["payload"]["certificate"])

    def test_concurrent_check_and_withdrawal_leave_one_consistent_outcome(self):
        self.certified()
        self.handoff()
        ready = Barrier(2)

        def perform(action):
            ready.wait(timeout=3)
            try:
                return action()
            except Refusal as exc:
                return exc.code

        with ThreadPoolExecutor(2) as threads:
            checking = threads.submit(perform, self.assist_check)
            leaving = threads.submit(perform, lambda: self.action(
                "resident-alpha", "revoke-assist", {"assist": "assist-permit"}))
            answers = (checking.result(), leaving.result())
        if isinstance(answers[0], dict):
            self.assertEqual(answers[1], "assist_checked")
            stored = self.action("assist-a", "view-assist", {
                "assist": "assist-permit", "purpose": "subsidy",
            })
            self.assertEqual(stored["state"], "used")
            self.assertEqual(stored["result"], answers[0]["result"])
            self.assertTrue(self.action("assist-a", "verify-assist", {
                "assist": "assist-permit", "purpose": "subsidy",
                "result": answers[0]["result"], "signature": answers[0]["signature"],
            })["valid"])
        else:
            self.assertEqual(answers[0], "assist_unavailable")
            self.assertEqual(answers[1]["state"], "withdrawn")
            self.error("not_found", self.action, "assist-a", "verify-assist", {
                "assist": "assist-permit", "purpose": "subsidy",
                "result": {"assist": "assist-permit"}, "signature": "0" * 64,
            })
        self.assertTrue(self.desk.inspect()["ok"])
