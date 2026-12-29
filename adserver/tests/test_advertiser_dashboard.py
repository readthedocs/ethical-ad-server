import datetime
from unittest import mock

import bs4
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.test import override_settings
from django.test.client import RequestFactory
from django.urls import reverse
from django_dynamic_fixture import get
from django_slack.utils import get_backend
from djstripe.models import Customer

from ..auth.models import UserAdvertiserMember
from ..constants import PAID_CAMPAIGN
from ..constants import PUBLISHER_HOUSE_CAMPAIGN
from ..models import AdType
from ..models import Advertisement
from ..models import Advertiser
from ..models import Campaign
from ..models import Flight
from ..models import Publisher
from ..models import Region
from ..models import Topic
from ..tasks import daily_update_advertisers
from ..utils import get_ad_day
from .common import ONE_PIXEL_PNG_BYTES


User = get_user_model()


class TestAdvertiserDashboardViews(TestCase):
    """Test the advertiser dashboard interface for creating and updating ads."""

    def setUp(self):
        self.publisher = get(
            Publisher, slug="test-publisher", allow_paid_campaigns=True
        )

        self.advertiser = get(
            Advertiser, name="Test Advertiser", slug="test-advertiser"
        )
        self.campaign = get(
            Campaign,
            name="Test Campaign",
            slug="test-campaign",
            advertiser=self.advertiser,
            campaign_type=PAID_CAMPAIGN,
        )
        self.flight = get(
            Flight,
            name="Test Flight",
            slug="test-flight",
            campaign=self.campaign,
            live=True,
            cpc=2.0,
            sold_clicks=2000,
            targeting_parameters={
                "include_countries": ["US", "CA"],
                "exclude_countries": ["DE"],
                "include_keywords": ["python"],
                "include_metro_codes": [205],
                "include_state_provinces": ["CA", "NY"],
            },
        )

        self.ad1 = get(
            Advertisement,
            name="Test Ad 1",
            slug="test-ad-1",
            flight=self.flight,
            image=None,
            content="ad text",
        )
        self.ad2 = get(
            Advertisement,
            name="Test Ad 2",
            slug="test-ad-2",
            flight=self.flight,
            image=SimpleUploadedFile(
                name="test.png", content=ONE_PIXEL_PNG_BYTES, content_type="image/png"
            ),
        )
        self.ad3 = get(
            Advertisement,
            name="Test Ad 3",
            slug="test-ad-3",
            flight=self.flight,
            image=None,
        )

        self.ad_type1 = get(
            AdType,
            name="Ad Type",
            has_image=False,
            max_text_length=100,
            description="test",
        )
        self.ad_type2 = get(
            AdType,
            name="Ad Type 2",
            has_image=True,
            image_height=None,
            image_width=None,
            max_text_length=1000,
            allowed_html_tags="",
        )
        self.ad_type3 = get(
            AdType,
            name="Ad Type 3",
            has_image=False,
            image_height=None,
            image_width=None,
            max_text_length=100,
            allowed_html_tags="",
        )

        self.ad1.ad_types.add(self.ad_type1)
        self.ad2.ad_types.add(self.ad_type2)
        self.ad3.ad_types.add(self.ad_type3)

        self.user = get(
            get_user_model(),
            name="test user",
            email="test@example.com",
            advertisers=[self.advertiser],
        )
        self.staff_user = get(
            get_user_model(),
            is_staff=True,
            name="Staff User",
            email="staff@example.com",
        )

        self.factory = RequestFactory()

    def test_advertiser_overview(self):
        url = reverse(
            "advertiser_main", kwargs={"advertiser_slug": self.advertiser.slug}
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        # Flight is "over"
        self.flight.live = False
        self.flight.start_date = get_ad_day().date() - datetime.timedelta(days=35)
        self.flight.end_date = get_ad_day().date() - datetime.timedelta(days=5)
        self.flight.save()

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "no active or upcoming flights")

        # Flight is live and ongoing
        self.flight.end_date = get_ad_day().date() + datetime.timedelta(days=5)
        self.flight.live = True
        self.flight.save()

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.flight.name)

        # New advertiser - gets the first time experience
        self.assertContains(
            response,
            "There are a few steps to getting started with your first ad campaign with us",
        )

        # Offer an ad
        request = self.factory.get("/")
        self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.ad_type1,
            div_id="foo",
            keywords=None,
        )
        daily_update_advertisers()

        response = self.client.get(url)
        self.assertNotContains(
            response,
            "There are a few steps to getting started with your first ad campaign with us",
        )
        self.assertContains(
            response, f"Month to date overview for {self.advertiser.name}"
        )

    def test_advertiser_choose(self):
        url = reverse("advertiser_choose", args=["advertiser_stripe_portal"])

        # Anonymous users are sent to log in
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        # A single advertiser redirects straight there, keeping the query string
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("advertiser_choose", args=["advertiser_report"]),
            {"start_date": "2026-01-01"},
        )
        self.assertRedirects(
            response,
            reverse("advertiser_report", args=[self.advertiser.slug])
            + "?start_date=2026-01-01",
            fetch_redirect_response=False,
        )

        # URL names that don't take just an advertiser slug are a 404
        for next_name in ("flight_detail", "dashboard-home", "nonexistent"):
            response = self.client.get(reverse("advertiser_choose", args=[next_name]))
            self.assertEqual(response.status_code, 404)

        # Several advertisers get a list to choose from
        other = get(Advertiser, name="Other Advertiser", slug="other-advertiser")
        self.user.advertisers.add(other)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, reverse("advertiser_stripe_portal", args=[other.slug])
        )
        self.assertContains(
            response,
            reverse("advertiser_stripe_portal", args=[self.advertiser.slug]),
        )

        # No advertisers explains why there's nothing to choose
        self.client.force_login(self.staff_user)
        response = self.client.get(url)
        self.assertContains(response, "does not have access to any advertisers")

    def test_flight_list_view(self):
        url = reverse("flight_list", kwargs={"advertiser_slug": self.advertiser.slug})

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.flight.name)

        # Make it a reporter who can't request a new flight
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Request a new flight")

        # Test that single flight does not show total budget row
        self.assertNotContains(response, "Total")

        # Add another flight in the same state (Current)
        get(
            Flight,
            name="Test Flight 2",
            slug="test-flight-2",
            campaign=self.campaign,
            live=True,
            cpc=1.5,
            sold_clicks=1000,
            start_date=get_ad_day().date() - datetime.timedelta(days=1),
        )

        response = self.client.get(url)
        # self.flight is 2000 clicks * 2.0 CPC = $4,000.00
        # flight2 is 1000 clicks * 1.5 CPC = $1,500.00
        # Total = $5,500.00
        self.assertContains(response, "$4,000.00")
        self.assertContains(response, "$1,500.00")
        self.assertContains(response, "Total")
        self.assertContains(response, "$5,500.00")

    def test_flight_list_total_budget_rounding(self):
        """Total budget matches the sum of displayed rounded flight budgets."""
        url = reverse("flight_list", kwargs={"advertiser_slug": self.advertiser.slug})
        self.client.force_login(self.user)

        # Create 4 upcoming CPM flights whose sold_impressions were truncated from
        # whole-dollar budgets ($64k, $40k, $12k, $4k) at $5.10 CPM.
        # Each flight's unrounded projected_total_value() is slightly under the
        # whole dollar (within half a cent), so each displays as .00 individually,
        # while their unrounded sum is 119999.991 (which would round to $119,999.99).
        cpm = 5.10
        start_date = get_ad_day().date() + datetime.timedelta(days=10)
        end_date = get_ad_day().date() + datetime.timedelta(days=40)
        for idx, budget in enumerate((64000, 40000, 12000, 4000), start=1):
            get(
                Flight,
                name=f"Upcoming CPM Flight {idx}",
                slug=f"upcoming-cpm-flight-{idx}",
                campaign=self.campaign,
                live=True,
                cpc=0,
                sold_clicks=0,
                cpm=cpm,
                sold_impressions=int(budget * 1000 / cpm),
                start_date=start_date,
                end_date=end_date,
            )

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "$64,000.00")
        self.assertContains(response, "$40,000.00")
        self.assertContains(response, "$12,000.00")
        self.assertContains(response, "$4,000.00")
        self.assertContains(response, "$120,000.00")
        self.assertNotContains(response, "$119,999.99")

    def test_flight_detail_view(self):
        url = reverse(
            "flight_detail",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ad1.name)

        # Set to a CPM flight
        self.flight.cpm = 2.0
        self.flight.cpc = 0
        self.flight.sold_clicks = 0
        self.flight.sold_impressions = 10000
        self.flight.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ad1.name)

        # Make it a reporter who can't edit
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Create advertisement")

    def test_flight_detail_view_ad_ordering(self):
        url = reverse(
            "flight_detail",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        self.client.force_login(self.user)

        self.ad3.live = True
        self.ad3.save()

        # Disable ad1 and then ad2 - ad2 is the most recently updated
        self.ad1.live = False
        self.ad1.save()
        self.ad2.live = False
        self.ad2.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["live_ads"]), [self.ad3])

        # Disabled ads are sorted by most recently updated, not alphabetically
        self.assertEqual(list(response.context["disabled_ads"]), [self.ad2, self.ad1])

        # Updating ad1 moves it to the top of the disabled list
        self.ad1.save()

        response = self.client.get(url)
        self.assertEqual(list(response.context["disabled_ads"]), [self.ad1, self.ad2])

    def test_flight_detail_metadata(self):
        url = reverse(
            "flight_detail",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        self.client.force_login(self.user)

        self.flight.prioritize_ads_ctr = False
        self.flight.save()

        resp = self.client.get(url)
        self.assertContains(resp, "Ads are chosen round-robin")

        self.campaign.campaign_type = PUBLISHER_HOUSE_CAMPAIGN
        self.campaign.save()

        resp = self.client.get(url)
        self.assertContains(resp, "House ads controlled by the publisher")

        # Test some includes
        self.flight.targeting_parameters = {
            "include_regions": ["us-ca"],
            "include_topics": ["security-privacy"],
            "include_publishers": ["readthedocs"],
            "include_domains": ["example.com"],
        }
        self.flight.prioritize_ads_ctr = True
        self.flight.save()

        resp = self.client.get(url)
        # self.fail(resp.content)
        self.assertContains(resp, "Ads with higher CTR are prioritized")
        self.assertContains(resp, "Topics:")
        self.assertContains(resp, "Security &amp; privacy")
        self.assertContains(resp, "Include regions:")
        self.assertContains(resp, "US &amp; Canada")
        self.assertContains(resp, "Include publishers")
        self.assertContains(resp, "Include domains")

        # Test some excludes
        self.flight.targeting_parameters = {
            "exclude_regions": ["us-ca"],
            "exclude_publishers": ["readthedocs"],
            "exclude_domains": ["example.com"],
            "mobile_traffic": "exclude",
            "days": ["saturday", "sunday"],
        }
        self.flight.save()

        resp = self.client.get(url)
        self.assertContains(resp, "Exclude regions")
        self.assertContains(resp, "Exclude publishers")
        self.assertContains(resp, "Exclude domains")
        self.assertContains(resp, "Mobile traffic: exclude")
        self.assertContains(resp, "Days: Saturday, Sunday")

        # Non-staff user should not see traffic cap even if set
        self.flight.traffic_cap = {"countries": {"US": 0.5}}
        self.flight.save()

        resp = self.client.get(url)
        self.assertNotContains(resp, "Traffic cap")

        # Staff user should see traffic cap
        self.client.force_login(self.staff_user)
        resp = self.client.get(url)
        self.assertContains(resp, "Traffic cap")

    def test_flight_create_view(self):
        url = reverse(
            "flight_create",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
            },
        )

        # Anonymous - no access
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["location"].startswith("/accounts/login/"))

        # Regular user - no access
        self.client.force_login(self.user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        # Staff user still requires permission
        self.client.force_login(self.staff_user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        self.staff_user.user_permissions.add(
            Permission.objects.get(
                codename="add_flight",
                content_type=ContentType.objects.get_for_model(Flight),
            )
        )
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.advertiser.name)

        name = "My new test flight"
        data = {
            "name": name,
            "campaign": self.campaign.pk,
        }
        resp = self.client.post(url, data=data)
        self.assertEqual(resp.status_code, 302)

        self.assertTrue(self.campaign.flights.filter(name=name).exists())

    def test_flight_update_view(self):
        url = reverse(
            "flight_update",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        # Anonymous - no access
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["location"].startswith("/accounts/login/"))

        # Regular user - no access
        self.client.force_login(self.user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        # Staff user still requires permission
        self.client.force_login(self.staff_user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        self.staff_user.user_permissions.add(
            Permission.objects.get(
                codename="change_flight",
                content_type=ContentType.objects.get_for_model(Flight),
            )
        )
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.flight.name)
        self.assertEqual(resp.context["form"].fields["niche_distance"].initial, 0.6)

        new_name = "New Name"

        data = {
            "name": new_name,
            "cpc": 2.5,
            "cpm": 0,
            "sold_clicks": 250,
            "sold_impressions": 0,
            "live": False,
            "start_date": get_ad_day().date(),
            "end_date": get_ad_day().date() + datetime.timedelta(days=2),
            "priority_multiplier": 1,
            "include_countries": "US  ,  CN",
            "exclude_countries": "",
            "include_keywords": "python, django",
            "niche_distance": 0.5,
            "niche_urls": "\n".join(
                [
                    # Make sure comments are stripped properly
                    "https://example.com/niche1/ ",
                    "https://example.com/niche2/",
                ]
            ),
        }
        resp = self.client.post(url, data=data)
        self.assertEqual(resp.status_code, 302)

        # Verify the DB was updated
        self.flight.refresh_from_db()
        self.assertEqual(self.flight.name, new_name)
        self.assertFalse(self.flight.live)
        self.assertAlmostEqual(self.flight.cpc, 2.5)
        self.assertEqual(self.flight.sold_clicks, 250)
        self.assertEqual(self.flight.included_countries, ["US", "CN"])
        self.assertEqual(self.flight.excluded_countries, [])
        self.assertEqual(self.flight.included_keywords, ["python", "django"])
        self.assertEqual(self.flight.niche_targeting, 0.5)

        # Analyzer is always running in testing - no need to check installed apps here
        # However, we are going to import it in the function just in case
        from ..analyzer.models import AnalyzedAdvertiserUrl  # noqa

        self.assertEqual(
            AnalyzedAdvertiserUrl.objects.filter(
                advertiser=self.advertiser, flights=self.flight
            ).count(),
            2,
        )

        # Ensure we didn't overwrite the metro and state/province targeting
        self.assertEqual(self.flight.included_state_provinces, ["CA", "NY"])
        self.assertEqual(self.flight.included_metro_codes, [205])

        # Test the no existing targeting case
        self.flight.targeting_parameters = None
        self.flight.save()
        data["include_countries"] = "US,CA"
        resp = self.client.post(url, data=data)
        self.assertEqual(resp.status_code, 302)
        self.flight.refresh_from_db()
        self.assertEqual(self.flight.included_countries, ["US", "CA"])

    def test_flight_update_invalid(self):
        url = reverse(
            "flight_update",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        self.client.force_login(self.staff_user)
        self.staff_user.user_permissions.add(
            Permission.objects.get(
                codename="change_flight",
                content_type=ContentType.objects.get_for_model(Flight),
            )
        )

        self.flight.targeting_parameters = {
            "niche_targeting": 0.35,
        }
        self.flight.save()

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Niche: Similarity 0.35 to")

        data = {
            "name": "New Name",
            "cpc": 2.5,
            "cpm": 0,
            "sold_clicks": 250,
            "sold_impressions": 0,
            "live": False,
            "start_date": get_ad_day().date(),
            "end_date": get_ad_day().date() + datetime.timedelta(days=2),
            "priority_multiplier": 1,
            "include_countries": "ABC",
            "exclude_countries": "",
            "include_keywords": "python, django",
            "niche_distance": 0.25,
            "niche_urls": "\n".join(
                [
                    "https://example.com/niche1/",
                    "invalid-url",
                ]
            ),
        }
        resp = self.client.post(url, data=data)
        self.assertEqual(resp.status_code, 200)

        self.assertContains(resp, "&#x27;invalid-url&#x27; is an invalid URL")
        self.assertContains(resp, "ABC is not a valid country code")

    def test_flight_autorenew_view(self):
        """Check that automatic renewals are working."""
        url = reverse(
            "flight_auto_renew",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        self.assertFalse(self.flight.auto_renew)

        # Anonymous - no access
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["location"].startswith("/accounts/login/"))

        user_no_advertisers = get(
            get_user_model(),
            name="test user2",
            email="test2@example.com",
        )

        # Regular user - no access
        self.client.force_login(user_no_advertisers)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        # Regular user - access to this advertiser
        self.client.force_login(self.user)

        # Make it a reporter who can't access
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Flight auto-renewal")

        resp = self.client.post(
            url,
            data={
                "auto_renew": True,
            },
            follow=True,
        )

        self.assertEqual(resp.status_code, 200)
        self.assertContains(
            resp,
            "Your flight will automatically renew when complete.",
        )
        self.flight.refresh_from_db()
        self.assertTrue(self.flight.auto_renew)

        resp = self.client.post(
            url,
            data={
                "auto_renew": False,
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(
            resp,
            "Your flight will not automatically renew when complete. "
            "Your account manager will contact you about renewing.",
        )
        self.flight.refresh_from_db()
        self.assertFalse(self.flight.auto_renew)

    def test_flight_renew_view(self):
        url = reverse(
            "flight_renew",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        # Anonymous - no access
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["location"].startswith("/accounts/login/"))

        # Regular user - no access
        self.client.force_login(self.user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        # Staff user still requires permission
        self.client.force_login(self.staff_user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        self.staff_user.user_permissions.add(
            Permission.objects.get(
                codename="change_flight",
                content_type=ContentType.objects.get_for_model(Flight),
            )
        )
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.flight.name)

        # Save a small update to the flight we're copying
        # We will verify this was copied
        self.flight.priority_multiplier = 10
        self.flight.save()

        new_name = "Renewed Flight"
        today = get_ad_day().date()

        data = {
            "name": new_name,
            "campaign": self.flight.campaign.pk,
            "cpc": 2.5,
            "cpm": 0,
            "sold_clicks": 250,
            "sold_impressions": 0,
            "live": False,
            "start_date": today,
            "end_date": today + datetime.timedelta(days=20),
            "advertisements": [self.ad1.pk, self.ad2.pk],
        }
        resp = self.client.post(url, data=data, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Successfully created new flight")
        self.assertContains(resp, "via renewal")

        # Verify the new flight was created in the DB
        new_flight = Flight.objects.filter(name=new_name).first()
        self.assertIsNotNone(new_flight)
        self.assertFalse(new_flight.live)
        self.assertAlmostEqual(new_flight.cpc, 2.5)
        self.assertEqual(new_flight.sold_clicks, 250)

        # Fields not on the form
        self.assertEqual(new_flight.included_countries, ["US", "CA"])
        self.assertEqual(new_flight.included_keywords, ["python"])
        self.assertEqual(
            new_flight.priority_multiplier, self.flight.priority_multiplier
        )

        # Ensure the ads were copied and live
        self.assertEqual(new_flight.advertisements.all().count(), 2)
        for ad in new_flight.advertisements.all():
            self.assertTrue(ad.live)

    @override_settings(
        # Use the memory email backend instead of front for testing
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONT_ENABLED=True,
    )
    def test_flight_request_view(self):
        url = reverse(
            "flight_request",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
            },
        )

        # Anonymous - no access
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["location"].startswith("/accounts/login/"))

        # Regular user - access to this advertiser
        self.client.force_login(self.user)

        # Make it a reporter who can't access
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        self.client.force_login(self.user)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Request a new flight")

        # Not modeled on an old flight
        resp = self.client.get(url + "?old_flight=&next=step-2")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(
            resp,
            "Your account manager will be notified to review your ads and targeting.",
        )

        backend = get_backend()
        backend.reset_messages()

        # Set regions and topics that are available to be chosen
        Region.objects.filter(slug__in=Region.NON_OVERLAPPING_REGIONS).update(
            selectable=True
        )
        Topic.objects.filter(
            slug__in=(
                "devops",
                "backend-web",
                "frontend-web",
                "data-science",
                "security-privacy",
            )
        ).update(selectable=True)

        new_name = "My New Flight"
        today = get_ad_day().date()
        budget = "3599"
        note = "This is a note that should appear in the email"
        data = {
            "name": new_name,
            "start_date": today,
            "end_date": today + datetime.timedelta(days=20),
            "advertisements": [],
            "budget": budget,
            "regions": ["us-ca"],
            "topics": ["devops"],
            "note": note,
        }

        resp = self.client.post(
            url + "?old_flight=&next=step-2", data=data, follow=True
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Successfully setup a new")
        self.assertContains(resp, "notified your account manager")

        # Email to account manager was sent with budget and note
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith("New Flight Request"))
        html_body = mail.outbox[0].body
        self.assertTrue(note in html_body)
        self.assertTrue(budget in html_body)

        # Verify the slack message was sent
        messages = backend.retrieve_messages()
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0]["text"].startswith("New flight request: User="))
        self.assertTrue(budget in messages[0]["text"])
        self.assertTrue(note in messages[0]["text"])

        new_flight = Flight.objects.filter(name=new_name).first()
        self.assertIsNotNone(new_flight)
        self.assertFalse(new_flight.live)
        self.assertEqual(new_flight.targeting_parameters["include_regions"], ["us-ca"])
        self.assertEqual(new_flight.targeting_parameters["include_topics"], ["devops"])

        backend.reset_messages()

        # Modeled on a past flight
        resp = self.client.get(url + "?old_flight=" + self.flight.slug + "&next=step-2")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(
            resp,
            "Your account manager will be notified to review your ads and targeting.",
        )

        resp = self.client.post(url, data=data, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Successfully setup a new")

        # Modeled on a CPM flight rounds sold_impressions to the nearest integer
        cpm_flight = get(
            Flight,
            name="Old CPM Flight",
            slug="old-cpm-flight",
            campaign=self.campaign,
            live=False,
            cpc=0,
            sold_clicks=0,
            cpm=5.95,
            sold_impressions=672269,
            targeting_parameters={},
            start_date=today - datetime.timedelta(days=30),
            end_date=today - datetime.timedelta(days=1),
        )
        cpm_data = {
            **data,
            "name": "Renewed CPM Flight",
            "budget": "4000",
        }
        resp = self.client.post(
            url + "?old_flight=" + cpm_flight.slug + "&next=step-2",
            data=cpm_data,
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        renewed_cpm_flight = Flight.objects.get(name="Renewed CPM Flight")
        # 4000 * 1000 / 5.95 = 672268.9075... -> rounds to 672269 (not truncated to 672268)
        self.assertEqual(renewed_cpm_flight.sold_impressions, 672269)

    def test_ad_detail_view(self):
        url = reverse(
            "advertisement_detail",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
                "advertisement_slug": self.ad1.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ad1.name)

        # Make it a reporter who can't access
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Edit advertisement")

    def test_ad_update_view(self):
        url = reverse(
            "advertisement_update",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
                "advertisement_slug": self.ad1.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.user)

        # Make it a reporter who can't access
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ad1.name)

        data = {
            "name": "New Name",
            "live": True,
            "link": "http://example.com",
            "headline": "Some Company: ",
            "content": "Sample text",
            "image": "",
            "ad_types": [self.ad_type1.pk],
        }
        response = self.client.post(url, data=data)
        self.assertEqual(response.status_code, 302, response.content)

        # Verify the DB was updated
        self.ad1.refresh_from_db()
        self.assertEqual(self.ad1.name, data["name"])

    def test_ad_create_view(self):
        url = reverse(
            "advertisement_create",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.user)

        # Make it a reporter who can't access
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Create advertisement")

        data = {
            "name": "New Name",
            "live": True,
            "link": "http://example.com",
            "headline": "Some Company: ",
            "content": "Sample text",
            "image": "",
            "ad_types": [self.ad_type1.pk],
        }
        response = self.client.post(url, data=data)
        self.assertEqual(response.status_code, 302)

        self.assertTrue(
            Advertisement.objects.filter(flight=self.flight, name="New Name").exists()
        )

    def test_ad_delete_view(self):
        url = reverse(
            "advertisement_remove",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
                "advertisement_slug": self.ad1.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.user)

        # Make it a reporter who can't access
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Remove advertisement")

        # Can remove ad1 - no impressions
        response = self.client.post(url, data={}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Successfully removed advertisement")

        self.assertFalse(Advertisement.objects.filter(pk=self.ad1.pk).exists())

    def test_ad_delete_view_fail(self):
        url = reverse(
            "advertisement_remove",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
                "advertisement_slug": self.ad1.slug,
            },
        )

        self.client.force_login(self.user)
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Remove advertisement")

        # Add an offer to ad1 so it can't be removed
        request = self.factory.get("/")
        self.ad1.offer_ad(
            request=request,
            publisher=self.publisher,
            ad_type_slug=self.ad_type1,
            div_id="foo",
            keywords=None,
        )

        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

        # Can't remove ad1 with a POST either
        response = self.client.post(url, data={})
        self.assertEqual(response.status_code, 404)

        self.assertTrue(Advertisement.objects.filter(pk=self.ad1.pk).exists())

    def test_ad_bulk_create_view(self):
        url = reverse(
            "advertisement_bulk_create",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Bulk create ads")

        with open(
            settings.BASE_DIR + "/adserver/tests/data/bulk_ad_upload_invalid.csv"
        ) as fd:
            resp = self.client.post(
                url,
                data={
                    "advertisements": fd,
                },
            )

            self.assertEqual(resp.status_code, 200)
            self.assertContains(
                resp, "Total text for &#x27;Invalid Ad1&#x27; must be 100 or less"
            )

        with open(settings.BASE_DIR + "/adserver/tests/data/bulk_ad_upload.csv") as fd:
            resp = self.client.post(
                url,
                data={
                    "advertisements": fd,
                },
            )

            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Preview and save your ads")

            soup = bs4.BeautifulSoup(resp.content, features="html.parser")
            elem = soup.find("input", attrs={"name": "signed_advertisements"})
            self.assertIsNotNone(elem)

            signed_ads = elem.attrs["value"]

        resp = self.client.post(
            url,
            follow=True,
            data={
                "signed_advertisements": signed_ads,
            },
        )

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Successfully uploaded")

        signed_ads = "invalid"
        resp = self.client.post(
            url,
            follow=True,
            data={
                "signed_advertisements": signed_ads,
            },
        )

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Upload expired or invalid")

    def test_ad_bulk_create_invalid_redirect(self):
        # invalid data to bulk create
        url = reverse(
            "advertisement_bulk_create",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )
        self.client.force_login(self.user)
        # Empty POST without advertisements or signed_advertisements should be invalid (depending on form)
        # If form.is_valid() is False, it redirects to get_error_url()
        resp = self.client.post(url, data={})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp["location"],
            reverse(
                "advertisement_bulk_create",
                kwargs={
                    "advertiser_slug": self.advertiser.slug,
                    "flight_slug": self.flight.slug,
                },
            ),
        )

    def test_ad_copy_invalid_order(self):
        url = reverse(
            "advertisement_copy",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )
        self.client.force_login(self.user)
        resp = self.client.get(url, {"order": "invalid-order"})
        self.assertEqual(resp.status_code, 200)
        # It should default to the first ordering option

    def test_ad_copy_valid_order(self):
        url = reverse(
            "advertisement_copy",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )
        self.client.force_login(self.user)
        # Assuming "created" is a valid order (it usually is in these views)
        resp = self.client.get(url, {"order": "created"})
        self.assertEqual(resp.status_code, 200)

    def test_stripe_portal_view_no_customer(self):
        url = reverse(
            "advertiser_stripe_portal", kwargs={"advertiser_slug": self.advertiser.slug}
        )
        self.client.force_login(self.user)
        self.advertiser.djstripe_customer = None
        self.advertiser.save()
        resp = self.client.get(url, follow=True)
        # Check messages in the request if response doesn't render them
        msgs = [m.message for m in get_messages(resp.wsgi_request)]
        self.assertIn("You can't access the billing portal.", msgs)

    @mock.patch("adserver.views.settings")
    def test_stripe_portal_view_no_key(self, mock_settings):
        # Mock settings to have no STRIPE_LIVE_SECRET_KEY
        mock_settings.STRIPE_LIVE_SECRET_KEY = None
        # Other settings need to be present
        mock_settings.DEBUG = False
        mock_settings.TESTING = True
        customer = get(Customer)
        self.advertiser.djstripe_customer = customer
        self.advertiser.save()

        url = reverse(
            "advertiser_stripe_portal", kwargs={"advertiser_slug": self.advertiser.slug}
        )
        self.client.force_login(self.user)
        resp = self.client.get(url, follow=True)
        msgs = [m.message for m in get_messages(resp.wsgi_request)]
        self.assertIn("Billing portal is not configured", msgs)

    @mock.patch("adserver.views.stripe.billing_portal.Session.create")
    def test_stripe_portal_view_success(self, mock_create):
        mock_create.return_value = mock.Mock(url="http://stripe.com/portal")
        customer = get(Customer)
        self.advertiser.djstripe_customer = customer
        self.advertiser.save()

        url = reverse(
            "advertiser_stripe_portal", kwargs={"advertiser_slug": self.advertiser.slug}
        )
        self.client.force_login(self.user)
        # Ensure STRIPE_LIVE_SECRET_KEY is set (or mocked as set)
        with self.settings(STRIPE_LIVE_SECRET_KEY="sk_test_123"):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp["Location"], "http://stripe.com/portal")

    @override_settings(
        FRONT_ENABLED=True,
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    )
    def test_flight_request_front_enabled(self):
        # This view requires an old_flight to be passed in GET
        url = reverse(
            "flight_request", kwargs={"advertiser_slug": self.advertiser.slug}
        )
        url += f"?old_flight={self.flight.slug}"
        self.client.force_login(self.user)
        data = {
            "name": "New Flight",
            "campaign": self.campaign.pk,
            "budget": "100",
            "note": "Test note",
            "start_date": "2026-01-10",
            "end_date": "2026-02-10",
        }
        resp = self.client.post(url, data=data)
        self.assertEqual(resp.status_code, 302)
        # Check that slack and email were "sent"
        self.assertEqual(len(mail.outbox), 1)

    def test_ad_copy_view(self):
        url = reverse(
            "advertisement_copy",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.user)

        # Make it a reporter who can't access
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_REPORTER
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        response = self.client.get(url)
        self.assertContains(response, "Re-use your previous ads")
        self.assertContains(response, self.ad1.name)

        # Perform the copy - new ad isn't live by default
        count_ads = Advertisement.objects.all().count()
        live_ads = Advertisement.objects.filter(live=True).count()
        response = self.client.post(
            url, data={"advertisements": [self.ad1.pk]}, follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Successfully copied 1 ads to flight")
        # Ads is +1 but live ads is the same
        self.assertEqual(Advertisement.objects.all().count(), count_ads + 1)
        self.assertEqual(Advertisement.objects.filter(live=True).count(), live_ads)

        # Copy again - new ad is live
        live_ads = Advertisement.objects.filter(live=True).count()
        response = self.client.post(
            url,
            data={"advertisements": [self.ad1.pk], "live_after_copy": True},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Successfully copied 1 ads to flight")
        self.assertEqual(Advertisement.objects.filter(live=True).count(), live_ads + 1)

    def test_deprecated_ad_type(self):
        url = reverse(
            "advertisement_create",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
            },
        )

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ad_type3.name)

        # Deprecate the ad type
        self.ad_type3.name += " (Deprecated)"
        self.ad_type3.deprecated = True
        self.ad_type3.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.ad_type3.name)

        # Ad3 has ad type 3
        url = reverse(
            "advertisement_update",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "flight_slug": self.flight.slug,
                "advertisement_slug": self.ad3.slug,
            },
        )

        # Since ad3 has ad type 3, that option is shown
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.ad_type3.name)

    def test_authorized_users(self):
        url = reverse(
            "advertiser_users",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        # Make it a manager who can't invite users
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.user.name)
        self.assertContains(response, self.user.email)
        self.assertNotContains(response, "Invite user")

        self.user.advertisers.remove(self.advertiser)

        self.client.force_login(self.staff_user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.user.name)
        self.assertContains(response, "There are no authorized users")

    def test_authorized_users_remove(self):
        url = reverse(
            "advertiser_users_remove",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
                "user_id": self.user.id,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        self.client.force_login(self.staff_user)

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.user.name)
        self.assertContains(response, self.user.email)

        # Remove the user from the advertiser
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.user.advertisers.count(), 0)

        # This user is no longer part of this advertiser
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    def test_authorized_users_invite(self):
        url = reverse(
            "advertiser_users_invite",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
            },
        )

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        # Make it a manager who can't invite users
        member = UserAdvertiserMember.objects.get(
            user=self.user, advertiser=self.advertiser
        )
        member.role = UserAdvertiserMember.ROLE_MANAGER
        member.save()

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        member.role = UserAdvertiserMember.ROLE_ADMIN
        member.save()

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invite user to")

        response = self.client.post(
            url,
            data={
                "name": "Another User",
                "email": "another@example.com",
                "role": UserAdvertiserMember.ROLE_MANAGER,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Successfully invited")

    def test_authorized_users_invite_existing(self):
        url = reverse(
            "advertiser_users_invite",
            kwargs={
                "advertiser_slug": self.advertiser.slug,
            },
        )

        self.client.force_login(self.user)

        name = "Another User"
        email = "another@example.com"

        response = self.client.post(
            url,
            data={
                "name": name,
                "email": email,
                "role": UserAdvertiserMember.ROLE_MANAGER,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Successfully invited")
        self.assertEqual(User.objects.filter(email=email).count(), 1)

        # Invite the same user again to check that the user isn't created again
        response = self.client.post(
            url,
            data={
                "name": "Yet Another User",
                "email": email,
                "role": UserAdvertiserMember.ROLE_MANAGER,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Successfully invited")
        self.assertEqual(User.objects.filter(email=email).count(), 1)
        self.assertEqual(User.objects.filter(name=name).count(), 1)
        self.assertEqual(
            UserAdvertiserMember.objects.filter(
                advertiser=self.advertiser, user__email=email
            ).count(),
            1,
        )

        # The 2nd request didn't create a user or update the user's name
        self.assertEqual(User.objects.filter(name="Yet Another User").count(), 0)
