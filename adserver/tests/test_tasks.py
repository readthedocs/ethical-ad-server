import datetime
from decimal import Decimal

from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from django_dynamic_fixture import get
from django_slack.utils import get_backend

from ..constants import HOUSE_CAMPAIGN
from ..constants import PUBLISHER_HOUSE_CAMPAIGN
from ..models import AdImpression
from ..models import Advertisement
from ..models import AdvertiserImpression
from ..models import Campaign
from ..models import DomainImpression
from ..models import Flight
from ..models import GeoImpression
from ..models import KeywordImpression
from ..models import Offer
from ..models import PlacementImpression
from ..models import Publisher
from ..models import PublisherImpression
from ..models import PublisherPaidImpression
from ..models import RegionImpression
from ..models import RegionTopicImpression
from ..models import UpliftImpression
from ..tasks import calculate_ad_ctrs
from ..tasks import calculate_publisher_ctrs
from ..tasks import daily_update_advertisers
from ..tasks import daily_update_domains
from ..tasks import daily_update_fixed_revenue
from ..tasks import daily_update_geos
from ..tasks import daily_update_impressions
from ..tasks import daily_update_keywords
from ..tasks import daily_update_placements
from ..tasks import daily_update_publishers
from ..tasks import daily_update_regiontopic
from ..tasks import daily_update_uplift
from ..tasks import disable_inactive_publishers
from ..tasks import notify_of_autorenewing_flights
from ..tasks import notify_of_completed_flights
from ..tasks import notify_of_daily_traffic_spikes
from ..tasks import notify_of_first_flight_launched
from ..tasks import notify_of_publisher_changes
from ..tasks import refresh_flight_denormalized_totals
from ..tasks import remove_old_client_ids
from ..tasks import remove_old_report_data
from ..tasks import update_previous_day_reports
from ..utils import get_ad_day
from .common import BaseAdModelsTestCase


class TasksTest(BaseAdModelsTestCase):
    def test_remove_client_ids(self):
        request = self.factory.get("/")
        request.user = AnonymousUser()

        offer_dict = self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type.slug,
            div_id="foo",
            keywords=None,
        )
        offer = Offer.objects.filter(pk=offer_dict["nonce"]).first()
        self.assertIsNotNone(offer)
        self.assertIsNotNone(offer.client_id)

        remove_old_client_ids()

        # Shouldn't remove the offer's client_id since it is "recent"
        offer.refresh_from_db()
        self.assertIsNotNone(offer.client_id)

        # Set the time back on the offer and the client_id should be blanked out
        offer.date = offer.date - datetime.timedelta(days=100)
        offer.save()
        remove_old_client_ids()

        # Offer's client_id is nulled out
        offer.refresh_from_db()
        self.assertIsNone(offer.client_id)

    def test_calculate_publisher_ctrs(self):
        self.publisher.allow_paid_campaigns = True
        self.publisher.save()

        calculate_publisher_ctrs()

        self.publisher.refresh_from_db()
        self.assertEqual(self.publisher.sampled_ctr, 0.0)

        # Add some views and clicks
        get(Offer, advertisement=self.ad1, publisher=self.publisher, viewed=True)
        get(Offer, advertisement=self.ad1, publisher=self.publisher, viewed=True)
        get(Offer, advertisement=self.ad1, publisher=self.publisher, viewed=True)
        get(Offer, advertisement=self.ad1, publisher=self.publisher, viewed=True)
        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            viewed=True,
            clicked=True,
        )

        daily_update_impressions()
        calculate_publisher_ctrs()

        self.publisher.refresh_from_db()
        self.assertEqual(self.publisher.sampled_ctr, 20)

    def test_calculate_ad_ctrs(self):
        calculate_ad_ctrs(min_views=0)

        self.ad1.refresh_from_db()
        self.assertAlmostEqual(self.ad1.sampled_ctr, 0.0)

        # Ad1: 9+1 views, 1 click
        for _ in range(9):
            get(Offer, advertisement=self.ad1, publisher=self.publisher, viewed=True)
        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            viewed=True,
            clicked=True,
        )

        # Ad2: 5+2 views, 2 clicks
        for _ in range(5):
            get(Offer, advertisement=self.ad2, publisher=self.publisher, viewed=True)
        for _ in range(2):
            get(
                Offer,
                advertisement=self.ad2,
                publisher=self.publisher,
                viewed=True,
                clicked=True,
            )

        daily_update_impressions()
        calculate_ad_ctrs(min_views=0)

        self.ad1.refresh_from_db()
        self.ad2.refresh_from_db()

        self.assertAlmostEqual(self.ad1.sampled_ctr, 100 * (1 / 10))
        self.assertAlmostEqual(self.ad2.sampled_ctr, 100 * (2 / 7))

    def _create_flight_totals_data(self):
        """Record delivery on the paid flight and on a new publisher house flight."""
        house_campaign = get(
            Campaign,
            advertiser=self.advertiser,
            campaign_type=PUBLISHER_HOUSE_CAMPAIGN,
        )
        house_flight = get(
            Flight,
            live=True,
            campaign=house_campaign,
            sold_impressions=10_000,
            cpm=0,
            start_date=get_ad_day().date(),
            end_date=get_ad_day().date() + datetime.timedelta(days=30),
            targeting_parameters={},
        )
        house_ad = get(Advertisement, live=True, image=None, flight=house_flight)

        get(
            AdImpression,
            advertisement=self.ad1,
            publisher=self.publisher,
            date=get_ad_day(),
            views=20,
            clicks=2,
        )
        get(
            AdImpression,
            advertisement=house_ad,
            publisher=self.publisher,
            date=get_ad_day(),
            views=30,
            clicks=3,
        )

        return house_flight

    def test_refresh_flight_denormalized_totals(self):
        house_flight = self._create_flight_totals_data()

        refresh_flight_denormalized_totals()

        self.flight.refresh_from_db()
        self.assertEqual(self.flight.total_views, 20)
        self.assertEqual(self.flight.total_clicks, 2)

        # Publisher house flights are skipped by default
        house_flight.refresh_from_db()
        self.assertEqual(house_flight.total_views, 0)
        self.assertEqual(house_flight.total_clicks, 0)

    @override_settings(ADSERVER_COUNT_PUBLISHER_HOUSE_DELIVERY=True)
    def test_refresh_flight_denormalized_totals_publisher_house(self):
        house_flight = self._create_flight_totals_data()

        refresh_flight_denormalized_totals()

        self.flight.refresh_from_db()
        self.assertEqual(self.flight.total_views, 20)
        self.assertEqual(self.flight.total_clicks, 2)

        house_flight.refresh_from_db()
        self.assertEqual(house_flight.total_views, 30)
        self.assertEqual(house_flight.total_clicks, 3)

    @override_settings(
        # Use the memory email backend instead of front for testing
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONT_ENABLED=True,
    )
    def test_notify_of_flights_launched(self):
        # Ensure there's a recipient for a wrapup email
        self.staff_user.advertisers.add(self.advertiser)

        notify_of_first_flight_launched()

        # Shouldn't be any flight launched messages
        self.assertEqual(len(mail.outbox), 0)

        self.flight.start_date = get_ad_day().date() - datetime.timedelta(days=1)
        self.flight.save()

        notify_of_first_flight_launched()

        # Should be one email for the flight that launched 'yesterday' now
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(
            mail.outbox[0].subject.startswith("Advertising campaign launched")
        )

    @override_settings(
        # Use the memory email backend instead of front for testing
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONT_ENABLED=True,
    )
    def test_notify_of_autorenewing_flights(self):
        # Ensure there's a recipient for a wrapup email
        self.staff_user.advertisers.add(self.advertiser)

        notify_of_autorenewing_flights()

        # Shouldn't be any completed flight messages
        self.assertEqual(len(mail.outbox), 0)

        # Set up flight to be 0% complete and auto renewing
        self.flight.start_date = get_ad_day().date()
        self.flight.end_date = get_ad_day().date() + datetime.timedelta(days=10)
        self.flight.auto_renew = True
        self.flight.sold_clicks = 100
        self.flight.cpc = 1.0
        self.flight.total_clicks = 0
        self.flight.save()

        # It is 0% complete, so no email should be sent
        notify_of_autorenewing_flights()
        self.assertEqual(len(mail.outbox), 0)
        self.flight.refresh_from_db()
        self.assertFalse(self.flight.auto_renew_notified)

        # Move the start date back so it is 90% complete (9 days of 10 days elapsed)
        self.flight.start_date = get_ad_day().date() - datetime.timedelta(days=9)
        self.flight.end_date = get_ad_day().date() + datetime.timedelta(days=1)
        self.flight.total_clicks = 90
        self.flight.save()

        notify_of_autorenewing_flights()

        # Should be one email for the auto-renewing flight now
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(
            mail.outbox[0].subject.startswith("Advertising flight renewing")
        )
        self.flight.refresh_from_db()
        self.assertTrue(self.flight.auto_renew_notified)

        # Calling again shouldn't send another email because auto_renew_notified is now True
        notify_of_autorenewing_flights()
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(
        # Use the memory email backend instead of front for testing
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONT_ENABLED=True,
    )
    def test_notify_completed_flights(self):
        # Ensure there's a recipient for a wrapup email
        self.staff_user.advertisers.add(self.advertiser)

        backend = get_backend()
        backend.reset_messages()

        notify_of_completed_flights()
        messages = backend.retrieve_messages()

        # Shouldn't be any completed flight messages
        self.assertEqual(len(messages), 0)
        self.assertEqual(len(mail.outbox), 0)

        # "Complete" the flight
        self.flight.sold_clicks = 1
        self.flight.total_views = 1
        self.flight.total_clicks = 1
        self.flight.save()
        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            viewed=True,
            clicked=True,
        )
        daily_update_impressions()

        backend.reset_messages()
        notify_of_completed_flights()

        # Should be one message for the completed flight now
        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith("Advertising flight wrapup"))

        # Flight should no longer be live
        self.flight.refresh_from_db()
        self.assertFalse(self.flight.live)

    @override_settings(
        # Use the memory email backend instead of front for testing
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONT_ENABLED=True,
    )
    def test_notify_completed_flights_hard_stop(self):
        # Ensure there's a recipient for a wrapup email
        self.staff_user.advertisers.add(self.advertiser)

        backend = get_backend()
        backend.reset_messages()

        notify_of_completed_flights()
        messages = backend.retrieve_messages()

        # Shouldn't be any completed flight messages
        self.assertEqual(len(messages), 0)
        self.assertEqual(len(mail.outbox), 0)

        # Set this flight to hard stop
        self.flight.sold_clicks = 100
        self.flight.total_views = 1_000
        self.flight.total_clicks = 50
        self.flight.hard_stop = True
        self.flight.start_date = timezone.now() - datetime.timedelta(days=31)
        self.flight.end_date = timezone.now() - datetime.timedelta(days=1)
        self.flight.save()

        # This should hard stop the flight
        notify_of_completed_flights()
        self.flight.refresh_from_db()

        # Flight should no longer be live
        self.assertFalse(self.flight.live)

        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 1)
        self.assertTrue(
            "was hard stopped. There was $100.00 value remaining" in messages[0]["text"]
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith("Advertising flight wrapup"))

    def test_notify_completed_flights_takeover(self):
        # Takeover flights don't complete based on clicks/views sold
        self.flight.takeover = True
        self.flight.sold_clicks = 0
        self.flight.sold_impressions = 0
        self.flight.total_views = 1_000
        self.flight.total_clicks = 10
        self.flight.start_date = timezone.now() - datetime.timedelta(days=5)
        self.flight.end_date = timezone.now() + datetime.timedelta(days=5)
        self.flight.save()
        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            viewed=True,
            clicked=True,
        )
        daily_update_impressions()

        notify_of_completed_flights()
        self.flight.refresh_from_db()
        self.assertTrue(self.flight.live)

        # Takeover flights always stop after their end date, even without hard stop
        self.assertFalse(self.flight.hard_stop)
        self.flight.end_date = timezone.now() - datetime.timedelta(days=1)
        self.flight.save()

        notify_of_completed_flights()
        self.flight.refresh_from_db()
        self.assertFalse(self.flight.live)

    def test_notify_completed_flights_fixed_price_and_autorenew(self):
        # Fixed-price flights don't complete early on 0 sold clicks/views,
        # always stop after end_date, and preserve fixed_price/takeover on auto-renew
        self.flight.takeover = True
        self.flight.hard_stop = True
        self.flight.cpc = 0
        self.flight.cpm = 0
        self.flight.fixed_price = Decimal("700.00")
        self.flight.sold_clicks = 0
        self.flight.sold_impressions = 0
        self.flight.auto_renew = True
        self.flight.start_date = timezone.now().date() - datetime.timedelta(days=6)
        self.flight.end_date = timezone.now().date() + datetime.timedelta(days=1)
        self.flight.save()

        notify_of_completed_flights()
        self.flight.refresh_from_db()
        self.assertTrue(self.flight.live)

        self.flight.end_date = timezone.now().date() - datetime.timedelta(days=1)
        self.flight.save()

        notify_of_completed_flights()
        self.flight.refresh_from_db()
        self.assertFalse(self.flight.live)

        renewed = Flight.objects.exclude(pk=self.flight.pk).first()
        self.assertIsNotNone(renewed)
        self.assertTrue(renewed.takeover)
        self.assertTrue(renewed.hard_stop)
        self.assertEqual(renewed.fixed_price, Decimal("700.00"))

    @override_settings(
        # Use the memory email backend instead of front for testing
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONT_ENABLED=True,
    )
    def test_notify_completed_flights_autorenew(self):
        # Ensure there's a recipient for a wrapup email
        self.staff_user.advertisers.add(self.advertiser)

        backend = get_backend()
        backend.reset_messages()

        notify_of_completed_flights()
        messages = backend.retrieve_messages()

        # Shouldn't be any completed flight messages
        self.assertEqual(len(messages), 0)
        self.assertEqual(len(mail.outbox), 0)

        # Set this flight to complete and renew
        self.flight.auto_renew = True
        self.flight.sold_clicks = 100
        self.flight.total_views = 1_000
        self.flight.total_clicks = 100
        self.flight.hard_stop = True
        self.flight.start_date = timezone.now() - datetime.timedelta(days=31)
        self.flight.end_date = timezone.now() - datetime.timedelta(days=1)
        self.flight.save()

        # Should be just the 1 active flight
        self.assertEqual(Flight.objects.filter(live=True).count(), 1)

        # This should stop and renew the flight
        notify_of_completed_flights()
        self.flight.refresh_from_db()

        # Flight should no longer be live
        # but the renewed flight is active
        self.assertFalse(self.flight.live)
        self.assertEqual(Flight.objects.filter(live=True).count(), 1)

        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 2)
        self.assertTrue("was automatically renewed as" in messages[1]["text"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith("Advertising flight wrapup"))

    def test_notify_of_publisher_changes(self):
        # Publisher changes only apply to paid campaigns
        self.publisher.allow_paid_campaigns = True
        self.publisher.save()

        backend = get_backend()
        backend.reset_messages()

        notify_of_publisher_changes()
        messages = backend.retrieve_messages()

        # Shouldn't be any publisher changes yet
        self.assertEqual(len(messages), 0)

        # Add some views and clicks
        for _ in range(50):
            get(Offer, advertisement=self.ad1, publisher=self.publisher, viewed=True)
        for _ in range(5):
            offer = get(
                Offer,
                advertisement=self.ad1,
                publisher=self.publisher,
                viewed=True,
                clicked=True,
            )

        # Add some impressions from a week ago
        eight_days_ago = offer.date - datetime.timedelta(days=8)
        for _ in range(100):
            get(
                Offer,
                advertisement=self.ad1,
                publisher=self.publisher,
                date=eight_days_ago,
                viewed=True,
            )
        for _ in range(35):
            get(
                Offer,
                advertisement=self.ad1,
                publisher=self.publisher,
                date=eight_days_ago,
                viewed=True,
                clicked=True,
            )

        daily_update_impressions()
        daily_update_impressions(eight_days_ago)

        # Ensure the ad impressions (used in the reports) are generated
        self.assertTrue(AdImpression.objects.filter(publisher=self.publisher).exists())

        backend.reset_messages()
        notify_of_publisher_changes(min_views=100)

        # Should be 1 message: one for revenue
        # Ads are $2 CPC ($10 last week vs $70 the previous week = $60 revenue diff)
        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 1, messages)
        self.assertTrue(
            '"revenue" was 10 last week and 70 the previous week (-85.71%)'
            in messages[0]["text"],
            messages[0]["text"],
        )

        backend.reset_messages()

        # No messages because it's below the minimum views
        notify_of_publisher_changes(min_views=1000)
        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 0)

        # No messages because the revenue change ($60) is below the dollar threshold
        notify_of_publisher_changes(min_views=100, min_revenue_diff=100)
        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 0)

    def test_notify_of_daily_traffic_spikes(self):
        # Publisher changes only apply to paid campaigns
        self.publisher.allow_paid_campaigns = True
        self.publisher.save()

        backend = get_backend()
        backend.reset_messages()

        notify_of_daily_traffic_spikes()
        messages = backend.retrieve_messages()

        # Shouldn't be any traffic spikes yet
        self.assertEqual(len(messages), 0)

        yesterday = get_ad_day() - datetime.timedelta(days=1)
        day_before = yesterday - datetime.timedelta(days=1)

        # Add 100 views to yesterday, 6 of them clicked ($2 CPC = $12 revenue)
        for i in range(100):
            get(
                Offer,
                advertisement=self.ad1,
                publisher=self.publisher,
                date=yesterday,
                viewed=True,
                clicked=i < 6,
            )

        # Add 10 views to the day before
        for _ in range(1):
            get(
                Offer,
                advertisement=self.ad1,
                publisher=self.publisher,
                date=day_before,
                viewed=True,
            )

        daily_update_impressions(yesterday)
        daily_update_impressions(day_before)

        backend.reset_messages()
        # Use smaller min_views for test speed, difference threshold of 2.0 (200% increase)
        notify_of_daily_traffic_spikes(min_views=100)

        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 1, messages)
        self.assertTrue(
            '"views" was 100 yesterday and 1 the previous day (+9900.00%)'
            in messages[0]["text"],
            messages[0]["text"],
        )

        backend.reset_messages()

        # No messages because it's below the minimum views
        notify_of_daily_traffic_spikes(min_views=1000)
        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 0)

        # No messages because the revenue change ($12) is below the dollar threshold
        notify_of_daily_traffic_spikes(min_views=100, min_revenue_diff=20)
        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 0)

    @override_settings(
        # Use the memory email backend instead of front for testing
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONT_ENABLED=True,
    )
    def test_disable_inactive_publishers(self):
        # Ensure there's a recipient for the email
        self.staff_user.publishers.add(self.publisher)

        backend = get_backend()
        backend.reset_messages()

        disable_inactive_publishers()
        messages = backend.retrieve_messages()

        # The publisher has not hit the threshold
        self.assertEqual(len(messages), 0)
        self.assertEqual(len(mail.outbox), 0)

        # Set this publisher up to be inactive
        self.publisher.allow_paid_campaigns = True
        self.publisher.created = timezone.now() - datetime.timedelta(days=100)
        self.publisher.save()

        disable_inactive_publishers(dry_run=True)
        self.publisher.refresh_from_db()
        self.assertTrue(self.publisher.allow_paid_campaigns)

        # Still nothing due to dry-run
        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 0)
        self.assertEqual(len(mail.outbox), 0)

        # Actually disable the publishers
        disable_inactive_publishers()
        self.publisher.refresh_from_db()
        self.assertFalse(self.publisher.allow_paid_campaigns)

        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(mail.outbox), 1)


class AggregationTaskTests(BaseAdModelsTestCase):
    def setUp(self):
        super().setUp()

        # Keyword Aggregation requires some targeting
        self.flight.targeting_parameters = {
            "include_keywords": ["backend", "security"],
        }
        self.flight.save()

        # Required for placement impression aggregation
        self.publisher.record_placements = True
        self.publisher.save()

        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            country="CA",
            viewed=False,
            keywords=["backend"],
            div_id="id_1",
            ad_type_slug=self.text_ad_type.slug,
            domain="example.com",
        )
        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            country="CA",
            viewed=True,
            view_time=6,
            keywords=["backend"],
            div_id="id_1",
            ad_type_slug=self.text_ad_type.slug,
            domain="example.com",
        )
        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            country="CA",
            viewed=True,
            view_time=6,
            clicked=True,
            uplifted=True,
            keywords=["backend"],
            div_id="id_1",
            ad_type_slug=self.text_ad_type.slug,
            domain="example.com",
        )
        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            country="MX",
            viewed=True,
            view_time=4,
            keywords=["backend"],
            div_id="id_2",
            ad_type_slug=self.text_ad_type.slug,
            domain="sub.example.com",
        )
        get(
            Offer,
            advertisement=self.ad2,
            publisher=self.publisher,
            country="MX",
            viewed=True,
            view_time=4,
            uplifted=True,
            keywords=["security"],
            div_id="id_2",
            ad_type_slug=self.text_ad_type.slug,
            domain="example.com",
        )
        get(
            Offer,
            advertisement=self.ad2,
            publisher=self.publisher,
            country="MX",
            viewed=True,
            view_time=4,
            uplifted=True,
            keywords=["security"],
            div_id="id_2",
            ad_type_slug=self.text_ad_type.slug,
            domain="sub.example.com",
        )

    def test_daily_update_impressions(self):
        # Ad1 - offered/decision=4, views=3, clicks=1
        # Ad2 - offered/decisions=2, views=2, clicks=0
        daily_update_impressions()

        # Verify that the aggregation task worked correctly
        ai1 = AdImpression.objects.filter(
            publisher=self.publisher, advertisement=self.ad1
        ).first()
        self.assertIsNotNone(ai1)
        self.assertEqual(ai1.offers, 4)
        self.assertEqual(ai1.views, 3)
        self.assertEqual(ai1.clicks, 1)
        self.assertEqual(ai1.view_time, 16)

        ai2 = AdImpression.objects.filter(
            publisher=self.publisher, advertisement=self.ad2
        ).first()
        self.assertIsNotNone(ai2)
        self.assertEqual(ai2.offers, 2)
        self.assertEqual(ai2.views, 2)
        self.assertEqual(ai2.clicks, 0)
        self.assertEqual(ai2.view_time, 8)

    def test_daily_update_advertiser_impressions(self):
        # Advertiser1 - offered/decision=6, views=5, clicks=1, spend=$2
        daily_update_impressions()
        daily_update_advertisers()

        # Verify that the aggregation task worked correctly
        ai = AdvertiserImpression.objects.filter(advertiser=self.advertiser).first()
        self.assertIsNotNone(ai)
        self.assertEqual(ai.decisions, 6)
        self.assertEqual(ai.offers, 6)
        self.assertEqual(ai.views, 5)
        self.assertEqual(ai.clicks, 1)
        self.assertAlmostEqual(float(ai.spend), 2.0)

    def test_daily_update_publisher_impressions(self):
        # Add a null offer (a decision that didn't result in an ad) in there
        get(
            Offer,
            advertisement=None,
            publisher=self.publisher,
            country="MX",
            viewed=False,
            view_time=None,
            keywords=["backend"],
            div_id="id_2",
            ad_type_slug=self.text_ad_type.slug,
        )

        # Publisher - offers=6, decisions=7, views=5, clicks=1, revenue=$2
        daily_update_impressions()
        daily_update_publishers()

        # Verify that the aggregation task worked correctly
        pi = PublisherImpression.objects.filter(publisher=self.publisher).first()
        self.assertIsNotNone(pi)
        self.assertEqual(pi.decisions, 7)
        self.assertEqual(pi.offers, 6)
        self.assertEqual(pi.views, 5)
        self.assertEqual(pi.clicks, 1)
        self.assertAlmostEqual(float(pi.revenue), 2.0)

        pi = PublisherPaidImpression.objects.filter(publisher=self.publisher).first()
        self.assertIsNotNone(pi)
        # The null offer isn't "paid" since there's no ad associated
        self.assertEqual(pi.decisions, 6)
        self.assertEqual(pi.offers, 6)
        self.assertEqual(pi.views, 5)
        self.assertEqual(pi.clicks, 1)
        self.assertAlmostEqual(float(pi.revenue), 2.0)

    def test_daily_update_no_paid_impressions(self):
        # Switch this to unpaid
        self.flight.cpc = 0
        self.flight.save()
        self.campaign.campaign_type = HOUSE_CAMPAIGN
        self.campaign.save()

        daily_update_impressions()
        daily_update_publishers()

        pi = PublisherImpression.objects.filter(publisher=self.publisher).first()
        self.assertIsNotNone(pi)

        pi = PublisherPaidImpression.objects.filter(publisher=self.publisher).first()
        self.assertIsNone(pi)

    def test_daily_update_keywords(self):
        # Ad1 - offered/decision=4, views=3, clicks=1
        # Ad2 - offered/decisions=2, views=2, clicks=0
        daily_update_keywords()

        # Verify that the aggregation task worked correctly
        ki_ad1 = KeywordImpression.objects.filter(
            keyword="backend", publisher=self.publisher, advertisement=self.ad1
        ).first()
        self.assertIsNotNone(ki_ad1)
        self.assertEqual(ki_ad1.offers, 4)
        self.assertEqual(ki_ad1.views, 3)
        self.assertEqual(ki_ad1.clicks, 1)

        ki_ad2 = KeywordImpression.objects.filter(
            keyword="security", publisher=self.publisher, advertisement=self.ad2
        ).first()
        self.assertIsNotNone(ki_ad2)
        self.assertEqual(ki_ad2.offers, 2)
        self.assertEqual(ki_ad2.views, 2)
        self.assertEqual(ki_ad2.clicks, 0)

        # Check with topics instead of keyword targeting
        self.flight.targeting_parameters = {
            # Should give same results for ad1, nothing for ad2
            "include_topics": ["backend-web"],
        }
        self.flight.save()

        # Ad1 - offered/decision=4, views=3, clicks=1
        # Ad2 - offered/decisions=2, views=2, clicks=0
        daily_update_keywords()

        ki_ad1 = KeywordImpression.objects.filter(
            keyword="backend", publisher=self.publisher, advertisement=self.ad1
        ).first()
        self.assertIsNotNone(ki_ad1)
        self.assertEqual(ki_ad1.offers, 4)
        self.assertEqual(ki_ad1.views, 3)
        self.assertEqual(ki_ad1.clicks, 1)

        ki_ad2 = KeywordImpression.objects.filter(
            keyword="security", publisher=self.publisher, advertisement=self.ad2
        ).first()
        self.assertIsNone(ki_ad2)

    def test_daily_update_geos(self):
        # Ad1/CA - offered/decision=3, views=2, clicks=1
        # Ad1/MX - offered/decision=1, views=1, clicks=0
        # Ad2/MX - offered/decisions=2, views=2, clicks=0
        daily_update_geos()

        # Verify that the aggregation task worked correctly
        geo_ad1_ca = GeoImpression.objects.filter(
            country="CA", publisher=self.publisher, advertisement=self.ad1
        ).first()
        self.assertIsNotNone(geo_ad1_ca)
        self.assertEqual(geo_ad1_ca.offers, 3)
        self.assertEqual(geo_ad1_ca.views, 2)
        self.assertEqual(geo_ad1_ca.clicks, 1)

        geo_ad1_mx = GeoImpression.objects.filter(
            country="MX", publisher=self.publisher, advertisement=self.ad1
        ).first()
        self.assertIsNotNone(geo_ad1_mx)
        self.assertEqual(geo_ad1_mx.offers, 1)
        self.assertEqual(geo_ad1_mx.views, 1)
        self.assertEqual(geo_ad1_mx.clicks, 0)

        geo_ad2_mx = GeoImpression.objects.filter(
            country="MX", publisher=self.publisher, advertisement=self.ad2
        ).first()
        self.assertIsNotNone(geo_ad2_mx)
        self.assertEqual(geo_ad2_mx.offers, 2)
        self.assertEqual(geo_ad2_mx.views, 2)
        self.assertEqual(geo_ad2_mx.clicks, 0)

        reg_na_ad1 = RegionImpression.objects.filter(
            region="us-ca", publisher=self.publisher, advertisement=self.ad1
        ).first()
        self.assertIsNotNone(reg_na_ad1)
        self.assertEqual(reg_na_ad1.offers, 3)
        self.assertEqual(reg_na_ad1.views, 2)
        self.assertEqual(reg_na_ad1.clicks, 1)

        reg_latam_ad1 = RegionImpression.objects.filter(
            region="latin-america", publisher=self.publisher, advertisement=self.ad1
        ).first()
        self.assertIsNotNone(reg_latam_ad1)
        self.assertEqual(reg_latam_ad1.offers, 1)
        self.assertEqual(reg_latam_ad1.views, 1)
        self.assertEqual(reg_latam_ad1.clicks, 0)

        reg_latam_ad2 = RegionImpression.objects.filter(
            region="latin-america", publisher=self.publisher, advertisement=self.ad2
        ).first()
        self.assertIsNotNone(reg_latam_ad2)
        self.assertEqual(reg_latam_ad2.offers, 2)
        self.assertEqual(reg_latam_ad2.views, 2)
        self.assertEqual(reg_latam_ad2.clicks, 0)

    def test_daily_update_regiontopic(self):
        # Ad1/backend/CA - offered/decision=3, views=2, clicks=1
        # Ad1/backend/MX - offered/decision=1, views=1, clicks=0
        # Ad2/security/MX - offered/decisions=2, views=2, clicks=0
        daily_update_regiontopic()

        na_backend_ad1 = RegionTopicImpression.objects.filter(
            region="us-ca", topic="backend-web", advertisement=self.ad1
        ).first()
        self.assertIsNotNone(na_backend_ad1)
        self.assertEqual(na_backend_ad1.offers, 3)
        self.assertEqual(na_backend_ad1.views, 2)
        self.assertEqual(na_backend_ad1.clicks, 1)

        latam_backend_ad1 = RegionTopicImpression.objects.filter(
            region="latin-america", topic="backend-web", advertisement=self.ad1
        ).first()
        self.assertIsNotNone(latam_backend_ad1)
        self.assertEqual(latam_backend_ad1.offers, 1)
        self.assertEqual(latam_backend_ad1.views, 1)
        self.assertEqual(latam_backend_ad1.clicks, 0)

        latam_security_ad2 = RegionTopicImpression.objects.filter(
            region="latin-america", topic="security-privacy", advertisement=self.ad2
        ).first()
        self.assertIsNotNone(latam_security_ad2)
        self.assertEqual(latam_security_ad2.offers, 2)
        self.assertEqual(latam_security_ad2.views, 2)
        self.assertEqual(latam_security_ad2.clicks, 0)

    def test_daily_update_uplift(self):
        # Ad1 - offered/decision=1, views=1, clicks=1
        # Ad2 - offered/decisions=2, views=2, clicks=0
        daily_update_uplift()

        uplift1 = UpliftImpression.objects.filter(advertisement=self.ad1).first()
        self.assertIsNotNone(uplift1)
        self.assertEqual(uplift1.offers, 1)
        self.assertEqual(uplift1.views, 1)
        self.assertEqual(uplift1.clicks, 1)

        uplift2 = UpliftImpression.objects.filter(advertisement=self.ad2).first()
        self.assertIsNotNone(uplift2)
        self.assertEqual(uplift2.offers, 2)
        self.assertEqual(uplift2.views, 2)
        self.assertEqual(uplift2.clicks, 0)

    def test_daily_update_domains(self):
        daily_update_domains()

        imp1 = DomainImpression.objects.filter(
            advertisement=self.ad1, domain="example.com"
        ).first()
        self.assertIsNotNone(imp1)
        self.assertEqual(imp1.offers, 3)
        self.assertEqual(imp1.views, 2)
        self.assertEqual(imp1.clicks, 1)

        imp2 = DomainImpression.objects.filter(
            advertisement=self.ad2, domain="sub.example.com"
        ).first()
        self.assertIsNotNone(imp2)
        self.assertEqual(imp2.offers, 1)
        self.assertEqual(imp2.views, 1)
        self.assertEqual(imp2.clicks, 0)

    def test_daily_update_placements(self):
        # Ad1/id_1 - offered/decision=3, views=2, clicks=1
        # Ad1/id_2 - offered/decisions=1, views=1, clicks=0
        # Ad2/id_2 - offered/decisions=2, views=2, clicks=0
        daily_update_placements()

        pi1_ad1 = PlacementImpression.objects.filter(
            advertisement=self.ad1, div_id="id_1"
        ).first()
        self.assertIsNotNone(pi1_ad1)
        self.assertEqual(pi1_ad1.offers, 3)
        self.assertEqual(pi1_ad1.views, 2)
        self.assertEqual(pi1_ad1.clicks, 1)

        pi2_ad1 = PlacementImpression.objects.filter(
            advertisement=self.ad1, div_id="id_2"
        ).first()
        self.assertIsNotNone(pi2_ad1)
        self.assertEqual(pi2_ad1.offers, 1)
        self.assertEqual(pi2_ad1.views, 1)
        self.assertEqual(pi2_ad1.clicks, 0)

        pi2_ad2 = PlacementImpression.objects.filter(
            advertisement=self.ad2, div_id="id_2"
        ).first()
        self.assertIsNotNone(pi2_ad2)
        self.assertEqual(pi2_ad2.offers, 2)
        self.assertEqual(pi2_ad2.views, 2)
        self.assertEqual(pi2_ad2.clicks, 0)

    def test_remove_old_report_data(self):
        # Add a very old offer
        old_date = timezone.now() - datetime.timedelta(days=370)
        get(
            Offer,
            advertisement=self.ad1,
            publisher=self.publisher,
            country="CA",
            viewed=True,
            view_time=6,
            clicked=True,
            keywords=["backend"],
            div_id="id_1",
            ad_type_slug=self.text_ad_type.slug,
            date=old_date,
        )

        # Run aggregations both for today and the very old day
        update_previous_day_reports(timezone.now())
        update_previous_day_reports(old_date)

        # Check that the aggregations match
        impression_old = RegionTopicImpression.objects.filter(
            region="us-ca",
            topic="backend-web",
            advertisement=self.ad1,
            date=old_date.date(),
        ).first()
        self.assertIsNotNone(impression_old)
        self.assertEqual(impression_old.offers, 1)
        self.assertEqual(impression_old.views, 1)
        self.assertEqual(impression_old.clicks, 1)

        # Remove old aggregation data and verify they are gone
        remove_old_report_data()
        self.assertFalse(
            RegionTopicImpression.objects.filter(
                region="us-ca",
                topic="backend-web",
                advertisement=self.ad1,
                date=old_date.date(),
            ).exists()
        )

        # Newer aggregation data are still there
        impression_new = RegionTopicImpression.objects.filter(
            region="us-ca",
            topic="backend-web",
            advertisement=self.ad1,
            date=timezone.now(),
        ).first()
        self.assertIsNotNone(impression_new)
        self.assertEqual(impression_new.offers, 3)
        self.assertEqual(impression_new.views, 2)
        self.assertEqual(impression_new.clicks, 1)

    def test_traffic_fill(self):
        # Ad1/CA - offered/decision=3, views=2, clicks=1
        # Ad1/MX - offered/decision=1, views=1, clicks=0
        # Ad2/MX - offered/decisions=2, views=2, clicks=0
        # All views/clicks on publisher1
        self.flight.total_views = 5
        self.flight.save()
        update_previous_day_reports(timezone.now())

        self.flight.refresh_from_db()

        self.assertIsNotNone(self.flight.traffic_fill)
        self.assertTrue("regions" in self.flight.traffic_fill)
        self.assertTrue("countries" in self.flight.traffic_fill)
        self.assertTrue("publishers" in self.flight.traffic_fill)
        self.assertDictEqual(
            self.flight.traffic_fill["countries"], {"CA": 0.4, "MX": 0.6}
        )
        self.assertDictEqual(
            self.flight.traffic_fill["publishers"], {self.publisher.slug: 1.0}
        )


class FixedRevenueTasksTests(BaseAdModelsTestCase):
    def setUp(self):
        super().setUp()
        self.today = get_ad_day().date()
        self.flight.cpc = 0
        self.flight.cpm = 0
        self.flight.sold_clicks = 0
        self.flight.sold_impressions = 0
        self.flight.takeover = True
        self.flight.hard_stop = True
        self.flight.live = True
        self.flight.start_date = self.today
        self.flight.end_date = self.today + datetime.timedelta(days=6)  # 7 days
        self.flight.fixed_price = Decimal("700.00")  # $100/day
        self.flight.targeting_parameters = {"include_publishers": [self.publisher.slug]}
        self.flight.save()

    def test_daily_update_fixed_revenue_weighted_by_views(self):
        ad3 = get(
            Advertisement,
            name="Test Ad 3",
            slug="test-ad-3",
            flight=self.flight,
            live=True,
            image=None,
        )
        ad4 = get(
            Advertisement,
            name="Test Ad 4 (no views)",
            slug="test-ad-4",
            flight=self.flight,
            live=True,
            image=None,
        )

        # 3 ads with 700, 200, 100 views + 1 ad with 0 views
        imp1 = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=self.ad1,
            date=self.today,
            offers=800,
            views=700,
        )
        imp2 = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=self.ad2,
            date=self.today,
            offers=300,
            views=200,
        )
        imp3 = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=ad3,
            date=self.today,
            offers=150,
            views=100,
        )
        imp4 = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=ad4,
            date=self.today,
            offers=10,
            views=0,
        )

        daily_update_fixed_revenue(self.today)

        imp1.refresh_from_db()
        imp2.refresh_from_db()
        imp3.refresh_from_db()
        imp4.refresh_from_db()

        self.assertEqual(imp1.fixed_revenue, Decimal("70.0000"))
        self.assertEqual(imp2.fixed_revenue, Decimal("20.0000"))
        self.assertEqual(imp3.fixed_revenue, Decimal("10.0000"))
        self.assertIsNone(imp4.fixed_revenue)

        # Verify rollup into PublisherImpression, PublisherPaidImpression, AdvertiserImpression
        daily_update_publishers(self.today)
        daily_update_advertisers(self.today)

        pi = PublisherImpression.objects.get(publisher=self.publisher, date=self.today)
        ppi = PublisherPaidImpression.objects.get(
            publisher=self.publisher, date=self.today
        )
        ai = AdvertiserImpression.objects.get(
            advertiser=self.advertiser, date=self.today
        )
        self.assertEqual(pi.revenue, Decimal("100.0000"))
        self.assertEqual(ppi.revenue, Decimal("100.0000"))
        self.assertEqual(ai.spend, Decimal("100.0000"))

    def test_daily_update_fixed_revenue_offers_fallback_and_rounding(self):
        # $1000 / 7 days = $142.8571 on day 1, split 2:1 by offers when views=0
        self.flight.fixed_price = Decimal("1000.00")
        self.flight.save()

        imp1 = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=self.ad1,
            date=self.today,
            offers=2,
            views=0,
        )
        imp2 = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=self.ad2,
            date=self.today,
            offers=1,
            views=0,
        )

        daily_update_fixed_revenue(self.today)

        imp1.refresh_from_db()
        imp2.refresh_from_db()
        self.assertEqual(
            imp1.fixed_revenue + imp2.fixed_revenue,
            self.flight.daily_fixed_price(self.today),
        )

    def test_daily_update_fixed_revenue_zero_impression_day(self):
        # No AdImpression rows exist at all on today
        self.assertFalse(
            AdImpression.objects.filter(
                advertisement__flight=self.flight, date=self.today
            ).exists()
        )

        daily_update_fixed_revenue(self.today)

        impressions = list(
            AdImpression.objects.filter(
                advertisement__flight=self.flight, date=self.today
            )
        )
        self.assertEqual(len(impressions), 1)
        self.assertEqual(impressions[0].publisher, self.publisher)
        self.assertEqual(impressions[0].advertisement, self.ad1)
        self.assertEqual(impressions[0].views, 0)
        self.assertEqual(impressions[0].fixed_revenue, Decimal("100.0000"))

        # Still rolls up to PublisherPaidImpression & AdvertiserImpression
        daily_update_publishers(self.today)
        daily_update_advertisers(self.today)

        ppi = PublisherPaidImpression.objects.get(
            publisher=self.publisher, date=self.today
        )
        ai = AdvertiserImpression.objects.get(
            advertiser=self.advertiser, date=self.today
        )
        self.assertEqual(ppi.revenue, Decimal("100.0000"))
        self.assertEqual(ai.spend, Decimal("100.0000"))

    def test_daily_update_fixed_revenue_zero_impression_missing_targets(self):
        # Missing include_publishers on a zero-impression day logs a warning and skips safely
        self.flight.targeting_parameters = {}
        self.flight.save()

        daily_update_fixed_revenue(self.today)
        self.assertFalse(
            AdImpression.objects.filter(
                advertisement__flight=self.flight, date=self.today
            ).exists()
        )

    def test_daily_update_fixed_revenue_multi_publisher(self):
        publisher2 = get(
            Publisher,
            name="Publisher 2",
            slug="publisher-2",
            allow_paid_campaigns=True,
        )
        self.flight.targeting_parameters = {
            "include_publishers": [self.publisher.slug, publisher2.slug]
        }
        self.flight.save()

        # Zero-impression day splits evenly across targeted publishers
        daily_update_fixed_revenue(self.today)
        imp1 = AdImpression.objects.get(publisher=self.publisher, date=self.today)
        imp2 = AdImpression.objects.get(publisher=publisher2, date=self.today)
        self.assertEqual(imp1.fixed_revenue, Decimal("50.0000"))
        self.assertEqual(imp2.fixed_revenue, Decimal("50.0000"))

        # Once views come in, re-running weights proportionally by views
        imp1.views = 300
        imp1.save()
        imp2.views = 100
        imp2.save()

        daily_update_fixed_revenue(self.today)
        imp1.refresh_from_db()
        imp2.refresh_from_db()
        self.assertEqual(imp1.fixed_revenue, Decimal("75.0000"))
        self.assertEqual(imp2.fixed_revenue, Decimal("25.0000"))

    def test_daily_update_fixed_revenue_paused_and_historical_backfill(self):
        yesterday = self.today - datetime.timedelta(days=1)
        two_days_ago = self.today - datetime.timedelta(days=2)
        self.flight.start_date = two_days_ago
        self.flight.end_date = two_days_ago + datetime.timedelta(days=6)  # 7 days
        self.flight.save()

        # Two days ago: zero-impression day while live
        daily_update_fixed_revenue(two_days_ago)
        # Yesterday: ran with views while live
        imp_yesterday = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=self.ad1,
            date=yesterday,
            offers=100,
            views=80,
        )
        daily_update_fixed_revenue(yesterday)
        # Today: accrued while live
        daily_update_fixed_revenue(self.today)

        # Now pause/stop the flight
        self.flight.live = False
        self.flight.save()

        # Today stops accruing immediately
        daily_update_fixed_revenue(self.today)
        imp_today = AdImpression.objects.get(
            publisher=self.publisher, advertisement=self.ad1, date=self.today
        )
        self.assertIsNone(imp_today.fixed_revenue)

        # Re-running historical days preserves past days that ran
        daily_update_fixed_revenue(yesterday)
        imp_yesterday.refresh_from_db()
        self.assertEqual(imp_yesterday.fixed_revenue, Decimal("100.0000"))

        daily_update_fixed_revenue(two_days_ago)
        imp_two_days_ago = AdImpression.objects.get(
            publisher=self.publisher, advertisement=self.ad1, date=two_days_ago
        )
        self.assertEqual(imp_two_days_ago.fixed_revenue, Decimal("100.0000"))

        # Clearing fixed_price clears stale fixed_revenue on target_date
        self.flight.fixed_price = None
        self.flight.save()
        daily_update_fixed_revenue(yesterday)
        imp_yesterday.refresh_from_db()
        self.assertIsNone(imp_yesterday.fixed_revenue)

    def test_daily_update_fixed_revenue_multi_month_exact_sum(self):
        # 31-day flight spanning Jan 15 - Feb 14 for $1000
        start = datetime.date(2026, 1, 15)
        end = datetime.date(2026, 2, 14)
        self.flight.start_date = start
        self.flight.end_date = end
        self.flight.fixed_price = Decimal("1000.00")
        self.flight.save()

        for offset in range(31):
            day = start + datetime.timedelta(days=offset)
            daily_update_fixed_revenue(day)
            daily_update_publishers(day)

        jan_total = sum(
            PublisherPaidImpression.objects.filter(
                publisher=self.publisher,
                date__year=2026,
                date__month=1,
            ).values_list("revenue", flat=True),
            Decimal("0.0000"),
        )
        feb_total = sum(
            PublisherPaidImpression.objects.filter(
                publisher=self.publisher,
                date__year=2026,
                date__month=2,
            ).values_list("revenue", flat=True),
            Decimal("0.0000"),
        )
        self.assertEqual(jan_total + feb_total, Decimal("1000.0000"))
        self.assertGreater(jan_total, Decimal("0"))
        self.assertGreater(feb_total, Decimal("0"))

    def _total_fixed_revenue(self):
        return sum(
            AdImpression.objects.filter(
                advertisement__flight=self.flight,
                fixed_revenue__isnull=False,
            ).values_list("fixed_revenue", flat=True),
            Decimal("0.0000"),
        )

    def test_daily_update_fixed_revenue_pause_and_resume(self):
        # 7-day $700 flight: run days 1-3, pause day 4, resume days 5-7 (same end_date)
        start = self.today - datetime.timedelta(days=3)
        end = start + datetime.timedelta(days=6)
        self.flight.start_date = start
        self.flight.end_date = end
        self.flight.save()

        # Days 1-3 accrue $100/day ($300 total)
        for offset in range(3):
            daily_update_fixed_revenue(start + datetime.timedelta(days=offset))
        self.assertEqual(self._total_fixed_revenue(), Decimal("300.0000"))

        # Day 4 (today): paused -> accrues $0
        self.flight.live = False
        self.flight.save()
        daily_update_fixed_revenue(start + datetime.timedelta(days=3))
        self.assertEqual(self._total_fixed_revenue(), Decimal("300.0000"))

        # Days 5-7: resumed -> remaining $400 spreads across 3 remaining days
        self.flight.live = True
        self.flight.save()
        for offset in range(4, 7):
            daily_update_fixed_revenue(start + datetime.timedelta(days=offset))

        self.assertEqual(self._total_fixed_revenue(), Decimal("700.0000"))

    def test_daily_update_fixed_revenue_pause_and_extend_end_date(self):
        # 7-day $700 flight: run days 1-3, pause day 4 and extend end_date by 1 day
        start = self.today - datetime.timedelta(days=3)
        end = start + datetime.timedelta(days=6)
        self.flight.start_date = start
        self.flight.end_date = end
        self.flight.save()

        # Days 1-3 accrue $100/day
        for offset in range(3):
            daily_update_fixed_revenue(start + datetime.timedelta(days=offset))

        # Day 4 (today): paused and end_date pushed out by 1 day
        self.flight.live = False
        self.flight.end_date = end + datetime.timedelta(days=1)
        self.flight.save()
        daily_update_fixed_revenue(start + datetime.timedelta(days=3))

        # Days 5-8: resumed -> remaining $400 spreads across 4 remaining days ($100/day)
        self.flight.live = True
        self.flight.save()
        for offset in range(4, 8):
            day = start + datetime.timedelta(days=offset)
            daily_update_fixed_revenue(day)
            day_imp = AdImpression.objects.get(
                advertisement__flight=self.flight, date=day
            )
            self.assertEqual(day_imp.fixed_revenue, Decimal("100.0000"))

        self.assertEqual(self._total_fixed_revenue(), Decimal("700.0000"))

        # Re-running an earlier past day preserves its $100 allocation
        day2 = start + datetime.timedelta(days=1)
        daily_update_fixed_revenue(day2)
        day2_imp = AdImpression.objects.get(
            advertisement__flight=self.flight, date=day2
        )
        self.assertEqual(day2_imp.fixed_revenue, Decimal("100.0000"))
        self.assertEqual(self._total_fixed_revenue(), Decimal("700.0000"))

    def test_daily_update_fixed_revenue_extend_end_date_mid_flight(self):
        # 7-day $700 flight: run days 1-3, then extend end_date by 3 days on day 4
        start = self.today - datetime.timedelta(days=3)
        end = start + datetime.timedelta(days=6)
        self.flight.start_date = start
        self.flight.end_date = end
        self.flight.save()

        # Days 1-2: zero-impression days ($100 each)
        for offset in range(2):
            daily_update_fixed_revenue(start + datetime.timedelta(days=offset))

        # Day 3 (yesterday): 100 views on ad1 -> $100
        yesterday = start + datetime.timedelta(days=2)
        imp_y1 = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=self.ad1,
            date=yesterday,
            offers=120,
            views=100,
        )
        daily_update_fixed_revenue(yesterday)
        imp_y1.refresh_from_db()
        self.assertEqual(imp_y1.fixed_revenue, Decimal("100.0000"))

        # Day 4 (today): extend end_date by 3 days (7 remaining days: offsets 3..9)
        self.flight.end_date = end + datetime.timedelta(days=3)
        self.flight.save()

        # Re-running yesterday with newly arrived views preserves yesterday's $100 total
        # while re-splitting proportionally across ads
        imp_y2 = AdImpression.objects.create(
            publisher=self.publisher,
            advertisement=self.ad2,
            date=yesterday,
            offers=120,
            views=100,
        )
        daily_update_fixed_revenue(yesterday)
        imp_y1.refresh_from_db()
        imp_y2.refresh_from_db()
        self.assertEqual(imp_y1.fixed_revenue, Decimal("50.0000"))
        self.assertEqual(imp_y2.fixed_revenue, Decimal("50.0000"))

        # Remaining $400 spreads across days 4..10 without exceeding $700
        for offset in range(3, 10):
            daily_update_fixed_revenue(start + datetime.timedelta(days=offset))
        self.assertEqual(self._total_fixed_revenue(), Decimal("700.0000"))

    def test_daily_update_fixed_revenue_push_start_date_and_never_exceeds_budget(self):
        # 7-day $700 flight: days 1-2 accrue $200, then start_date is pushed to today
        start = self.today - datetime.timedelta(days=2)
        end = start + datetime.timedelta(days=6)
        self.flight.start_date = start
        self.flight.end_date = end
        self.flight.save()

        daily_update_fixed_revenue(start)
        daily_update_fixed_revenue(start + datetime.timedelta(days=1))
        self.assertEqual(self._total_fixed_revenue(), Decimal("200.0000"))

        # Push start_date forward to today (5 days remaining: today..end)
        self.flight.start_date = self.today
        self.flight.save()

        for offset in range(5):
            daily_update_fixed_revenue(self.today + datetime.timedelta(days=offset))
        self.assertEqual(self._total_fixed_revenue(), Decimal("700.0000"))

        # Extending end_date after full fixed_price is already allocated allocates $0
        extra_day = end + datetime.timedelta(days=1)
        self.flight.end_date = extra_day
        self.flight.save()
        daily_update_fixed_revenue(extra_day)
        self.assertFalse(
            AdImpression.objects.filter(
                advertisement__flight=self.flight,
                date=extra_day,
                fixed_revenue__isnull=False,
            ).exists()
        )
        self.assertEqual(self._total_fixed_revenue(), Decimal("700.0000"))

    def test_daily_update_fixed_revenue_clears_stale_today_on_date_shift_or_cap(self):
        # Accrue today ($100), then push start_date to tomorrow -> today's stale allocation clears
        daily_update_fixed_revenue(self.today)
        imp_today = AdImpression.objects.get(
            advertisement__flight=self.flight, date=self.today
        )
        self.assertEqual(imp_today.fixed_revenue, Decimal("100.0000"))

        self.flight.start_date = self.today + datetime.timedelta(days=1)
        self.flight.save()
        daily_update_fixed_revenue(self.today)
        imp_today.refresh_from_db()
        self.assertIsNone(imp_today.fixed_revenue)

        # If prior days already cover a lowered fixed_price, today's allocation clears to None
        yesterday = self.today - datetime.timedelta(days=1)
        self.flight.start_date = yesterday
        self.flight.end_date = self.today + datetime.timedelta(days=5)
        self.flight.fixed_price = Decimal("700.00")
        self.flight.save()

        daily_update_fixed_revenue(yesterday)  # $100
        daily_update_fixed_revenue(self.today)  # $100
        imp_today.refresh_from_db()
        self.assertEqual(imp_today.fixed_revenue, Decimal("100.0000"))

        self.flight.fixed_price = Decimal("100.00")
        self.flight.save()
        daily_update_fixed_revenue(self.today)
        imp_today.refresh_from_db()
        self.assertIsNone(imp_today.fixed_revenue)
        self.assertEqual(self._total_fixed_revenue(), Decimal("100.0000"))
