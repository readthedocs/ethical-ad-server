import datetime
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django_dynamic_fixture import get

from ..forms import AdvertisementForm
from ..forms import FlightAdminForm
from ..forms import FlightForm
from ..forms import FlightRenewForm
from ..models import AdType
from ..models import Advertisement
from ..models import Campaign
from ..models import Flight
from ..utils import get_ad_day
from .common import ONE_PIXEL_PNG_BYTES


class FormTests(TestCase):
    def setUp(self):
        self.campaign = get(Campaign, name="Test Campaign", slug="test-campaign")
        self.flight = get(Flight, name="Test Flight", campaign=self.campaign)
        self.ad_type = get(AdType, has_text=True, max_text_length=100, has_image=False)
        self.ad = get(
            Advertisement,
            name="Test Ad",
            flight=self.flight,
            text="",  # New style ad
            headline="Old Headline",
            content="Old Body",
            cta="Old CTA",
        )
        self.ad.ad_types.add(self.ad_type)

        self.old_style_ad = get(
            Advertisement,
            name="Test Ad",
            flight=self.flight,
            text="This is a test",
            headline="",
            content="",
            cta="",
        )
        self.old_style_ad.ad_types.add(self.ad_type)

        self.image_ad_type = get(
            AdType,
            has_text=True,
            has_image=True,
            image_height=None,
            image_width=None,
            max_text_length=100,
        )

        self.ad_data = {
            "name": "Advertisement Test",
            "link": "http://example.com",
            "image": None,
            "live": True,
            "headline": "Test Advertiser:",
            "content": "Compelling Copy...",
            "cta": "Buy Stuff Today!",
            "ad_types": [self.ad_type.pk],
        }
        self.files = {
            "image": SimpleUploadedFile(
                name="test.png", content=ONE_PIXEL_PNG_BYTES, content_type="image/png"
            )
        }

        # This is for use with `old_style_ad`
        self.old_style_ad_data = {
            "name": "Advertisement Test",
            "link": "http://example.com",
            "image": None,
            "live": True,
            "text": "This is a test",
            "ad_types": [self.ad_type.pk],
        }

    def test_admin_flight_form(self):
        data = {
            "name": "Test Flight",
            "slug": "test-flight",
            "cpc": 1.0,
            "cpm": 1.0,
            "sold_clicks": 100,
            "sold_impressions": 100_000,
            "campaign": self.campaign.pk,
            "live": True,
            "priority_multiplier": 1,
            "pacing_interval": 60 * 60 * 24,
            "start_date": get_ad_day().date(),
            "end_date": get_ad_day().date() + datetime.timedelta(days=2),
        }
        form = FlightAdminForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"], ["A flight cannot have both CPC & CPM"]
        )

        # A flight can't have both a CPC & CPM
        data["cpc"] = 0.0
        form = FlightAdminForm(data=data)
        self.assertTrue(form.is_valid())

        # A flight can't combine fixed_price with CPM or CPC
        data["fixed_price"] = 1000.0
        form = FlightAdminForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"],
            ["A flight cannot combine a fixed price with CPC or CPM"],
        )

        # A fixed price flight requires takeover=True
        data["cpm"] = 0.0
        form = FlightAdminForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"],
            ["A fixed price is only valid for takeover flights"],
        )

        # A takeover flight requires hard_stop=True
        data["takeover"] = True
        form = FlightAdminForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"],
            ["A takeover flight must have hard stop enabled"],
        )

        # Valid fixed_price flight with cpc=0, cpm=0, takeover=True, and hard_stop=True
        data["hard_stop"] = True
        form = FlightAdminForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)

    def test_flight_form(self):
        new_name = "New Name"
        data = {
            "name": new_name,
            "cpc": 1.0,
            "cpm": 1.0,
            "sold_clicks": 100,
            "sold_impressions": 100_000,
            "live": True,
            "priority_multiplier": 1,
            "start_date": get_ad_day().date(),
            "end_date": get_ad_day().date() + datetime.timedelta(days=2),
            "include_countries": "",
            "exclude_countries": "",
            "include_keywords": "",
        }
        form = FlightForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"], ["A flight cannot have both CPC & CPM"]
        )

        # A flight can't have both a CPC & CPM
        data["cpc"] = 0.0
        form = FlightForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)

        # Invalid country code
        data["include_countries"] = "US, YY"
        form = FlightForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["include_countries"], ["YY is not a valid country code"]
        )

        data["include_countries"] = "US ,  CN"
        form = FlightForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)

        # Start date comes after end date
        data["end_date"] = data["start_date"] - datetime.timedelta(days=2)
        form = FlightForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"], ["The end date must come after the start date"]
        )

        # fixed_price is admin-only, but editing an existing fixed-price flight
        # still prevents combining it with CPC or CPM
        self.assertNotIn("fixed_price", form.fields)
        self.flight.takeover = True
        self.flight.hard_stop = True
        self.flight.fixed_price = Decimal("700.00")
        self.flight.save()

        data["end_date"] = data["start_date"] + datetime.timedelta(days=6)
        form = FlightForm(data=data, instance=self.flight)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"],
            ["A flight cannot combine a fixed price with CPC or CPM"],
        )

        data["cpm"] = 0.0
        form = FlightForm(data=data, instance=self.flight)
        self.assertTrue(form.is_valid(), form.errors)

    def test_flight_renew_form_preserves_fixed_price(self):
        self.flight.takeover = True
        self.flight.hard_stop = True
        self.flight.fixed_price = Decimal("700.00")
        self.flight.cpc = 0
        self.flight.cpm = 0
        self.flight.save()

        data = {
            "name": "Renewed Flight",
            "campaign": self.campaign.pk,
            "cpc": 0.0,
            "cpm": 1.0,
            "sold_clicks": 0,
            "sold_impressions": 0,
            "live": True,
            "start_date": get_ad_day().date(),
            "end_date": get_ad_day().date() + datetime.timedelta(days=6),
        }

        # Renewing a fixed-price flight with CPM > 0 fails validation
        form = FlightRenewForm(
            data=data,
            advertiser=self.campaign.advertiser,
            flight=self.flight,
        )
        self.assertNotIn("fixed_price", form.fields)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"],
            ["A flight cannot combine a fixed price with CPC or CPM"],
        )

        # Renewing with cpc=0 and cpm=0 succeeds and copies fixed_price and takeover
        data["cpm"] = 0.0
        form = FlightRenewForm(
            data=data,
            advertiser=self.campaign.advertiser,
            flight=self.flight,
        )
        self.assertTrue(form.is_valid(), form.errors)
        renewed = form.save()
        self.assertTrue(renewed.takeover)
        self.assertTrue(renewed.hard_stop)
        self.assertEqual(renewed.fixed_price, Decimal("700.00"))

    def test_flight_form_niche_distance(self):
        # Default initial niche_distance is 0.6 when flight has no niche targeting
        form = FlightForm(instance=self.flight)
        self.assertEqual(form.fields["niche_distance"].initial, 0.6)

        base_data = {
            "name": self.flight.name,
            "cpc": 0.0,
            "cpm": 1.0,
            "sold_clicks": 0,
            "sold_impressions": 100_000,
            "live": True,
            "priority_multiplier": 1,
            "start_date": get_ad_day().date(),
            "end_date": get_ad_day().date() + datetime.timedelta(days=2),
            "include_countries": "",
            "exclude_countries": "",
            "include_keywords": "",
        }

        # Submitting niche_distance without niche_urls does not set niche_targeting
        data = {**base_data, "niche_distance": 0.6, "niche_urls": ""}
        form = FlightForm(data=data, instance=self.flight)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["niche_distance"])
        flight = form.save()
        self.assertEqual(flight.niche_targeting, 0.0)
        self.assertNotIn("niche_targeting", flight.targeting_parameters)

        # Whitespace-only niche_urls also does not set niche_targeting
        data = {**base_data, "niche_distance": 0.5, "niche_urls": "   \n  "}
        form = FlightForm(data=data, instance=self.flight)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["niche_distance"])
        flight = form.save()
        self.assertEqual(flight.niche_targeting, 0.0)
        self.assertNotIn("niche_targeting", flight.targeting_parameters)

        # Submitting niche_urls without niche_distance defaults to 0.6
        data = {
            **base_data,
            "niche_distance": "",
            "niche_urls": "https://example.com/niche1/",
        }
        form = FlightForm(data=data, instance=self.flight)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["niche_distance"], 0.6)
        flight = form.save()
        self.assertEqual(flight.niche_targeting, 0.6)

        # Submitting niche_urls with an explicit niche_distance uses that value
        data = {
            **base_data,
            "niche_distance": 0.4,
            "niche_urls": "https://example.com/niche1/",
        }
        form = FlightForm(data=data, instance=self.flight)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["niche_distance"], 0.4)
        flight = form.save()
        self.assertEqual(flight.niche_targeting, 0.4)

        # Unbound form for flight with existing niche_targeting uses its value
        form = FlightForm(instance=flight)
        self.assertEqual(form.fields["niche_distance"].initial, 0.4)

        # Clearing niche_urls removes niche_targeting and associated URLs even if niche_distance is submitted
        data = {**base_data, "niche_distance": 0.6, "niche_urls": ""}
        form = FlightForm(data=data, instance=flight)
        self.assertTrue(form.is_valid(), form.errors)
        flight = form.save()
        self.assertEqual(flight.niche_targeting, 0.0)
        self.assertNotIn("niche_targeting", flight.targeting_parameters)
        self.assertEqual(flight.analyzedadvertiserurl_set.count(), 0)

        # Invalid niche_distance with niche_urls still fails validation
        data = {
            **base_data,
            "niche_distance": 1.5,
            "niche_urls": "https://example.com/niche1/",
        }
        form = FlightForm(data=data, instance=flight)
        self.assertFalse(form.is_valid())
        self.assertIn("niche_distance", form.errors)

    def test_ad_type_required(self):
        self.ad_data["ad_types"] = []
        form = AdvertisementForm(
            data=self.ad_data, files={}, instance=self.ad, flight=self.flight
        )

        self.assertFalse(form.is_valid(), form.errors)
        self.assertEqual(
            form.errors["ad_types"], [AdvertisementForm.messages["ad_type_required"]]
        )

    def test_text_too_long(self):
        # Valid text-only ad
        form = AdvertisementForm(
            data=self.ad_data, files={}, instance=self.ad, flight=self.flight
        )
        self.assertTrue(form.is_valid(), form.errors)

        data = self.ad_data.copy()
        data["headline"] = ""
        data["content"] = (
            "This is precisely 100 characters if you count the number exactly. "
            "I know it's true because I counted"
        )
        data["cta"] = ""

        form = AdvertisementForm(
            data=data, files={}, instance=self.ad, flight=self.flight
        )
        self.assertTrue(form.is_valid(), form.errors)

        # Invalid - text too long
        data["headline"] = "1"
        form = AdvertisementForm(
            data=data, files={}, instance=self.ad, flight=self.flight
        )
        self.assertFalse(form.is_valid(), form.errors)

        expected_text = "{}{}{}".format(
            data["headline"],
            data["content"],
            data["cta"],
        )
        self.assertEqual(
            form.errors["content"],
            [
                AdvertisementForm.messages["text_too_long"]
                % {
                    "ad_type": str(self.ad_type),
                    "ad_type_max_chars": self.ad_type.max_text_length,
                    "text_len": len(expected_text),
                }
            ],
        )

    def test_text_ad_with_image(self):
        # This is OK
        form = AdvertisementForm(
            data=self.ad_data, files=self.files, instance=self.ad, flight=self.flight
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNotNone(form.cleaned_data.get("image"))

    def test_image_missing(self):
        self.ad_data["ad_types"] = [self.image_ad_type.pk]
        form = AdvertisementForm(data=self.ad_data, files={}, flight=self.flight)
        self.assertFalse(form.is_valid(), form.errors)

        self.assertEqual(
            form.errors["image"],
            [
                AdvertisementForm.messages["missing_image"]
                % {"ad_type": str(self.image_ad_type)}
            ],
        )

    def test_multi_error(self):
        self.image_ad_type.max_text_length = 10
        self.image_ad_type.save()
        self.ad_data["ad_types"] = [self.image_ad_type.pk]
        form = AdvertisementForm(data=self.ad_data, files={}, flight=self.flight)
        self.assertFalse(form.is_valid(), form.errors)

        self.assertEqual(
            form.errors["image"],
            [
                AdvertisementForm.messages["missing_image"]
                % {"ad_type": str(self.image_ad_type)}
            ],
        )

        expected_text = "{}{}{}".format(
            self.ad_data["headline"],
            self.ad_data["content"],
            self.ad_data["cta"],
        )
        self.assertEqual(
            form.errors["content"],
            [
                AdvertisementForm.messages["text_too_long"]
                % {
                    "ad_type": str(self.image_ad_type),
                    "ad_type_max_chars": self.image_ad_type.max_text_length,
                    "text_len": len(expected_text),
                }
            ],
        )

    def test_image_dimensions(self):
        self.image_ad_type.image_width = 1
        self.image_ad_type.image_height = 1
        self.image_ad_type.save()
        self.ad_data["ad_types"] = [self.image_ad_type.pk]

        form = AdvertisementForm(
            data=self.ad_data, files=self.files, instance=self.ad, flight=self.flight
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNotNone(form.cleaned_data.get("image"))

        # Set the required dimensions to something else
        self.image_ad_type.image_width = 3
        self.image_ad_type.image_height = 3
        self.image_ad_type.save()
        self.ad_data["ad_types"] = [self.image_ad_type.pk]

        form = AdvertisementForm(
            data=self.ad_data, files=self.files, instance=self.ad, flight=self.flight
        )
        self.assertFalse(form.is_valid(), form.errors)
        self.assertEqual(
            form.errors["image"],
            [
                AdvertisementForm.messages["invalid_dimensions"]
                % {
                    "ad_type": str(self.image_ad_type),
                    "ad_type_width": self.image_ad_type.image_width,
                    "ad_type_height": self.image_ad_type.image_height,
                    "width": 1,
                    "height": 1,
                }
            ],
        )

    def test_ad_create_form(self):
        self.ad_data["name"] = "Another test!!"

        # Test that the slug gets the campaign prepended
        form = AdvertisementForm(data=self.ad_data, flight=self.flight)
        self.assertTrue(form.is_valid(), form.errors)
        ad = form.save()
        self.assertEqual(ad.flight, self.flight)
        self.assertEqual(ad.name, self.ad_data["name"])

        # Save an ad with the same name and make sure the slug is made unique
        form = AdvertisementForm(data=self.ad_data, flight=self.flight)
        self.assertTrue(form.is_valid(), form.errors)
        ad = form.save()
        self.assertEqual(ad.flight, self.flight)
        self.assertEqual(ad.name, self.ad_data["name"])

        # Another with no need to rewrite the slug
        self.ad_data["name"] = "Test Campaign Third Test"
        self.ad_data["content"] = "a test"
        form = AdvertisementForm(data=self.ad_data, flight=self.flight)
        self.assertTrue(form.is_valid(), form.errors)
        ad = form.save()
        self.assertEqual(ad.name, self.ad_data["name"])
        self.assertEqual(ad.content, self.ad_data["content"])

    def test_ad_multiple_ad_types(self):
        self.ad_data["ad_types"] = [self.ad_type.pk, self.image_ad_type.pk]
        form = AdvertisementForm(data=self.ad_data, files={}, flight=self.flight)
        self.assertFalse(form.is_valid(), form.errors)

        self.assertEqual(
            form.errors["image"],
            [
                AdvertisementForm.messages["missing_image"]
                % {"ad_type": str(self.image_ad_type)}
            ],
        )

        form = AdvertisementForm(
            data=self.ad_data, files=self.files, flight=self.flight
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_content_required(self):
        # When this is a "new style" ad form, at least content of headline, content and CTA is required
        self.ad_data["content"] = ""
        form = AdvertisementForm(data=self.ad_data, flight=self.flight)
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["content"], ["This field is required."])

    # Below are tests for old-style ads with a single text field instead of broken out
    # headline, content, and CTA
    def test_ad_form_add_link(self):
        text = self.old_style_ad_data["text"]
        form = AdvertisementForm(
            data=self.old_style_ad_data, flight=self.flight, instance=self.old_style_ad
        )
        self.assertTrue(form.is_valid(), form.errors)
        ad = form.save()

        self.assertEqual(ad.text, f"<a>{text}</a>")

    def test_ad_broken_html(self):
        # Ensures the ad validator is called by the form
        text = "<a>noendtag"
        self.old_style_ad_data["text"] = text
        form = AdvertisementForm(
            data=self.old_style_ad_data, flight=self.flight, instance=self.old_style_ad
        )
        self.assertTrue(form.is_valid(), form.errors)
        ad = form.save()
        self.assertEqual(ad.text, text + "</a>")

    def test_ad_malicious_html(self):
        text = '<script>alert("foo")</script>'
        self.old_style_ad_data["text"] = text
        form = AdvertisementForm(
            data=self.old_style_ad_data, flight=self.flight, instance=self.old_style_ad
        )
        self.assertTrue(form.is_valid(), form.errors)
        ad = form.save()
        self.assertEqual(ad.text, '<a>alert("foo")</a>')

    def test_ad_remove_inline_style(self):
        text = '<b style="color: red">text</b>'
        self.old_style_ad_data["text"] = text
        form = AdvertisementForm(
            data=self.old_style_ad_data, flight=self.flight, instance=self.old_style_ad
        )
        self.assertTrue(form.is_valid(), form.errors)
        ad = form.save()
        self.assertEqual(ad.text, "<a><b>text</b></a>")
