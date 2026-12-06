from concurrent.futures import ThreadPoolExecutor

from service.domain import journeys, trials
from tests.ferry_fixture import FerryCase, PersistedCase, sailing


def outcome(passenger, on_time, received=500, sailing="W19", leg="outbound", trial="batch"):
    return {"trial": trial, "passenger": passenger, "leg": leg, "sailing": sailing,
            "on_time": on_time, "received": received}


class EnrollmentTests(FerryCase):
    def test_new_passengers_split_evenly_between_arms(self):
        result = trials.enroll(self.db, {"trial": "batch", "passengers": ["a", "b", "c", "d"]})
        self.assertEqual(result["groups"], {"original": 2, "direct": 2})
        self.assertEqual([row["group"] for row in result["assigned"]],
                         ["original", "direct", "original", "direct"])

    def test_odd_batch_leaves_only_a_one_slot_imbalance(self):
        result = trials.enroll(self.db, {"trial": "batch", "passengers": ["a", "b", "c"]})
        self.assertEqual(result["groups"], {"original": 2, "direct": 1})

    def test_same_passenger_keeps_the_first_group(self):
        first = trials.trial_group(self.db, {"trial": "batch", "passenger": "a"})
        again = trials.trial_group(self.db, {"trial": "batch", "passenger": "a"})
        self.assertEqual(first["group"], "original")
        self.assertFalse(any(row["created"] for row in [again]))
        self.assertEqual(again["position"], first["position"])

    def test_duplicate_names_and_bad_rows_are_reported_not_enrolled(self):
        result = trials.enroll(self.db, {"trial": "batch",
                                         "passengers": ["a", "a", 7, {"passenger": "b"}]})
        self.assertEqual(result["enrolled"], 2)
        self.assertEqual([row["row"] for row in result["rejected"]], [1, 2])
        self.assertEqual(result["groups"], {"original": 1, "direct": 1})

    def test_empty_cohort_is_rejected(self):
        with self.assertRaises(ValueError):
            trials.enroll(self.db, {"trial": "batch", "passengers": []})


class OutcomeTests(FerryCase):
    def setUp(self):
        super().setUp()
        trials.enroll(self.db, {"trial": "batch", "passengers": ["a", "b", "c", "d"]})

    def test_outcome_requires_enrollment(self):
        result = trials.record(self.db, {"outcomes": [outcome("x", True)]})
        self.assertEqual(result["applied"], 0)
        self.assertEqual(result["rejected"][0]["row"], 0)
        self.assertIn("not enrolled", result["rejected"][0]["message"])

    def test_later_callback_corrects_and_is_reported(self):
        trials.record(self.db, {"outcomes": [outcome("a", True, 500)]})
        corrected = trials.record(self.db, {"outcomes": [outcome("a", False, 520)]})
        self.assertEqual(corrected["receipts"][0]["reason"], "corrected")
        stale = trials.record(self.db, {"outcomes": [outcome("a", True, 510)]})
        self.assertEqual(stale["receipts"][0]["reason"], "stale")

    def test_same_receipt_must_not_change_the_outcome(self):
        trials.record(self.db, {"outcomes": [outcome("a", True, 500)]})
        result = trials.record(self.db, {"outcomes": [outcome("a", False, 500)]})
        self.assertEqual(result["applied"], 0)
        self.assertIn("same receipt", result["rejected"][0]["message"])

    def test_partial_callbacks_cover_only_part_of_the_cohort(self):
        trials.record(self.db, {"outcomes": [outcome("a", True), outcome("b", False)]})
        result = trials.report(self.db, {"trial": "batch"})
        self.assertEqual(result["observed"], 2)
        self.assertEqual(result["groups"]["original"], {"enrolled": 2, "observed": 1, "on_time": 1,
                                                        "unknown": 1, "observed_rate": 1.0,
                                                        "worst_case_rate": 0.5,
                                                        "best_case_rate": 1.0})
        self.assertEqual(result["groups"]["direct"], {"enrolled": 2, "observed": 1, "on_time": 0,
                                                      "unknown": 1, "observed_rate": 0.0,
                                                      "worst_case_rate": 0.0,
                                                      "best_case_rate": 0.5})


class PartialObservationTests(FerryCase):
    """The remaining on-time slots can be split any way; direct only wins if it wins at worst."""

    def enroll(self, direct_on_time, original_on_time, size=4):
        passengers = [f"p{i}" for i in range(size)]
        trials.enroll(self.db, {"trial": "batch", "passengers": passengers})
        # Alternating assignment: even positions original, odd positions direct.
        for index, passenger in enumerate(passengers):
            arm = "original" if index % 2 == 0 else "direct"
            on_time = original_on_time if arm == "original" else direct_on_time
            trials.record(self.db, {"outcomes": [outcome(passenger, on_time)]})
        return passengers

    def report_direct_only(self):
        """Only the two direct passengers have called back; both were on time."""
        trials.record(self.db, {"outcomes": [outcome("p1", True), outcome("p3", True)]})

    def test_clear_direct_advantage_keeps_priority(self):
        self.enroll(direct_on_time=True, original_on_time=False)
        result = trials.report(self.db, {"trial": "batch"})
        self.assertTrue(result["direct_priority"])
        self.assertEqual(result["comparison"]["direct_worst_case"], 1.0)
        self.assertEqual(result["comparison"]["original_best_case"], 0.0)

    def test_quota_that_could_flip_the_advantage_removes_priority(self):
        # Only the direct callbacks are in, both on time. The sailing report says
        # all four of the cohort were on time, so the two remaining slots could
        # both be original: direct 2/4 against original 2/4 is a tie at worst.
        trials.enroll(self.db, {"trial": "batch", "passengers": ["p0", "p1", "p2", "p3"]})
        self.report_direct_only()
        trials.punctuality(self.db, {"sailings": [
            {"trial": "batch", "sailing": "W19", "on_time": 4, "received": 501}]})
        result = trials.report(self.db, {"trial": "batch"})
        self.assertFalse(result["direct_priority"])
        self.assertEqual(result["comparison"]["remaining_to_original"], 2)

    def test_quota_smaller_than_the_edge_keeps_priority(self):
        # One extra on-time passenger can go to the original arm, leaving
        # direct on 2/2 and original on 1/2: the edge still holds.
        trials.enroll(self.db, {"trial": "batch", "passengers": ["p0", "p1", "p2", "p3"]})
        self.report_direct_only()
        trials.punctuality(self.db, {"sailings": [
            {"trial": "batch", "sailing": "W19", "on_time": 3, "received": 501}]})
        result = trials.report(self.db, {"trial": "batch"})
        self.assertTrue(result["direct_priority"])
        self.assertEqual(result["comparison"]["remaining_to_original"], 1)

    def test_reported_quota_matching_callbacks_keeps_priority(self):
        self.enroll(direct_on_time=True, original_on_time=False)
        trials.punctuality(self.db, {"sailings": [
            {"trial": "batch", "sailing": "W19", "on_time": 2, "received": 501}]})
        self.assertTrue(trials.report(self.db, {"trial": "batch"})["direct_priority"])

    def test_unreported_quota_leaves_the_split_open(self):
        # No sailing report yet, so the direct arm is credited only with what
        # callbacks already show; the two unknown original members may still both
        # be on time, which ties the arms and withholds priority.
        trials.enroll(self.db, {"trial": "batch", "passengers": ["p0", "p1", "p2", "p3"]})
        self.report_direct_only()
        result = trials.report(self.db, {"trial": "batch"})
        self.assertFalse(result["direct_priority"])
        self.assertIsNone(result["comparison"]["remaining_on_time"])
        self.assertEqual(result["comparison"]["original_best_case"], 1.0)

    def test_late_correction_can_take_the_edge_away(self):
        self.enroll(direct_on_time=True, original_on_time=False)
        self.assertTrue(trials.report(self.db, {"trial": "batch"})["direct_priority"])
        trials.record(self.db, {"outcomes": [
            outcome("p1", False, received=520),
            outcome("p3", False, received=520),
        ]})
        result = trials.report(self.db, {"trial": "batch"})
        self.assertFalse(result["direct_priority"])
        self.assertFalse(trials.direct_priority(self.db, "batch"))

    def test_correction_that_restores_the_edge_returns_priority(self):
        self.enroll(direct_on_time=False, original_on_time=True)
        self.assertFalse(trials.report(self.db, {"trial": "batch"})["direct_priority"])
        trials.record(self.db, {"outcomes": [
            outcome("p0", False, received=530), outcome("p2", False, received=530),
            outcome("p1", True, received=530), outcome("p3", True, received=530),
        ]})
        self.assertTrue(trials.report(self.db, {"trial": "batch"})["direct_priority"])

    def test_tied_rates_do_not_grant_priority(self):
        for index, passenger in enumerate(("p0", "p1", "p2", "p3")):
            trials.trial_group(self.db, {"trial": "batch", "passenger": passenger})
        trials.record(self.db, {"outcomes": [outcome(p, True) for p in ("p0", "p1", "p2", "p3")]})
        self.assertFalse(trials.report(self.db, {"trial": "batch"})["direct_priority"])


class ConcurrentAssignmentTests(PersistedCase):
    def test_two_counters_querying_one_person_share_one_group(self):
        app = self.application()

        def ask(_):
            return app.dispatch("trial-group", {"trial": "batch", "passenger": "only"})

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(ask, range(16)))
        groups = {result["group"] for result, _ in results}
        positions = {result["position"] for result, _ in results}
        self.assertEqual(groups, {"original"})
        self.assertEqual(positions, {0})
        summary, _ = app.dispatch("trial-report", {"trial": "batch"})
        self.assertEqual(summary["groups"]["original"]["enrolled"], 1)
        self.assertEqual(summary["groups"]["direct"]["enrolled"], 0)


class JourneyOrderingTests(FerryCase):
    query = {"origin": "West", "destination": "Reef", "now": 420}

    def test_original_ordering_without_a_trial(self):
        self.load_minimal()
        result = journeys.search(self.db, self.query)
        self.assertIsNone(result["group"])
        self.assertEqual(result["ordering"], "original")
        self.assertEqual(result["keys"], ["A/B", "D"])

    def enroll(self, direct_on_time, original_on_time):
        self.load_minimal()
        trials.enroll(self.db, {"trial": "batch", "passengers": ["d", "o"]})
        # "d" sits at position 0 => original; "o" position 1 => direct.
        trials.record(self.db, {"outcomes": [
            outcome("d", original_on_time), outcome("o", direct_on_time)]})

    def test_direct_first_for_newcomers_while_advantage_holds(self):
        self.enroll(direct_on_time=True, original_on_time=False)
        result = journeys.search(self.db, dict(self.query, trial="batch", passenger="new"))
        self.assertEqual(result["ordering"], "direct-first")
        self.assertIsNone(result["group"])
        self.assertEqual(result["keys"], ["D", "A/B"])

    def test_newcomer_falls_back_when_the_advantage_is_lost(self):
        self.enroll(direct_on_time=False, original_on_time=True)
        result = journeys.search(self.db, dict(self.query, trial="batch", passenger="new"))
        self.assertEqual(result["ordering"], "original")
        self.assertEqual(result["keys"], ["A/B", "D"])

    def test_enrolled_passenger_keeps_the_first_group_on_the_return_leg(self):
        self.enroll(direct_on_time=True, original_on_time=False)
        outbound = journeys.search(self.db, dict(self.query, trial="batch", passenger="d"))
        self.assertEqual(outbound["group"], "original")
        self.assertEqual(outbound["ordering"], "original")
        # Even after a correction destroys the direct advantage, the enrolled
        # passenger's return leg is ranked by the group they were first given.
        trials.record(self.db, {"outcomes": [outcome("o", False, received=530)]})
        returned = journeys.search(self.db, dict(self.query, trial="batch", passenger="d"))
        self.assertEqual((returned["group"], returned["ordering"]), ("original", "original"))
        direct_passenger = journeys.search(self.db, dict(self.query, trial="batch", passenger="o"))
        self.assertEqual((direct_passenger["group"], direct_passenger["ordering"]),
                         ("direct", "direct-first"))

    def test_unknown_passenger_requires_a_trial_label(self):
        with self.assertRaises(ValueError):
            journeys.Query.parse(dict(self.query, passenger="someone"))
