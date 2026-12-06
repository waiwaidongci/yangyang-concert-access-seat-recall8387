"""Elevator plan publication, route-aware recall and shared trip capacity."""
from concurrent.futures import ThreadPoolExecutor

from service.domain import elevator_routes as elevators
from service.errors import ServiceError
from tests.business_support import ACTION_INDEX, RoutedCase


class ElevatorPlans(RoutedCase):
    def test_plan_versions_and_effective_dates_advance(self):
        self.submit()
        first = self.publish_plan()
        self.assertEqual(first["version"], 1)
        later = self.plan()
        later["transfer_penalty"] = 12
        for version, day, config, expected in (
                (2, "2026-10-02", later, "plan_out_of_order"),
                (1, "2026-10-03", later, "plan_immutable")):
            with self.subTest(version=version, day=day):
                code = self.rejects(409, ACTION_INDEX["publish-elevator-plan"], {
                    "performance": self.spec["record"]["performance"],
                    "version": version, "starts": day, "config": config})
                self.assertEqual(code, expected)

    def test_published_plan_cannot_be_rewritten(self):
        self.submit()
        self.publish_plan()
        changed = self.plan()
        changed["transfer_penalty"] = 12
        code = self.rejects(409, ACTION_INDEX["publish-elevator-plan"], {
            "performance": self.spec["record"]["performance"],
            "version": 1, "starts": "2026-10-02", "config": changed})
        self.assertEqual(code, "plan_immutable")

    def test_route_must_catch_every_transfer(self):
        with self.assertRaises(ValueError):
            elevators.normalize_config({
                "show_start": "19:00",
                "trips": [
                    {"trip": "E1", "departs": "17:40", "arrives": "17:55", "wheelchairs": 2},
                    {"trip": "E2", "departs": "17:50", "arrives": "18:05", "wheelchairs": 2},
                ],
                "routes": [{"route": "late", "section": "main",
                            "legs": ["E1", "E2"], "transfer_minutes": 5}],
            }, "EVENING-19")

    def test_route_must_arrive_before_show(self):
        with self.assertRaises(ValueError):
            elevators.normalize_config({
                "show_start": "18:00",
                "trips": [{"trip": "E1", "departs": "17:40",
                           "arrives": "18:10", "wheelchairs": 2}],
                "routes": [{"route": "late", "section": "main", "legs": ["E1"]}],
            }, "EVENING-19")

    def test_plan_read_reports_capacity_and_only_effective_plans(self):
        self.submit()
        self.publish_plan()
        read = self.call(ACTION_INDEX["elevator-plan"], {"performance": "EVENING-19", "day": self.day})
        self.assertEqual(read["trip_usage"]["D1"]["remaining"], 1)
        self.assertEqual(self.rejects(404, ACTION_INDEX["elevator-plan"],
                                      {"performance": "EVENING-19", "day": "2026-10-01"}),
                         "plan_unknown")


class RouteAwareRecall(RoutedCase):
    def test_search_recommends_the_roomier_route(self):
        self.populate()
        self.publish_plan()
        [offer] = self.call(ACTION_INDEX["find-accessible-seats"], self.query())["results"]
        self.assertEqual(offer["elevator"]["route"], "early")
        self.assertEqual([leg["trip"] for leg in offer["elevator"]["legs"]], ["E1", "E2"])
        self.assertEqual(offer["elevator_plan"], 1)

    def test_route_is_fixed_while_holding_the_reservation(self):
        self.populate()
        self.publish_plan()
        hold = self.issue()
        self.assertEqual(hold["result"]["reservation"]["route"]["route"], "early")
        status = self.call(ACTION_INDEX["access-hold-status"], {"receipt": hold["receipt"], "day": "2026-10-10"})
        self.assertEqual(status["status"], "issued")

    def test_publishing_a_plan_invalidates_an_older_hold(self):
        self.populate()
        hold = self.issue()
        self.publish_plan()
        status = self.call(ACTION_INDEX["access-hold-status"], {"receipt": hold["receipt"], "day": self.day})
        self.assertEqual(status["status"], "stale")

    def test_hold_fails_when_route_capacity_is_gone(self):
        self.populate()
        self.publish_plan(config={
            "show_start": "19:00",
            "trips": [{"trip": "X", "departs": "18:00", "arrives": "18:20", "wheelchairs": 1}],
            "routes": [{"route": "single", "section": "main", "legs": ["X"]}],
        })
        [offer] = self.call(ACTION_INDEX["find-accessible-seats"], self.query())["results"]
        self.issue(client_ref="first")
        payload = self.query(key=self.key, client="desk", client_ref="second",
                             token=offer["token"])
        self.assertEqual(self.rejects(409, ACTION_INDEX["hold-access-seats"],
                                      payload | self.spec["delivery_option"]),
                         "route_capacity")


class SharedTripCapacity(RoutedCase):
    def test_sections_sharing_one_trip_cannot_both_board(self):
        self.set_policy(self.spec["settings"])
        self.submit()
        balcony = self.spec["other_record"]
        balcony["section"] = "balcony"
        balcony["seats"] = {
            name.replace("B", "C"): {"kind": seat["kind"],
                                     "neighbors": [n.replace("B", "C") for n in seat["neighbors"]]}
            for name, seat in balcony["seats"].items()}
        self.submit(key=self.other, record=balcony)
        for key in (self.key, self.other):
            self.approve(key=key)
        config = {
            "show_start": "19:00",
            "trips": [{"trip": "X", "departs": "18:00", "arrives": "18:20", "wheelchairs": 1}],
            "routes": [
                {"route": "main-x", "section": "main", "legs": ["X"]},
                {"route": "balcony-x", "section": "balcony", "legs": ["X"]},
            ],
        }
        self.publish_plan(config=config, performance="EVENING-19")
        fields = self.spec["criteria"]
        self.issue(client_ref="main-1")
        with self.assertRaises(ServiceError) as blocked:
            self.issue(key=self.other, client_ref="balcony-1", criteria=fields)
        self.assertEqual(blocked.exception.code, "route_capacity")

    def test_parallel_bookings_fill_a_trip_only_once(self):
        self.populate()
        self.publish_plan(config={
            "show_start": "19:00",
            "trips": [{"trip": "X", "departs": "18:00", "arrives": "18:20", "wheelchairs": 1}],
            "routes": [{"route": "single", "section": "main", "legs": ["X"]}],
        })
        [offer] = self.call(ACTION_INDEX["find-accessible-seats"], self.query())["results"]

        def book(ref):
            payload = self.query(key=self.key, client="desk", client_ref=ref, token=offer["token"])
            try:
                return self.call(ACTION_INDEX["hold-access-seats"], payload)["result"]["reservation"]["route"]["route"]
            except ServiceError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(book, ["order-1", "order-2"]))
        self.assertCountEqual(replies, ["single", "route_capacity"])

    def test_cancelling_returns_only_unboarded_places(self):
        self.populate()
        self.publish_plan()
        hold = self.issue()
        self.call(ACTION_INDEX["validate-access-leg"], {"receipt": hold["receipt"], "leg": "E1"})
        self.call(ACTION_INDEX["release-access-hold"], {"receipt": hold["receipt"]})
        usage = self.call(ACTION_INDEX["elevator-plan"], {"performance": "EVENING-19", "day": self.day})["trip_usage"]
        self.assertEqual((usage["E1"]["used"], usage["E2"]["used"]), (1, 0))
        again = self.call(ACTION_INDEX["release-access-hold"], {"receipt": hold["receipt"]})
        self.assertIn("cancelled", again["status"])
        self.assertEqual(self.call(ACTION_INDEX["elevator-plan"], {"performance": "EVENING-19",
                                        "day": self.day})["trip_usage"]["E2"]["used"], 0)

    def test_cancel_without_boarding_returns_both_legs(self):
        self.populate()
        self.publish_plan()
        hold = self.issue()
        self.call(ACTION_INDEX["release-access-hold"], {"receipt": hold["receipt"]})
        usage = self.call(ACTION_INDEX["elevator-plan"], {"performance": "EVENING-19", "day": self.day})["trip_usage"]
        self.assertEqual((usage["E1"]["used"], usage["E2"]["used"]), (0, 0))

    def test_receipt_returns_seat_numbers_and_legs(self):
        self.populate()
        self.publish_plan()
        hold = self.issue()
        checked = self.call(ACTION_INDEX["access-hold-status"], {"receipt": hold["receipt"], "day": self.day})
        reservation = checked["result"]["reservation"]
        self.assertEqual(reservation["seats"], ["A01", "A02"])
        self.assertEqual([leg["trip"] for leg in reservation["route"]["legs"]], ["E1", "E2"])
