"""Pure local tests; no provider, real credentials, billing changes or sends."""
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from telegram_bot.free_tier import (
    BudgetError, CU_HOUR, Evidence, FREE_LIMIT, MAX_BUNDLE_BYTES, MB,
    RECEIPT_RESERVE, SOFT_LIMIT, Units, assess_fixture, project_period,
    stage_demand, tick_demand,
)


class FreeTierTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 22, 9, tzinfo=timezone.utc)
        self.evidence = Evidence(
            observed_at=self.now, period_start=datetime(2026, 12, 1, tzinfo=timezone.utc),
            period_end=datetime(2027, 1, 1, tzinfo=timezone.utc),
            used=Units(), pending=Units(), plan="Free",
            verified_free_only=True, no_payment_method=True,
            complete_project_usage=True, verified_project_identity=True,
        )

    def verdict(self, evidence=None, demand=None, **kw):
        return assess_fixture(now=self.now, evidence=evidence if evidence is not None else self.evidence,
                              demand=demand if demand is not None else tick_demand(), **kw)

    def test_default_estimate(self):
        x = project_period()
        self.assertEqual(x.polls, 2976)
        self.assertEqual(x.total.compute_mcu_seconds, 77*CU_HOUR+CU_HOUR*4//10)
        self.assertEqual(x.total.object_bytes, 288*MB)
        self.assertEqual(x.total.egress_bytes, 3970*MB)
        self.assertEqual(x.over, ())

    def test_five_minute_poll_exceeds_compute_budget(self):
        x = project_period(tick_minutes=5)
        self.assertIn("compute_mcu_seconds", x.over)
        self.assertGreater(x.total.compute_mcu_seconds, FREE_LIMIT.compute_mcu_seconds)

    def test_autoscaling_or_long_activity_breaks_budget(self):
        self.assertIn("compute_mcu_seconds", project_period(compute_milli=500).over)
        self.assertIn("compute_mcu_seconds", project_period(active_seconds=120).over)

    def test_pins_cannot_be_ignored(self):
        self.assertIn("object_bytes", project_period(pinned_extra_bytes=4_000*MB).over)

    def test_measured_pilot_estimate(self):
        self.assertEqual(project_period(bundle_bytes=17_253_673).over, ())

    def test_invalid_budget_values(self):
        for kv in ({"days": True}, {"tick_minutes": 7}, {"bundle_bytes":MAX_BUNDLE_BYTES+1},
                   {"retained_days":6}, {"compute_milli":0}, {"database_bytes":-1}):
            with self.subTest(kv=kv), self.assertRaises(BudgetError):
                project_period(**kv)
        for value in (True, -1, 1.1, "1"):
            with self.subTest(value=value), self.assertRaises(BudgetError):
                Units(egress_bytes=value)

    def test_selected_media_only(self):
        self.assertEqual(tick_demand(1*MB).egress_bytes, 1_250_000)
        self.assertEqual(stage_demand(MAX_BUNDLE_BYTES).object_bytes, MAX_BUNDLE_BYTES)
        for f in (tick_demand, stage_demand):
            with self.assertRaises(BudgetError):
                f(MAX_BUNDLE_BYTES+1)

    def test_no_production_even_if_fixture_passes(self):
        v=self.verdict()
        self.assertEqual(v.status,"fixture_capacity_ok")
        self.assertFalse(v.publication_enabled)

    def test_plan_and_payment_method_fail_closed(self):
        for kw in (dict(plan="Launch"), dict(plan="Unknown"), dict(verified_free_only=False),
                   dict(no_payment_method=False), dict(complete_project_usage=False),
                   dict(verified_project_identity=False), dict(no_payment_method=1)):
            with self.subTest(kw=kw):
                self.assertEqual(self.verdict(replace(self.evidence,**kw)).reason,"free_plan_not_verified")

    def test_missing_evidence(self):
        self.assertEqual(assess_fixture(now=self.now,evidence=None,demand=tick_demand()).status,"hold")

    def test_stale_future_wrong_period_and_naive_time(self):
        for kw in (dict(observed_at=self.now-timedelta(minutes=16)),
                   dict(observed_at=self.now+timedelta(seconds=1)),
                   dict(period_end=self.now),
                   dict(period_start=self.now+timedelta(days=1)),
                   dict(observed_at=self.now.replace(tzinfo=None))):
            with self.subTest(kw=kw):
                self.assertEqual(self.verdict(replace(self.evidence,**kw)).status,"hold")

    def test_exact_soft_boundary_includes_receipt_reserve(self):
        demand=Units(object_bytes=1)
        used=Units(object_bytes=SOFT_LIMIT.object_bytes-1)
        self.assertEqual(self.verdict(replace(self.evidence,used=used),demand).status,"fixture_capacity_ok")
        self.assertEqual(self.verdict(replace(self.evidence,used=used,pending=Units(object_bytes=1)),demand).dimensions,("object_bytes",))

    def test_db_and_receipt_reserve(self):
        d=tick_demand()
        used=Units(database_bytes=SOFT_LIMIT.database_bytes-d.database_bytes-RECEIPT_RESERVE.database_bytes+1)
        self.assertEqual(self.verdict(replace(self.evidence,used=used),d).dimensions,("database_bytes",))

    def test_monthly_allocation_includes_pending(self):
        used=Units(egress_bytes=SOFT_LIMIT.egress_bytes-RECEIPT_RESERVE.egress_bytes-250_000)
        e=replace(self.evidence,used=used,pending=Units(egress_bytes=1))
        self.assertEqual(self.verdict(e).dimensions,("egress_bytes",))

    def test_all_limits_checked(self):
        v=self.verdict(replace(self.evidence,used=FREE_LIMIT))
        self.assertEqual(v.status,"hold")
        self.assertEqual(len(v.dimensions),4)

    def test_hold_beats_eligible_and_zero_demand(self):
        self.assertEqual(self.verdict(unresolved=True).reason,"unresolved_or_unknown")
        self.assertEqual(self.verdict(demand=Units()).reason,"demand_missing")

    def test_malformed_usage(self):
        self.assertEqual(self.verdict(replace(self.evidence,used=None)).status,"hold")

    def test_28_day_period(self):
        now=datetime(2027,2,1,tzinfo=timezone.utc)
        ev=replace(self.evidence,observed_at=now,period_start=now,period_end=now+timedelta(days=28))
        self.assertEqual(assess_fixture(now=now,evidence=ev,demand=tick_demand()).status,"fixture_capacity_ok")

if __name__=="__main__":
    unittest.main()
