from service.domain import workflow
from service.errors import ServiceError
from tests.ferry_fixture import FerryCase, PersistedCase, sailing


class OperatorWorkflow(FerryCase):
    def test_configure_repeats_without_destroying_state(self):
        self.load_minimal()
        workflow.configure(self.db)
        self.assertEqual(self.dispatch("operating-summary", {})["active_release"], 1)

    def test_notice_batch_reports_valid_and_dirty_receipts_separately(self):
        payload = {"notices": [
            {"boat": "A", "sequence": 1, "state": "cancelled", "received": 425},
            {"boat": "B", "sequence": 0, "state": "running", "received": 425},
            {"boat": "A", "sequence": 1, "state": "cancelled", "received": 425},
        ]}
        outcome = self.dispatch("ingest-notices", payload)
        self.assertEqual(outcome["applied"], 1)
        self.assertEqual(outcome["rejected"][0]["row"], 1)
        self.assertEqual(outcome["receipts"][1]["reason"], "duplicate")
        self.assertEqual(outcome["watermark"], {"events": 1, "last_received": 425})

    def test_pier_departure_list_shows_operational_blockage(self):
        self.load_minimal()
        self.dispatch("ingest-notices", {"notices": [
            {"boat": "A", "sequence": 1, "state": "cancelled", "received": 420}
        ]})
        result = workflow.inspect_departure(self.db, {"origin": "West", "now": 420})
        self.assertEqual(result["blocked"], [{"sailing": "A", "reason": "cancelled"}])
        self.assertEqual([row["sailing"] for row in result["sailings"]], ["D"])

    def test_schedule_diff_displays_added_removed_and_modified(self):
        self.load_minimal()
        self.dispatch("create-schedule", {"label": "revision"})
        self.dispatch("upload-schedule", {"release": 2, "sailings": [
            sailing(arrival=466), sailing("X", "West", "Reef", 440, 500),
            sailing("B", "Pier", "Reef", 495, 560, "Harbor"),
        ]})
        delta = self.dispatch("compare-schedules", {"previous_release": 1, "candidate_release": 2})
        self.assertEqual(delta["added"], ["X"])
        self.assertEqual(delta["removed"], ["D"])
        self.assertEqual(delta["modified"], ["A"])
        self.assertEqual(delta["unchanged"], 1)

    def test_explanation_follows_dock_version_then_notice(self):
        self.load_minimal()
        data = {"origin": "West", "via": "Pier", "first": "A", "second": "B", "now": 420}
        before = workflow.explain_connection(self.db, data)
        self.assertTrue(before["eligible"])
        self.assertEqual(before["rule_version"], 0)
        self.dispatch("set-transfer-rule", {"port": "Pier", "minimum": 40})
        after = workflow.explain_connection(self.db, data)
        self.assertFalse(after["eligible"])
        self.assertEqual(after["reason"], "insufficient_layover")
        self.assertEqual(after["rule_version"], 1)

    def test_trial_actions_are_registered_and_round_trip(self):
        self.load_minimal()
        enrolled = self.dispatch("enroll-trial", {
            "trial": "batch", "passengers": ["p0", "p1", "p2"]})
        self.assertEqual(enrolled["groups"], {"original": 2, "direct": 1})
        self.dispatch("record-punctuality", {"sailings": [
            {"trial": "batch", "sailing": "D", "on_time": 2, "received": 500}]})
        self.dispatch("record-outcomes", {"outcomes": [
            {"trial": "batch", "passenger": "p1", "sailing": "D",
             "on_time": True, "received": 501}]})
        report = self.dispatch("trial-report", {"trial": "batch"})
        self.assertEqual(report["reported_on_time"], 2)
        self.assertEqual(report["direct_priority"], True)

    def test_bad_trial_rows_are_rejected_without_losing_the_batch(self):
        self.load_minimal()
        result = self.dispatch("record-outcomes", {"outcomes": [
            {"trial": "missing", "passenger": "p0", "sailing": "D",
             "on_time": True, "received": 500},
            {"trial": "batch", "passenger": "p1", "sailing": "D",
             "on_time": 1, "received": 500},
        ]})
        self.assertEqual(result["applied"], 0)
        self.assertEqual([row["row"] for row in result["rejected"]], [0, 1])

    def test_persisted_release_rejects_archived_mutation_after_restart(self):
        harness = PersistedCase()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        app = harness.application()
        app.dispatch("create-schedule", {"label": "initial"})
        app.dispatch("upload-schedule", {"release": 1, "sailings": [sailing()]})
        app.dispatch("publish-schedule", {"release": 1})
        restored = harness.application()
        with self.assertRaises(ServiceError):
            restored.dispatch("upload-schedule", {"release": 1, "sailings": [sailing("D")]})
        summary, _ = restored.dispatch("operating-summary", {})
        self.assertEqual(summary["corridors"], [{"origin": "West", "destination": "Pier", "sailings": 1}])
