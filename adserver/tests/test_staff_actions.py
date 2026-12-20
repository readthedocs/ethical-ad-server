import tempfile
from datetime import datetime as dt
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django_dynamic_fixture import get

from ..models import Advertisement
from ..models import Advertiser
from ..models import Campaign
from ..models import Flight
from ..models import Offer
from ..models import Publisher
from ..models import PublisherGroup
from ..models import PublisherPayout
from ..staff.forms import CreateAdvertiserForm
from ..staff.forms import CreatePublisherForm
from ..staff.views import PublisherFinishPayoutView
from ..tasks import daily_update_fixed_revenue
from ..tasks import daily_update_impressions
from ..tasks import daily_update_publishers
from .common import ONE_PIXEL_PNG_BYTES


User = get_user_model()


class CreateAdvertiserTest(TestCase):
    def setUp(self):
        self.user = get(
            get_user_model(),
            name="test user",
            email="test@example.com",
        )
        self.staff_user = get(
            get_user_model(),
            is_staff=True,
            name="Staff User",
            email="staff@example.com",
        )
        perm = Permission.objects.get(
            codename="add_advertiser",
            content_type=ContentType.objects.get_for_model(Advertiser),
        )
        self.staff_user.user_permissions.add(perm)

        self.pub_group_rtd = get(
            PublisherGroup,
            slug="readthedocs",
            default_enabled=True,
        )
        self.pub_group_ea = get(
            PublisherGroup,
            slug="ethicalads-network",
            default_enabled=True,
        )
        self.pub_group_other = get(
            PublisherGroup,
            slug="other",
        )

    def test_form(self):
        advertiser_name = "Test Advertiser"
        user_name = "User Name"
        user_email = "user@example.com"
        data = {
            "advertiser_name": advertiser_name,
            "user_name": user_name,
            "user_email": user_email,
        }
        form = CreateAdvertiserForm(data=data)
        self.assertTrue(form.is_valid())
        form.save()

        self.assertTrue(Advertiser.objects.filter(name=advertiser_name).exists())
        self.assertTrue(Campaign.objects.filter(name=advertiser_name).exists())
        advertiser = Advertiser.objects.filter(name=advertiser_name).first()
        self.assertTrue(Flight.objects.filter(campaign__advertiser=advertiser).exists())

        user = User.objects.filter(email=user_email).first()
        self.assertIsNotNone(user)
        self.assertEqual(user.advertisers.count(), 1)

        # Advertiser and user exists now
        form = CreateAdvertiserForm(data=data)
        self.assertFalse(form.is_valid())

        # Create another advertiser with the same user + logo
        advertiser_name = "Test Advertiser 2"
        data = {
            "advertiser_name": advertiser_name,
            "user_email": user_email,
        }
        with tempfile.TemporaryDirectory() as tmp_media:
            from django.test import override_settings

            with override_settings(MEDIA_ROOT=tmp_media):
                logo_file = SimpleUploadedFile(
                    "test_logo.png", ONE_PIXEL_PNG_BYTES, content_type="image/png"
                )
                form = CreateAdvertiserForm(
                    data=data, files={"advertiser_logo": logo_file}
                )
                self.assertTrue(form.is_valid())
                form.save()

                self.assertTrue(
                    Advertiser.objects.filter(name=advertiser_name).exists()
                )
                advertiser2 = Advertiser.objects.get(name=advertiser_name)
                self.assertTrue(bool(advertiser2.advertiser_logo))
                self.assertTrue(
                    advertiser2.advertiser_logo.name.endswith("test_logo.png")
                )

        user = User.objects.filter(email=user_email).first()
        self.assertEqual(user.advertisers.count(), 2)

    def test_view(self):
        url = reverse("create-advertiser")

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        # Non-staff - Forbidden
        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        # Staff user
        self.client.force_login(self.staff_user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        advertiser_name = "Test Advertiser"
        user_name = "User Name"
        user_email = "user@example.com"
        data = {
            "advertiser_name": advertiser_name,
            "user_name": user_name,
            "user_email": user_email,
        }
        response = self.client.post(url, data=data)
        self.assertEqual(response.status_code, 302)

        # Check that an advertiser was created
        advertiser = Advertiser.objects.filter(name=advertiser_name).first()
        self.assertIsNotNone(advertiser)

        # Check that a campaign was created for the advertiser
        campaign = Campaign.objects.filter(advertiser=advertiser).first()
        self.assertIsNotNone(campaign)

        # Check that the campaign targets the two pub groups (readthedocs and ethicalads-network)
        for slug in ("readthedocs", "ethicalads-network"):
            self.assertTrue(campaign.publisher_groups.filter(slug=slug).exists())
        self.assertFalse(
            campaign.publisher_groups.filter(pk=self.pub_group_other.pk).exists()
        )


class CreatePublisherTest(TestCase):
    def setUp(self):
        CreateAdvertiserTest.setUp(self)

        self.site = "foo.com"
        self.user_name = "User Name"
        self.user_email = "user@example.com"
        self.keywords = "frontend,bar"
        self.data = {
            "site": self.site,
            "user_name": self.user_name,
            "user_email": self.user_email,
            "keywords": self.keywords,
        }

        perm = Permission.objects.get(
            codename="add_publisher",
            content_type=ContentType.objects.get_for_model(Publisher),
        )
        self.staff_user.user_permissions.add(perm)

    def test_form(self):
        form = CreatePublisherForm(data=self.data)
        self.assertTrue(form.is_valid())
        form.save()

        self.assertTrue(Publisher.objects.filter(name=self.site).exists())
        publisher = Publisher.objects.filter(name=self.site).first()
        self.assertEqual(publisher.keywords, self.keywords.split(","))
        self.assertEqual(
            publisher.publisher_groups.first().slug, CreatePublisherForm.DEFAULT_GROUP
        )

        user = User.objects.filter(email=self.user_email).first()
        self.assertIsNotNone(user)
        self.assertEqual(user.publishers.count(), 1)

        # Publisher now exists
        form = CreatePublisherForm(data=self.data)
        self.assertFalse(form.is_valid())

    def test_form_existing_user(self):
        data = {
            "site": self.site,
            "user_name": self.user_name,
            "user_email": self.user.email,  # User exists
            "keywords": self.keywords,
        }

        form = CreatePublisherForm(data=data)
        self.assertTrue(form.is_valid())
        form.save()

        self.assertTrue(Publisher.objects.filter(name=self.site).exists())

        self.assertEqual(User.objects.filter(email=self.user.email).count(), 1)
        user = User.objects.filter(email=self.user.email).first()
        self.assertEqual(user.publishers.count(), 1)

    def test_view(self):
        url = reverse("create-publisher")

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        # Non-staff - Forbidden
        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        # Staff user
        self.client.force_login(self.staff_user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(url, data=self.data)
        self.assertEqual(response.status_code, 302)

        self.assertTrue(Publisher.objects.filter(name=self.site).exists())


class PublisherPayoutTests(TestCase):
    def setUp(self):
        from .test_publisher_dashboard import TestPublisherDashboardViews  # noqa

        TestPublisherDashboardViews.setUp(self)

        # Create offers to pay out last month
        last_month = timezone.now().replace(day=1) - timedelta(days=1)
        self.publisher1.created = last_month
        self.publisher1.save()

        # 50 clicks * 2 CPC = $100 ($70 shared)
        for x in range(50):
            get(
                Offer,
                advertisement=self.ad1,
                publisher=self.publisher1,
                viewed=True,
                clicked=True,
                date=last_month,
            )

        # Index data into proper table
        daily_update_impressions(day=last_month)
        daily_update_publishers(day=last_month)

    def test_list_view(self):
        url = reverse("staff-publisher-payouts")

        # Anonymous - no access
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["location"].startswith("/accounts/login/"))

        # Non-staff - Forbidden
        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        # Publisher payout ready
        self.client.force_login(self.staff_user)
        list_response = self.client.get(url)
        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, "<td>$70.00</td>")
        self.assertContains(list_response, f"<span>{self.publisher1.name}</span>")

    def test_list_view_filters(self):
        url = reverse("staff-publisher-payouts")
        self.client.force_login(self.staff_user)

        # Filter paid
        list_response = self.client.get(url + "?paid=True")
        self.assertEqual(list_response.status_code, 200)
        self.assertNotContains(list_response, "<td>$70.00</td>")
        self.assertNotContains(list_response, f"<span>{self.publisher1.name}</span>")

        list_response = self.client.get(url + "?paid=False")
        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, "<td>$70.00</td>")
        self.assertContains(list_response, f"<span>{self.publisher1.name}</span>")

        # Filter first
        list_response = self.client.get(url + "?first=True")
        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, "<td>$70.00</td>")
        self.assertContains(list_response, f"<span>{self.publisher1.name}</span>")

        list_response = self.client.get(url + "?first=False")
        self.assertEqual(list_response.status_code, 200)
        self.assertNotContains(list_response, "<td>$70.00</td>")
        self.assertNotContains(list_response, f"<span>{self.publisher1.name}</span>")

        # Filter publisher
        list_response = self.client.get(url + "?publisher=foo")
        self.assertEqual(list_response.status_code, 200)
        self.assertNotContains(list_response, "<td>$70.00</td>")
        self.assertNotContains(list_response, f"<span>{self.publisher1.name}</span>")

        list_response = self.client.get(url + "?publisher=test")
        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, "<td>$70.00</td>")
        self.assertContains(list_response, f"<span>{self.publisher1.name}</span>")

    def test_list_view_change_sort_and_filter(self):
        url = reverse("staff-publisher-payouts")
        self.client.force_login(self.staff_user)
        cache.clear()
        self.addCleanup(cache.clear)

        last_month = timezone.now().replace(day=1) - timedelta(days=1)
        self.publisher2.created = last_month
        self.publisher2.save()

        # Publisher 2 also earns $70 this cycle
        for x in range(50):
            get(
                Offer,
                advertisement=self.ad1,
                publisher=self.publisher2,
                viewed=True,
                clicked=True,
                date=last_month,
            )
        daily_update_impressions(day=last_month)
        daily_update_publishers(day=last_month)

        # Last month's payouts: publisher1 +40% ($50 -> $70), publisher2 -50% ($140 -> $70)
        get(
            PublisherPayout,
            status="paid",
            publisher=self.publisher1,
            amount=50,
            date=last_month,
        )
        get(
            PublisherPayout,
            status="paid",
            publisher=self.publisher2,
            amount=140,
            date=last_month,
        )

        def publishers(response):
            return [pub.pk for pub in response.context["payouts"]]

        pub1, pub2 = self.publisher1.pk, self.publisher2.pk

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "40.00%")
        self.assertContains(response, "-50.00%")
        self.assertEqual(response.context["payouts"][self.publisher1]["change"], 40)

        # Sorting
        response = self.client.get(url + "?sort=-change")
        self.assertEqual(publishers(response), [pub1, pub2])
        response = self.client.get(url + "?sort=change")
        self.assertEqual(publishers(response), [pub2, pub1])
        response = self.client.get(url + "?sort=abs_change")
        self.assertEqual(publishers(response), [pub2, pub1])
        # Invalid sort falls back to the default
        response = self.client.get(url + "?sort=bogus")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["sort"], "")

        # Filtering
        response = self.client.get(url + "?min_change=0")
        self.assertEqual(publishers(response), [pub1])
        response = self.client.get(url + "?max_change=0")
        self.assertEqual(publishers(response), [pub2])
        response = self.client.get(url + "?min_change=-60&max_change=50")
        self.assertEqual(sorted(publishers(response)), sorted([pub1, pub2]))
        response = self.client.get(url + "?min_change=50")
        self.assertEqual(publishers(response), [])
        # Invalid values are ignored
        response = self.client.get(url + "?min_change=abc&max_change=nan")
        self.assertEqual(sorted(publishers(response)), sorted([pub1, pub2]))

    def test_list_view_ctr_sort(self):
        url = reverse("staff-publisher-payouts")
        self.client.force_login(self.staff_user)
        cache.clear()
        self.addCleanup(cache.clear)

        last_month = timezone.now().replace(day=1) - timedelta(days=1)
        self.publisher2.created = last_month
        self.publisher2.save()

        # Publisher 2 earns the same $70 but at a 50% CTR (publisher 1 is at 100%)
        for x in range(100):
            get(
                Offer,
                advertisement=self.ad1,
                publisher=self.publisher2,
                viewed=True,
                clicked=x < 50,
                date=last_month,
            )
        daily_update_impressions(day=last_month)
        daily_update_publishers(day=last_month)

        pub1, pub2 = self.publisher1.pk, self.publisher2.pk

        response = self.client.get(url + "?sort=-ctr")
        self.assertEqual([pub.pk for pub in response.context["payouts"]], [pub1, pub2])
        response = self.client.get(url + "?sort=ctr")
        self.assertEqual([pub.pk for pub in response.context["payouts"]], [pub2, pub1])

    def test_list_view_change_filter_excludes_missing_change(self):
        """Publishers with no previous payout are excluded when filtering by change."""
        url = reverse("staff-publisher-payouts")
        self.client.force_login(self.staff_user)
        cache.clear()
        self.addCleanup(cache.clear)

        response = self.client.get(url)
        self.assertContains(response, f"<span>{self.publisher1.name}</span>")

        response = self.client.get(url + "?min_change=-100")
        self.assertNotContains(response, f"<span>{self.publisher1.name}</span>")

        # Sorting keeps publishers without a change
        response = self.client.get(url + "?sort=-change")
        self.assertContains(response, f"<span>{self.publisher1.name}</span>")

    def test_list_view_payout_method_phases(self):
        """Stripe and non-Stripe payouts can be listed separately."""
        url = reverse("staff-publisher-payouts")
        self.client.force_login(self.staff_user)
        name = f"<span>{self.publisher1.name}</span>"

        self.publisher1.payout_method = "stripe"
        self.publisher1.save()

        response = self.client.get(url + "?payout_method=stripe")
        self.assertContains(response, name)
        response = self.client.get(url + "?payout_method=non-stripe")
        self.assertNotContains(response, name)
        self.assertContains(response, "Everything except Stripe")

        self.publisher1.payout_method = "paypal"
        self.publisher1.save()

        response = self.client.get(url + "?payout_method=stripe")
        self.assertNotContains(response, name)
        response = self.client.get(url + "?payout_method=non-stripe")
        self.assertContains(response, name)
        self.assertContains(
            response, '<option value="non-stripe" selected>', html=False
        )

    def test_list_view_paid_filter_with_emailed_payout(self):
        """An emailed-but-not-paid payout should count as unpaid, not paid."""
        url = reverse("staff-publisher-payouts")
        self.client.force_login(self.staff_user)

        # Simulate the staff having sent the payout email for this cycle.
        get(
            PublisherPayout,
            status="emailed",
            publisher=self.publisher1,
            amount=70,
            date=timezone.now(),
        )

        # paid=False should still include the publisher (the payout was emailed but not paid).
        list_response = self.client.get(url + "?paid=False")
        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, f"<span>{self.publisher1.name}</span>")

        # paid=True should NOT include the publisher (not yet paid).
        list_response = self.client.get(url + "?paid=True")
        self.assertEqual(list_response.status_code, 200)
        self.assertNotContains(list_response, f"<span>{self.publisher1.name}</span>")

    @override_settings(
        # Use the memory email backend instead of front for testing
        FRONT_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        FRONT_ENABLED=True,
    )
    def test_create_view(self):
        self.client.force_login(self.staff_user)

        # Need a user otherwise the email isn't sent because there's no recipients
        self.user.publishers.add(self.publisher1)

        # Start payout
        start_url = reverse(
            "staff-start-publisher-payout",
            kwargs=dict(publisher_slug=self.publisher1.slug),
        )
        start_response = self.client.get(start_url)
        self.assertEqual(start_response.status_code, 200)
        self.assertContains(start_response, 'value="EthicalAds"')
        self.assertContains(
            start_response, f"EthicalAds Payout - {self.publisher1.name}"
        )

        # Send email
        data = {
            "sender": "Test",
            "subject": "Test subject",
            "body": "cool email",
            "amount": "40534",
            "archive": True,
        }
        post_response = self.client.post(start_url, data=data)
        self.assertEqual(post_response.status_code, 302)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Test subject")

        # Resubmitting doesn't send a second email or create a second payout
        post_response = self.client.post(start_url, data=data, follow=True)
        self.assertContains(post_response, "already started this month")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.publisher1.payouts.count(), 1)

    def test_finish_view(self):
        self.client.force_login(self.staff_user)

        self.payout = get(
            PublisherPayout,
            status="emailed",
            publisher=self.publisher1,
            amount=55,
            date=timezone.now() - timedelta(days=3),
        )
        self.payout2 = get(
            PublisherPayout,
            status="emailed",
            publisher=self.publisher1,
            amount=77,
            date=timezone.now() - timedelta(days=2),
        )
        self.payout3 = get(
            PublisherPayout,
            status="emailed",
            publisher=self.publisher1,
            amount=99,
            date=timezone.now() - timedelta(days=1),
        )

        self.assertEqual(self.payout.status, "emailed")

        # Start payout
        finish_url = reverse(
            "staff-finish-publisher-payout",
            kwargs=dict(publisher_slug=self.publisher1.slug),
        )
        finish_response = self.client.get(finish_url)
        self.assertEqual(finish_response.status_code, 200)
        self.assertContains(finish_response, self.payout3.get_status_display())
        self.assertContains(finish_response, '$<span id="payout-amount">99.00</span>')
        # Verify individual copy buttons are present
        self.assertContains(finish_response, "copy-btn")
        self.assertContains(finish_response, 'data-copy-target="payout-amount"')
        self.assertContains(finish_response, 'data-copy-target="payout-subject"')

        post_response = self.client.post(
            finish_url, data={"payout_id": self.payout3.pk}
        )
        self.assertEqual(post_response.status_code, 302)
        # requery to get new object
        self.assertEqual(PublisherPayout.objects.get(pk=self.payout3.pk).status, "paid")

        # Resubmitting doesn't pay the older unpaid payouts
        post_response = self.client.post(
            finish_url, data={"payout_id": self.payout3.pk}, follow=True
        )
        self.assertContains(post_response, "already paid")
        self.assertEqual(
            PublisherPayout.objects.get(pk=self.payout2.pk).status, "emailed"
        )

    def test_finish_view_stripe_payout(self):
        self.client.force_login(self.staff_user)

        payout = get(
            PublisherPayout,
            status="emailed",
            publisher=self.publisher1,
            amount=55,
            date=timezone.now(),
            method="stripe",
        )
        finish_url = reverse(
            "staff-finish-publisher-payout",
            kwargs=dict(publisher_slug=self.publisher1.slug),
        )
        pay_method = (
            "adserver.staff.views.PublisherFinishPayoutView.pay_via_stripe_connect"
        )

        # Without a transfer ID, the payout is not marked paid
        data = {"stripe-payout-confirm": "on", "payout_id": payout.pk}
        with patch(pay_method, return_value=Mock(id=None)):
            with self.assertRaises(RuntimeError):
                self.client.post(finish_url, data=data)
        payout.refresh_from_db()
        self.assertEqual(payout.status, "emailed")

        # With a transfer ID, the payout is marked paid
        with patch(pay_method, return_value=Mock(id="tr_12345")):
            self.client.post(finish_url, data=data)
        payout.refresh_from_db()
        self.assertEqual(payout.status, "paid")
        self.assertEqual(payout.note, "Stripe Transfer: tr_12345")

    @patch("adserver.staff.views.Transfer.sync_from_stripe_data")
    @patch("adserver.staff.views.stripe.Transfer.create")
    def test_stripe_transfer_idempotency_key(self, transfer_create, sync):
        payout = Mock(id=1234, amount=55)
        PublisherFinishPayoutView().pay_via_stripe_connect(payout)
        self.assertEqual(
            transfer_create.call_args.kwargs["idempotency_key"],
            "publisher-payout-1234",
        )

    def test_percent_change_across_year_boundary(self):
        """Test that % change calculation works correctly when crossing year boundaries."""
        self.client.force_login(self.staff_user)

        # Simulate being in January 2026
        # Mock the current time to be January 15, 2026
        mock_now = timezone.make_aware(dt(2026, 1, 15, 12, 0, 0))

        # Create a paid payout for December 2025 (last month)
        december_2025 = timezone.make_aware(dt(2025, 12, 15, 12, 0, 0))
        get(
            PublisherPayout,
            status="paid",
            publisher=self.publisher1,
            amount=100.00,
            date=december_2025,
        )

        # Create offers for December 2025 that should be paid out in January 2026 ("current" mocked month)
        # We need to create offers for the period since the last payout
        # Create data from Dec 1 2025 to Dec 31 2025 for the "due" report
        # December has 31 days, so range(1, 32) gives us days 1-31
        for day in range(1, 32):  # Days 1-31 of December
            offer_date = timezone.make_aware(dt(2025, 12, day, 12, 0, 0))
            for _ in range(5):  # 5 clicks per day = 155 clicks total
                get(
                    Offer,
                    advertisement=self.ad1,
                    publisher=self.publisher1,
                    viewed=True,
                    clicked=True,
                    date=offer_date,
                )

            # Index data for December 2025
            daily_update_impressions(day=offer_date)
            daily_update_publishers(day=offer_date)

        url = reverse("staff-publisher-payouts")

        with patch("django.utils.timezone.now", return_value=mock_now):
            # Clear any cache that might interfere
            cache.clear()

            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

            # The view should find the December 2025 payout and calculate % change
            # Check that the response contains the publisher
            self.assertContains(response, f"<span>{self.publisher1.name}</span>")

            # Check that % change is displayed (not "N/A")
            # The new amount should be different from $100, so we should see a percentage
            # We're checking that it's not showing "N/A" which would indicate the bug
            # Using a simpler assertion that doesn't depend on exact HTML formatting
            self.assertNotContains(response, "N/A")

    def test_fixed_price_takeover_included_in_payout(self):
        """Takeover fixed-price daily earnings automatically tabulate into publisher payouts."""
        cache.clear()
        self.addCleanup(cache.clear)

        last_month = timezone.now().replace(day=1) - timedelta(days=1)
        prev_day = last_month - timedelta(days=1)
        self.publisher2.created = prev_day
        self.publisher2.revenue_share_percentage = 70.0
        self.publisher2.save()

        # 2-day takeover flight for $200 gross ($100/day -> $70/day revshare = $140 total)
        takeover_flight = get(
            Flight,
            name="Publisher2 Takeover",
            slug="publisher2-takeover",
            campaign=self.ad1.flight.campaign,
            cpc=0,
            cpm=0,
            sold_clicks=0,
            sold_impressions=0,
            takeover=True,
            hard_stop=True,
            live=True,
            start_date=prev_day.date(),
            end_date=last_month.date(),
            fixed_price=Decimal("200.00"),
            targeting_parameters={"include_publishers": [self.publisher2.slug]},
        )
        takeover_ad = get(
            Advertisement,
            name="Takeover Ad",
            slug="takeover-ad-payout",
            flight=takeover_flight,
            live=True,
            image=None,
        )

        # Day 1: served views; Day 2: zero-impression day (both accrue $100 gross)
        get(
            Offer,
            advertisement=takeover_ad,
            publisher=self.publisher2,
            viewed=True,
            clicked=False,
            date=prev_day,
        )
        for day in (prev_day, last_month):
            daily_update_impressions(day=day)
            daily_update_fixed_revenue(day=day)
            daily_update_publishers(day=day)

        url = reverse("staff-publisher-payouts")
        self.client.force_login(self.staff_user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"<span>{self.publisher2.name}</span>")
        self.assertContains(response, "<td>$140.00</td>")
