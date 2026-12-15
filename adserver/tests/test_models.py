import datetime
import tempfile
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.core.cache import caches
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import override_settings
from django.utils import timezone
from django_dynamic_fixture import get

from ..constants import CLICKS
from ..constants import FLIGHT_STATE_CURRENT
from ..constants import FLIGHT_STATE_PAST
from ..constants import FLIGHT_STATE_UPCOMING
from ..constants import VIEWS
from ..models import AdImpression
from ..models import AdType
from ..models import Advertisement
from ..models import Advertiser
from ..models import Campaign
from ..models import Flight
from ..models import Offer
from ..models import Publisher
from ..reports import AdvertiserReport
from ..utils import GeolocationData
from ..utils import get_ad_day
from .common import ONE_PIXEL_PNG_BYTES
from .common import BaseAdModelsTestCase


class TestProtectedModels(BaseAdModelsTestCase):
    """Test that models extending IndestructibleModel can't be deleted"""

    def test_delete_model(self):
        self.ad1.delete()  # Shouldn't raise because ads without impressions can be deleted
        self.assertRaises(IntegrityError, self.campaign.delete)
        self.assertRaises(IntegrityError, self.flight.delete)

        request = self.factory.get("/")
        self.ad2.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type,
            div_id="foo",
            keywords=None,
        )

        # Now that ad2 has an offer, it can't be deleted
        self.assertRaises(IntegrityError, self.ad2.delete)

    def test_queryset(self):
        self.assertRaises(IntegrityError, Advertisement.objects.all().delete)
        self.assertRaises(IntegrityError, Flight.objects.all().delete)
        self.assertRaises(IntegrityError, Campaign.objects.all().delete)


class TestAdModels(BaseAdModelsTestCase):
    def test_geo_include(self):
        # Show to countries if no targeting/excludes
        self.assertTrue(self.flight.show_to_geo(GeolocationData("US")))
        self.assertTrue(self.flight.show_to_geo(GeolocationData("UK")))
        self.assertTrue(self.flight.show_to_geo(GeolocationData("CA")))

        self.flight.targeting_parameters = {"include_countries": ["US", "UK"]}
        self.flight.save()

        self.assertTrue(self.flight.show_to_geo(GeolocationData("US")))
        self.assertTrue(self.flight.show_to_geo(GeolocationData("UK")))
        self.assertFalse(self.flight.show_to_geo(GeolocationData("CA")))

        # Unknown geo
        self.assertFalse(self.flight.show_to_geo(GeolocationData()))

        # Test regions
        self.flight.targeting_parameters = {"include_regions": ["us-ca", "eu"]}
        self.flight.save()

        self.assertTrue(self.flight.show_to_geo(GeolocationData("US")))
        self.assertTrue(self.flight.show_to_geo(GeolocationData("FR")))
        self.assertFalse(self.flight.show_to_geo(GeolocationData("AU")))

    def test_geo_exclude(self):
        self.assertTrue(self.flight.show_to_geo(GeolocationData("AZ")))

        self.flight.targeting_parameters = {"exclude_countries": ["US", "AZ"]}
        self.flight.save()

        self.assertTrue(self.flight.show_to_geo(GeolocationData("UK")))
        self.assertFalse(self.flight.show_to_geo(GeolocationData("AZ")))
        self.assertFalse(self.flight.show_to_geo(GeolocationData("US")))

        # Test regions
        self.flight.targeting_parameters = {
            "exclude_regions": ["exclude", "south-asia"]
        }
        self.flight.save()

        self.assertTrue(self.flight.show_to_geo(GeolocationData("US")))
        self.assertTrue(self.flight.show_to_geo(GeolocationData("FR")))
        self.assertFalse(self.flight.show_to_geo(GeolocationData("CN")))
        self.assertFalse(self.flight.show_to_geo(GeolocationData("IN")))

    def test_geo_state_metro_include(self):
        self.assertTrue(self.flight.show_to_geo(GeolocationData("US", "CA", 825)))

        self.flight.targeting_parameters = {
            "include_countries": ["US"],
            "include_state_provinces": ["CA", "OR"],
        }
        self.flight.save()

        self.assertTrue(self.flight.show_to_geo(GeolocationData("US", "CA", 825)))
        self.assertFalse(self.flight.show_to_geo(GeolocationData("US", "WA", 819)))

        self.flight.targeting_parameters = {
            "include_countries": ["US"],
            "include_metro_codes": [819],
        }
        self.flight.save()

        self.assertFalse(self.flight.show_to_geo(GeolocationData("US", "CA", 825)))
        self.assertTrue(self.flight.show_to_geo(GeolocationData("US", "WA", 819)))

    def test_geo_cap(self):
        self.assertTrue(self.flight.show_to_geo(GeolocationData("US")))

        self.flight.traffic_cap = {
            "countries": {"US": 0.5},
        }
        self.flight.traffic_fill = {
            "countries": {"US": 0.45},
        }
        self.flight.save()

        # US hasn't hit the cap yet
        self.assertTrue(self.flight.show_to_geo(GeolocationData("US")))

        self.flight.traffic_fill = {
            "countries": {"US": 0.55},
        }
        self.flight.save()

        # US exceeds the cap and the flight won't show in the US
        self.assertFalse(self.flight.show_to_geo(GeolocationData("US")))
        self.assertTrue(self.flight.show_to_geo(GeolocationData("CA")))

    def test_region_cap(self):
        self.assertTrue(self.flight.show_to_geo(GeolocationData("US")))

        self.flight.traffic_cap = {
            "regions": {"us-ca": 0.5},
        }
        self.flight.traffic_fill = {
            "regions": {"us-ca": 0.45},
        }
        self.flight.save()

        # NA hasn't hit the cap yet
        self.assertTrue(self.flight.show_to_geo(GeolocationData("US")))

        self.flight.traffic_fill = {
            "regions": {"us-ca": 0.55},
        }
        self.flight.save()

        # NA region exceeds the cap and the flight won't show in the US or Canada
        self.assertFalse(self.flight.show_to_geo(GeolocationData("CA")))
        self.assertFalse(self.flight.show_to_geo(GeolocationData("US")))
        self.assertTrue(self.flight.show_to_geo(GeolocationData("DE")))

    def test_keyword_targeting(self):
        self.assertTrue(self.flight.show_to_keywords(["django"]))

        self.flight.targeting_parameters["include_keywords"] = ["django"]
        self.flight.save()

        self.assertFalse(self.flight.show_to_keywords([]))
        self.assertFalse(self.flight.show_to_keywords(["rails"]))
        self.assertTrue(self.flight.show_to_keywords(["django", "rails"]))

        self.flight.targeting_parameters["exclude_keywords"] = ["rails"]
        self.flight.save()

        self.assertFalse(self.flight.show_to_keywords([]))
        self.assertTrue(self.flight.show_to_keywords(["django"]))
        self.assertFalse(self.flight.show_to_keywords(["django", "rails"]))

        self.flight.targeting_parameters = {
            "include_topics": ["backend-web", "frontend-web"]
        }
        self.flight.save()

        self.assertFalse(self.flight.show_to_keywords([]))
        self.assertTrue(self.flight.show_to_keywords(["django"]))
        self.assertTrue(self.flight.show_to_keywords(["javascript"]))
        self.assertFalse(self.flight.show_to_keywords(["devops"]))

    def test_publisher_targeting(self):
        self.flight.targeting_parameters["include_publishers"] = [self.publisher.slug]
        self.flight.save()
        self.assertTrue(self.flight.show_on_publisher(self.publisher))

        self.flight.targeting_parameters["include_publishers"] = [
            "another-publisher-slug"
        ]
        self.flight.save()
        self.assertFalse(self.flight.show_on_publisher(self.publisher))

        self.flight.targeting_parameters = {"exclude_publishers": [self.publisher.slug]}
        self.flight.save()
        self.assertFalse(self.flight.show_on_publisher(self.publisher))

        self.flight.targeting_parameters["exclude_publishers"] = [
            "another-publisher-slug"
        ]
        self.flight.save()
        self.assertTrue(self.flight.show_on_publisher(self.publisher))

    def test_publisher_traffic_cap(self):
        self.assertTrue(self.flight.show_on_publisher(self.publisher))

        self.flight.traffic_cap = {
            "publishers": {self.publisher.slug: 0.5},
        }
        self.flight.save()

        # This publisher isn't in the "fill"
        self.assertTrue(self.flight.show_on_publisher(self.publisher))

        self.flight.traffic_fill = {
            "publishers": {self.publisher.slug: 0.45},
        }
        self.flight.save()

        # Publisher doesn't exceed the cap
        self.assertTrue(self.flight.show_on_publisher(self.publisher))

        self.flight.traffic_fill = {
            "publishers": {self.publisher.slug: 0.51},
        }
        self.flight.save()

        # Fill exceeds the cap - this flight is not eligible to be shown on the publisher
        self.assertFalse(self.flight.show_on_publisher(self.publisher))

    def test_domain_targeting(self):
        self.flight.targeting_parameters["include_domains"] = ["example.com"]
        self.flight.save()
        self.assertTrue(
            self.flight.show_on_domain("https://example.com/path/to/resource")
        )

        self.flight.targeting_parameters["include_domains"] = ["another-example.com"]
        self.flight.save()
        self.assertFalse(
            self.flight.show_on_domain("https://example.com/path/to/resource")
        )

        self.flight.targeting_parameters = {
            "exclude_domains": ["bad-domain.com", "example.com"]
        }
        self.flight.save()
        self.assertFalse(
            self.flight.show_on_domain("https://example.com/path/to/resource")
        )

        # If only using exclude, show on blank/unknown URLs
        self.assertTrue(self.flight.show_on_domain(None))
        self.assertTrue(self.flight.show_on_domain(""))

        self.flight.targeting_parameters["exclude_domains"] = ["bad-domain.com"]
        self.flight.save()
        self.assertTrue(
            self.flight.show_on_domain("https://example.com/path/to/resource")
        )

    def test_start_date_math(self):
        self.flight.pacing_interval = 60 * 60 * 24
        self.flight.start_date = get_ad_day().date() - datetime.timedelta(days=14)
        self.flight.end_date = self.flight.start_date + datetime.timedelta(days=30)
        self.flight.save()

        self.assertEqual(self.flight.days_remaining(), 16)
        # 15/31% through the flight, 0% through the clicks
        self.assertEqual(self.flight.clicks_needed_this_interval(), 484)

        self.flight.start_date = get_ad_day().date()
        self.flight.end_date = self.flight.start_date + datetime.timedelta(days=30)
        self.flight.save()

        self.flight.sold_clicks = 1000
        self.assertEqual(self.flight.days_remaining(), 30)
        self.assertEqual(self.flight.clicks_remaining(), 1000)
        self.assertEqual(self.flight.clicks_needed_this_interval(), 33)

        self.flight.sold_clicks = 950
        self.assertEqual(self.flight.clicks_needed_this_interval(), 31)

        self.flight.sold_clicks = 0
        self.assertEqual(self.flight.clicks_needed_this_interval(), 0)

        self.flight.sold_impressions = 10000
        # 0% through the views, 31 days
        self.assertEqual(self.flight.views_needed_this_interval(), 323)

        self.flight.start_date = get_ad_day().date() - datetime.timedelta(days=15)
        self.flight.end_date = self.flight.start_date + datetime.timedelta(days=30)
        # 16/31% through the flight, 0% through the views
        self.assertEqual(self.flight.views_needed_this_interval(), 5162)

    def test_custom_interval(self):
        now = get_ad_day()

        # eg. campaign starts on the 1st, today is the 15th, ends on the 31st
        # Completed intervals (through first 14 days) = 14 * 24
        # 1 hour intervals instead of the normal 1 day
        self.flight.pacing_interval = 60 * 60
        self.flight.sold_clicks = 10_050
        self.flight.start_date = now.date() - datetime.timedelta(days=14)
        self.flight.end_date = self.flight.start_date + datetime.timedelta(days=30)
        self.flight.save()

        self.assertEqual(self.flight.sold_days(), 31 * 24)

        with mock.patch("adserver.models.timezone") as tz:
            # Make this deterministic so we don't run into edge cases
            # Set to the start date
            tz.now.return_value = now - datetime.timedelta(days=14)

            percent_remaining = (31 * 24 - 1) / (31 * 24)
            pace = int(self.flight.sold_clicks * percent_remaining)

            self.assertEqual(self.flight.days_remaining(), 31 * 24 - 1)
            self.assertEqual(
                self.flight.clicks_needed_this_interval(),
                self.flight.sold_clicks - pace,
            )

        with mock.patch("adserver.models.timezone") as tz:
            tz.now.return_value = now

            # 17 full days remaining (16 days + 23 hours + current interval)
            self.assertEqual(self.flight.days_remaining(), 17 * 24 - 1)

            percent_remaining = (17 * 24 - 1) / (31 * 24)
            pace = int(self.flight.sold_clicks * percent_remaining)

            # We are 14 full days through the flight and 0% through the clicks
            # So we need all the clicks from the previous 14 days
            # plus whatever is expected in the current interval
            self.assertEqual(
                self.flight.clicks_needed_this_interval(),
                self.flight.sold_clicks - pace,
            )

            # Make the flight overfulfilled
            self.flight.total_clicks = int(self.flight.sold_clicks * 0.80)
            self.assertEqual(self.flight.clicks_needed_this_interval(), 0)

    def test_render_ad(self):
        ad_type1 = get(
            AdType,
            template=None,
            has_image=True,
            max_text_length=100,
            image_height=None,
            image_width=None,
        )

        self.ad1.ad_types.add(ad_type1.pk)
        self.assertIn("<b>Test</b>", self.ad1.render_ad(ad_type1))

        self.ad2.ad_types.add(ad_type1.pk)
        self.assertIn("ethical-ad", self.ad2.render_ad(ad_type1))
        self.assertIn("<img", self.ad2.render_ad(ad_type1))
        self.assertIn("<b>Test</b>", self.ad2.render_ad(ad_type1))

        ad_type2 = get(
            AdType, template="Nothing here", has_image=False, max_text_length=100
        )
        self.ad1.ad_types.remove(ad_type1.pk)
        self.ad1.ad_types.add(ad_type2.pk)
        self.ad1.image = None
        self.ad1.save()

        self.assertIn("Nothing here", self.ad1.render_ad(ad_type2))
        self.assertNotIn("Test", self.ad1.render_ad(ad_type2))

    def test_render_ad_no_pixel(self):
        ad_type1 = get(
            AdType,
            template=None,
            has_image=True,
            max_text_length=100,
            image_height=None,
            image_width=None,
        )

        publisher = get(Publisher, render_pixel=True)

        self.ad1.ad_types.add(ad_type1.pk)
        self.assertIn(
            "<b>Test</b>",
            self.ad1.render_ad(ad_type1, publisher=publisher, view_url="test.com"),
        )
        self.assertIn(
            "ethical-pixel",
            self.ad1.render_ad(ad_type1, publisher=publisher, view_url="test.com"),
        )

        publisher.render_pixel = False

        self.assertIn(
            "<b>Test</b>",
            self.ad1.render_ad(ad_type1, publisher=publisher, view_url="test.com"),
        )
        self.assertNotIn(
            "ethical-pixel",
            self.ad1.render_ad(ad_type1, publisher=publisher, view_url="test.com"),
        )

    def test_click_view_links_in_render(self):
        self.ad1.text = "<a>Call to Action!</a>"
        self.ad1.save()
        self.ad1.ad_types.add(self.text_ad_type)

        self.assertIn(self.ad1.link, self.ad1.render_ad(self.text_ad_type))

        view_url = "http://view.link"
        click_url = "http://view.link"
        output = self.ad1.render_ad(
            self.text_ad_type, click_url=click_url, view_url=view_url
        )
        self.assertIn(view_url, output)
        self.assertIn(click_url, output)

    def test_body_escaping_ad(self):
        self.ad1.text = "<a>Call to Action & such!</a>"
        self.ad1.save()
        self.ad1.ad_types.add(self.text_ad_type)

        request = self.factory.get("/")

        output = self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type,
            div_id="foo",
            keywords=None,
        )
        self.assertTrue("copy" in output)
        self.assertDictEqual(
            output["copy"],
            {
                "headline": "",
                "content": "Call to Action & such!",
                "cta": "",
            },
        )

    def test_ad_fields_breakout(self):
        self.ad1.text = ""
        self.ad1.headline = "Sample Advertiser"
        self.ad1.content = "Compelling body copy..."
        self.ad1.cta = "Buy Stuff Today!"
        self.ad1.save()
        self.ad1.ad_types.add(self.text_ad_type)

        request = self.factory.get("/")

        output = self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type,
            div_id="foo",
            keywords=None,
        )
        self.assertTrue("copy" in output)
        self.assertDictEqual(
            output["copy"],
            {
                "headline": self.ad1.headline,
                "content": self.ad1.content,
                "cta": self.ad1.cta,
            },
        )

    def test_ad_country_click_breakdown(self):
        dt = timezone.now() - datetime.timedelta(days=30)
        report = self.ad1.country_click_breakdown(dt, timezone.now())
        self.assertDictEqual(report, {})

        request = self.factory.get("/")

        request.ip_address = "127.0.0.1"
        request.user_agent = "test user agent"

        offer = get(Offer, publisher=self.publisher)

        self.ad1.track_click(request, self.publisher, offer=offer)
        self.ad1.track_click(request, self.publisher, offer=offer)
        self.ad1.track_impression(request, CLICKS, self.publisher, offer=offer)
        self.ad1.track_impression(
            request, VIEWS, self.publisher, offer=offer
        )  # Doesn't count

        report = self.ad1.country_click_breakdown(dt, timezone.now())
        self.assertDictEqual(report, {"Unknown": 3})

    def test_ad_copy(self):
        count_ads = Advertisement.objects.all().count()

        self.ad1.ad_types.set([self.text_ad_type])

        self.ad1.image = SimpleUploadedFile(
            "test_image.jpg", b"file_content", content_type="image/jpeg"
        )
        self.ad1.save()

        ad1_copy = self.ad1.__copy__()

        # Should be one more ad than before
        self.assertEqual(Advertisement.objects.all().count(), count_ads + 1)

        self.assertNotEqual(ad1_copy, self.ad1)
        self.assertTrue(self.text_ad_type in list(ad1_copy.ad_types.all()))
        self.assertEqual(ad1_copy.image.name, self.ad1.image.name)
        self.assertEqual(ad1_copy.image.url, self.ad1.image.url)

    def test_offer_ad_send_bid_rate(self):
        """Test that offer_ad includes bid rate if publisher enabled it."""
        publisher = self.publisher
        publisher.send_bid_rate = True
        publisher.revenue_share_percentage = 70.0
        publisher.save()

        # Test CPM
        flight = self.flight
        flight.cpm = 10.00
        flight.cpc = 0
        flight.save()

        decision = self.ad1.offer_ad(
            self.factory.get("/"),
            publisher,
            "text",
            "div-id",
            [],
        )
        self.assertEqual(decision["cpm"], 7.00)
        self.assertNotIn("cpc", decision)

        # Test CPC
        flight.cpm = 0
        flight.cpc = 2.50
        flight.save()

        decision = self.ad1.offer_ad(
            self.factory.get("/"),
            publisher,
            "text",
            "div-id",
            [],
        )
        self.assertEqual(decision["cpc"], 1.75)
        self.assertNotIn("cpm", decision)

        # Test different revenue share percentage
        publisher.revenue_share_percentage = 50.0
        publisher.save()
        decision = self.ad1.offer_ad(
            self.factory.get("/"),
            publisher,
            "text",
            "div-id",
            [],
        )
        self.assertEqual(decision["cpc"], 1.25)

        # Test disabled
        publisher.send_bid_rate = False
        publisher.save()
        decision = self.ad1.offer_ad(
            self.factory.get("/"),
            publisher,
            "text",
            "div-id",
            [],
        )
        self.assertNotIn("cpm", decision)
        self.assertNotIn("cpc", decision)

    def test_offer_ad_logo(self):
        """Test that offer_ad includes the logo if provided."""
        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                # By default no logo
                decision = self.ad1.offer_ad(
                    self.factory.get("/"),
                    self.publisher,
                    "text",
                    "div-id",
                    [],
                )
                self.assertIsNone(decision.get("logo"))

                # Add advertiser logo
                img = SimpleUploadedFile(
                    "logo.png", ONE_PIXEL_PNG_BYTES, content_type="image/png"
                )
                self.ad1.flight.campaign.advertiser.advertiser_logo = img
                self.ad1.flight.campaign.advertiser.save()

                decision = self.ad1.offer_ad(
                    self.factory.get("/"),
                    self.publisher,
                    "text",
                    "div-id",
                    [],
                )
                self.assertTrue(decision.get("logo", "").endswith("logo.png"))

                # Add flight logo, it should override
                img2 = SimpleUploadedFile(
                    "flight_logo.png", ONE_PIXEL_PNG_BYTES, content_type="image/png"
                )
                self.ad1.flight.flight_logo = img2
                self.ad1.flight.save()

                decision = self.ad1.offer_ad(
                    self.factory.get("/"),
                    self.publisher,
                    "text",
                    "div-id",
                    [],
                )
                self.assertTrue(decision.get("logo", "").endswith("flight_logo.png"))

    def test_campaign_totals(self):
        self.assertAlmostEqual(self.campaign.total_value(), 0.0)

        # Each click is $2
        self.ad1.incr(CLICKS, self.publisher)
        self.ad1.incr(CLICKS, self.publisher)

        self.flight.refresh_denormalized_totals()

        self.assertAlmostEqual(self.campaign.total_value(), 4.0)

        cpm_flight = get(
            Flight,
            live=True,
            campaign=self.campaign,
            sold_impressions=10,
            cpm=100,
            start_date=get_ad_day().date(),
            end_date=get_ad_day().date() + datetime.timedelta(days=30),
            targeting_parameters={},
        )
        ad2 = get(
            Advertisement,
            name="promo slug",
            slug="ad-slug2",
            link="http://example.com",
            live=True,
            image=None,
            ad_type=None,
            text="<b>Test</b>",
            flight=cpm_flight,
        )

        # Each view is $0.1
        ad2.incr(VIEWS, self.publisher)
        ad2.incr(VIEWS, self.publisher)
        ad2.incr(VIEWS, self.publisher)

        # Refresh denormalized totals for both flights
        self.flight.refresh_denormalized_totals()
        cpm_flight.refresh_denormalized_totals()

        self.assertAlmostEqual(self.campaign.total_value(), 4.3)

    def test_flight_state(self):
        self.assertEqual(self.flight.state, FLIGHT_STATE_CURRENT)

        self.flight.live = False
        self.assertEqual(self.flight.state, FLIGHT_STATE_UPCOMING)

        self.flight.live = True
        self.flight.start_date = timezone.now().date() - datetime.timedelta(days=50)
        self.flight.end_date = timezone.now().date() - datetime.timedelta(days=20)

        # Still current because it's still live
        self.assertEqual(self.flight.state, FLIGHT_STATE_CURRENT)

        self.flight.live = False
        self.assertEqual(self.flight.state, FLIGHT_STATE_PAST)

    def test_flight_value_remaining(self):
        self.assertAlmostEqual(self.flight.value_remaining(), 1000 * 2)

        self.flight.sold_clicks = 100
        self.flight.save()
        self.assertAlmostEqual(self.flight.value_remaining(), 100 * 2)

        # Each click is $2
        self.ad1.incr(CLICKS, self.publisher)
        self.ad1.incr(CLICKS, self.publisher)
        self.ad1.incr(CLICKS, self.publisher)

        self.flight.refresh_denormalized_totals()
        self.assertAlmostEqual(self.flight.value_remaining(), 97 * 2)

        self.flight.cpm = 50.0
        self.flight.cpc = 0
        self.flight.sold_clicks = 0
        self.flight.sold_impressions = 100
        self.flight.save()

        self.assertAlmostEqual(self.flight.value_remaining(), 5.0)

        # Each view is $0.05
        for _ in range(25):
            self.ad1.incr(VIEWS, self.publisher)

        self.flight.refresh_denormalized_totals()
        self.assertAlmostEqual(self.flight.value_remaining(), 5.0 - (25 * 0.05))

    def test_projected_total_value(self):
        self.assertAlmostEqual(self.flight.projected_total_value(), 1000 * 2)

        # Clicks don't affect the projected total value
        self.ad1.incr(CLICKS, self.publisher)
        self.ad1.incr(CLICKS, self.publisher)
        self.ad1.incr(CLICKS, self.publisher)

        self.flight.refresh_denormalized_totals()
        self.assertAlmostEqual(self.flight.projected_total_value(), 1000 * 2)

        self.flight.cpm = 50.0
        self.flight.cpc = 0
        self.flight.sold_clicks = 0
        self.flight.sold_impressions = 100
        self.flight.save()

        self.assertAlmostEqual(self.flight.projected_total_value(), 5.0)

    def test_fixed_price_flight_calculations(self):
        today = get_ad_day().date()
        self.flight.cpc = 0
        self.flight.cpm = 0
        self.flight.sold_clicks = 0
        self.flight.sold_impressions = 0
        self.flight.takeover = True
        self.flight.live = True
        self.flight.start_date = today
        self.flight.end_date = today + datetime.timedelta(days=6)  # 7 inclusive days
        self.flight.fixed_price = Decimal("1000.00")
        self.flight.save()

        self.assertEqual(self.flight.duration_days(), 7)
        self.assertAlmostEqual(self.flight.projected_total_value(), 1000.0)

        # Verify daily_fixed_price sums across all 7 days to fixed_price exactly
        daily_sum = sum(
            (
                self.flight.daily_fixed_price(today + datetime.timedelta(days=i))
                for i in range(7)
            ),
            Decimal("0.0000"),
        )
        self.assertEqual(daily_sum, Decimal("1000.0000"))
        self.assertEqual(self.flight.daily_fixed_price(today), Decimal("142.8571"))
        self.assertEqual(
            self.flight.daily_fixed_price(self.flight.end_date), Decimal("142.8574")
        )
        # Datetime input and out-of-range dates
        self.assertEqual(
            self.flight.daily_fixed_price(
                datetime.datetime.combine(today, datetime.time(12, 0))
            ),
            Decimal("142.8571"),
        )
        self.assertEqual(
            self.flight.daily_fixed_price(today - datetime.timedelta(days=1)),
            Decimal("0.0000"),
        )
        self.assertEqual(
            self.flight.daily_fixed_price(today + datetime.timedelta(days=7)),
            Decimal("0.0000"),
        )

        # spend_today and total_value do not execute any DB queries
        with self.assertNumQueries(0):
            self.assertAlmostEqual(self.flight.spend_today(), 142.8571)
            self.flight.total_value()

        # Paused flight has $0 spend_today
        self.flight.live = False
        with self.assertNumQueries(0):
            self.assertAlmostEqual(self.flight.spend_today(), 0.0)
        self.flight.live = True

        # Time-proportional total_value / value_remaining / percent_complete
        before_start = datetime.datetime.combine(
            today - datetime.timedelta(days=1),
            datetime.time(12, 0),
            tzinfo=datetime.UTC,
        )
        with mock.patch("adserver.models.timezone.now", return_value=before_start):
            self.assertAlmostEqual(self.flight.total_value(), 0.0)
            self.assertAlmostEqual(self.flight.value_remaining(), 1000.0)
            self.assertAlmostEqual(self.flight.percent_complete(), 0.0)
            self.assertAlmostEqual(self.flight.spend_today(), 0.0)

        midpoint = datetime.datetime.combine(
            today + datetime.timedelta(days=3),
            datetime.time(12, 0),
            tzinfo=datetime.UTC,
        )
        with mock.patch("adserver.models.timezone.now", return_value=midpoint):
            self.assertAlmostEqual(self.flight.total_value(), 500.0, places=2)
            self.assertAlmostEqual(self.flight.value_remaining(), 500.0, places=2)
            self.assertAlmostEqual(self.flight.percent_complete(), 50.0, places=2)
            self.assertAlmostEqual(self.flight.spend_today(), 142.8571)

        after_end = datetime.datetime.combine(
            today + datetime.timedelta(days=7),
            datetime.time(12, 0),
            tzinfo=datetime.UTC,
        )
        with mock.patch("adserver.models.timezone.now", return_value=after_end):
            self.assertAlmostEqual(self.flight.total_value(), 1000.0)
            self.assertAlmostEqual(self.flight.value_remaining(), 0.0)
            self.assertAlmostEqual(self.flight.percent_complete(), 100.0)
            self.assertAlmostEqual(self.flight.spend_today(), 0.0)

        # Invalid date range safely returns 0
        invalid = Flight(
            name="Invalid",
            slug="invalid",
            campaign=self.campaign,
            fixed_price=Decimal("500.00"),
            start_date=today,
            end_date=today - datetime.timedelta(days=1),
        )
        self.assertEqual(invalid.duration_days(), 0)
        self.assertEqual(invalid.daily_fixed_price(), Decimal("0.0000"))
        self.assertEqual(invalid.total_value(), 0.0)

        # Fixed price of None / 0 returns 0 daily rate
        self.flight.fixed_price = None
        self.assertEqual(self.flight.daily_fixed_price(), Decimal("0.0000"))

    @override_settings(STRIPE_ENABLED=True)
    @mock.patch("adserver.models.Invoice.sync_from_stripe_data")
    @mock.patch("adserver.models.stripe.Invoice.create")
    @mock.patch("adserver.models.stripe.InvoiceItem.create")
    def test_create_invoice_fixed_price(
        self, mock_invoice_item, mock_invoice_create, mock_sync
    ):
        customer = mock.MagicMock(id="cus_test123")
        mock_sync.return_value = mock.MagicMock(pk=None)

        self.flight.cpc = 0
        self.flight.cpm = 0
        self.flight.fixed_price = Decimal("1500.00")
        self.flight.save()

        with mock.patch.object(
            type(self.advertiser),
            "djstripe_customer",
            new_callable=mock.PropertyMock,
            return_value=customer,
        ):
            Flight.create_invoice([self.flight])

        mock_invoice_item.assert_called_once()
        call_kwargs = mock_invoice_item.call_args.kwargs
        self.assertEqual(call_kwargs["quantity"], 1)
        self.assertEqual(call_kwargs["unit_amount_decimal"], Decimal("150000.00"))
        self.assertIn("fixed price", call_kwargs["description"])
        mock_invoice_create.assert_called_once()

    def test_duration_percent_complete(self):
        import pytz

        now = timezone.now()
        self.flight.start_date = now.date()
        self.flight.end_date = now.date() + datetime.timedelta(days=9)
        self.flight.save()

        start_datetime = pytz.utc.localize(
            datetime.datetime.combine(
                self.flight.start_date, datetime.datetime.min.time()
            )
        )
        end_datetime = pytz.utc.localize(
            datetime.datetime.combine(
                self.flight.end_date, datetime.datetime.max.time()
            )
        )
        total_seconds = (end_datetime - start_datetime).total_seconds()

        with mock.patch("adserver.models.timezone.now") as mock_now:
            # Before start
            mock_now.return_value = start_datetime - datetime.timedelta(days=1)
            self.assertEqual(self.flight.duration_percent_complete(), 0.0)

            # After end
            mock_now.return_value = end_datetime + datetime.timedelta(days=1)
            self.assertEqual(self.flight.duration_percent_complete(), 100.0)

            # 50% complete
            mock_now.return_value = start_datetime + datetime.timedelta(
                seconds=total_seconds / 2
            )
            self.assertAlmostEqual(self.flight.duration_percent_complete(), 50.0)

            # 25% complete
            mock_now.return_value = start_datetime + datetime.timedelta(
                seconds=total_seconds / 4
            )
            self.assertAlmostEqual(self.flight.duration_percent_complete(), 25.0)

    @override_settings(ADSERVER_DO_NOT_TRACK=True)
    def test_offer_ad(self):
        request = self.factory.get("/")
        request.ip_address = "1.1.1.1"
        request.user_agent = (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/90.0.4430.72 Safari/537.36"
        )

        div_id = "foo"
        url = "http://example.com/path.html"
        keywords = ["python", "ruby"]

        output = self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type,
            div_id=div_id,
            keywords=keywords,
            url=url,
        )
        offer = Offer.objects.get(pk=output["nonce"])

        self.assertEqual(offer.publisher, self.publisher)
        self.assertEqual(offer.advertisement, self.ad1)
        self.assertEqual(offer.div_id, div_id)
        self.assertEqual(offer.url, url)
        self.assertEqual(offer.domain, "example.com")
        self.assertEqual(offer.ip, "1.1.0.0")  # anonymized
        self.assertEqual(offer.os_family, "Linux")
        self.assertEqual(offer.browser_family, "Chrome")
        self.assertFalse(offer.viewed)
        self.assertFalse(offer.clicked)
        self.assertFalse(offer.uplifted)
        self.assertIsNone(offer.user_agent)
        self.assertTrue("python" in offer.keywords)
        self.assertTrue("ruby" in offer.keywords)

        # Test the publisher after setting record_offer_details
        self.publisher.record_offer_details = True
        self.publisher.save()

        # Offer the ad again
        output = self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type,
            div_id=div_id,
            keywords=keywords,
            url=url,
        )
        offer = Offer.objects.get(pk=output["nonce"])
        self.assertIsNotNone(offer.user_agent)

    def test_niche_targeting(self):
        # Default case (no niche targeting set): returns True
        self.flight.targeting_parameters = {}
        self.flight.save()
        self.assertTrue(self.flight.show_to_niche_targeting({}))

        # Niche targeting set
        self.flight.targeting_parameters = {"niche_targeting": 0.5}
        self.flight.save()

        # weights is None: should return False (prevents crash)
        self.assertFalse(self.flight.show_to_niche_targeting(None))

        # weights is empty: should return False
        self.assertFalse(self.flight.show_to_niche_targeting({}))

        # weights has the advertiser, but weight >= goal: should return False
        # advertiser matches self.advertiser
        weights = {self.advertiser: 0.6}
        self.assertFalse(self.flight.show_to_niche_targeting(weights))

        # weights has the advertiser, and weight < goal: should return True
        weights = {self.advertiser: 0.4}
        self.assertTrue(self.flight.show_to_niche_targeting(weights))

        # advertiser not in weights: should return False
        other_advertiser = get(Advertiser)
        weights = {other_advertiser: 0.1}
        self.assertFalse(self.flight.show_to_niche_targeting(weights))

    def test_refund(self):
        request = self.factory.get("/")

        request.ip_address = "127.0.0.1"
        request.user_agent = "test user agent"

        output = self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type,
            div_id="foo",
            keywords=None,
        )
        offer1 = Offer.objects.get(pk=output["nonce"])
        output = self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type,
            div_id="foo",
            keywords=None,
        )
        offer2 = Offer.objects.get(pk=output["nonce"])
        output = self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.text_ad_type,
            div_id="foo",
            keywords=None,
        )
        offer3 = Offer.objects.get(pk=output["nonce"])

        self.ad1.track_view(request, self.publisher, offer=offer1)
        self.ad1.track_view(request, self.publisher, offer=offer2)
        self.ad1.track_view(request, self.publisher, offer=offer3)
        self.ad1.invalidate_nonce(VIEWS, offer1.pk)
        self.ad1.invalidate_nonce(VIEWS, offer2.pk)
        self.ad1.invalidate_nonce(VIEWS, offer3.pk)

        # Each click is $2.00 (cpc)
        click1 = self.ad1.track_click(request, self.publisher, offer=offer1)
        click2 = self.ad1.track_click(request, self.publisher, offer=offer2)
        click3 = self.ad1.track_click(request, self.publisher, offer=offer3)
        self.ad1.invalidate_nonce(CLICKS, offer1.pk)
        self.ad1.invalidate_nonce(CLICKS, offer2.pk)
        self.ad1.invalidate_nonce(CLICKS, offer3.pk)

        for offer in (offer1, offer2, offer3):
            offer.refresh_from_db()
            self.assertTrue(offer.viewed)
            self.assertTrue(offer.clicked)
            self.assertFalse(offer.is_refunded)

        for click in (click1, click2, click3):
            self.assertIsNotNone(click)

        self.flight.refresh_denormalized_totals()

        self.assertEqual(self.flight.total_clicks, 3)

        impression = self.ad1.impressions.get(
            publisher=self.publisher, date=click1.date.date()
        )
        self.assertEqual(impression.clicks, 3)

        report = AdvertiserReport(
            AdImpression.objects.filter(advertisement__flight=self.flight)
        )
        report.generate()
        self.assertAlmostEqual(report.total["clicks"], 3)
        self.assertAlmostEqual(report.total["cost"], 6.0)

        # Refund 2 of the 3 offers (including the clicks/views)
        self.assertTrue(offer1.refund())
        self.assertTrue(offer2.refund())

        # Ensure you can't double refund
        self.assertFalse(offer1.refund())

        self.assertTrue(offer1.is_refunded)
        self.assertTrue(offer2.is_refunded)
        self.assertFalse(offer3.is_refunded)

        # Ensure the refunded offers still count as clicked/viewed (although those are refunded as well)
        for offer in (offer1, offer2):
            self.assertTrue(offer.viewed)
            self.assertTrue(offer.clicked)

        # Reload data from the DB
        self.flight.refresh_denormalized_totals()
        impression.refresh_from_db()

        self.assertEqual(self.flight.total_clicks, 1)
        self.assertEqual(impression.clicks, 1)
        self.assertEqual(self.flight.total_views, 1)
        self.assertEqual(impression.views, 1)

        report = AdvertiserReport(
            AdImpression.objects.filter(advertisement__flight=self.flight)
        )
        report.generate()
        self.assertAlmostEqual(report.total["views"], 1)
        self.assertAlmostEqual(report.total["clicks"], 1)
        self.assertAlmostEqual(report.total["cost"], 2.0)


class FlightCachedMethodTest(BaseAdModelsTestCase):
    """Tests for Flight.views_today() and Flight.clicks_today() caching behavior."""

    def setUp(self):
        super().setUp()
        # Clear the local cache before each test to start fresh
        caches[settings.CACHE_LOCAL_ALIAS].clear()

    def test_views_today_uses_cache_on_second_call(self):
        """Repeated calls to views_today() should not hit the DB after the first call."""
        # Prime the cache with a first call
        self.flight.views_today()

        # Second call should use the cache - zero DB queries
        with self.assertNumQueries(0):
            result = self.flight.views_today()

        self.assertEqual(result, 0)

    def test_clicks_today_uses_cache_on_second_call(self):
        """Repeated calls to clicks_today() should not hit the DB after the first call."""
        self.flight.clicks_today()

        with self.assertNumQueries(0):
            result = self.flight.clicks_today()

        self.assertEqual(result, 0)

    def test_views_today_bypass_cache_hits_db(self):
        """bypass_cache=True should force a fresh DB query."""
        self.flight.views_today()  # prime cache

        # bypass_cache forces at least one DB query
        with self.assertNumQueries(1):
            self.flight.views_today(bypass_cache=True)

    def test_clicks_today_bypass_cache_hits_db(self):
        """bypass_cache=True should force a fresh DB query."""
        self.flight.clicks_today()  # prime cache

        with self.assertNumQueries(1):
            self.flight.clicks_today(bypass_cache=True)

    def test_views_today_annotated_attr_skips_db(self):
        """An annotated flight_views_today attribute avoids DB and cache lookups."""
        self.flight.flight_views_today = 55

        with self.assertNumQueries(0):
            result = self.flight.views_today()

        self.assertEqual(result, 55)

    def test_clicks_today_annotated_attr_skips_db(self):
        """An annotated flight_clicks_today attribute avoids DB and cache lookups."""
        self.flight.flight_clicks_today = 33

        with self.assertNumQueries(0):
            result = self.flight.clicks_today()

        self.assertEqual(result, 33)
