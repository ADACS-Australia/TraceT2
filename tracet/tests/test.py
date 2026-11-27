import datetime
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from astropy.coordinates import SkyCoord
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.db import connection
import requests
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from telescopes.atca.models import ATCA
from telescopes.mwa.models import MWACorrelator, MWAGW
from tracet import models
from tracet.models.decision import Vote
from tracet.tests.telescope.models import Telescope


# The 0099 data migration is a module (not importable by dotted path with a
# leading digit), so load it explicitly and call its transform function.
migration_0099 = importlib.import_module("tracet.migrations.0099_observation_data")


class BaseTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        # Set up standard objects to be used in tests
        cls.user = get_user_model().objects.create_user(
            username="user1",
            email="test@test.com",
            password="password",
        )

        cls.stream1 = models.Stream.objects.create(
            name="stream1",
            domain="kafka-one.test:9092",
            enabled=True,
        )
        cls.stream2 = models.Stream.objects.create(
            name="stream2",
            domain="kafka-two.test:9092",
            enabled=True,
        )

        for stream in (cls.stream1, cls.stream2):
            models.Topic.objects.create(
                name="xml-topic",
                stream=stream,
                type="xml",
            )
            models.Topic.objects.create(
                name="json-topic",
                stream=stream,
                type="json",
            )

        cls.trigger_xml = models.Trigger.objects.create(
            name="XML Trigger 1",
            user=cls.user,
            priority=1,
            expiry=10,
            eventid_path="/voe:VOEvent/What/Group[@name='Svom_Identifiers']/Param[@name='Burst_Id']/@value",
            time_path="/voe:VOEvent/WhereWhen/ObsDataLocation/ObservationLocation/AstroCoords/Time/TimeInstant/ISOTime/text()",
            active=True,
        )
        cls.trigger_xml.topics.set(models.Topic.objects.filter(type="xml"))

        Telescope.objects.create(
            trigger=cls.trigger_xml,
            ra_path="/voe:VOEvent/WhereWhen/ObsDataLocation/ObservationLocation/AstroCoords/Position2D/Value2/C1/text()",
            dec_path="/voe:VOEvent/WhereWhen/ObsDataLocation/ObservationLocation/AstroCoords/Position2D/Value2/C2/text()",
        )

        cls.trigger_json = models.Trigger.objects.create(
            name="JSON Trigger 1",
            user=cls.user,
            priority=1,
            expiry=10,
            eventid_path="$.id",
            time_path="$.trigger_time",
            active=True,
        )
        cls.trigger_json.topics.set(models.Topic.objects.filter(type="json"))

        Telescope.objects.create(
            trigger=cls.trigger_json,
            ra_path="$.ra",
            dec_path="$.dec",
        )

    def get_xml(self, event_id="evt-001", event_time=None):
        if event_time is None:
            event_time = timezone.now()

        with open(Path(__file__).parent / "notice.xml") as f:
            return (
                f.read()
                .format(
                    event_id=event_id,
                    event_time=event_time,
                )
                .encode()
            )

    def get_json(self, event_id="evt-001", event_time=None):
        if event_time is None:
            event_time = timezone.now()

        with open(Path(__file__).parent / "notice.json") as f:
            d = json.load(f)

        d["id"] = event_id
        d["trigger_time"] = event_time.isoformat()
        return json.dumps(d).encode()

    def create_notice(self, *, topic, offset, payload, created=None):
        """Mirror the production listener: it always populates Notice.created
        from the message timestamp (Event.querylatest orders notices by it)."""
        return models.Notice.objects.create(
            topic=topic,
            offset=offset,
            payload=payload,
            created=created if created is not None else timezone.now(),
        )

    def fresh_trigger(self, trigger_id):
        """Fetch a fresh Trigger instance. Mutating a cached instance corrupts
        anything that already resolved the reverse accessors (see design.md §9)."""
        return models.Trigger.objects.get(id=trigger_id)

    def fresh_event(self, event_id):
        return models.Event.objects.get(id=event_id)

    def assert_close_pointings(self, got, want):
        """Pointings round-trip through SkyCoord deg→rad→deg: compare loosely."""
        self.assertEqual(len(got), len(want))
        for (gr, gd), (wr, wd) in zip(got, want):
            self.assertAlmostEqual(gr, wr, places=6)
            self.assertAlmostEqual(gd, wd, places=6)

    def assert_close_pointings(self, got, want):
        """Pointings round-trip through SkyCoord deg→rad→deg: compare loosely."""
        self.assertEqual(len(got), len(want))
        for (gr, gd), (wr, wd) in zip(got, want):
            self.assertAlmostEqual(gr, wr, places=6)
            self.assertAlmostEqual(gd, wd, places=6)


class NoticeIngestionTest(BaseTestCase):
    """Notices are created from Kafka messages and trigger the pipeline."""

    def test_notice_created_on_subscribed_topic_fires_decision(self):
        """A notice on a topic the trigger listens to creates an Event + Decision."""

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-001"),
        )

        # Signal should have created 1 Event and 1 Decision
        self.assertEqual(models.Event.objects.count(), 1)
        self.assertEqual(models.Decision.objects.count(), 1)

        event = models.Event.objects.all()[0]
        self.assertEqual(event.eventid, "evt-001")
        self.assertEqual(event.notices.count(), 1)

        decision = models.Decision.objects.all()[0]
        self.assertEqual(decision.source, models.Decision.Source.NOTICE)

        # The PASS decision filed exactly one Observation, attributable to it.
        self.assertEqual(models.Observation.objects.count(), 1)
        obs = decision.observation
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_OK)
        self.assertEqual(obs.decision, decision)
        self.assertEqual(decision.created_observations.count(), 1)

    def test_multiple_notices_same_event_grouped(self):
        """Multiple notices with the same event_id are grouped into one Event."""

        event_time = datetime.datetime(2025, 1, 1, 12, 30, 15, tzinfo=datetime.UTC)

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-123", event_time=event_time),
        )

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-123", event_time=event_time),
        )

        self.assertEqual(models.Event.objects.count(), 1)

        event = models.Event.objects.all()[0]
        self.assertEqual(event.eventid, "evt-123")
        self.assertEqual(event.time, event_time)
        self.assertEqual(event.notices.count(), 2)
        self.assertEqual(event.decisions.count(), 2)

    def test_trigger_order_by_priority_refusal_is_recorded(self):
        """Priority only orders who reacts first; the later trigger is refused.

        Both triggers share one observatory, so the first PASS files (SUBMIT_OK)
        and the second — regardless of its priority — is a recorded BLOCKED.
        """

        # Clone a second trigger with a lower (numerically higher) priority
        trigger_xml2 = self.fresh_trigger(self.trigger_xml.id)
        trigger_xml2.pk = None
        trigger_xml2.priority = 9
        trigger_xml2.save()
        trigger_xml2.topics.set(self.trigger_xml.topics.all())
        telescope = self.trigger_xml.get_telescope()
        telescope.pk = None
        telescope.trigger = trigger_xml2
        telescope.save()

        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(event_id="evt-001"),
        )

        self.assertEqual(self.trigger_xml.events.count(), 1)
        self.assertEqual(trigger_xml2.events.count(), 1)

        decision1 = self.trigger_xml.events.first().decisions.first()
        decision2 = trigger_xml2.events.first().decisions.first()

        # Priority 1 was processed before priority 9 …
        self.assertLess(decision1.created, decision2.created)
        # … and only the first one filed; the other is a recorded refusal.
        self.assertEqual(
            decision1.observation.status, models.Observation.Status.SUBMIT_OK
        )
        self.assertEqual(
            decision2.observation.status, models.Observation.Status.BLOCKED
        )
        self.assertEqual(models.Observation.objects.count(), 2)

        # Raising the second trigger's priority changes nothing: occupancy, not
        # priority, is what refuses it. (Fresh instance: cached objects are stale.)
        low = self.fresh_trigger(trigger_xml2.id)
        low.priority = 0
        low.save()
        manual = models.Decision.objects.create(
            event=self.fresh_event(low.events.first().id),
            source=models.Decision.Source.MANUAL,
        )
        manual.process()
        self.assertEqual(manual.observation.status, models.Observation.Status.BLOCKED)
        self.assertEqual(models.Observation.objects.count(), 3)


class ExpirationConditionTest(BaseTestCase):
    """Expiration condition votes PASS within the window, MAYBE after."""

    def test_within_expiration_window(self):
        now = datetime.datetime.now(datetime.UTC)
        event_time = now - datetime.timedelta(minutes=5)

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-123", event_time=event_time),
        )

        factors = list(models.Decision.objects.first().factors.all())
        self.assertEqual(len(factors), 1)
        self.assertEqual(factors[0].vote, models.Vote.PASS)

    def test_expired_event(self):
        """An event older than the expiry window gets a MAYBE from expiration."""
        now = datetime.datetime.now(datetime.UTC)
        event_time = now - datetime.timedelta(minutes=12)

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-123", event_time=event_time),
        )

        factors = list(models.Decision.objects.first().factors.all())
        self.assertEqual(len(factors), 1)
        self.assertEqual(factors[0].vote, models.Vote.MAYBE)


class NumericRangeConditionTest(BaseTestCase):
    """Numeric range condition: val1 <= value < val2."""

    def test_value_in_range(self):
        models.NumericRangeCondition.objects.create(
            trigger=self.trigger_json,
            selector="$.snr",
            val1=10,
            val2=14,
            if_true=Vote.PASS,
            if_false=Vote.FAIL,
        )

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(
                event_id="evt-123", event_time=datetime.datetime.now(datetime.UTC)
            ),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.PASS)

    def test_value_out_of_range(self):
        models.NumericRangeCondition.objects.create(
            trigger=self.trigger_json,
            selector="$.snr",
            val1=14,
            val2=16,
            if_true=Vote.PASS,
            if_false=Vote.MAYBE,
        )

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(
                event_id="evt-123", event_time=datetime.datetime.now(datetime.UTC)
            ),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.MAYBE)

    def test_missing_selector_returns_null_vote(self):
        """When the selector finds nothing, the factor vote is null."""
        models.NumericRangeCondition.objects.create(
            trigger=self.trigger_json,
            selector="$.snr_missing",
            val1=14,
            val2=16,
            if_true=Vote.PASS,
            if_false=Vote.FAIL,
        )

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(
                event_id="evt-123", event_time=datetime.datetime.now(datetime.UTC)
            ),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.FAIL)
        self.assertIsNone(decision.factors.last().vote)

    def test_non_numeric_value(self):
        models.NumericRangeCondition.objects.create(
            trigger=self.trigger_json,
            selector="$.trigger_time_inf_freq",
            val1=14,
            val2=16,
            if_true=Vote.PASS,
            if_false=Vote.MAYBE,
        )

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(
                event_id="evt-123", event_time=datetime.datetime.now(datetime.UTC)
            ),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.FAIL)


class BooleanConditionTest(BaseTestCase):
    def test_truthy_value(self):
        models.BooleanCondition.objects.create(
            trigger=self.trigger_xml,
            selector="/voe:VOEvent/What/Group[@name='Misc_Flags']/Param[@name='Flt_Generated']/@value",
            if_true=Vote.FAIL,
            if_false=Vote.PASS,
        )
        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(),
        )

        decision = models.Decision.objects.first()
        self.assertEqual(decision.factors.last().vote, Vote.FAIL)

    def test_falsy_value(self):
        models.BooleanCondition.objects.create(
            trigger=self.trigger_xml,
            selector="/voe:VOEvent/What/Group[@name='Misc_Flags']/Param[@name='Near_Bright_Star']/@value",
            if_true=Vote.PASS,
            if_false=Vote.FAIL,
        )
        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(),
        )

        decision = models.Decision.objects.first()
        self.assertEqual(decision.factors.last().vote, Vote.FAIL)

    def test_missing_selector_null_vote(self):
        models.BooleanCondition.objects.create(
            trigger=self.trigger_xml,
            selector="/voe:VOEvent/What/Group[@name='Misc_Flags']/Param[@name='Missing']/@value",
            if_true=Vote.PASS,
            if_false=Vote.FAIL,
        )
        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(),
        )

        decision = models.Decision.objects.first()
        self.assertIsNone(decision.factors.last().vote)


class EqualityConditionTest(BaseTestCase):
    def test_value_matches(self):
        models.EqualityCondition.objects.create(
            trigger=self.trigger_json,
            selector="$.alert_type",
            vals="initial\nprelim\nfinal",
            if_true=Vote.PASS,
            if_false=Vote.FAIL,
        )

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.factors.last().vote, Vote.PASS)

    def test_value_does_not_match(self):
        models.EqualityCondition.objects.create(
            trigger=self.trigger_json,
            selector="$.alert_type",
            vals="prelim\nfinal",
            if_true=Vote.PASS,
            if_false=Vote.MAYBE,
        )

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.factors.last().vote, Vote.MAYBE)

    def test_single_candidate(self):
        models.EqualityCondition.objects.create(
            trigger=self.trigger_json,
            selector="$.alert_type",
            vals="initial",
            if_true=Vote.FAIL,
            if_false=Vote.PASS,
        )

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.factors.last().vote, Vote.FAIL)


class DecisionConclusionTest(BaseTestCase):
    """The decision conclusion is the minimum of all factor votes."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        models.BooleanCondition.objects.create(
            trigger=cls.trigger_xml,
            selector="/voe:VOEvent/What/Group[@name='Misc_Flags']/Param[@name='Flt_Generated']/@value",
            if_true=Vote.PASS,
            if_false=Vote.FAIL,
        )

        models.NumericRangeCondition.objects.create(
            trigger=cls.trigger_xml,
            selector="/voe:VOEvent/What/Group/Param[@name='SNR']/@value",
            val1=5,
            val2=10,
            if_true=Vote.PASS,
            if_false=Vote.FAIL,
        )

        models.EqualityCondition.objects.create(
            trigger=cls.trigger_xml,
            selector="//WhereWhen/ObsDataLocation/ObservatoryLocation/@id",
            vals="GEOLEO",
            if_true=Vote.PASS,
            if_false=Vote.MAYBE,
        )

    def test_all_pass_concludes_pass(self):
        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.PASS)

    def test_one_fail_concludes_fail(self):
        c = self.trigger_xml.booleanconditions.first()
        c.if_true = Vote.FAIL
        c.save()

        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.FAIL)

    def test_one_maybe_concludes_maybe(self):
        c = self.trigger_xml.equalityconditions.first()
        c.if_true = Vote.MAYBE
        c.save()

        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.MAYBE)

    def test_null_vote_treated_as_fail(self):
        c = self.trigger_xml.numericrangeconditions.first()
        c.selector = "//NOT_PRESENT/text()"
        c.save()

        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(),
        )
        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.FAIL)


class FactorInheritanceTest(BaseTestCase):
    """Factors from successive notices inherit previous votes when selector is null."""

    def test_factor_inheritance(self):
        """When a second notice's selector returns null, the first factor is inherited."""

        models.NumericRangeCondition.objects.create(
            trigger=self.trigger_json,
            selector="$.snr",
            val1=10,
            val2=100.0,
            if_true=Vote.PASS,
            if_false=Vote.FAIL,
        )

        # First notice: has flux → PASS
        self.create_notice(
            topic=self.trigger_json.topics.last(),
            offset=1,
            payload=self.get_json(),
        )

        # Second notice: no flux → null vote → inherits PASS from first
        d = json.loads(self.get_json())
        del d["snr"]

        self.create_notice(
            topic=self.trigger_json.topics.last(),
            offset=2,
            payload=json.dumps(d).encode(),
        )

        (decision1, decision2) = list(models.Decision.objects.all().order_by("created"))

        self.assertEqual(decision1.conclusion, Vote.PASS)
        self.assertEqual(decision2.conclusion, Vote.PASS)

        self.assertFalse(decision1.factors.last().inherited)
        self.assertTrue(decision2.factors.last().inherited)


class CoreTreeTest(BaseTestCase):
    """The frozen shared routing tree, over the stub telescope (no HTTP anywhere).

    Matrix from telescope-plan.md §5.1: claim → submit/block/update outcomes,
    PENDING semantics, laziness, and the attribution invariants.
    """

    NAMESPACE = "testobservatory"

    def test_pass_decision_claims_then_submits(self):
        """nothing live → claim PENDING exists before the wire primitive runs."""
        captured = {}
        real_submit = Telescope.submit_observation

        def spy_submit(self, observation):
            # The primitive receives the claimed row: PK present, status PENDING.
            captured["pk"] = observation.pk
            captured["status"] = observation.status
            return real_submit(self, observation)

        with mock.patch.object(Telescope, "submit_observation", spy_submit):
            self.create_notice(
                topic=self.trigger_json.topics.first(),
                offset=1,
                payload=self.get_json(),
            )

        self.assertEqual(captured["status"], models.Observation.Status.PENDING)
        obs = models.Observation.objects.get()
        self.assertEqual(obs.id, captured["pk"])  # same row, mutated in place
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_OK)
        self.assertTrue(obs.is_live)
        self.assertFalse(obs.istest)

        # Filled data, one log row, both FKs attributable to the creator decision.
        payload = obs.data[self.NAMESPACE]
        self.assertEqual(payload["configuration"], "TestConfig")
        self.assert_close_pointings(payload["pointings"], [[71.82861, 77.5123739]])
        self.assertTrue(
            datetime.datetime.fromisoformat(payload["finish"]) > timezone.now()
        )
        decision = models.Decision.objects.get()
        self.assertEqual(obs.logs.count(), 1)
        log = obs.logs.get()
        self.assertEqual(log.status, models.Observation.Status.SUBMIT_OK)
        self.assertEqual(log.decision, decision)
        self.assertEqual(list(decision.created_observations.all()), [obs])

    def test_non_pass_decisions_create_no_observation(self):
        """FAIL and un-promoted MAYBE decisions have no Observation at all."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(
                event_time=datetime.datetime.now(datetime.UTC)
                - datetime.timedelta(minutes=20)
            ),
        )

        decision = models.Decision.objects.first()
        self.assertEqual(decision.conclusion, Vote.MAYBE)
        self.assertIsNone(decision.observation)
        self.assertEqual(models.Observation.objects.count(), 0)

    def test_rejection_and_invalid_coords_are_submit_failed(self):
        """Primitive failures convert to recorded SUBMIT_FAILED; request is None."""
        telescope = self.trigger_xml.get_telescope()
        telescope.refresh_from_db()
        telescope.reject = True
        telescope.save()

        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(event_id="evt-rej"),
        )

        obs = models.Observation.objects.get()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertFalse(obs.is_success)
        log = obs.logs.get()
        self.assertEqual(log.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertIsNone(log.request)
        self.assertIn("rejected this request", log.response)

    def test_invalid_coords_parse_failure_text(self):
        telescope = self.trigger_xml.get_telescope()
        telescope.refresh_from_db()
        telescope.ra_path = "//RA-garbage/@value"
        telescope.save()

        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(event_id="evt-badcoords"),
        )

        obs = models.Observation.objects.get()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_FAILED)
        log = obs.logs.get()
        self.assertIn("RA,Dec", log.response)
        self.assertIsNone(log.request)

    def test_live_observation_blocks_other_event(self):
        """live, different event → BLOCKED naming the blocker; nothing filed."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-live"),
        )
        blocker = models.Observation.objects.get()

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-other"),
        )

        self.assertEqual(models.Observation.objects.count(), 2)
        blocked = models.Observation.objects.order_by("-created").first()
        self.assertEqual(blocked.status, models.Observation.Status.BLOCKED)
        self.assertEqual(blocked.logs.count(), 1)
        self.assertIn(
            f"occupied by observation {blocker.id}", blocked.logs.get().response
        )

    def test_manual_does_not_override_another_events_live_observation(self):
        """Bypassing the COMPLETE gate does not mean bypassing live occupancy."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-live"),
        )
        blocker = models.Observation.objects.get()

        # A notice for another event is refused; a MANUAL decision for that
        # same other event must be refused too.
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-other"),
        )
        other = models.Event.objects.get(eventid="evt-other")
        manual = models.Decision.objects.create(
            event=other, source=models.Decision.Source.MANUAL
        )
        manual.process()

        blocked = models.Observation.objects.order_by("-created").first()
        self.assertEqual(blocked.status, models.Observation.Status.BLOCKED)
        self.assertEqual(blocked.decision, manual)
        self.assertIn(
            f"occupied by observation {blocker.id}", blocked.logs.get().response
        )

    def test_same_event_update_mutates_the_same_row(self):
        """live, same event → UPDATE_OK: this row's pointings + finish move."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-upd"),
        )
        obs = models.Observation.objects.get()
        old_finish = obs.data[self.NAMESPACE]["finish"]

        # Move the live pointing far away so the (fixture-coord) update exceeds
        # the stub's repointing threshold.
        payload = obs.data[self.NAMESPACE]
        payload["pointings"] = [[200.0, -30.0]]
        obs.save()

        decision2 = models.Decision.objects.create(
            event=self.fresh_event(obs.event.id),
            source=models.Decision.Source.MANUAL,
        )
        decision2.process()

        obs.refresh_from_db()
        self.assertEqual(obs.status, models.Observation.Status.UPDATE_OK)
        self.assertEqual(models.Observation.objects.count(), 1)  # same row
        self.assert_close_pointings(
            obs.data[self.NAMESPACE]["pointings"], [[71.82861, 77.5123739]]
        )
        self.assertNotEqual(obs.data[self.NAMESPACE]["finish"], old_finish)
        self.assertEqual(obs.logs.count(), 2)
        self.assertEqual(
            obs.logs.order_by("-created").first().status,
            models.Observation.Status.UPDATE_OK,
        )
        # The update decision created no row of its own (at most one Observation
        # per Decision): it is attributable only through its log row.
        self.assertEqual(decision2.created_observations.count(), 0)

    def test_same_event_below_threshold_skipped(self):
        """Same event, pointings unmoved → UPDATE_SKIPPED, data untouched."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-skip"),
        )
        obs = models.Observation.objects.get()
        before = dict(obs.data[self.NAMESPACE])

        decision2 = models.Decision.objects.create(
            event=self.fresh_event(obs.event.id),
            source=models.Decision.Source.MANUAL,
        )
        decision2.process()

        obs.refresh_from_db()
        self.assertEqual(obs.status, models.Observation.Status.UPDATE_SKIPPED)
        self.assertTrue(obs.is_live)
        self.assertEqual(obs.data[self.NAMESPACE], before)
        self.assertIn(
            "repointing threshold", obs.logs.order_by("-created").first().response
        )

    def test_pending_claim_blocks_same_and_other_events(self):
        """live PENDING (crashed handler) → refusals; fresh PENDING stays put."""
        with mock.patch.object(
            Telescope, "submit_observation", side_effect=RuntimeError("simulated crash")
        ):
            with self.assertLogs("tracet.signals", "ERROR"):
                self.create_notice(
                    topic=self.trigger_json.topics.first(),
                    offset=1,
                    payload=self.get_json(event_id="evt-pend"),
                )

        pending = models.Observation.objects.get()
        self.assertEqual(pending.status, models.Observation.Status.PENDING)
        self.assertEqual(pending.logs.count(), 0)  # the outcome was never recorded

        # Same event, still pending → recorded refusal, no wire call (the stub's
        # primitive would have changed data; it stayed empty).
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-pend"),
        )
        self.assertEqual(models.Observation.objects.count(), 2)
        blocked_same = models.Observation.objects.order_by("-created").first()
        self.assertEqual(blocked_same.status, models.Observation.Status.BLOCKED)
        self.assertIn("still pending", blocked_same.logs.get().response)
        pending.refresh_from_db()
        self.assertEqual(pending.status, models.Observation.Status.PENDING)  # untouched
        self.assertEqual(pending.logs.count(), 0)

        # Different event → also refused (occupancy).
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=3,
            payload=self.get_json(event_id="evt-pend-other"),
        )
        blocked_other = models.Observation.objects.order_by("-created").first()
        self.assertEqual(blocked_other.status, models.Observation.Status.BLOCKED)
        self.assertIn("occupied", blocked_other.logs.get().response)

    def test_stale_pending_flips_without_log_then_resubmits(self):
        """A claim older than PENDING_TIMEOUT flips to SUBMIT_FAILED lazily —
        writing no log row — and the event becomes retryable."""
        with mock.patch.object(
            Telescope, "submit_observation", side_effect=RuntimeError("simulated crash")
        ):
            with self.assertLogs("tracet.signals", "ERROR"):
                self.create_notice(
                    topic=self.trigger_json.topics.first(),
                    offset=1,
                    payload=self.get_json(event_id="evt-stale"),
                )

        dead = models.Observation.objects.get()
        self.assertEqual(dead.status, models.Observation.Status.PENDING)
        dead.created = timezone.now() - datetime.timedelta(seconds=61)
        dead.save()

        # Next handling of this observatory+mode lazily flips the stale claim
        # (no log row) and, with nothing live now, files the new decision.
        decision2 = models.Decision.objects.create(
            event=self.fresh_event(dead.event.id),
            source=models.Decision.Source.MANUAL,
        )
        decision2.process()

        dead.refresh_from_db()
        self.assertEqual(dead.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertEqual(dead.logs.count(), 0)  # clock flips are silent
        self.assertEqual(models.Observation.objects.count(), 2)
        fresh = models.Observation.objects.order_by("-created").first()
        self.assertEqual(fresh.status, models.Observation.Status.SUBMIT_OK)
        self.assertEqual(fresh.event_id, dead.event_id)

    def test_late_outcome_is_dropped_with_warning(self):
        """If the row is retired mid-wire-call, the record phase drops the
        (now-too-late) outcome: no log row, just a warning."""

        def flip_during_wire(self, observation):
            models.Observation.objects.filter(pk=observation.pk).update(
                status=models.Observation.Status.COMPLETE
            )
            return (models.Observation.Status.SUBMIT_OK, None, "{}")

        with mock.patch.object(Telescope, "submit_observation", flip_during_wire):
            with self.assertLogs("tracet.models.telescope", "WARNING") as captured:
                self.create_notice(
                    topic=self.trigger_json.topics.first(),
                    offset=1,
                    payload=self.get_json(event_id="evt-late"),
                )

        obs = models.Observation.objects.get()
        self.assertEqual(obs.status, models.Observation.Status.COMPLETE)
        self.assertEqual(obs.logs.count(), 0)  # dropped outcome wrote nothing
        self.assertTrue(
            any("Late outcome dropped" in r.getMessage() for r in captured.records)
        )

    def test_complete_gates_its_event_for_automatic_decisions(self):
        """A COMPLETE observation blocks later automatic decisions on its event."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-done"),
        )
        obs = models.Observation.objects.get()
        payload = obs.data[self.NAMESPACE]
        payload["finish"] = (timezone.now() - datetime.timedelta(minutes=1)).isoformat()
        obs.save()

        # Auto decision on the same event: the telescope's lazy is_complete
        # check flips to COMPLETE, then the event gate refuses.
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-done"),
        )
        obs.refresh_from_db()
        self.assertEqual(obs.status, models.Observation.Status.COMPLETE)
        auto = models.Observation.objects.order_by("-created").first()
        self.assertEqual(auto.status, models.Observation.Status.BLOCKED)
        self.assertIn("already observed", auto.logs.get().response)

    def test_manual_retrigger_bypasses_complete_gate(self):
        """A MANUAL decision may re-observe an event that already completed."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-redo"),
        )
        first = models.Observation.objects.get()
        payload = first.data[self.NAMESPACE]
        payload["finish"] = (timezone.now() - datetime.timedelta(minutes=1)).isoformat()
        first.save()

        manual = models.Decision.objects.create(
            event=self.fresh_event(first.event.id),
            source=models.Decision.Source.MANUAL,
        )
        manual.process()

        # The live row flipped to COMPLETE; the manual decision then filed a
        # brand-new observation instead of being blocked.
        first.refresh_from_db()
        self.assertEqual(first.status, models.Observation.Status.COMPLETE)
        self.assertEqual(models.Observation.objects.count(), 2)
        filed = models.Observation.objects.order_by("-created").first()
        self.assertEqual(filed.status, models.Observation.Status.SUBMIT_OK)
        self.assertEqual(filed.event_id, first.event_id)
        self.assertEqual(filed.decision, manual)
        self.assertEqual(manual.observation, filed)
        self.assertEqual(manual.created_observations.count(), 1)

    def test_test_complete_does_not_gate_real_automatic(self):
        """A COMPLETE test observation must not block a real automatic decision."""
        trigger = self.fresh_trigger(self.trigger_json.id)
        trigger.active = False
        trigger.save()

        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-world"),
        )
        test_obs = models.Observation.objects.get()
        self.assertTrue(test_obs.istest)
        payload = test_obs.data[self.NAMESPACE]
        payload["finish"] = (timezone.now() - datetime.timedelta(minutes=1)).isoformat()
        test_obs.save()

        # Complete it; the test-world gate still refuses test decisions.
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-world"),
        )
        test_obs.refresh_from_db()
        self.assertEqual(test_obs.status, models.Observation.Status.COMPLETE)
        self.assertEqual(
            models.Observation.objects.order_by("-created").first().status,
            models.Observation.Status.BLOCKED,
        )

        # Back in the real world the same event is unobserved: submit.
        trigger.active = True
        trigger.save()
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=3,
            payload=self.get_json(event_id="evt-world"),
        )
        real = models.Observation.objects.order_by("-created").first()
        self.assertFalse(real.istest)
        self.assertEqual(real.status, models.Observation.Status.SUBMIT_OK)

    def test_real_complete_does_not_gate_test_automatic(self):
        """A COMPLETE real observation must not block a test automatic decision."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-world"),
        )
        real_obs = models.Observation.objects.get()
        self.assertFalse(real_obs.istest)
        payload = real_obs.data[self.NAMESPACE]
        payload["finish"] = (timezone.now() - datetime.timedelta(minutes=1)).isoformat()
        real_obs.save()

        # Complete it; the real-world gate still refuses real decisions.
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-world"),
        )
        real_obs.refresh_from_db()
        self.assertEqual(real_obs.status, models.Observation.Status.COMPLETE)
        self.assertEqual(
            models.Observation.objects.order_by("-created").first().status,
            models.Observation.Status.BLOCKED,
        )

        # In the test world the same event is unobserved: submit.
        trigger = self.fresh_trigger(self.trigger_json.id)
        trigger.active = False
        trigger.save()
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=3,
            payload=self.get_json(event_id="evt-world"),
        )
        test_obs = models.Observation.objects.order_by("-created").first()
        self.assertTrue(test_obs.istest)
        self.assertEqual(test_obs.status, models.Observation.Status.SUBMIT_OK)

    def test_manual_test_retrigger_ignores_real_complete(self):
        """The worlds stay split for MANUAL: a test retrigger never sees a real
        COMPLETE (and vice versa)."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-world"),
        )
        real_obs = models.Observation.objects.get()
        payload = real_obs.data[self.NAMESPACE]
        payload["finish"] = (timezone.now() - datetime.timedelta(minutes=1)).isoformat()
        real_obs.save()

        # Flip the real row to COMPLETE via a real automatic decision.
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-world"),
        )
        real_obs.refresh_from_db()
        self.assertEqual(real_obs.status, models.Observation.Status.COMPLETE)

        trigger = self.fresh_trigger(self.trigger_json.id)
        trigger.active = False
        trigger.save()

        manual = models.Decision.objects.create(
            event=self.fresh_event(real_obs.event.id),
            source=models.Decision.Source.MANUAL,
        )
        manual.process()

        filed = models.Observation.objects.order_by("-created").first()
        self.assertTrue(filed.istest)
        self.assertEqual(filed.status, models.Observation.Status.SUBMIT_OK)
        self.assertEqual(filed.decision, manual)
        real_obs.refresh_from_db()
        self.assertEqual(real_obs.status, models.Observation.Status.COMPLETE)

    def test_blocked_gates_nothing(self):
        """After the occupying job completes, the blocked event submits normally."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-occ"),
        )
        occupier = models.Observation.objects.get()
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-blocked"),
        )
        blocked = models.Observation.objects.order_by("-created").first()
        self.assertEqual(blocked.status, models.Observation.Status.BLOCKED)

        # The occupier's window elapses (lazily, at the next handling).
        payload = occupier.data[self.NAMESPACE]
        payload["finish"] = (timezone.now() - datetime.timedelta(minutes=1)).isoformat()
        occupier.save()

        decision2 = models.Decision.objects.create(
            event=self.fresh_event(blocked.event.id),
            source=models.Decision.Source.MANUAL,
        )
        decision2.process()

        occupier.refresh_from_db()
        self.assertEqual(occupier.status, models.Observation.Status.COMPLETE)
        filed = models.Observation.objects.order_by("-created").first()
        self.assertEqual(filed.status, models.Observation.Status.SUBMIT_OK)
        self.assertEqual(filed.event_id, blocked.event_id)

    def test_test_and_real_observations_are_isolated(self):
        """Test observations never govern real decisions (and vice versa)."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-iso"),
        )
        self.assertEqual(models.Observation.objects.count(), 1)
        self.assertFalse(models.Observation.objects.get().istest)

        # Deactivate: the new (test) decision must NOT see the live real
        # observation — without isolation it would be refused as occupied.
        trigger = self.fresh_trigger(self.trigger_json.id)
        trigger.active = False
        trigger.save()
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=2,
            payload=self.get_json(event_id="evt-iso-test"),
        )
        self.assertEqual(models.Observation.objects.count(), 2)
        self.assertTrue(models.Observation.objects.order_by("-created").first().istest)
        self.assertEqual(
            models.Observation.objects.order_by("-created").first().status,
            models.Observation.Status.SUBMIT_OK,
        )

    def test_secrets_redacted_from_stored_logs(self):
        telescope = self.trigger_xml.get_telescope()
        telescope.secret = "SEKRIT-TOKEN-42"
        telescope.reject = True
        telescope.save()

        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(event_id="evt-redact"),
        )

        obs = models.Observation.objects.get()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_FAILED)
        log = obs.logs.get()
        self.assertIn("HIDDEN", log.response)
        self.assertNotIn("SEKRIT-TOKEN-42", log.response)
        # The traceback itself is gone too — only the redacted text persists
        self.assertNotIn("SEKRIT-TOKEN-42", str(obs.data))


class ManualDispatchTest(BaseTestCase):
    """Dispatch is explicit (telescope-plan.md Phase 1): Decision.save() no
    longer fires a telescope — only an explicit Decision.process() call does."""

    def test_decision_save_alone_does_not_fire_telescope(self):
        # Baseline: the notice path creates one event/decision/observation
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-manual"),
        )
        self.assertEqual(models.Observation.objects.count(), 1)

        # A would-be-PASS (MANUAL) decision created directly must NOT fire.
        event = models.Event.objects.get(eventid="evt-manual")
        models.Decision.objects.create(
            event=self.fresh_event(event.id), source=models.Decision.Source.MANUAL
        )
        self.assertEqual(models.Observation.objects.count(), 1)

        # Re-saving an existing (PASSing) decision must NOT fire either —
        # including a partial save — no matter how often it is saved.
        existing = models.Decision.objects.filter(event__id=event.id).first()
        existing.save()
        existing.save(update_fields=["created"])
        self.assertEqual(models.Observation.objects.count(), 1)

    def test_decision_process_dispatches_telescope(self):
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-manual"),
        )
        obs = models.Observation.objects.get()
        event = obs.event

        # Creating the decision alone must not have fired anything: the count
        # is still just the notice-path observation. This is what pins that
        # Decision.process() — not Decision.save() — is the dispatch path.
        decision2 = models.Decision.objects.create(
            event=self.fresh_event(event.id),
            source=models.Decision.Source.MANUAL,
        )
        self.assertEqual(models.Observation.objects.count(), 1)
        self.assertIsNone(decision2.observation)

        decision2.process()

        # Same event, coords unmoved (below threshold) → the live row is
        # updated in place; no second row is ever created.
        obs.refresh_from_db()
        self.assertEqual(obs.status, models.Observation.Status.UPDATE_SKIPPED)
        self.assertEqual(models.Observation.objects.count(), 1)
        self.assertEqual(decision2.observation, obs)
        self.assertEqual(obs.logs.order_by("-created").first().decision, decision2)

    def test_retrigger_view_post_creates_and_dispatches_decision(self):
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-manual"),
        )
        event = models.Event.objects.get(eventid="evt-manual")

        # Only the notice-path observation exists until the POST dispatches.
        self.assertEqual(models.Observation.objects.count(), 1)

        # The rules-based permission check (tracet/permissions.py) passes via
        # is_trigger_owner: the test user owns the trigger.
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("triggerview", args=[self.trigger_json.id]),
            {"eventid": event.id},
        )

        self.assertEqual(response.status_code, 302)
        # The MANUAL decision updated the live row (below threshold) — routing,
        # not duplication: still one Observation, now with a second log row.
        self.assertEqual(models.Observation.objects.count(), 1)
        obs = models.Observation.objects.get()
        manual = obs.logs.order_by("-created").first()
        self.assertEqual(manual.decision.source, models.Decision.Source.MANUAL)
        self.assertEqual(obs.status, models.Observation.Status.UPDATE_SKIPPED)

    def test_manual_fail_still_does_not_dispatch(self):
        """MANUAL promotes MAYBE→PASS but never overrides a FAIL."""
        event = models.Event.objects.create(
            trigger=self.fresh_trigger(self.trigger_json.id),
            eventid="evt-empty",
        )
        manual = models.Decision.objects.create(
            event=event, source=models.Decision.Source.MANUAL
        )
        # No notices → a synthetic FAIL factor; MANUAL does not promote FAIL.
        self.assertEqual(manual.conclusion, Vote.FAIL)
        manual.process()
        self.assertEqual(models.Observation.objects.count(), 0)

    def test_simulated_decision_never_dispatches(self):
        """TriggerView's simulated Decision.get_or_create never fires a telescope."""
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-sim"),
        )
        count = models.Observation.objects.count()
        event = models.Event.objects.get(eventid="evt-sim")

        decision, _ = models.Decision.objects.get_or_create(
            event=event,
            created=timezone.now(),
            source=models.Decision.Source.SIMULATED,
        )
        decision.process()

        self.assertEqual(models.Observation.objects.count(), count)


class InterestingDecisionsAndViewsTest(BaseTestCase):
    """The home dashboard: one representative decision per event, and pages."""

    NAMESPACE = "testobservatory"

    def test_interesting_decisions_one_representative_success_first(self):
        # evt-f: observation attempted but rejected (only a failed log)
        tel = self.trigger_xml.get_telescope()
        tel.reject = True
        tel.save()
        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(event_id="evt-f"),
        )

        # evt-mix: a PASS decision with a successful observation …
        tel.refresh_from_db()
        tel.reject = False
        tel.save()
        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=2,
            payload=self.get_xml(event_id="evt-mix"),
        )
        success_obs = models.Observation.objects.order_by("-created").first()
        # … then, once that observation is finished, a later decision on the
        # same event — refused by the event gate (its own BLOCKED log row).
        payload = success_obs.data[self.NAMESPACE]
        payload["finish"] = (timezone.now() - datetime.timedelta(minutes=1)).isoformat()
        success_obs.save()
        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=3,
            payload=self.get_xml(event_id="evt-mix"),
        )

        # evt-n: decision concludes MAYBE, no observation at all
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(
                event_id="evt-n",
                event_time=timezone.now() - datetime.timedelta(minutes=20),
            ),
        )

        decisions = list(models.Decision.get_interesting_decisions())
        self.assertEqual(len(decisions), 3)
        by_event = {d.event.eventid: d for d in decisions}
        self.assertEqual(set(by_event), {"evt-f", "evt-mix", "evt-n"})

        # Success-first precedence: the representative for evt-mix is the
        # decision whose log carries a success status (not the BLOCKED one).
        representative = by_event["evt-mix"]
        self.assertTrue(
            representative.observationlogs.filter(
                status__in=models.Observation.SUCCESS_STATUSES
            ).exists()
        )
        self.assertEqual(
            representative.observation.status,
            models.Observation.Status.COMPLETE,
        )

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {
                "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
            },
        }
    )
    def test_pages_render_and_recent_success_skips_failed(self):
        # Earlier successful observation …
        self.create_notice(
            topic=self.trigger_json.topics.first(),
            offset=1,
            payload=self.get_json(event_id="evt-ok"),
        )
        success = models.Observation.objects.get()
        payload = success.data[self.NAMESPACE]
        payload["finish"] = (timezone.now() - datetime.timedelta(seconds=1)).isoformat()
        success.save()
        tel = models.Trigger.objects.get(id=self.trigger_json.id).telescope
        tel.is_complete(success)  # clock flip → COMPLETE (writes no log)
        self.assertEqual(success.status, models.Observation.Status.COMPLETE)
        self.assertEqual(success.logs.count(), 1)

        # … newer failed observation (must not win "recent successful")
        tel2 = models.Trigger.objects.get(id=self.trigger_xml.id).telescope
        tel2.reject = True
        tel2.save()
        self.create_notice(
            topic=self.trigger_xml.topics.first(),
            offset=1,
            payload=self.get_xml(event_id="evt-late-fail"),
        )
        failed = models.Observation.objects.order_by("-created").first()
        self.assertEqual(failed.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertLess(success.created, failed.created)

        self.client.force_login(self.user)
        for url in (
            reverse("home"),
            reverse("observations"),
            reverse("observationview", args=[failed.id]),
            reverse("observationview", args=[success.id]),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

        response = self.client.get(reverse("home"))
        self.assertEqual(response.context["recentsuccessfulobservation"].id, success.id)
        self.assertContains(response, "TestObservatory")


class RealTelescopeTest(BaseTestCase):
    """Pin the REAL MWA/ATCA integrations (with HTTP mocked at requests)."""

    def setUp(self):
        super().setUp()
        # EncryptedTextField reads the key from the environment on every use.
        key_patch = mock.patch.dict(
            os.environ, {"FIELD_ENCRYPTION_KEY": Fernet.generate_key().decode()}
        )
        key_patch.start()
        self.addCleanup(key_patch.stop)

    def _make_topic(self, name):
        return models.Topic.objects.create(name=name, stream=self.stream1, type="json")

    @staticmethod
    def _resp(text):
        resp = mock.MagicMock()
        resp.text = text
        resp.raise_for_status = mock.MagicMock()
        return resp

    def _make_mwa(self, trigger, threshold=5.0):
        mwa = MWACorrelator(
            trigger=trigger,
            projectid="C1",
            secure_key="MWA-SEKRIT-99",
            repointing_threshold=threshold,
            tileset=MWACorrelator.TileSet.P2_COMPACT,
            frequency="145,24",
            ra_path="$.ra",
            dec_path="$.dec",
        )
        mwa.save()
        return mwa

    def _make_trigger(self, topic, priority=1):
        trigger = models.Trigger.objects.create(
            name=f"Real Trigger on {topic.name}",
            user=self.user,
            priority=priority,
            expiry=10,
            eventid_path="$.id",
            time_path="$.trigger_time",
            active=True,
        )
        trigger.topics.set([topic])
        return trigger

    def _payload(self, event_id):
        # The JSON fixture already carries ra/dec keys (which the MWA/ATCA
        # selectors used here point at); get_json only swaps id/trigger_time.
        return self.get_json(event_id=event_id)

    def test_mwa_submit_fills_data_and_redacts(self):
        topic = self._make_topic("mwa-json")
        trigger = self._make_trigger(topic)
        self._make_mwa(trigger)

        with mock.patch(
            "telescopes.mwa.models.requests.get",
            return_value=self._resp('{"success": true}'),
        ) as get:
            self.create_notice(topic=topic, offset=1, payload=self._payload("evt-m"))

        # Every call site carries an explicit timeout (telescope-plan.md §7.13).
        self.assertEqual(get.call_args.kwargs["timeout"], 10)

        obs = models.Observation.objects.get()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_OK)
        payload = obs.data["mwa"]
        self.assert_close_pointings(payload["pointings"], [[71.82861, 77.5123739]])
        self.assertEqual(payload["configuration"], "Correlator")
        self.assertEqual(payload["freqspecs"], ["145,24"])
        self.assertTrue(
            datetime.datetime.fromisoformat(payload["finish"]) > timezone.now()
        )

        # The raw params carried the plaintext key; what is STORED is redacted.
        log = obs.logs.get()
        self.assertEqual(log.request["secure_key"], "HIDDEN")
        self.assertNotIn("MWA-SEKRIT-99", json.dumps(log.request))
        self.assertNotIn("MWA-SEKRIT-99", log.response)

    def test_mwa_rejection_and_bad_coords_and_timeout_convert(self):
        topic = self._make_topic("mwa-json2")
        trigger = self._make_trigger(topic)
        self._make_mwa(trigger)

        with mock.patch(
            "telescopes.mwa.models.requests.get",
            return_value=self._resp('{"success": false, "error": "busy"}'),
        ):
            self.create_notice(topic=topic, offset=1, payload=self._payload("evt-r"))
        obs = models.Observation.objects.get()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertIn("busy", obs.logs.get().response)

        # Invalid coords (no ra/dec in payload) → preparation failure text.
        bad_payload = json.loads(self.get_json(event_id="evt-bad"))
        bad_payload.pop("ra")
        bad_payload.pop("dec")
        with mock.patch("telescopes.mwa.models.requests.get"):
            self.create_notice(
                topic=topic, offset=2, payload=json.dumps(bad_payload).encode()
            )
        bad = models.Observation.objects.order_by("-created").first()
        self.assertEqual(bad.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertIn("RA,Dec", bad.logs.get().response)

        # A transport timeout converts to SUBMIT_FAILED — nothing raises.
        with mock.patch(
            "telescopes.mwa.models.requests.get",
            side_effect=requests.Timeout("timmed out"),
        ):
            self.create_notice(
                topic=topic, offset=3, payload=self._payload("evt-timeout")
            )
        timed = models.Observation.objects.order_by("-created").first()
        self.assertEqual(timed.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertIn("Timeout", timed.logs.get().response)

    def test_mwa_blocked_makes_no_http_call(self):
        topic = self._make_topic("mwa-json3")
        trigger = self._make_trigger(topic)
        self._make_mwa(trigger)

        with mock.patch(
            "telescopes.mwa.models.requests.get",
            return_value=self._resp('{"success": true}'),
        ) as get:
            self.create_notice(topic=topic, offset=1, payload=self._payload("evt-b1"))
            self.assertEqual(get.call_count, 1)

            # Different event, observatory occupied → BLOCKED, wire untouched.
            get.reset_mock()
            self.create_notice(topic=topic, offset=2, payload=self._payload("evt-b2"))
            get.assert_not_called()

        blocked = models.Observation.objects.order_by("-created").first()
        self.assertEqual(blocked.status, models.Observation.Status.BLOCKED)

    def test_gw_submit_dumps_buffer_update_does_not(self):
        topic = self._make_topic("gw-json")
        trigger = self._make_trigger(topic)
        gw = MWAGW(
            trigger=trigger,
            projectid="C1",
            repointing_threshold=1.0,
            frequency="70,1",
            skymap_path="$.id",
        )
        gw.save()
        coords = [SkyCoord(70, -20, unit="deg")] * 4

        with (
            mock.patch.object(MWAGW, "get_pointings", return_value=coords),
            mock.patch("telescopes.mwa.models.requests.get") as get,
        ):
            get.side_effect = [
                self._resp('{"dumped": true}'),
                self._resp('{"success": true}'),
            ]
            self.create_notice(
                topic=topic, offset=1, payload=self.get_json(event_id="evt-gw")
            )
            obs = models.Observation.objects.get()
            self.assertEqual(obs.status, models.Observation.Status.SUBMIT_OK)
            self.assertEqual(get.call_count, 2)  # buffer dump THEN the trigger
            self.assertIn("triggerbuffer", get.call_args_list[0].args[0])
            self.assertIn("triggervcs", get.call_args_list[1].args[0])
            self.assertIn("Buffer dump:", obs.logs.get().response)
            self.assertIn("dumped", obs.logs.get().response)
            self.assertEqual(get.call_args.kwargs["timeout"], 10)

            # Same-event update: a re-trigger only — never a buffer dump.
            payload = obs.data["mwa"]
            payload["pointings"] = [[10.0, 10.0]] * 4
            obs.save()
            get.reset_mock()
            get.side_effect = [self._resp('{"success": true}')]
            decision2 = models.Decision.objects.create(
                event=self.fresh_event(obs.event.id),
                source=models.Decision.Source.MANUAL,
            )
            decision2.process()

        obs.refresh_from_db()
        self.assertEqual(obs.status, models.Observation.Status.UPDATE_OK)
        self.assertEqual(get.call_count, 1)
        self.assertIn("triggervcs", get.call_args.args[0])
        self.assertNotIn("Buffer dump:", obs.logs.order_by("-created").first().response)

    def _make_atca(self, topic):
        trigger = self._make_trigger(topic)
        atca = ATCA(
            trigger=trigger,
            project_code="P1",
            authentication_token="ATCA-TOKEN-7",
            ra_path="$.ra",
            dec_path="$.dec",
            frequency_configuration="5550,100,100,200,200",
            maximum_lag=60,
            minimum_integration=1,
            maximum_integration=10,
            minimum_elevation=10,
            calibration_integration=1,
            calibration_gap=5,
        )
        atca.save()
        return trigger

    def test_atca_accept_fills_data_and_redacts(self):
        topic = self._make_topic("atca-json")
        self._make_atca(topic)

        with mock.patch(
            "telescopes.atca.models.requests.post",
            return_value=self._resp(
                '{"accepted": true, "requestId": "R1", "targetId": "T1"}'
            ),
        ) as post:
            self.create_notice(
                topic=topic, offset=1, payload=self.get_json(event_id="evt-a1")
            )

        self.assertEqual(post.call_args.kwargs["timeout"], 10)
        obs = models.Observation.objects.get()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_OK)
        data = obs.data["atca"]
        self.assertEqual(data["request_id"], "R1")
        self.assertEqual(data["target_id"], "T1")
        self.assert_close_pointings(data["pointings"], [[71.82861, 77.5123739]])
        # Stand-in clock: finish = acceptance + maximum_integration (lag = 0).
        finish = datetime.datetime.fromisoformat(data["finish"])
        self.assertAlmostEqual((finish - obs.created).total_seconds(), 600, delta=30)
        # The plaintext token never reaches the stored payloads.
        log = obs.logs.get()
        self.assertEqual(log.request["authToken"], "HIDDEN")
        self.assertNotIn("ATCA-TOKEN-7", json.dumps(log.request))
        self.assertNotIn("ATCA-TOKEN-7", log.response)

    def test_atca_update_is_honest_stub_failure(self):
        topic = self._make_topic("atca-json2")
        self._make_atca(topic)

        with mock.patch(
            "telescopes.atca.models.requests.post",
            return_value=self._resp(
                '{"accepted": true, "requestId": "R1", "targetId": "T1"}'
            ),
        ):
            self.create_notice(
                topic=topic, offset=1, payload=self.get_json(event_id="evt-a2")
            )
        obs = models.Observation.objects.get()

        # Same-event refinement → the stub's visible failure; the row stays live.
        decision2 = models.Decision.objects.create(
            event=self.fresh_event(obs.event.id),
            source=models.Decision.Source.MANUAL,
        )
        decision2.process()

        obs.refresh_from_db()
        self.assertEqual(obs.status, models.Observation.Status.UPDATE_FAILED)
        self.assertTrue(obs.is_live)
        second = obs.logs.order_by("-created").first()
        self.assertEqual(second.status, models.Observation.Status.UPDATE_FAILED)
        self.assertIn("modify_target", second.response)
        self.assertIsNone(second.request)

    def test_atca_cross_event_blocked_and_failure_shapes(self):
        topic = self._make_topic("atca-json3")
        self._make_atca(topic)

        with mock.patch(
            "telescopes.atca.models.requests.post",
            return_value=self._resp(
                '{"accepted": true, "requestId": "R1", "targetId": "T1"}'
            ),
        ) as post:
            self.create_notice(
                topic=topic, offset=1, payload=self.get_json(event_id="evt-a3")
            )
            obs = models.Observation.objects.get()
            post.reset_mock()
            # Different event while live → BLOCKED with no wire call at all.
            self.create_notice(
                topic=topic, offset=2, payload=self.get_json(event_id="evt-a4")
            )
            post.assert_not_called()
        blocked = models.Observation.objects.order_by("-created").first()
        self.assertEqual(blocked.status, models.Observation.Status.BLOCKED)

        # The live observation's window elapses (lazily, at next handling) …
        payload = obs.data["atca"]
        payload["finish"] = (timezone.now() - datetime.timedelta(minutes=1)).isoformat()
        obs.save()

        # … now a fresh filing attempt actually reaches the wire: an unaccepted
        # reply converts to SUBMIT_FAILED with the reason as text.
        with mock.patch(
            "telescopes.atca.models.requests.post",
            return_value=self._resp('{"accepted": false, "error": "no capacity"}'),
        ):
            self.create_notice(
                topic=topic, offset=3, payload=self.get_json(event_id="evt-a5")
            )
        rejected = models.Observation.objects.order_by("-created").first()
        self.assertEqual(rejected.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertIn("no capacity", rejected.logs.get().response)

    def test_atca_invalid_json_and_http_error_and_timeout_convert(self):
        topic = self._make_topic("atca-json4")
        self._make_atca(topic)

        with mock.patch(
            "telescopes.atca.models.requests.post",
            return_value=self._resp("<html>not json</html>"),
        ):
            self.create_notice(
                topic=topic, offset=1, payload=self.get_json(event_id="evt-a6")
            )
        obs = models.Observation.objects.order_by("-created").first()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertIn("invalid JSON", obs.logs.get().response)

        http_error = self._resp("{}")
        http_error.raise_for_status.side_effect = requests.HTTPError("500")
        with mock.patch(
            "telescopes.atca.models.requests.post", return_value=http_error
        ):
            self.create_notice(
                topic=topic, offset=2, payload=self.get_json(event_id="evt-a7")
            )
        obs = models.Observation.objects.order_by("-created").first()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_FAILED)

        with mock.patch(
            "telescopes.atca.models.requests.post",
            side_effect=requests.Timeout("timed out"),
        ):
            self.create_notice(
                topic=topic, offset=3, payload=self.get_json(event_id="evt-a8")
            )
        obs = models.Observation.objects.order_by("-created").first()
        self.assertEqual(obs.status, models.Observation.Status.SUBMIT_FAILED)


class LegacyMigrationTest(TestCase):
    """§2.7: the 0099 row transform maps legacy shapes onto the new model."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = get_user_model().objects.create_user(
            username="mig", email="mig@test.com", password="password"
        )
        cls.trigger = models.Trigger.objects.create(
            name="mig-trigger",
            user=cls.user,
            priority=1,
            expiry=10,
            eventid_path="$.id",
            time_path="$.trigger_time",
            active=True,
        )

    def _decision_for(self, eventid):
        event = models.Event.objects.create(trigger=self.trigger, eventid=eventid)
        return models.Decision.objects.create(
            event=event, source=models.Decision.Source.NOTICE
        )

    def _run(self, rows):
        with connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE tracet_observation_legacy (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    decision_id INTEGER, created TEXT, finish TEXT,
                    observatory TEXT, configuration TEXT, _pointings TEXT,
                    priority INTEGER, status TEXT, istest INTEGER, log TEXT
                )
                """
            )
            for row in rows:
                cursor.execute(
                    """
                    INSERT INTO tracet_observation_legacy
                        (decision_id, created, finish, observatory, configuration,
                         _pointings, priority, status, istest, log)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )
        # The transform reads legacy rows and writes the new tables itself.
        migration_0099.migrate_legacy_rows(None, SimpleNamespace(connection=connection))

    def test_legacy_shapes_map_to_new_rows(self):
        ok_decision = self._decision_for("evt-ok")
        fail_decision = self._decision_for("evt-fail")
        clash_decision = self._decision_for("evt-clash")

        old = "2026-01-01 00:00:00+00:00"
        self._run(
            [
                # api_ok row: finish in the past → COMPLETE with data payload
                (
                    ok_decision.id,
                    old,
                    "2026-01-02 00:00:00+00:00",
                    "TestObservatory",
                    "TestConfig",
                    "[[71.82861, 77.5123739]]",
                    1,
                    "api_ok",
                    0,
                    "legacy ok blob",
                ),
                # failure row → SUBMIT_FAILED, blob → log response
                (
                    fail_decision.id,
                    old,
                    None,
                    "TestObservatory",
                    "",
                    None,
                    1,
                    "api_failure",
                    0,
                    "legacy failure blob",
                ),
                # clash row → BLOCKED (decision carried to both FKs)
                (
                    clash_decision.id,
                    old,
                    None,
                    "TestObservatory",
                    "",
                    None,
                    1,
                    "clash",
                    1,
                    "legacy clash blob",
                ),
                # decision-less row → dropped (creator/event unknowable)
                (
                    None,
                    old,
                    None,
                    "TestObservatory",
                    "",
                    None,
                    1,
                    "api_ok",
                    0,
                    "orphan blob",
                ),
            ]
        )

        self.assertEqual(models.Observation.objects.count(), 3)

        ok = models.Observation.objects.get(decision=ok_decision)
        self.assertEqual(ok.status, models.Observation.Status.COMPLETE)
        self.assertEqual(
            ok.data["testobservatory"]["pointings"], [[71.82861, 77.5123739]]
        )
        self.assertEqual(ok.data["testobservatory"]["configuration"], "TestConfig")
        self.assertEqual(
            datetime.datetime.fromisoformat(ok.data["testobservatory"]["finish"]),
            datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc),
        )
        ok_log = ok.logs.get()
        self.assertEqual(ok_log.status, "complete")
        self.assertEqual(ok_log.decision, ok_decision)
        self.assertEqual(ok_log.response, "legacy ok blob")
        self.assertIsNone(ok_log.request)

        fail = models.Observation.objects.get(decision=fail_decision)
        self.assertEqual(fail.status, models.Observation.Status.SUBMIT_FAILED)
        self.assertEqual(fail.logs.get().response, "legacy failure blob")

        clash = models.Observation.objects.get(decision=clash_decision)
        self.assertEqual(clash.status, models.Observation.Status.BLOCKED)
        self.assertEqual(clash.data, {})
        clash_log = clash.logs.get()
        self.assertEqual(clash_log.status, "blocked")
        self.assertEqual(clash_log.response, "legacy clash blob")
        self.assertTrue(clash.istest)
