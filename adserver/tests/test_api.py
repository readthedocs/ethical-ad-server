import datetime
import json
import re
import urllib
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import Client
from django.test import TestCase
from django.test import override_settings
from django.test.client import RequestFactory
from django.urls import reverse
from django.utils import timezone
from django_dynamic_fixture import get
from rest_framework.authtoken.models import Token

from .. import utils as adserver_utils
from ..api.permissions import AdDecisionPermission
from ..api.permissions import AdvertiserPermission
from ..api.permissions import PublisherPermission
from ..constants import CLICKS
from ..constants import COMMUNITY_CAMPAIGN
from ..constants import HOUSE_CAMPAIGN
from ..constants import PAID_CAMPAIGN
from ..constants import VIEWS
from ..models import AdType
from ..models import Advertisement
from ..models import Advertiser
from ..models import Campaign
from ..models import Click
from ..models import Flight
from ..models import GeoImpression
from ..models import Offer
from ..models import Publisher
from ..models import PublisherGroup
from ..models import View
from ..utils import GeolocationData


class ApiPermissionTest(TestCase):
    def setUp(self):
        self.advertiser = get(Advertiser, slug="test-advertiser")
        self.publisher = get(
            Publisher,
            slug="test-publisher",
            unauthed_ad_decisions=False,
            allow_paid_campaigns=True,
        )

        self.ad_decision_permission = AdDecisionPermission()
        self.publisher_permission = PublisherPermission()
        self.advertiser_permission = AdvertiserPermission()

        self.user = get(get_user_model(), email="test1@example.com")
        self.staff_user = get(
            get_user_model(), email="test2@example.com", is_staff=True
        )

        self.factory = RequestFactory()
        self.request = self.factory.get("/")
        self.request.user = AnonymousUser()

    def test_publisher_permission(self):
        # obj is not a publisher
        self.assertFalse(
            self.publisher_permission.has_object_permission(self.request, None, None)
        )
        self.assertFalse(
            self.publisher_permission.has_object_permission(
                self.request, None, self.advertiser
            )
        )

        # User not authed
        self.assertFalse(
            self.publisher_permission.has_object_permission(
                self.request, None, self.publisher
            )
        )

        self.request.user = self.user

        # No access on publisher
        self.assertFalse(
            self.publisher_permission.has_object_permission(
                self.request, None, self.publisher
            )
        )

        self.user.publishers.add(self.publisher)

        self.assertTrue(
            self.publisher_permission.has_object_permission(
                self.request, None, self.publisher
            )
        )

        self.request.user = self.staff_user
        self.assertTrue(
            self.publisher_permission.has_object_permission(
                self.request, None, self.publisher
            )
        )

    def test_ad_decision_permission(self):
        # obj is not a publisher
        self.assertFalse(
            self.ad_decision_permission.has_object_permission(self.request, None, None)
        )
        self.assertFalse(
            self.ad_decision_permission.has_object_permission(
                self.request, None, self.advertiser
            )
        )

        # User not authed
        self.assertFalse(
            self.ad_decision_permission.has_object_permission(
                self.request, None, self.publisher
            )
        )

        self.publisher.unauthed_ad_decisions = True
        self.publisher.save()

        self.assertTrue(
            self.ad_decision_permission.has_object_permission(
                self.request, None, self.publisher
            )
        )

    def test_advertiser_permission(self):
        # obj is not a advertiser
        self.assertFalse(
            self.advertiser_permission.has_object_permission(self.request, None, None)
        )
        self.assertFalse(
            self.advertiser_permission.has_object_permission(
                self.request, None, self.publisher
            )
        )

        # User not authed
        self.assertFalse(
            self.advertiser_permission.has_object_permission(
                self.request, None, self.advertiser
            )
        )

        self.request.user = self.user

        # No access on publisher
        self.assertFalse(
            self.advertiser_permission.has_object_permission(
                self.request, None, self.advertiser
            )
        )

        self.user.advertisers.add(self.advertiser)

        self.assertTrue(
            self.advertiser_permission.has_object_permission(
                self.request, None, self.advertiser
            )
        )

        self.request.user = self.staff_user
        self.assertTrue(
            self.advertiser_permission.has_object_permission(
                self.request, None, self.advertiser
            )
        )


class BaseApiTest(TestCase):
    def setUp(self):
        self.publisher = self.publisher1 = get(
            Publisher,
            slug="test-publisher",
            unauthed_ad_decisions=False,
            allow_paid_campaigns=True,
        )
        self.publisher2 = get(
            Publisher,
            slug="another-publisher",
            unauthed_ad_decisions=False,
            allow_paid_campaigns=True,
        )
        self.publisher_group = get(PublisherGroup, name="ad network group")
        self.publisher_group.publishers.add(self.publisher)
        self.advertiser1 = get(
            Advertiser, name="Test Advertiser", slug="test-advertiser"
        )
        self.campaign = get(
            Campaign,
            slug="campaign-slug",
            advertiser=self.advertiser1,
            publisher_groups=[self.publisher_group],
        )
        self.flight = get(
            Flight, live=True, campaign=self.campaign, sold_clicks=1000, cpc=1.0
        )
        self.ad_type = get(AdType, has_image=False, slug="z")
        self.ad = get(
            Advertisement,
            slug="ad-slug",
            name="ad",
            link="http://example.com",
            image=None,
            live=True,
            flight=self.flight,
        )
        self.ad.ad_types.add(self.ad_type)

        self.ip_address = "8.8.8.8"
        self.user_agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_13_4) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/66.0.3359.181 Safari/537.36"

        self.placements = [{"div_id": "a", "ad_type": self.ad_type.slug}]
        self.data = {
            "placements": self.placements,
            "publisher": self.publisher.slug,
            "user_ua": self.user_agent,
            "user_ip": self.ip_address,
        }
        self.query_params = {
            "div_ids": "a",
            "ad_types": self.ad_type.slug,
            "priorities": 1,
            "publisher": self.publisher.slug,
        }

        self.user = get(get_user_model())
        self.user.publishers.add(self.publisher)
        self.token = Token.objects.create(user=self.user)
        self.url = reverse("api:decision")

        self.staff_user = get(
            get_user_model(), email="test-staff@example.com", is_staff=True
        )
        self.staff_token = Token.objects.create(user=self.staff_user)

        self.client = Client(headers={"authorization": "Token {}".format(self.token)})
        self.staff_client = Client(
            headers={"authorization": "Token {}".format(self.staff_token)}
        )
        # To be counted, the UA and IP must be valid, non-blocklisted/non-bots
        self.proxy_client = Client(
            headers={"user-agent": self.user_agent}, REMOTE_ADDR=self.ip_address
        )

        self.unauth_client = Client()

        # Clear the cache - for some reason, some cache values seem to linger between tests
        cache.clear()


class AdDecisionApiTests(BaseApiTest):
    def test_get_request(self):
        resp = self.client.get(self.url)

        # No data passed
        self.assertEqual(resp.status_code, 400)

        resp = self.client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

    def test_get_unauth_permissions(self):
        resp = self.unauth_client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 401)

        # Allow this publisher to request ads without API authorization
        self.publisher.unauthed_ad_decisions = True
        self.publisher.save()

        resp = self.unauth_client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

    def test_post_request(self):
        resp = self.client.post(self.url)
        self.assertTrue(400 <= resp.status_code <= 499)

        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

    def test_cors_headers(self):
        # Test CORS headers on GET request
        resp = self.client.get(
            self.url, self.query_params, headers={"origin": "https://example.com"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

        # Test CORS headers on POST request
        resp = self.client.post(
            self.url,
            json.dumps(self.data),
            content_type="application/json",
            headers={"origin": "https://example.com"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

        # Test CORS headers on OPTIONS preflight request
        resp = self.client.options(
            self.url,
            headers={
                "origin": "https://example.com",
                "access-control-request-method": "POST",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")
        self.assertIn("POST", resp.headers.get("Access-Control-Allow-Methods", ""))

    def test_invalid_auth(self):
        client = Client()
        resp = client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 401)

        client = Client(headers={"authorization": "invalid"})
        resp = client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 401)

    def test_no_placements(self):
        self.data["placements"] = []
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_not_live(self):
        self.ad.live = False
        self.ad.save()

        # Not live - shouldn't be displayed
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json, {})

    def test_ad_response_fields(self):
        # Test a new style ad
        self.ad.headline = "Test headline"
        self.ad.content = "Test ad body"
        self.ad.cta = "Test CTA"
        self.ad.text = ""
        self.ad.save()

        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertTrue("id" in resp_json)
        self.assertTrue("copy" in resp_json)
        self.assertEqual(resp_json["body"], "Test headline Test ad body Test CTA")
        self.assertEqual(resp_json["copy"]["headline"], self.ad.headline)
        self.assertEqual(resp_json["copy"]["cta"], self.ad.cta)
        self.assertEqual(resp_json["copy"]["content"], self.ad.content)
        self.assertTrue(self.ad.content in resp_json["text"])
        self.assertTrue("</a>" in resp_json["text"])
        self.assertTrue(
            resp_json["text"].endswith(
                '<strong class="ea-headline">Test headline </strong><span class="ea-body">Test ad body</span><strong class="ea-cta"> Test CTA</strong></a>'
            ),
            resp_json["text"],
        )

        # Test old style ad
        self.ad.headline = None
        self.ad.content = None
        self.ad.cta = None
        self.ad.text = "<a>This is only a test</a>"
        self.ad.save()

        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertTrue("id" in resp_json)
        self.assertTrue("copy" in resp_json)
        self.assertEqual(resp_json["body"], "This is only a test")
        self.assertEqual(resp_json["copy"]["headline"], "")
        self.assertEqual(resp_json["copy"]["cta"], "")
        self.assertEqual(resp_json["copy"]["content"], "This is only a test")
        self.assertTrue(
            resp_json["text"].endswith("This is only a test</a>"), resp_json["text"]
        )

    def test_force_ad(self):
        # Force ad on the unauthed client
        self.publisher.unauthed_ad_decisions = True
        self.publisher.save()

        # Ad does not exist
        self.data["force_ad"] = "unknown-slug"
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json, {})

        # Ensure the unauthed/JSONP client supports forcing an ad
        self.query_params["force_ad"] = "unknown-slug"
        resp = self.unauth_client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json, {})

        # Mark a live ad to non-live
        self.ad.live = False
        self.ad.save()

        # Forcing the ad ignores "live"
        self.data["force_ad"] = "ad-slug"
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertTrue("id" in resp_json)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Force the same ad with the unauth/JSONP client
        # Forcing an ad ignores campaign type checking
        self.query_params["campaign_types"] = "house"
        self.query_params["force_ad"] = "ad-slug"
        resp = self.unauth_client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertTrue("id" in resp_json)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

    def test_force_ad_counted(self):
        # Paid ads don't count
        # But ads can be forced even if the flight is not live
        self.ad.flight.live = False
        self.ad.flight.campaign.campaign_type = "paid"
        self.ad.flight.campaign.save()

        self.data["force_ad"] = "ad-slug"

        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertTrue("id" in resp.json())
        self.assertEqual(resp.json()["id"], "ad-slug")
        self.proxy_client.get(resp.json()["view_url"])
        offer = self.ad.offers.first()
        self.assertFalse(offer.viewed)
        self.assertFalse(offer.paid_eligible)

        # House ads are counted even when forced
        self.ad.flight.campaign.campaign_type = "house"
        self.ad.flight.campaign.save()

        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.proxy_client.get(resp.json()["view_url"])
        self.assertTrue(self.ad.offers.first().viewed)

    def test_force_campaign(self):
        # Force ad on the unauthed client
        self.publisher.unauthed_ad_decisions = True
        self.publisher.save()

        self.data["force_campaign"] = "unknown-campaign"
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json, {})

        # Ensure the unauthed/JSONP client supports forcing an ad
        self.query_params["force_campaign"] = "unknown-campaign"
        resp = self.unauth_client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json, {})

        # Force the ad campaign
        self.data["force_campaign"] = self.campaign.slug
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertTrue("id" in resp_json)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Force the same ad with the unauth/JSONP client
        self.query_params["force_campaign"] = self.campaign.slug
        resp = self.unauth_client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertTrue("id" in resp_json)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

    def test_unknown_ad_type(self):
        data = {
            "placements": [{"div_id": "a", "ad_type": "unknown"}],
            "publisher": self.publisher.slug,
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json, {}, resp_json)

    def test_invalid_publisher(self):
        # Missing publisher
        data = {"placements": [{"div_id": "a", "ad_type": "unknown"}]}
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400, resp.content)

        # Unknown publisher
        data["publisher"] = "does-not-exist"
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_publishers(self):
        # the user has no permissions on this publisher
        data = {"placements": self.placements, "publisher": self.publisher2.slug}
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 403, resp.content)

        self.user.publishers.add(self.publisher2)
        data = {"placements": self.placements, "publisher": self.publisher2.slug}
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {})

        # Allow this publisher on the campaign
        self.publisher_group.publishers.add(self.publisher2)
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

    def test_publisher_disabled(self):
        self.publisher2.disabled = True
        self.publisher2.save()

        self.user.publishers.add(self.publisher2)
        data = {"placements": self.placements, "publisher": self.publisher2.slug}
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json(), {"publisher": ["Disabled publisher"]})

    def test_publisher_groups(self):
        # Get an ad for the first publisher
        data = {"placements": self.placements, "publisher": self.publisher1.slug}
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Get an ad for this publisher except there are no eligible ads
        data["publisher"] = self.publisher2.slug
        resp = self.staff_client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {})

        # Add publisher 2 to the targeted publisher group
        self.publisher_group.publishers.add(self.publisher2)

        # Now there's an ad for publisher2
        resp = self.staff_client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Remove pub2 from the main targeted group
        # but create a second group with all publishers
        self.publisher_group.publishers.remove(self.publisher2)
        publisher_group_all = get(PublisherGroup, name="all pubs")
        publisher_group_all.publishers.add(self.publisher1)
        publisher_group_all.publishers.add(self.publisher2)
        self.campaign.publisher_groups.add(publisher_group_all)

        resp = self.staff_client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

    def test_campaign_types(self):
        community_campaign = get(
            Campaign,
            publisher_groups=[self.publisher_group],
            campaign_type=COMMUNITY_CAMPAIGN,
        )
        house_campaign = get(
            Campaign,
            publisher_groups=[self.publisher_group],
            campaign_type=HOUSE_CAMPAIGN,
        )

        data = {
            "placements": self.placements,
            "publisher": self.publisher.slug,
            "campaign_types": [PAID_CAMPAIGN],
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)
        self.assertEqual(resp_json["campaign_type"], PAID_CAMPAIGN)

        offer = Offer.objects.get(pk=resp_json["nonce"])
        self.assertTrue(offer.paid_eligible)

        # Try community only
        data["campaign_types"] = [COMMUNITY_CAMPAIGN]
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {}, resp_json)

        # Set the flight to a community campaign and verify that it is returned
        self.flight.campaign = community_campaign
        self.flight.save()
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)
        self.assertEqual(resp_json["campaign_type"], COMMUNITY_CAMPAIGN)
        offer = Offer.objects.get(pk=resp_json["nonce"])
        self.assertFalse(offer.paid_eligible)

        # Try multiple campaign types
        data["campaign_types"] = [PAID_CAMPAIGN, HOUSE_CAMPAIGN]
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {}, resp_json)

        # Set the flight to a house campaign and verify that it is returned
        self.flight.campaign = house_campaign
        self.flight.save()
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)
        self.assertEqual(resp_json["campaign_type"], HOUSE_CAMPAIGN)

        # try an invalid campaign type
        data["campaign_types"] = [PAID_CAMPAIGN, HOUSE_CAMPAIGN, "unknown"]
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400, resp.content)

        # No campaign type -> all campaign types are valid
        data["campaign_types"] = []
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        # Check keywords on the unauthed client
        self.publisher.unauthed_ad_decisions = True
        self.publisher.save()

        # Ensure the JSONP client handles campaign type restrictions as well
        self.query_params["campaign_types"] = "{}|{}".format(
            PAID_CAMPAIGN, COMMUNITY_CAMPAIGN
        )
        resp = self.unauth_client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json(), {})

    def test_very_long_div_id(self):
        div_id = "abc" * 99
        self.data["placements"][0]["div_id"] = div_id
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["div_id"], div_id, resp_json)

        # The Offer.div_id is only 100 chars max
        offer = Offer.objects.get(pk=resp_json["nonce"])
        self.assertEqual(offer.div_id, div_id[: Offer.DIV_MAXLENGTH])

    def test_keywords(self):
        data = {
            "placements": self.placements,
            "publisher": self.publisher.slug,
            "campaign_types": [PAID_CAMPAIGN],
            "keywords": [""],  # Blank keyword - should be ok
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Empty keywords should be fine too
        data["keywords"] = []
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Lots of keywords but not too many
        data["keywords"] = [f"a-{i}" for i in range(100)]
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Too many keywords - reject it!
        data["keywords"] = [f"a-{i}" for i in range(101)]
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400, resp.content)

        # Ensure keywords are taken into account in ad targeting
        self.flight.targeting_parameters = {"include_keywords": ["django"]}
        self.flight.save()

        # No keywords -> flight isn't chosen
        data["keywords"] = []
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        resp_json = resp.json()
        self.assertEqual(resp_json, {}, resp_json)

        # Correct keyword included, flight is shown
        data["keywords"] = ["django", "python"]
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        resp_json = resp.json()
        self.assertTrue("id" in resp_json)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Check keywords on the unauthed client
        self.publisher.unauthed_ad_decisions = True
        self.publisher.save()

        # Ensure the JSONP client handles keywords as well
        self.query_params["keywords"] = "python|django"
        resp = self.unauth_client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200, resp.content)
        resp_json = resp.json()
        self.assertTrue("id" in resp_json)
        self.assertEqual(resp_json["id"], "ad-slug", resp_json)

        # Ignore API keywords for this publisher - sending keywords doesn't matter
        self.publisher.allow_api_keywords = False
        self.publisher.save()
        data["keywords"] = ["django", "python"]
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        resp_json = resp.json()
        self.assertEqual(resp_json, {}, resp_json)

    def test_sticky_decision(self):
        resp = self.client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200)
        nonce1 = resp.json()["nonce"]

        resp = self.client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200)
        nonce2 = resp.json()["nonce"]

        # First test the default of no stickiness (in dev/test)
        self.assertNotEqual(nonce1, nonce2)

        with override_settings(ADSERVER_STICKY_DECISION_DURATION=5):
            resp = self.client.get(self.url, self.query_params)
            self.assertEqual(resp.status_code, 200)
            nonce1 = resp.json()["nonce"]

            self.publisher.cache_ads = True
            self.publisher.save()

            resp = self.client.get(self.url, self.query_params)
            nonce2 = resp.json()["nonce"]
            self.assertEqual(nonce1, nonce2)

            # Test with custom duration on publisher
            self.publisher.cache_ads_duration = 10
            self.publisher.save()
            resp = self.client.get(self.url, self.query_params)
            self.assertEqual(resp.json()["nonce"], nonce1)

        # Clear the cache so this setting doesn't mess up the next test
        cache.clear()

    def test_rotations_logging(self):
        self.query_params["rotations"] = 2
        with self.assertLogs("adserver.api.views", level="INFO") as cm:
            resp = self.client.get(self.url, self.query_params)
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(any("Ad rotation" in msg for msg in cm.output))

    def test_multiple_placements(self):
        self.query_params["placement_index"] = 0
        resp = self.client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue("id" in resp.json())  # Gets an ad successfully

        # No ad since `publisher.allow_multiple_placements` is False (the default)
        self.query_params["placement_index"] = 1
        resp = self.client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200)
        self.assertDictEqual(resp.json(), {})

        self.publisher.allow_multiple_placements = True
        self.publisher.save()

        self.query_params["placement_index"] = 1
        resp = self.client.get(self.url, self.query_params)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue("id" in resp.json())  # Gets an ad successfully

    def test_multiple_placements_no_ad(self):
        """
        Requesting multiple placements with no available ad should return empty, not a 500.

        This happens when multiple placements are in the request and no ad is selected.
        In that case, the backend returns placement=None (since it can't determine which
        of the multiple placements applies), and _prepare_response must handle None gracefully.
        """
        self.ad.live = False
        self.ad.save()

        # POST with two placements and no available ad
        data = self.data.copy()
        data["placements"] = [
            {"div_id": "a", "ad_type": self.ad_type.slug},
            {"div_id": "b", "ad_type": self.ad_type.slug},
        ]
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertDictEqual(resp.json(), {})

        # With cache_ads enabled, sticky decisions are skipped when placement is None
        # (i.e. for prioritized/grouped ad requests with no ad result)
        self.publisher.cache_ads = True
        self.publisher.save()
        with override_settings(ADSERVER_STICKY_DECISION_DURATION=5):
            resp = self.client.post(
                self.url, json.dumps(data), content_type="application/json"
            )
            self.assertEqual(resp.status_code, 200)
            self.assertDictEqual(resp.json(), {})


class AdvertiserApiTests(BaseApiTest):
    def setUp(self):
        super().setUp()

        self.advertiser2 = get(
            Advertiser, name="Another Advertiser", slug="another-advertiser"
        )

        self.user.advertisers.add(self.advertiser1)
        self.campaign.save()

        # Urls
        self.advertiser_list_url = reverse("api:advertisers-list")
        self.advertiser1_detail_url = reverse(
            "api:advertisers-detail", args=[self.advertiser1.slug]
        )
        self.advertiser2_detail_url = reverse(
            "api:advertisers-detail", args=[self.advertiser2.slug]
        )
        self.advertiser1_report_url = reverse(
            "api:advertisers-report", args=[self.advertiser1.slug]
        )
        self.advertiser2_report_url = reverse(
            "api:advertisers-report", args=[self.advertiser2.slug]
        )
        self.advertiser1_geo_report_url = reverse(
            "api:advertisers-geo-report", args=[self.advertiser1.slug]
        )
        self.advertiser1_publisher_report_url = reverse(
            "api:advertisers-publisher-report", args=[self.advertiser1.slug]
        )

    def test_advertiser_access(self):
        # User has access to advertiser1 but not advertiser2
        resp = self.client.get(
            self.advertiser_list_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["slug"], self.advertiser1.slug)

        for url in (
            self.advertiser1_detail_url,
            self.advertiser1_report_url,
            self.advertiser1_geo_report_url,
            self.advertiser1_publisher_report_url,
        ):
            resp = self.client.get(url, content_type="application/json")
            self.assertEqual(resp.status_code, 200, resp.content)

        for url in (self.advertiser2_detail_url, self.advertiser2_report_url):
            resp = self.client.get(url, content_type="application/json")
            self.assertEqual(resp.status_code, 404, resp.content)

        # With access to advertiser2, the APIs succeed
        self.user.advertisers.add(self.advertiser2)
        for url in (self.advertiser2_detail_url, self.advertiser2_report_url):
            resp = self.client.get(url, content_type="application/json")
            self.assertEqual(resp.status_code, 200, resp.content)

        # Staff also has access
        resp = self.staff_client.get(
            self.advertiser_list_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["count"], 2)

    def test_no_cors_headers(self):
        resp = self.client.get(
            self.advertiser_list_url,
            content_type="application/json",
            headers={"origin": "https://example.com"},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertNotIn("Access-Control-Allow-Origin", resp.headers)

    def test_advertiser_report(self):
        resp = self.client.get(
            self.advertiser1_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["days"], [])
        self.assertEqual(data["total"]["clicks"], 0)
        self.assertEqual(data["total"]["views"], 0)

        self.ad.incr(VIEWS, self.publisher1)
        self.ad.incr(VIEWS, self.publisher1)
        self.ad.incr(CLICKS, self.publisher1)

        # These still count even though they're on a different publisher
        self.ad.incr(VIEWS, self.publisher2)
        self.ad.incr(CLICKS, self.publisher2)

        resp = self.client.get(
            self.advertiser1_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["total"]["clicks"], 2)
        self.assertEqual(data["total"]["views"], 3)

        # Test flight and advertisement details
        self.assertEqual(len(data["flights"]), 1)
        self.assertEqual(data["flights"][0]["slug"], self.flight.slug)
        self.assertEqual(data["flights"][0]["report"]["total"]["clicks"], 2)
        self.assertEqual(data["flights"][0]["report"]["total"]["views"], 3)
        self.assertEqual(len(data["flights"][0]["report"]["days"]), 1)

        self.assertEqual(len(data["flights"][0]["advertisements"]), 1)
        self.assertEqual(data["flights"][0]["advertisements"][0]["slug"], self.ad.slug)
        self.assertEqual(
            data["flights"][0]["advertisements"][0]["report"]["total"]["clicks"], 2
        )
        self.assertEqual(
            data["flights"][0]["advertisements"][0]["report"]["total"]["views"], 3
        )
        self.assertEqual(
            len(data["flights"][0]["advertisements"][0]["report"]["days"]), 1
        )

        # Check with a specified start date
        start_date = (timezone.now() + datetime.timedelta(days=3)).strftime("%Y-%m-%d")
        resp = self.client.get(
            self.advertiser1_report_url,
            data={"start_date": start_date},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["days"], [])
        self.assertEqual(data["total"]["clicks"], 0)
        self.assertEqual(data["total"]["views"], 0)

        # Staff also has access
        resp = self.staff_client.get(
            self.advertiser1_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_advertiser_geo_report(self):
        # No data yet
        resp = self.client.get(
            self.advertiser1_geo_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["results"], [])
        self.assertEqual(data["total"]["views"], 0)
        self.assertEqual(data["total"]["clicks"], 0)

        get(
            GeoImpression,
            advertisement=self.ad,
            country="US",
            date=timezone.now().date(),
            views=100,
            clicks=10,
        )
        get(
            GeoImpression,
            advertisement=self.ad,
            country="CA",
            date=timezone.now().date(),
            views=50,
            clicks=2,
        )

        resp = self.client.get(
            self.advertiser1_geo_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["total"]["views"], 150)
        self.assertEqual(data["total"]["clicks"], 12)
        self.assertEqual(len(data["results"]), 2)
        # Ordered by views descending - the US row is first.
        # The breakdown label is the country name in the "index" field.
        self.assertEqual(data["results"][0]["index"], "United States of America")
        self.assertEqual(data["results"][0]["views"], 100)
        self.assertEqual(data["results"][0]["clicks"], 10)
        # The flight CPC is 1.0 so cost == clicks
        self.assertAlmostEqual(data["results"][0]["cost"], 10.0)

    def test_advertiser_publisher_report(self):
        # No data yet
        resp = self.client.get(
            self.advertiser1_publisher_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["results"], [])
        self.assertEqual(data["total"]["views"], 0)

        self.ad.incr(VIEWS, self.publisher1)
        self.ad.incr(VIEWS, self.publisher1)
        self.ad.incr(CLICKS, self.publisher1)
        self.ad.incr(VIEWS, self.publisher2)

        resp = self.client.get(
            self.advertiser1_publisher_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["total"]["views"], 3)
        self.assertEqual(data["total"]["clicks"], 1)
        self.assertEqual(len(data["results"]), 2)
        # Results are broken down by publisher, labeled in the "index" field
        self.assertEqual(data["results"][0]["index"], str(self.publisher1))
        self.assertEqual(data["results"][0]["views"], 2)
        self.assertEqual(data["results"][0]["clicks"], 1)

        # Respects the start_date filter
        start_date = (timezone.now() + datetime.timedelta(days=3)).strftime("%Y-%m-%d")
        resp = self.client.get(
            self.advertiser1_publisher_report_url,
            data={"start_date": start_date},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["results"], [])
        self.assertEqual(data["total"]["views"], 0)


class PublisherApiTests(BaseApiTest):
    def setUp(self):
        super().setUp()

        # Urls
        self.publisher_list_url = reverse("api:publishers-list")
        self.publisher1_detail_url = reverse(
            "api:publishers-detail", args=[self.publisher1.slug]
        )
        self.publisher2_detail_url = reverse(
            "api:publishers-detail", args=[self.publisher2.slug]
        )
        self.publisher1_report_url = reverse(
            "api:publishers-report", args=[self.publisher1.slug]
        )
        self.publisher2_report_url = reverse(
            "api:publishers-report", args=[self.publisher2.slug]
        )

    def test_publisher_access(self):
        # User has access to publisher1 but not publisher2
        resp = self.client.get(self.publisher_list_url, content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["slug"], self.publisher1.slug)

        for url in (self.publisher1_detail_url, self.publisher1_report_url):
            resp = self.client.get(url, content_type="application/json")
            self.assertEqual(resp.status_code, 200, resp.content)

        for url in (self.publisher2_detail_url, self.publisher2_report_url):
            resp = self.client.get(url, content_type="application/json")
            self.assertEqual(resp.status_code, 404, resp.content)

        # With access to publisher2, the APIs succeed
        self.user.publishers.add(self.publisher2)
        for url in (self.publisher2_detail_url, self.publisher2_report_url):
            resp = self.client.get(url, content_type="application/json")
            self.assertEqual(resp.status_code, 200, resp.content)

        # Staff also has access
        resp = self.staff_client.get(
            self.publisher_list_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_publisher_report(self):
        resp = self.client.get(
            self.publisher1_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["days"], [])
        self.assertEqual(data["total"]["clicks"], 0)
        self.assertEqual(data["total"]["views"], 0)

        self.ad.incr(VIEWS, self.publisher1)
        self.ad.incr(VIEWS, self.publisher1)
        self.ad.incr(CLICKS, self.publisher1)

        # For publisher 2, these shouldn't count
        self.ad.incr(VIEWS, self.publisher2)
        self.ad.incr(CLICKS, self.publisher2)

        resp = self.client.get(
            self.publisher1_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["total"]["clicks"], 1)
        self.assertEqual(data["total"]["views"], 2)

        # Check with a specified start date
        start_date = (timezone.now() + datetime.timedelta(days=3)).strftime("%Y-%m-%d")
        resp = self.client.get(
            self.publisher1_report_url,
            data={"start_date": start_date},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["days"], [])
        self.assertEqual(data["total"]["clicks"], 0)
        self.assertEqual(data["total"]["views"], 0)

        # Staff also has access
        resp = self.staff_client.get(
            self.publisher1_report_url, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)


class AdvertisingIntegrationTests(BaseApiTest):
    def setUp(self):
        super().setUp()

        self.user.publishers.add(self.publisher2)
        self.publisher_group.publishers.add(self.publisher2)

        self.page_url = "http://example.com"

    def test_ad_view_and_tracking(self):
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        nonce = data["nonce"]

        # At this point, the ad has been "offered" but not "viewed"
        impression = self.ad.impressions.filter(publisher=self.publisher1).first()
        self.assertEqual(impression.decisions, 1)
        self.assertEqual(impression.offers, 1)
        self.assertEqual(impression.views, 0)

        # Ensure also that an offer object is written
        self.assertEqual(
            Offer.objects.filter(
                advertisement=self.ad, publisher=self.publisher1
            ).count(),
            1,
        )

        # Simulate an ad view and verify it was viewed
        view_url = reverse(
            "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )

        resp = self.proxy_client.get(view_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

        # Verify an impression was written
        impression = self.ad.impressions.filter(publisher=self.publisher1).first()
        self.assertEqual(impression.decisions, 1)
        self.assertEqual(impression.offers, 1)
        self.assertEqual(impression.views, 1)

        # Ensure also that a view object is written
        self.assertEqual(
            View.objects.filter(
                advertisement=self.ad, publisher=self.publisher1
            ).count(),
            1,
        )

        view_time_url = (
            reverse(
                "view-time-proxy",
                kwargs={"advertisement_id": self.ad.pk, "nonce": nonce},
            )
            + "?view_time=a"
        )
        resp = self.proxy_client.get(view_time_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Invalid view time")

        view_time_url = (
            reverse(
                "view-time-proxy",
                kwargs={"advertisement_id": self.ad.pk, "nonce": "invalid-nonce"},
            )
            + "?view_time=10"
        )
        resp = self.proxy_client.get(view_time_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Invalid view time")

        # Ensure the view time was recorded
        view_time_url = (
            reverse(
                "view-time-proxy",
                kwargs={"advertisement_id": self.ad.pk, "nonce": nonce},
            )
            + "?view_time=10"
        )
        resp = self.proxy_client.get(view_time_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Updated view time")

        # Simulate for a different publisher
        data = {"placements": self.placements, "publisher": self.publisher2.slug}
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        impression = self.ad.impressions.filter(publisher=self.publisher2).first()
        self.assertEqual(impression.decisions, 1)
        self.assertEqual(impression.offers, 1)
        self.assertEqual(impression.views, 0)

    def test_multiple_ad_offers_views(self):
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
        }
        times = 5

        # Simulate some offers and views
        for _ in range(times):
            resp = self.client.post(
                self.url, json.dumps(data), content_type="application/json"
            )
            self.assertEqual(resp.status_code, 200, resp.content)

            # Simulate the view
            view_url = reverse(
                "view-proxy",
                kwargs={"advertisement_id": self.ad.pk, "nonce": resp.json()["nonce"]},
            )
            resp = self.proxy_client.get(view_url)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

        impression = self.ad.impressions.filter(publisher=self.publisher1).first()
        self.assertEqual(impression.decisions, times)
        self.assertEqual(impression.offers, times)
        self.assertEqual(impression.views, times)

    def test_ad_views_for_forced_ads(self):
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            # When an ad is forced, it shouldn't count for billing views/clicks
            "force_ad": self.ad.slug,
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        nonce = data["nonce"]

        self.assertEqual(nonce, "forced")

        # Simulate an ad view and verify it was viewed
        view_url = reverse(
            "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )

        resp = self.proxy_client.get(view_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Unknown offer")

        # Verify an impression was written - but not considered viewed
        impression = self.ad.impressions.filter(publisher=self.publisher1).first()
        self.assertEqual(impression.decisions, 1)
        self.assertEqual(impression.offers, 1)
        self.assertEqual(impression.views, 0)

    def test_ad_click_and_tracking(self):
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "url": self.page_url,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        nonce = data["nonce"]

        # At this point, the ad has been "offered" but not "clicked"
        impression = self.ad.impressions.filter(publisher=self.publisher1).first()
        self.assertEqual(impression.decisions, 1)
        self.assertEqual(impression.offers, 1)
        self.assertEqual(impression.clicks, 0)

        # Ensure also that an offer object is written
        offer = Offer.objects.filter(
            advertisement=self.ad, publisher=self.publisher1
        ).first()
        self.assertIsNotNone(offer)
        self.assertEqual(offer.url, self.page_url)

        # Ad clicked without a view
        click_url = reverse(
            "click-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )
        resp = self.proxy_client.get(click_url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["X-Adserver-Reason"], "Old/Invalid nonce")

        # now do a view
        click_url = reverse(
            "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )
        resp = self.proxy_client.get(click_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

        # and the click should work
        click_url = reverse(
            "click-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )
        resp = self.proxy_client.get(click_url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed click")

        # Verify an impression was written
        impression = self.ad.impressions.filter(publisher=self.publisher1).first()
        self.assertEqual(impression.decisions, 1)
        self.assertEqual(impression.offers, 1)
        self.assertEqual(impression.clicks, 1)

        # Ensure also that a click object is written
        clicks = Click.objects.filter(advertisement=self.ad, publisher=self.publisher1)
        self.assertEqual(clicks.count(), 1)
        click = clicks.first()

        # Ip is anonymized
        self.assertEqual(click.ip, "8.8.0.0")
        self.assertEqual(click.publisher, self.publisher1)
        self.assertEqual(click.advertisement, self.ad)
        self.assertEqual(click.os_family, "Mac OS X")
        self.assertEqual(click.url, self.page_url)

    def test_user_geoip_passed_ip(self):
        new_ip = "255.255.255.255"
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "url": self.page_url,
            "user_ip": new_ip,
            "user_ua": self.user_agent,
        }
        with mock.patch("adserver.utils.get_geoipdb_geolocation") as get_geo:
            get_geo.return_value = GeolocationData("US", "NY", asn=13335)

            resp = self.client.post(
                self.url, json.dumps(data), content_type="application/json"
            )
        self.assertEqual(resp.status_code, 200, resp.content)

        # Check that the new IP was used for ad targeting
        self.assertEqual(resp["X-Adserver-RealIP"], new_ip)
        self.assertEqual(resp["X-Adserver-Country"], "US")
        self.assertEqual(resp["X-Adserver-Region"], "NY")
        self.assertEqual(resp["X-Adserver-Asn"], "13335")

    def test_multiple_passed_ip(self):
        first_ip = "255.255.255.255"
        new_ip = f"{first_ip},1.1.1.1,8.8.8.8"
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "url": self.page_url,
            "user_ip": new_ip,
            "user_ua": self.user_agent,
        }
        with mock.patch("adserver.utils.get_geoipdb_geolocation") as get_geo:
            get_geo.return_value = GeolocationData("US", "NY")

            resp = self.client.post(
                self.url, json.dumps(data), content_type="application/json"
            )
        self.assertEqual(resp.status_code, 200, resp.content)

        # Check that the first IP was used
        self.assertEqual(resp["X-Adserver-RealIP"], first_ip)

    def test_invalid_ip(self):
        ip = "255.255.256.255"
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "url": self.page_url,
            "user_ip": ip,
            "user_ua": self.user_agent,
        }
        with mock.patch("adserver.utils.get_geoipdb_geolocation") as get_geo:
            get_geo.return_value = GeolocationData(None, None)

            resp = self.client.post(
                self.url, json.dumps(data), content_type="application/json"
            )
        self.assertEqual(resp.status_code, 400)

    @override_settings(ADSERVER_RECORD_VIEWS=False)
    def test_record_views_false(self):
        self.publisher1.record_views = False
        self.publisher1.slug = "readthedocs-test"
        self.publisher1.save()
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        nonce = resp.json()["nonce"]

        # Simulate an ad view and verify it was viewed
        view_url = reverse(
            "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )

        resp = self.proxy_client.get(view_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

        # Verify an impression was written
        impression = self.ad.impressions.filter(publisher=self.publisher1).first()
        self.assertEqual(impression.decisions, 1)
        self.assertEqual(impression.offers, 1)
        self.assertEqual(impression.views, 1)

        # Ensure also that a view object was NOT written due to ADSERVER_RECORD_VIEWS=False
        self.assertFalse(
            View.objects.filter(
                advertisement=self.ad, publisher=self.publisher1
            ).exists()
        )

    @override_settings(ADSERVER_RECORD_VIEWS=False)
    def test_record_views_ad_network(self):
        # Set the publisher flag to always record views
        # It should override the one in settings
        self.publisher1.record_views = True
        self.publisher1.record_placements = True
        self.publisher1.save()

        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        nonce = resp.json()["nonce"]

        # Simulate an ad view and verify it was viewed
        view_url = reverse(
            "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )

        resp = self.proxy_client.get(view_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

        # Verify an impression was written
        impression = self.ad.impressions.filter(publisher=self.publisher1).first()
        self.assertEqual(impression.decisions, 1)
        self.assertEqual(impression.offers, 1)
        self.assertEqual(impression.views, 1)

        # Make sure we're writing ads for ad network views
        self.assertTrue(
            View.objects.filter(
                advertisement=self.ad, publisher=self.publisher1
            ).exists()
        )

    def test_record_uplift(self):
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        nonce = resp.json()["nonce"]

        # Simulate an ad view and verify it was viewed
        view_url = reverse(
            "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )

        # No uplifted offers
        self.assertFalse(
            Offer.objects.filter(
                advertisement=self.ad, publisher=self.publisher1, uplifted=True
            ).exists()
        )

        resp = self.proxy_client.get(view_url, {"uplift": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

        # Confirm uplift is stored in the DB,
        # and that it doesn't overwrite the ``viewed`` attribute.
        self.assertTrue(
            Offer.objects.filter(
                advertisement=self.ad,
                publisher=self.publisher1,
                uplifted=True,
                viewed=True,
            ).exists()
        )
        # Test for regressions on https://github.com/readthedocs/ethical-ad-server/pull/290
        self.assertFalse(
            Offer.objects.filter(
                advertisement=self.ad,
                publisher=self.publisher1,
                uplifted=True,
                viewed=False,
            ).exists()
        )

    def test_view_time(self):
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        nonce = resp.json()["nonce"]

        # Simulate an ad view and verify it was viewed
        view_url = reverse(
            "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )
        view_time_url = reverse(
            "view-time-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )

        # Tracks the ad view but without any view time attached
        resp = self.proxy_client.get(view_url)
        self.assertEqual(resp.status_code, 200)

        offer = Offer.objects.filter(
            advertisement=self.ad,
            publisher=self.publisher1,
            viewed=True,
        ).first()
        self.assertIsNotNone(offer)
        self.assertIsNone(offer.view_time)
        self.assertEqual(offer.rotations, 1)

        # Test invalid view time
        resp = self.proxy_client.get(view_time_url, {"view_time": "invalid"})
        self.assertEqual(resp.status_code, 200)
        offer.refresh_from_db()
        self.assertIsNone(offer.view_time)

        resp = self.proxy_client.get(view_time_url, {"view_time": "-1"})
        self.assertEqual(resp.status_code, 200)
        offer.refresh_from_db()
        self.assertIsNone(offer.view_time)

        # Test valid view time
        time_viewed = 55
        resp = self.proxy_client.get(view_time_url, {"view_time": time_viewed})
        self.assertEqual(resp.status_code, 200)
        offer.refresh_from_db()
        self.assertEqual(offer.view_time, time_viewed)

    def test_ad_rotate(self):
        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
            "rotations": "2",
        }
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        self.assertTrue(
            Offer.objects.filter(
                advertisement=self.ad, publisher=self.publisher1, rotations=2
            ).exists()
        )

    def test_nullable_offers(self):
        self.ad.live = False
        self.ad.save()

        # Not live - shouldn't be displayed
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        # Confirm a null offer is written
        self.assertEqual(
            Offer.objects.filter(advertisement=None, publisher=self.publisher1).count(),
            1,
        )

    def test_offer_url(self):
        referrer_url = "http://example.com/path.html"
        post_url = "http://example.com/altpath.html"

        # Defaults to the referrer if no URL sent
        resp = self.client.post(
            self.url,
            json.dumps(self.data),
            content_type="application/json",
            headers={"referer": referrer_url},
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        offer = Offer.objects.filter(id=resp.json()["nonce"]).first()
        self.assertIsNotNone(offer)
        self.assertEqual(offer.url, referrer_url)

        # Passed URL overrides the referrer
        self.data["url"] = post_url
        resp = self.client.post(
            self.url,
            json.dumps(self.data),
            content_type="application/json",
            headers={"referer": referrer_url},
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        offer = Offer.objects.filter(id=resp.json()["nonce"]).first()
        self.assertIsNotNone(offer)
        self.assertEqual(offer.url, post_url)

        # Invalid URL - rejected
        self.data["url"] = "invalid-url"
        resp = self.client.post(
            self.url,
            json.dumps(self.data),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)

        # Missing URL
        del self.data["url"]
        resp = self.client.post(
            self.url,
            json.dumps(self.data),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        offer = Offer.objects.filter(id=resp.json()["nonce"]).first()

        # Offer is accepted - URL is set to None
        self.assertIsNotNone(offer)
        self.assertIsNone(offer.url)

    def test_publisher_daily_cap(self):
        # Add a daily cap for this publisher
        self.publisher1.daily_cap = 1.75
        self.publisher1.save()

        data = {
            "placements": self.placements,
            "publisher": self.publisher1.slug,
            "user_ip": self.ip_address,
            "user_ua": self.user_agent,
        }

        # Simulate 2 views/clicks
        for i in range(2):
            resp = self.client.post(
                self.url, json.dumps(data), content_type="application/json"
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            resp_data = resp.json()
            self.assertTrue("nonce" in resp_data, resp.content)
            nonce = resp_data["nonce"]

            # Simulate an ad view/click
            # Note: this flight is $1 CPC
            view_url = reverse(
                "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
            )
            click_url = reverse(
                "click-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
            )

            self.proxy_client.get(view_url)
            resp = self.proxy_client.get(click_url)
            self.assertEqual(resp["X-Adserver-Reason"], "Billed click")

            self.assertAlmostEqual(
                self.publisher1.get_daily_earn(), (i + 1) * self.flight.cpc
            )

        # Now that we've hit the daily cap, we won't get a paid ad
        resp = self.client.post(
            self.url, json.dumps(data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {})

    def test_get_decision(self):
        url = reverse("api:decision")
        query = {
            "publisher": self.publisher.slug,
            "div_ids": "foo|bar",
            "ad_types": f"{self.ad_type.slug}|z",
            "priorities": "1|2",
            "keywords": "django|python",
            "campaign_types": "paid|house",
        }
        resp = self.client.get(url, query)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["id"], "ad-slug")

    def test_disabled_publisher(self):
        self.publisher.disabled = True
        self.publisher.save()
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["publisher"][0], "Disabled publisher")

    def test_invalid_user_ip_is_ignored(self):
        self.data["user_ip"] = "not-an-ip"
        with self.assertLogs("adserver.api.serializers", level="WARNING") as cm:
            resp = self.client.post(
                self.url, json.dumps(self.data), content_type="application/json"
            )
            self.assertEqual(resp.status_code, 400)
            self.assertTrue(
                any("Invalid ad decision user IP address" in msg for msg in cm.output)
            )

    def test_multiple_ips_in_header(self):
        self.data["user_ip"] = "8.8.8.8, 1.1.1.1"
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["id"], "ad-slug")

    def test_api_keywords_disabled(self):
        self.publisher.allow_api_keywords = False
        self.publisher.save()
        self.data["keywords"] = ["django"]
        self.flight.targeting_parameters = {"include_keywords": ["django"]}
        self.flight.save()

        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.json(), {})

    def test_invalid_rotations(self):
        self.data["rotations"] = 10  # max 9
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_invalid_campaign_types(self):
        self.data["campaign_types"] = ["not-a-type"]
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_no_placements_invalid(self):
        self.data["placements"] = []
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_unauthorized_publisher(self):
        other_publisher = get(Publisher, unauthed_ad_decisions=False)
        self.data["publisher"] = other_publisher.slug
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        # 403 because permissions check object permissions (publisher)
        self.assertEqual(resp.status_code, 403)

    def test_forcing_ad_is_forced(self):
        self.data["force_ad"] = self.ad.slug
        resp = self.client.post(
            self.url, json.dumps(self.data), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 200)
        # Since force_ad is present, forced=True in backend.
        # This is harder to check directly without mocking backend or checking response data but _prepare_response is called with forced=True.


class TestProxyViews(BaseApiTest):
    def setUp(self):
        # Even though this test doesn't use the API,
        # I want the base setup of the API tests
        super().setUp()

        self.staff_user = get(get_user_model(), is_staff=True)

        self.factory = RequestFactory()
        self.request = self.factory.get("/")
        self.request.user = AnonymousUser()
        self.request.user_agent = self.user_agent
        self.request.ip_address = self.ip_address

        self.offer = self.ad.offer_ad(
            request=self.request,
            publisher=self.publisher,
            ad_type_slug=self.ad_type.slug,
            div_id="foo",
            keywords=None,
        )
        self.nonce = self.offer["nonce"]

        self.client = Client(
            headers={"user-agent": self.user_agent}, REMOTE_ADDR=self.ip_address
        )
        self.url = reverse(
            "view-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": self.nonce}
        )
        self.click_url = reverse(
            "click-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": self.nonce}
        )

    def tearDown(self):
        # Reset the UA blocklist
        adserver_utils.BLOCKLISTED_UA_REGEXES = []

        # Reset the referrer blocklist
        adserver_utils.BLOCKLISTED_REFERRERS_REGEXES = []

        # Reset the IP blocklist
        adserver_utils.BLOCKLISTED_IPS = []

    def test_view_tracking_valid(self):
        resp = self.client.get(self.url)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

    def test_view_tracking_invalid_nonce(self):
        url = reverse(
            "view-proxy",
            kwargs={"advertisement_id": self.ad.pk, "nonce": "invalidnonce"},
        )
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Unknown offer")

    def test_view_tracking_internal_ip(self):
        client = Client(
            headers={"user-agent": self.user_agent}, REMOTE_ADDR="127.0.0.1"
        )
        resp = client.get(self.url)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Internal IP")

    def test_view_tracking_known_user(self):
        self.client.force_login(self.staff_user)
        resp = self.client.get(self.url)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Known user impression")

        self.client.force_login(self.user)
        resp = self.client.get(self.url)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Known user impression")

    def test_view_tracking_bot(self):
        bot_ua = (
            "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
        )

        resp = self.client.get(self.url, headers={"user-agent": bot_ua})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Bot impression")

        # https://support.apple.com/en-us/119829
        applebot_ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15 (Applebot/0.1; +http://www.apple.com/go/applebot)"

        resp = self.client.get(self.url, headers={"user-agent": applebot_ua})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Bot impression")

    def test_view_tracking_unknown_ua(self):
        unknown_ua = "Unrecognized UA"
        resp = self.client.get(self.url, headers={"user-agent": unknown_ua})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Unrecognized user agent")

    @override_settings(ADSERVER_BLOCKLISTED_USER_AGENTS=["Safari"])
    def test_view_tracking_blocked_ua(self):
        # Override the settings for the blocklist
        # This can't be done with ``override_settings`` because the setting is already processed
        adserver_utils.BLOCKLISTED_UA_REGEXES = [
            re.compile(s) for s in settings.ADSERVER_BLOCKLISTED_USER_AGENTS
        ]

        ua = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_13_6) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/69.0.3497.100 Safari/537.36"
        )
        resp = self.client.get(self.url, headers={"user-agent": ua})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Blocked UA impression")

    @override_settings(ADSERVER_BLOCKLISTED_REFERRERS=["http://invalid.referrer"])
    def test_view_tracking_blocked_referrer(self):
        # Override the settings for the blocklist
        # This can't be done with ``override_settings`` because the setting is already processed
        adserver_utils.BLOCKLISTED_REFERRERS_REGEXES = [
            re.compile(s) for s in settings.ADSERVER_BLOCKLISTED_REFERRERS
        ]

        resp = self.client.get(self.url, headers={"referer": "http://invalid.referrer"})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Blocked referrer impression")

    def test_view_tracking_blocked_ip(self):
        adserver_utils.BLOCKLISTED_IPS = set([self.ip_address])

        resp = self.client.get(self.url)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Blocked IP impression")

    def test_view_tracking_invalid_ad(self):
        url = reverse(
            "view-proxy", kwargs={"advertisement_id": 99999, "nonce": "invalidnonce"}
        )
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 404)

    @override_settings(ADSERVER_VIEW_RATELIMITS=["1/m"])
    def test_view_tracking_mismatched_os(self):
        Offer.objects.filter(id=self.offer["nonce"]).update(os_family="Windows")
        resp = self.client.get(self.url)
        self.assertEqual(resp["X-Adserver-Reason"], "Mismatched OS")

    def test_view_tracking_mismatched_browser(self):
        Offer.objects.filter(id=self.offer["nonce"]).update(browser_family="Firefox")
        resp = self.client.get(self.url)
        self.assertEqual(resp["X-Adserver-Reason"], "Mismatched browser")

    def test_view_tracking_cpm_billing(self):
        self.flight.cpm = 10.0
        self.flight.save()
        resp = self.client.get(self.url)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed view")
        self.publisher.refresh_from_db()
        self.assertAlmostEqual(float(self.publisher.get_daily_earn()), 10.0 / 1000)

    def test_view_tracking_unknown_publisher(self):
        # We need a unique IP to avoid ratelimit
        client = Client(headers={"user-agent": self.user_agent}, REMOTE_ADDR="1.1.1.1")
        offer = Offer.objects.get(id=self.offer["nonce"])
        with mock.patch(
            "adserver.models.Offer.publisher", new_callable=mock.PropertyMock
        ) as mock_pub:
            mock_pub.return_value = None
            with mock.patch(
                "adserver.views.BaseProxyView.get_offer", return_value=offer
            ):
                resp = client.get(self.url)
                self.assertEqual(resp["X-Adserver-Reason"], "Unknown publisher")

    def test_click_tracking_allowed_domains_logging(self):
        self.publisher.allowed_domains = "other.com"
        self.publisher.save()
        Offer.objects.filter(id=self.offer["nonce"]).update(
            url="http://example.com", viewed=True
        )
        # We need a logger check
        with self.assertLogs("adserver.views", level="WARNING") as cm:
            resp = self.client.get(self.click_url)
            self.assertEqual(resp.status_code, 302)
            self.assertTrue(
                any(
                    "Offer URL is not on the allowed domain list" in msg
                    for msg in cm.output
                )
            )

    @override_settings(ADSERVER_VIEW_RATELIMITS=["1/m"])
    def test_view_tracking_ratelimit(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

        # View the ad again with a new nonce
        offer = self.ad.offer_ad(
            request=self.request,
            publisher=self.publisher,
            ad_type_slug=self.ad_type.slug,
            div_id="foo",
            keywords=None,
        )
        view_url = offer["view_url"]
        resp = self.client.get(view_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Adserver-Reason"], "Ratelimited view impression")

    @override_settings(
        ADSERVER_ASNS_TO_RATELIMIT=[13335],
        ADSERVER_ASN_RATELIMITS=["1/m"],
    )
    def test_view_tracking_asn_ratelimit(self):
        with self.modify_settings(
            MIDDLEWARE={
                "append": "adserver.middleware.CloudflareGeoIpMiddleware",
            }
        ):
            headers = {"x-cloudflare-geo-asnum": "13335"}
            resp = self.client.get(self.url, headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["X-Adserver-Reason"], "Billed view")

            # Clicks should not be ASN ratelimited even after the view hits the limit
            resp = self.client.get(self.click_url, headers=headers)
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp["X-Adserver-Reason"], "Billed click")

            # View the ad again with a new nonce from the same ASN
            offer = self.ad.offer_ad(
                request=self.request,
                publisher=self.publisher,
                ad_type_slug=self.ad_type.slug,
                div_id="foo",
                keywords=None,
            )
            view_url = offer["view_url"]
            resp = self.client.get(view_url, headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["X-Adserver-Reason"], "ASN Ratelimited impression")

    def test_click_tracking_variable_expansion(self):
        self.ad.link = "http://example.com?utm_source=${publisher}&ad=${advertisement}"
        self.ad.save()

        Offer.objects.filter(id=self.offer["nonce"]).update(viewed=True)
        resp = self.client.get(self.click_url)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp["Location"],
            "http://example.com?utm_source=test-publisher&ad=ad-slug&ea-publisher=test-publisher",
        )

        # invalid string replacement template
        base_url = "http://example.com"
        query_params = {"utm_source": "${test}publisher", "t": 1}
        self.ad.link = base_url + "?" + urllib.parse.urlencode(query_params)
        self.ad.save()

        resp = self.client.get(self.click_url)

        # Even with an invalid template, this should "work" without failing
        self.assertEqual(resp.status_code, 302)
        query_params.update({"ea-publisher": "test-publisher"})
        self.assertEqual(
            resp["Location"], base_url + "?" + urllib.parse.urlencode(query_params)
        )

    def test_click_tracking_no_publisher(self):
        offer = Offer.objects.get(id=self.offer["nonce"])
        offer.viewed = True
        offer.save()
        # Mocking publisher as None
        with mock.patch(
            "adserver.models.Offer.publisher", new_callable=mock.PropertyMock
        ) as mock_pub:
            mock_pub.return_value = None
            with mock.patch(
                "adserver.views.BaseProxyView.get_offer", return_value=offer
            ):
                resp = self.client.get(self.click_url)
                self.assertEqual(resp.status_code, 302)
                # It should redirect with 'unknown' publisher
                self.assertIn("ea-publisher=unknown", resp["Location"])

    def test_click_tracking_valid(self):
        Offer.objects.filter(id=self.offer["nonce"]).update(viewed=True)
        resp = self.client.get(self.click_url)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp["Location"], self.ad.link + "?ea-publisher=test-publisher"
        )
        self.assertEqual(resp["X-Adserver-Reason"], "Billed click")

        # Don't track dupes
        resp = self.client.get(self.click_url)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp["Location"], self.ad.link + "?ea-publisher=test-publisher"
        )
        self.assertEqual(resp["X-Adserver-Reason"], "Old/Invalid nonce")

    @override_settings(ADSERVER_CLICK_RATELIMITS=["1/s", "1/m"])
    def test_click_tracking_ratelimit(self):
        Offer.objects.filter(id=self.offer["nonce"]).update(viewed=True)
        resp = self.client.get(self.click_url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed click")

        # Click the ad again with a new nonce
        offer = self.ad.offer_ad(
            request=self.request,
            publisher=self.publisher,
            ad_type_slug=self.ad_type.slug,
            div_id="foo",
            keywords=None,
        )
        Offer.objects.filter(id=offer["nonce"]).update(viewed=True)
        nonce = offer["nonce"]
        click_url = reverse(
            "click-proxy", kwargs={"advertisement_id": self.ad.pk, "nonce": nonce}
        )
        resp = self.client.get(click_url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["X-Adserver-Reason"], "Ratelimited click impression")

    def test_click_tracking_valid_country_targeting(self):
        self.ad.flight.targeting_parameters = {"include_countries": ["CA"]}
        self.ad.flight.save()

        Offer.objects.filter(id=self.offer["nonce"]).update(viewed=True)

        with self.modify_settings(
            MIDDLEWARE={
                "append": "adserver.middleware.CloudflareGeoIpMiddleware",
            }
        ):
            resp = self.client.get(self.click_url, headers={"cf-ipcountry": "CA"})

            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp["X-Adserver-Reason"], "Billed click")

    def test_click_tracking_invalid_targeting(self):
        self.ad.flight.targeting_parameters = {"include_countries": ["CA"]}
        self.ad.flight.save()

        Offer.objects.filter(id=self.offer["nonce"]).update(viewed=True)

        resp = self.client.get(self.click_url, headers={"cf-ipcountry": "FR"})

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["X-Adserver-Reason"], "Invalid targeting impression")

        # Set the ad to target a specific state and metro
        self.ad.flight.targeting_parameters = {
            "include_countries": ["US"],
            "include_state_provinces": ["CA"],
            "include_metro_codes": [825, 803],  # San Diego, LA
        }
        self.ad.flight.save()

        with mock.patch("adserver.views.get_geolocation") as get_geo:
            get_geo.return_value = GeolocationData("US", "ID", 757)  # Boise, ID
            resp = self.client.get(self.click_url)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["X-Adserver-Reason"], "Invalid targeting impression")

        with mock.patch("adserver.views.get_geolocation") as get_geo:
            get_geo.return_value = GeolocationData("US", "CA", 807)  # Bay Area
            resp = self.client.get(self.click_url)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["X-Adserver-Reason"], "Invalid targeting impression")

        with mock.patch("adserver.views.get_geolocation") as get_geo:
            get_geo.return_value = GeolocationData("US", "CA", 825)  # San Diego, CA
            resp = self.client.get(self.click_url)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["X-Adserver-Reason"], "Billed click")


class BaseReadOnlyApiTest(BaseApiTest):
    """Shared setup for the flight and advertisement API tests."""

    def setUp(self):
        super().setUp()

        self.user.advertisers.add(self.advertiser1)

        # A second advertiser the user does *not* have access to
        self.advertiser2 = get(
            Advertiser, name="Another Advertiser", slug="another-advertiser"
        )
        self.campaign2 = get(
            Campaign, slug="another-campaign", advertiser=self.advertiser2
        )
        self.flight2 = get(
            Flight,
            slug="another-flight",
            live=True,
            campaign=self.campaign2,
        )

    def assertEndpointsReadOnly(self, list_url, detail_url):
        """Writes to these API endpoints should be rejected - even for staff."""
        for method, url in (
            ("post", list_url),
            ("patch", detail_url),
            ("delete", detail_url),
        ):
            resp = getattr(self.staff_client, method)(
                url, "{}", content_type="application/json"
            )
            self.assertEqual(resp.status_code, 405, f"{method} {url}")


class FlightApiTests(BaseReadOnlyApiTest):
    def setUp(self):
        super().setUp()

        self.flight_list_url = reverse(
            "api:flights-list",
            kwargs={"advertiser_slug": self.advertiser1.slug},
        )
        self.flight2_list_url = reverse(
            "api:flights-list",
            kwargs={"advertiser_slug": self.advertiser2.slug},
        )
        self.flight1_detail_url = reverse(
            "api:flights-detail",
            kwargs={
                "advertiser_slug": self.advertiser1.slug,
                "flight_slug": self.flight.slug,
            },
        )
        self.flight2_detail_url = reverse(
            "api:flights-detail",
            kwargs={
                "advertiser_slug": self.advertiser2.slug,
                "flight_slug": self.flight2.slug,
            },
        )

    def test_flight_list(self):
        # Unauthenticated requests are rejected
        resp = self.unauth_client.get(self.flight_list_url)
        self.assertEqual(resp.status_code, 401)

        # The user can list flights of their advertisers
        resp = self.client.get(self.flight_list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["slug"], self.flight.slug)

        # No flights are returned for advertisers the user can't access
        resp = self.client.get(self.flight2_list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["count"], 0)

        # Staff users can list any advertiser's flights
        resp = self.staff_client.get(self.flight2_list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["slug"], self.flight2.slug)

    def test_flight_list_ordering(self):
        """Flights are ordered by Flight.order_flights (state, date, name)."""
        today = timezone.now().date()

        # A past flight whose name comes first alphabetically
        get(
            Flight,
            name="A Past Flight",
            slug="a-past-flight",
            campaign=self.campaign,
            live=False,
            start_date=today - datetime.timedelta(days=20),
            end_date=today - datetime.timedelta(days=10),
        )
        # Another past flight with a newer start date
        get(
            Flight,
            name="Z Past Flight",
            slug="z-past-flight",
            campaign=self.campaign,
            live=False,
            start_date=today - datetime.timedelta(days=10),
            end_date=today - datetime.timedelta(days=5),
        )
        # An upcoming flight
        get(
            Flight,
            name="M Upcoming Flight",
            slug="m-upcoming-flight",
            campaign=self.campaign,
            live=False,
            start_date=today + datetime.timedelta(days=5),
            end_date=today + datetime.timedelta(days=15),
        )
        # Current flight started older
        get(
            Flight,
            name="B Current Flight",
            slug="b-current-flight",
            campaign=self.campaign,
            live=True,
            start_date=today - datetime.timedelta(days=10),
            end_date=today + datetime.timedelta(days=10),
        )
        # Current flight started newer
        get(
            Flight,
            name="X Current Flight",
            slug="x-current-flight",
            campaign=self.campaign,
            live=True,
            start_date=today - datetime.timedelta(days=2),
            end_date=today + datetime.timedelta(days=10),
        )
        # Current flight started newer with name tiebreaker
        get(
            Flight,
            name="C Current Flight",
            slug="c-current-flight",
            campaign=self.campaign,
            live=True,
            start_date=today - datetime.timedelta(days=2),
            end_date=today + datetime.timedelta(days=10),
        )

        resp = self.client.get(self.flight_list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()

        all_flights = Flight.objects.filter(campaign__advertiser=self.advertiser1)
        expected_ordered_slugs = [f.slug for f in Flight.order_flights(all_flights)]
        actual_slugs = [f["slug"] for f in data["results"]]

        self.assertEqual(actual_slugs, expected_ordered_slugs)

        # Verify pagination preserves the ordering
        resp = self.client.get(self.flight_list_url + "?limit=2&offset=2")
        self.assertEqual(resp.status_code, 200, resp.content)
        page_data = resp.json()
        self.assertEqual(
            [f["slug"] for f in page_data["results"]],
            expected_ordered_slugs[2:4],
        )

    def test_flight_detail(self):
        resp = self.client.get(self.flight1_detail_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()

        # The fields match the flights in the advertiser report API
        self.assertEqual(
            set(data.keys()),
            {
                "name",
                "slug",
                "live",
                "cpc",
                "cpm",
                "fixed_price",
                "targeting_parameters",
                "start_date",
                "end_date",
                "created",
                "modified",
            },
        )
        self.assertEqual(data["name"], self.flight.name)
        self.assertEqual(data["cpc"], 1.0)
        self.assertTrue(data["live"])

        # No access to flights of other advertisers
        resp = self.client.get(self.flight2_detail_url)
        self.assertEqual(resp.status_code, 404, resp.content)

        # Staff can see any flight
        resp = self.staff_client.get(self.flight2_detail_url)
        self.assertEqual(resp.status_code, 200, resp.content)

        # The flight isn't found under the wrong advertiser
        url = reverse(
            "api:flights-detail",
            kwargs={
                "advertiser_slug": self.advertiser2.slug,
                "flight_slug": self.flight.slug,
            },
        )
        resp = self.staff_client.get(url)
        self.assertEqual(resp.status_code, 404, resp.content)

    def test_flight_read_only(self):
        self.assertEndpointsReadOnly(self.flight_list_url, self.flight1_detail_url)


class AdvertisementApiTests(BaseReadOnlyApiTest):
    def setUp(self):
        super().setUp()

        # An ad in the other advertiser's flight
        self.other_ad = get(
            Advertisement,
            slug="other-ad",
            image=None,
            live=True,
            flight=self.flight2,
            text="",
            headline="Other Corp:",
            content="Check out our new thing",
            cta="Try it now!",
        )
        self.other_ad.ad_types.add(self.ad_type)

        self.ad_list_url = reverse(
            "api:advertisements-list",
            kwargs={
                "advertiser_slug": self.advertiser1.slug,
                "flight_slug": self.flight.slug,
            },
        )
        self.other_ad_list_url = reverse(
            "api:advertisements-list",
            kwargs={
                "advertiser_slug": self.advertiser2.slug,
                "flight_slug": self.flight2.slug,
            },
        )
        self.ad_detail_url = reverse(
            "api:advertisements-detail",
            kwargs={
                "advertiser_slug": self.advertiser1.slug,
                "flight_slug": self.flight.slug,
                "advertisement_slug": self.ad.slug,
            },
        )
        self.other_ad_detail_url = reverse(
            "api:advertisements-detail",
            kwargs={
                "advertiser_slug": self.advertiser2.slug,
                "flight_slug": self.flight2.slug,
                "advertisement_slug": self.other_ad.slug,
            },
        )

    def test_ad_list(self):
        # Unauthenticated requests are rejected
        resp = self.unauth_client.get(self.ad_list_url)
        self.assertEqual(resp.status_code, 401)

        # The user can list ads in their advertisers' flights
        resp = self.client.get(self.ad_list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["slug"], self.ad.slug)

        # No ads are returned for advertisers the user can't access
        resp = self.client.get(self.other_ad_list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["count"], 0)

        # Staff users can list any flight's ads
        resp = self.staff_client.get(self.other_ad_list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["slug"], self.other_ad.slug)

    def test_ad_detail(self):
        resp = self.client.get(self.ad_detail_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()

        # The fields match the advertisements in the advertiser report API
        self.assertEqual(
            set(data.keys()),
            {
                "name",
                "slug",
                "text",
                "headline",
                "content",
                "cta",
                "image",
                "link",
                "ad_types",
                "live",
                "created",
                "modified",
            },
        )
        self.assertEqual(data["name"], self.ad.name)
        self.assertEqual(data["link"], self.ad.link)
        self.assertEqual(data["ad_types"], [self.ad_type.name])

        # No access to ads of other advertisers
        resp = self.client.get(self.other_ad_detail_url)
        self.assertEqual(resp.status_code, 404, resp.content)

        # Staff can see any ad
        resp = self.staff_client.get(self.other_ad_detail_url)
        self.assertEqual(resp.status_code, 200, resp.content)

        # Newer ads have the headline, content, and call to action
        data = resp.json()
        self.assertEqual(data["headline"], "Other Corp:")
        self.assertEqual(data["content"], "Check out our new thing")
        self.assertEqual(data["cta"], "Try it now!")

        # The ad isn't found under the wrong flight
        url = reverse(
            "api:advertisements-detail",
            kwargs={
                "advertiser_slug": self.advertiser2.slug,
                "flight_slug": self.flight2.slug,
                "advertisement_slug": self.ad.slug,
            },
        )
        resp = self.staff_client.get(url)
        self.assertEqual(resp.status_code, 404, resp.content)

    def test_ad_read_only(self):
        self.assertEndpointsReadOnly(self.ad_list_url, self.ad_detail_url)
