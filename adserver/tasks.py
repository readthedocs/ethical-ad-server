"""Celery tasks for the ad server."""

import datetime
import logging
from collections import defaultdict
from decimal import ROUND_HALF_UP
from decimal import Decimal

from django.conf import settings
from django.contrib.sites.shortcuts import get_current_site
from django.core import mail
from django.core.cache import cache
from django.db.models import Count
from django.db.models import DecimalField
from django.db.models import F
from django.db.models import FloatField
from django.db.models import Q
from django.db.models import Sum
from django.db.models import Value
from django.db.models.functions import Coalesce
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django_slack import slack_message

from config.celery_app import app

from .constants import FLIGHT_STATE_CURRENT
from .constants import FLIGHT_STATE_UPCOMING
from .constants import PAID_CAMPAIGN
from .constants import PUBLISHER_HOUSE_CAMPAIGN
from .etl.aggregations import DomainAggregation
from .etl.aggregations import GeoAggregation
from .etl.aggregations import RegionAggregation
from .etl.aggregations import RotationAggregation
from .etl.aggregations import UpliftAggregation
from .etl.utils import offers_dump_exists
from .importers import psf
from .models import AdImpression
from .models import Advertisement
from .models import Advertiser
from .models import AdvertiserImpression
from .models import DomainImpression
from .models import Flight
from .models import GeoImpression
from .models import KeywordImpression
from .models import Offer
from .models import PlacementImpression
from .models import Publisher
from .models import PublisherImpression
from .models import PublisherPaidImpression
from .models import Region
from .models import RegionImpression
from .models import RegionTopicImpression
from .models import RotationImpression
from .models import Topic
from .models import UpliftImpression
from .reports import PublisherReport
from .utils import calculate_ctr
from .utils import calculate_percent_diff
from .utils import generate_absolute_url
from .utils import get_ad_day
from .utils import get_day


log = logging.getLogger(__name__)  # noqa


@app.task()
def daily_update_geos(day=None, geo=True, region=True):
    """
    Update the Geo & region index each day.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    if not geo and not region:
        log.error("geo or region required, please pass one as True")
        return

    log.info(
        "Updating RegionImpressions and/or GeoImpressions for %s-%s",
        start_date,
        end_date,
    )

    if region:
        # Delete all previous Region impressions
        RegionImpression.objects.using("default").filter(
            date__gte=start_date,
            date__lt=end_date,
        ).delete()
    if geo:
        # Delete all previous Geo impressions
        GeoImpression.objects.using("default").filter(
            date__gte=start_date,
            date__lt=end_date,
        ).delete()

    if offers_dump_exists(start_date):
        # Use the optimized aggregation that requires a daily dump of offers to cloud storage
        if geo:
            agg = GeoAggregation(start_date, end_date)
            agg.aggregate()
        if region:
            agg = RegionAggregation(start_date, end_date)
            agg.aggregate()
        return

    topic_mapping = defaultdict(
        lambda: {
            "decisions": 0,
            "offers": 0,
            "views": 0,
            "clicks": 0,
        }
    )
    queryset = Offer.objects.using(settings.REPLICA_SLUG).filter(
        # For region and topic reports, we are excluding ads that were ineligible to be paid
        # from the aggregations unless the publisher isn't approved for paid ads.
        # This will give us more accurate KPIs on fill rates for paid publishers.
        Q(paid_eligible=True) | Q(publisher__allow_paid_campaigns=False),
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )
    for values in (
        queryset.values("advertisement", "country", "publisher")
        .annotate(
            total_decisions=Count("country"),
            total_offers=Count("country", filter=Q(advertisement__isnull=False)),
            total_views=Count("country", filter=Q(viewed=True)),
            total_clicks=Count("country", filter=Q(clicked=True)),
        )
        .filter(total_decisions__gt=0)
        .order_by("-total_decisions")
        .iterator()
    ):
        country = values["country"]
        if geo:
            impression, _ = GeoImpression.objects.using("default").get_or_create(
                publisher_id=values["publisher"],
                advertisement_id=values["advertisement"],
                country=country,
                date=start_date,
            )
            GeoImpression.objects.using("default").filter(pk=impression.pk).update(
                decisions=values["total_decisions"],
                offers=values["total_offers"],
                views=values["total_views"],
                clicks=values["total_clicks"],
            )

        if region:
            _region = Region.get_region_from_country_code(country)

            publisher = values["publisher"]
            advertisement = values["advertisement"]
            topic_mapping[f"{advertisement}:{publisher}:{_region}"]["decisions"] += (
                values["total_decisions"]
            )
            topic_mapping[f"{advertisement}:{publisher}:{_region}"]["offers"] += values[
                "total_offers"
            ]
            topic_mapping[f"{advertisement}:{publisher}:{_region}"]["views"] += values[
                "total_views"
            ]
            topic_mapping[f"{advertisement}:{publisher}:{_region}"]["clicks"] += values[
                "total_clicks"
            ]

    if region:
        for data, value in topic_mapping.items():
            ad, publisher, _region = data.split(":")
            # Handle the conversion of None
            if ad == "None":
                ad = None
            impression, _ = RegionImpression.objects.using("default").get_or_create(
                publisher_id=publisher,
                advertisement_id=ad,
                region=_region,
                date=start_date,
            )
            RegionImpression.objects.using("default").filter(pk=impression.pk).update(
                decisions=F("decisions") + value["decisions"],
                offers=F("offers") + value["offers"],
                views=F("views") + value["views"],
                clicks=F("clicks") + value["clicks"],
            )


@app.task()
def daily_update_placements(day=None):
    """
    Update the Placement index each day.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating PlacementImpressions for %s-%s", start_date, end_date)

    queryset = Offer.objects.using(settings.REPLICA_SLUG).filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )

    for values in (
        queryset.values("publisher", "advertisement", "div_id", "ad_type_slug")
        .annotate(
            total_decisions=Count("div_id"),
            total_offers=Count("div_id", filter=Q(advertisement__isnull=False)),
            total_views=Count("div_id", filter=Q(viewed=True)),
            total_clicks=Count("div_id", filter=Q(clicked=True)),
        )
        .filter(total_decisions__gt=0)
        .filter(publisher__record_placements=True)
        .exclude(div_id__regex=r"(rtd-\w{4}|ad_\w{4}).*")
        .order_by("-total_decisions")
        .iterator()
    ):
        impression, _ = PlacementImpression.objects.using("default").get_or_create(
            publisher_id=values["publisher"],
            advertisement_id=values["advertisement"],
            div_id=values["div_id"],
            ad_type_slug=values["ad_type_slug"],
            date=start_date,
        )
        PlacementImpression.objects.using("default").filter(pk=impression.pk).update(
            decisions=values["total_decisions"],
            offers=values["total_offers"],
            views=values["total_views"],
            clicks=values["total_clicks"],
        )


@app.task()
def daily_update_impressions(day=None):
    """
    Update the AdImpression index each day.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating AdImpressions for %s-%s", start_date, end_date)

    queryset = Offer.objects.using(settings.REPLICA_SLUG).filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )

    for values in (
        queryset.values("publisher", "advertisement")
        # This needs to be publisher and not advertisement to gets decisions properly
        .annotate(
            total_decisions=Count("publisher"),
            total_offers=Count("publisher", filter=Q(advertisement__isnull=False)),
            total_views=Count("publisher", filter=Q(viewed=True)),
            total_clicks=Count("publisher", filter=Q(clicked=True)),
            view_time=Sum("view_time"),
        )
        .filter(total_decisions__gt=0)
        .order_by("-total_decisions")
        .iterator()
    ):
        impression, _ = AdImpression.objects.using("default").get_or_create(
            publisher_id=values["publisher"],
            advertisement_id=values["advertisement"],
            date=start_date,
        )
        AdImpression.objects.using("default").filter(pk=impression.pk).update(
            decisions=values["total_decisions"],
            offers=values["total_offers"],
            views=values["total_views"],
            clicks=values["total_clicks"],
            view_time=values["view_time"],
        )


@app.task()
def daily_update_keywords(day=None):
    """
    Update the KeywordImpression index each day.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating KeywordImpression for %s-%s", start_date, end_date)

    # Remove all old keyword impressions, because they are cumulative
    KeywordImpression.objects.using("default").filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    ).delete()

    keyword_mapping = defaultdict(
        lambda: {
            "decisions": 0,
            "offers": 0,
            "views": 0,
            "clicks": 0,
        }
    )

    queryset = Offer.objects.using(settings.REPLICA_SLUG).filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )

    all_topics = Topic.load_from_cache()

    for values in (
        queryset.values("publisher", "advertisement", "keywords", "viewed", "clicked")
        .annotate(
            # NOTE: decisions and offers will be wrong on this table (they'll match views)
            #       because the table is already joined against advertisement/flight
            total_decisions=Count("keywords"),
            total_offers=Count("keywords", filter=Q(advertisement__isnull=False)),
            total_views=Count("keywords", filter=Q(viewed=True)),
            total_clicks=Count("keywords", filter=Q(clicked=True)),
        )
        .exclude(advertisement__isnull=True)
        # We don't record empty keyword lists in the DB - just NULLs
        .exclude(keywords__isnull=True)
        .order_by("-total_decisions")
        .values(
            "publisher",
            "advertisement",
            "keywords",
            "advertisement__flight__targeting_parameters",
            "total_decisions",
            "total_offers",
            "total_views",
            "total_clicks",
        )
        .iterator()
    ):
        if not (
            values["keywords"] and values["advertisement__flight__targeting_parameters"]
        ):
            continue

        page_keywords = set(values["keywords"])
        flight_targeting = values["advertisement__flight__targeting_parameters"]

        flight_keywords = set(flight_targeting.get("include_keywords", {}))
        flight_topics = set(flight_targeting.get("include_topics", {}))

        # If this flight targeted topics, add those as well
        for topic in flight_topics:
            if topic in all_topics:
                for kw in all_topics[topic]:
                    flight_keywords.add(kw)

        # Only store keywords where the advertiser targeting
        # matched the keywords on the offer
        matched_keywords = page_keywords & flight_keywords

        for keyword in matched_keywords:
            advertisement_id = values["advertisement"]
            publisher_id = values["publisher"]
            index = f"{advertisement_id}:{publisher_id}:{keyword}"

            keyword_mapping[index]["decisions"] += values["total_decisions"]
            keyword_mapping[index]["offers"] += values["total_offers"]
            keyword_mapping[index]["views"] += values["total_views"]
            keyword_mapping[index]["clicks"] += values["total_clicks"]

    keyword_imps = []
    for data, value in keyword_mapping.items():
        ad, publisher, keyword = data.split(":")
        keyword_imps.append(
            KeywordImpression(
                date=start_date,
                publisher_id=publisher,
                advertisement_id=ad,
                keyword=keyword,
                decisions=value["decisions"],
                offers=value["offers"],
                views=value["views"],
                clicks=value["clicks"],
            )
        )

    # Create all the keyword impressions in single batch
    KeywordImpression.objects.bulk_create(keyword_imps)


@app.task()
def daily_update_regiontopic(day=None):
    """
    Update the RegionTopicImpression index each day.

    Each data point will have one region, but multiple possible topics.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating RegionTopic's for %s-%s", start_date, end_date)

    # Remove all old impressions, because they are cumulative
    RegionTopicImpression.objects.using("default").filter(
        date__gte=start_date, date__lt=end_date
    ).delete()

    all_topics = Topic.load_from_cache()

    topic_mapping = defaultdict(
        lambda: {
            "decisions": 0,
            "offers": 0,
            "views": 0,
            "clicks": 0,
        }
    )
    queryset = Offer.objects.using(settings.REPLICA_SLUG).filter(
        # For region and topic reports, we are excluding ads that were ineligible to be paid
        # from the aggregations unless the publisher isn't approved for paid ads.
        # This will give us more accurate KPIs on fill rates for paid publishers.
        Q(paid_eligible=True) | Q(publisher__allow_paid_campaigns=False),
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )
    for values in (
        queryset.values("advertisement", "keywords", "country")
        .annotate(
            total_decisions=Count("country"),
            total_offers=Count("country", filter=Q(advertisement__isnull=False)),
            total_views=Count("country", filter=Q(viewed=True)),
            total_clicks=Count("country", filter=Q(clicked=True)),
        )
        .filter(total_decisions__gt=0)
        .order_by("-total_decisions")
        .values(
            "keywords",
            "advertisement",
            "country",
            "total_decisions",
            "total_offers",
            "total_views",
            "total_clicks",
        )
        .iterator()
    ):
        if not (values["keywords"] and values["country"]):
            continue

        keywords = values["keywords"]
        country = values["country"]
        ad = values["advertisement"]
        publisher_keywords = set(keywords)

        topics = set()
        for keyword in publisher_keywords:
            for topic in all_topics:
                if keyword in all_topics[topic]:
                    topics.add(topic)

        # If nothing gets set as a topic, assign it other
        if not topics:
            topics.add("other")

        region = Region.get_region_from_country_code(country)

        # Aggregate data into topic_mapping to save doing queries until we have everything counted
        # This is important because we can't query on keywords, so we have a lot of records that increment
        # the total count on the region & topic.
        for topic in topics:
            topic_mapping[f"{ad}:{region}:{topic}"]["decisions"] += values[
                "total_decisions"
            ]
            topic_mapping[f"{ad}:{region}:{topic}"]["offers"] += values["total_offers"]
            topic_mapping[f"{ad}:{region}:{topic}"]["views"] += values["total_views"]
            topic_mapping[f"{ad}:{region}:{topic}"]["clicks"] += values["total_clicks"]

    for data, value in topic_mapping.items():
        ad, region, topic = data.split(":")
        # Handle the conversion of
        if ad == "None":
            ad = None
        impression, _ = RegionTopicImpression.objects.using("default").get_or_create(
            date=start_date, advertisement_id=ad, region=region, topic=topic
        )
        # these are a sum because we can't query for specific keywords from postgres,
        # so a specific publisher and advertisement set could return the same keyword:
        # ['python', 'django'] and ['python, 'flask'] both are `python` in this case.
        RegionTopicImpression.objects.using("default").filter(pk=impression.pk).update(
            decisions=F("decisions") + value["decisions"],
            offers=F("offers") + value["offers"],
            views=F("views") + value["views"],
            clicks=F("clicks") + value["clicks"],
        )


@app.task()
def daily_update_uplift(day=None):
    """
    Generate the daily index of UpliftImpressions.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating uplift for %s-%s", start_date, end_date)

    # Delete any previous uplift data for this day
    UpliftImpression.objects.using("default").filter(
        date__gte=start_date,
        date__lt=end_date,
    ).delete()

    if offers_dump_exists(start_date):
        # Use the optimized aggregation that requires a daily dump of offers to cloud storage
        agg = UpliftAggregation(start_date, end_date)
        agg.aggregate()
        return

    queryset = Offer.objects.using(settings.REPLICA_SLUG).filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )

    for values in (
        queryset.values("publisher", "advertisement")
        .annotate(
            total_decisions=Count("uplifted"),
            total_offers=Count("uplifted", filter=Q(advertisement__isnull=False)),
            total_views=Count("uplifted", filter=Q(viewed=True)),
            total_clicks=Count("uplifted", filter=Q(clicked=True)),
        )
        .filter(total_decisions__gt=0)
        .order_by("-total_decisions")
        .values(
            "publisher",
            "advertisement",
            "total_decisions",
            "total_offers",
            "total_views",
            "total_clicks",
        )
        .iterator()
    ):
        impression, _ = UpliftImpression.objects.using("default").get_or_create(
            publisher_id=values["publisher"],
            advertisement_id=values["advertisement"],
            date=start_date,
        )
        UpliftImpression.objects.using("default").filter(pk=impression.pk).update(
            decisions=values["total_decisions"],
            offers=values["total_offers"],
            views=values["total_views"],
            clicks=values["total_clicks"],
        )


@app.task()
def daily_update_domains(day=None):
    """
    Generate the daily index of DomainImpressions.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating domains for %s-%s", start_date, end_date)

    # Delete any previous domain data for this day
    DomainImpression.objects.using("default").filter(
        date__gte=start_date,
        date__lt=end_date,
    ).delete()

    if offers_dump_exists(start_date):
        # Use the optimized aggregation that requires a daily dump of offers to cloud storage
        agg = DomainAggregation(start_date, end_date)
        agg.aggregate()
        return

    queryset = Offer.objects.using(settings.REPLICA_SLUG).filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )

    for values in (
        queryset.values("advertisement", "domain")
        .annotate(
            total_decisions=Count("domain"),
            total_offers=Count("domain", filter=Q(advertisement__isnull=False)),
            total_views=Count("domain", filter=Q(viewed=True)),
            total_clicks=Count("domain", filter=Q(clicked=True)),
        )
        .exclude(domain__isnull=True)
        .filter(total_views__gt=0)
        .order_by("-total_decisions")
        .values(
            "advertisement",
            "domain",
            "total_decisions",
            "total_offers",
            "total_views",
            "total_clicks",
        )
        .iterator()
    ):
        impression, _ = DomainImpression.objects.using("default").get_or_create(
            advertisement_id=values["advertisement"],
            domain=values["domain"],
            date=start_date,
        )
        DomainImpression.objects.using("default").filter(pk=impression.pk).update(
            decisions=values["total_decisions"],
            offers=values["total_offers"],
            views=values["total_views"],
            clicks=values["total_clicks"],
        )


@app.task()
def daily_update_rotations(day=None):
    """
    Generate the daily index of RotationImpressions.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating rotation data for %s-%s", start_date, end_date)

    # Delete any previous rotations for this day
    RotationImpression.objects.using("default").filter(
        date__gte=start_date,
        date__lt=end_date,
    ).delete()

    if offers_dump_exists(start_date):
        # Use the optimized aggregation that requires a daily dump of offers to cloud storage
        agg = RotationAggregation(start_date, end_date)
        agg.aggregate()
        return

    queryset = Offer.objects.using(settings.REPLICA_SLUG).filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )

    for values in (
        queryset.values("publisher", "advertisement")
        .filter(rotations__gt=1)
        .annotate(
            total_decisions=Count("publisher"),
            total_offers=Count("publisher", filter=Q(advertisement__isnull=False)),
            total_views=Count("publisher", filter=Q(viewed=True)),
            total_clicks=Count("publisher", filter=Q(clicked=True)),
        )
        .filter(total_decisions__gt=0)
        .order_by("-total_decisions")
        .values(
            "publisher",
            "advertisement",
            "total_decisions",
            "total_offers",
            "total_views",
            "total_clicks",
        )
        .iterator()
    ):
        impression, _ = RotationImpression.objects.using("default").get_or_create(
            publisher_id=values["publisher"],
            advertisement_id=values["advertisement"],
            date=start_date,
        )
        RotationImpression.objects.using("default").filter(pk=impression.pk).update(
            decisions=values["total_decisions"],
            offers=values["total_offers"],
            views=values["total_views"],
            clicks=values["total_clicks"],
        )


def _allocate_fixed_revenue(impressions, daily_revenue):
    """
    Distribute ``daily_revenue`` across ``impressions`` and save to the database.

    Weights proportionally by views (falling back to offers, then equal weight).
    Any sub-cent rounding remainder is applied to the highest-weighted row so the
    sum across all rows equals ``daily_revenue`` exactly.
    """
    if not impressions:
        return

    total_views = sum(imp.views for imp in impressions)
    if total_views > 0:
        weights = [imp.views for imp in impressions]
    else:
        total_offers = sum(imp.offers for imp in impressions)
        if total_offers > 0:
            weights = [imp.offers for imp in impressions]
        else:
            weights = [1 for _ in impressions]

    total_weight = sum(weights)
    shares = []
    max_weight_idx = 0
    for idx, weight in enumerate(weights):
        if weight > weights[max_weight_idx]:
            max_weight_idx = idx
        if weight == 0:
            shares.append(None)
        else:
            share = (daily_revenue * Decimal(weight) / Decimal(total_weight)).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            shares.append(share)

    allocated = sum((s for s in shares if s is not None), Decimal("0.0000"))
    remainder = daily_revenue - allocated
    if remainder != 0:
        shares[max_weight_idx] = (
            shares[max_weight_idx] or Decimal("0.0000")
        ) + remainder

    for imp, share in zip(impressions, shares):
        AdImpression.objects.using("default").filter(pk=imp.pk).update(
            fixed_revenue=share
        )


def _calculate_daily_fixed_revenue(
    flight, target_date, other_accrued, existing_day_total, today
):
    """
    Calculate the gross fixed revenue to allocate for ``flight`` on ``target_date``.

    Spreads remaining unallocated funds (``flight.fixed_price - other_accrued``)
    across the remaining days through ``flight.end_date`` so pausing or shifting dates
    never causes total allocations to exceed ``flight.fixed_price`` or drop revenue.

    For past days (``target_date < today``) that already have an allocation, preserves
    the existing daily total (capped at remaining funds) so later date edits do not
    retroactively alter historical totals while still allowing view-weight re-splits.
    """
    remaining_funds = max(
        Decimal("0.0000"),
        (flight.fixed_price - other_accrued).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        ),
    )
    if remaining_funds <= 0:
        return Decimal("0.0000")

    if target_date < today and existing_day_total > 0:
        return min(existing_day_total, remaining_funds)

    remaining_days = (flight.end_date - target_date).days + 1
    if remaining_days <= 1:
        return remaining_funds

    return (remaining_funds / Decimal(remaining_days)).quantize(
        Decimal("0.0001"), rounding=ROUND_HALF_UP
    )


@app.task()
def daily_update_fixed_revenue(day=None):
    """
    Attribute daily fixed-price revenue to AdImpressions for active fixed-price flights.

    For live paid flights with ``fixed_price > 0`` whose date range includes ``day``:
    - Computes remaining unallocated funds from prior ``AdImpression.fixed_revenue`` rows
      so total allocations never exceed ``flight.fixed_price`` and pauses or date shifts
      smoothly spread remaining funds across the remaining days.
    - Distributes the day's revenue proportionally by views across the flight's
      ``AdImpression`` rows on ``day`` (falling back to offers).
    - On zero-impression days, creates/uses an ``AdImpression`` row for each targeted
      publisher (using the flight's first live ad) so revenue still accrues.

    Paused/stopped flights (``live=False``) do not accrue new revenue on ``day``;
    past days that already ran are preserved when backfilling historical reports.

    :arg day: An optional datetime or date object representing a day
    """
    start_date, _ = get_day(day)
    target_date = start_date.date()
    today = get_ad_day().date()

    log.info("Updating fixed revenue for %s", target_date)

    # Clear fixed_revenue on any impressions for target_date whose flight no longer has a fixed_price.
    # For today or future dates, also clear stale allocations if flight dates moved out of range.
    # This is very defensive, but it basically would fix the data if a fixed revenue flight is started
    # and then converted to a normal paid campaign.
    stale_filter = Q(advertisement__flight__fixed_price__isnull=True) | Q(
        advertisement__flight__fixed_price__lte=0
    )
    if target_date >= today:
        stale_filter |= Q(advertisement__flight__start_date__gt=target_date) | Q(
            advertisement__flight__end_date__lt=target_date
        )
    AdImpression.objects.using("default").filter(
        date=target_date,
        fixed_revenue__isnull=False,
    ).filter(stale_filter).update(fixed_revenue=None)

    flights = (
        Flight.objects.filter(
            campaign__campaign_type=PAID_CAMPAIGN,
            fixed_price__gt=0,
            start_date__lte=target_date,
            end_date__gte=target_date,
        )
        .select_related("campaign")
        .order_by("pk")
    )

    for flight in flights:
        impressions = list(
            AdImpression.objects.using("default")
            .filter(advertisement__flight=flight, date=target_date)
            .order_by("pk")
        )
        has_delivery = any(imp.views > 0 or imp.offers > 0 for imp in impressions)

        # Paused/stopped/completed flight on today or future: stop accruing immediately.
        if not flight.live and target_date >= today:
            if impressions:
                AdImpression.objects.using("default").filter(
                    pk__in=[imp.pk for imp in impressions]
                ).update(fixed_revenue=None)
            continue

        # Sum fixed_revenue already allocated on all earlier days plus any finalized
        # past days (< today) after target_date so total allocations never exceed fixed_price.
        other_accrued = AdImpression.objects.using("default").filter(
            advertisement__flight=flight, fixed_revenue__isnull=False
        ).filter(
            Q(date__lt=target_date) | Q(date__gt=target_date, date__lt=today)
        ).aggregate(total=Sum("fixed_revenue"))["total"] or Decimal("0.0000")
        existing_day_total = sum(
            (imp.fixed_revenue for imp in impressions if imp.fixed_revenue is not None),
            Decimal("0.0000"),
        )
        daily_revenue = _calculate_daily_fixed_revenue(
            flight,
            target_date,
            other_accrued=other_accrued,
            existing_day_total=existing_day_total,
            today=today,
        )
        if daily_revenue <= 0:
            stale_pks = [imp.pk for imp in impressions if imp.fixed_revenue is not None]
            if stale_pks:
                AdImpression.objects.using("default").filter(pk__in=stale_pks).update(
                    fixed_revenue=None
                )
            continue

        if flight.live:
            if has_delivery:
                _allocate_fixed_revenue(impressions, daily_revenue)
            else:
                publishers = list(
                    Publisher.objects.filter(
                        slug__in=flight.included_publishers
                    ).order_by("pk")
                )
                ad = (
                    flight.advertisements.filter(live=True).order_by("pk").first()
                    or flight.advertisements.order_by("pk").first()
                )
                if not publishers or not ad:
                    log.warning(
                        "Cannot accrue zero-impression fixed revenue for flight %s on %s: "
                        "missing targeted publishers or advertisement",
                        flight,
                        target_date,
                    )
                    continue

                target_impressions = []
                for publisher in publishers:
                    imp, _ = AdImpression.objects.using("default").get_or_create(
                        publisher=publisher,
                        advertisement=ad,
                        date=target_date,
                    )
                    target_impressions.append(imp)

                target_pks = {imp.pk for imp in target_impressions}
                stale_pks = [
                    imp.pk
                    for imp in impressions
                    if imp.pk not in target_pks and imp.fixed_revenue is not None
                ]
                if stale_pks:
                    AdImpression.objects.using("default").filter(
                        pk__in=stale_pks
                    ).update(fixed_revenue=None)

                _allocate_fixed_revenue(target_impressions, daily_revenue)
        else:
            # Paused/stopped/completed flight on a past day: preserve/re-split days that ran.
            if has_delivery:
                _allocate_fixed_revenue(impressions, daily_revenue)
            elif existing_day_total > daily_revenue:
                allocated_impressions = [
                    imp for imp in impressions if imp.fixed_revenue is not None
                ]
                _allocate_fixed_revenue(allocated_impressions, daily_revenue)


@app.task()
def daily_update_advertisers(day=None):
    """
    Generate the daily index of AdvertiserImpressions.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating advertiser impressions for %s-%s", start_date, end_date)

    # Important: uses the *already calculated* AdImpression index
    # This should make this much faster than using the Offers table
    queryset = AdImpression.objects.using(settings.REPLICA_SLUG).filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )

    for values in (
        queryset.values(
            "advertisement__flight__campaign__advertiser__name",
            "advertisement__flight__campaign__advertiser_id",
        )
        .annotate(
            total_decisions=Sum("decisions"),
            total_offers=Sum("offers"),
            total_views=Sum("views"),
            total_clicks=Sum("clicks"),
            total_spend=Sum(
                (F("clicks") * F("advertisement__flight__cpc"))
                + (F("views") * F("advertisement__flight__cpm") / 1000)
                + Coalesce(
                    F("fixed_revenue"),
                    Value(Decimal("0.0000")),
                    output_field=DecimalField(),
                ),
                output_field=FloatField(),
            ),
        )
        .filter(advertisement__isnull=False)
        .order_by("advertisement__flight__campaign__advertiser__name")
        .iterator()
    ):
        advertiser_id = values["advertisement__flight__campaign__advertiser_id"]
        impression, _ = AdvertiserImpression.objects.using("default").get_or_create(
            advertiser_id=advertiser_id,
            date=start_date,
        )
        AdvertiserImpression.objects.using("default").filter(pk=impression.pk).update(
            decisions=values["total_decisions"],
            offers=values["total_offers"],
            views=values["total_views"],
            clicks=values["total_clicks"],
            spend=values["total_spend"],
        )


@app.task()
def daily_update_publishers(day=None):
    """
    Generate the daily index of PublisherImpressions.

    :arg day: An optional datetime object representing a day
    """
    start_date, end_date = get_day(day)

    log.info("Updating publisher impressions for %s-%s", start_date, end_date)

    # Important: uses the *already calculated* AdImpression index
    # This should make this much faster than using the Offers table
    queryset = AdImpression.objects.using(settings.REPLICA_SLUG).filter(
        date__gte=start_date,
        date__lt=end_date,  # Things at UTC midnight should count towards tomorrow
    )

    for model, filters in (
        (PublisherImpression, {}),
        (
            PublisherPaidImpression,
            {"advertisement__flight__campaign__campaign_type": PAID_CAMPAIGN},
        ),
    ):
        for values in (
            queryset.filter(**filters)
            .values("publisher__name", "publisher_id")
            .annotate(
                total_decisions=Sum("decisions"),
                total_offers=Sum(
                    "offers", filter=Q(advertisement__isnull=False), default=0
                ),
                total_views=Sum("views"),
                total_clicks=Sum("clicks"),
                total_revenue=Sum(
                    (F("clicks") * F("advertisement__flight__cpc"))
                    + (F("views") * F("advertisement__flight__cpm") / 1000)
                    + Coalesce(
                        F("fixed_revenue"),
                        Value(Decimal("0.0000")),
                        output_field=DecimalField(),
                    ),
                    output_field=FloatField(),
                    default=0,
                ),
            )
            .order_by("publisher__name")
            .iterator()
        ):
            impression, _ = model.objects.using("default").get_or_create(
                publisher_id=values["publisher_id"],
                date=start_date,
            )
            model.objects.using("default").filter(pk=impression.pk).update(
                decisions=values["total_decisions"],
                offers=values["total_offers"],
                views=values["total_views"],
                clicks=values["total_clicks"],
                revenue=values["total_revenue"],
            )


@app.task(
    time_limit=60 * 60 * 4,
    autoretry_for=(Exception,),
    retry_kwargs={"max_retries": 3},
    retry_backoff=True,
)
def daily_update_reports():
    """Update today's report data rather than the previous day."""
    day, _ = get_day()
    update_previous_day_reports(day)


@app.task(time_limit=60 * 60 * 4)
def update_previous_day_reports(day=None):
    """
    Complete all report data for the previous day.

    :arg day: An optional datetime object representing a day.
    """
    start_date, _ = get_day(day)

    if not day:
        # If not specified,
        # do the previous day now that the day is complete
        start_date -= datetime.timedelta(days=1)

    # Do all reports
    daily_update_geos(start_date)
    daily_update_placements(start_date)
    daily_update_impressions(start_date)
    daily_update_fixed_revenue(start_date)  # Important: after daily_update_impressions
    daily_update_advertisers(start_date)  # Important: after daily_update_fixed_revenue
    daily_update_publishers(start_date)  # Important: after daily_update_fixed_revenue
    daily_update_keywords(start_date)
    daily_update_uplift(start_date)
    daily_update_domains(start_date)
    daily_update_rotations(start_date)
    daily_update_regiontopic(start_date)

    # Updates an aggregation on each paid flight
    update_flight_traffic_fill.apply_async()

    if not day:
        # Update cache with last successful run timestamp - used in health checks
        # Only do this for the nightly task, not for manual runs of the task with a specific day.
        cache.set(
            "health.update_previous_day_reports",
            timezone.now().isoformat(),
            timeout=None,  # Never expire
        )


@app.task()
def remove_old_report_data(days=366):
    """
    Remove old report data for selected reports from the database.

    Removes:
    - geo breakdown data
    - placement data
    - keyword data
    - uplift data
    - regiontopic data
    """
    old_cutoff = get_ad_day() - datetime.timedelta(days=days)

    models = (
        GeoImpression,
        PlacementImpression,
        KeywordImpression,
        UpliftImpression,
        RegionTopicImpression,
    )

    for model in models:
        model_name = model.__name__
        log.info("Deleting old %s before %s", model_name, old_cutoff)
        model.objects.filter(date__lt=old_cutoff).delete()


@app.task()
def remove_old_client_ids(days=90):
    """Remove old Client IDs which are used for short periods for fraud prevention."""
    old_cutoff = get_ad_day() - datetime.timedelta(days=days)
    while True:
        offer_ids = Offer.objects.filter(
            date__lt=old_cutoff, client_id__isnull=False
        ).values("pk")[:1000]
        offers_changed = Offer.objects.filter(pk__in=offer_ids).update(client_id=None)
        if not offers_changed:
            break


@app.task()
def calculate_publisher_ctrs(days=7):
    """Calculate average CTRs for paid ads on a publisher for the last X days."""
    sample_cutoff = get_ad_day() - datetime.timedelta(days=days)

    for publisher in Publisher.objects.filter(allow_paid_campaigns=True):
        queryset = AdImpression.objects.filter(
            date__gte=sample_cutoff,
            publisher=publisher,
            advertisement__flight__campaign__campaign_type=PAID_CAMPAIGN,
        )
        report = PublisherReport(queryset)
        report.generate()

        if report.total["views"] > 0:
            publisher.sampled_ctr = report.total["ctr"]
            publisher.save()


@app.task()
def calculate_ad_ctrs(days=7, min_views=1_000):
    """Calculate sampled CTRs for all active ads for the last X days."""
    sample_cutoff = get_ad_day() - datetime.timedelta(days=days)

    for ad in Advertisement.objects.filter(live=True, flight__live=True):
        result = AdImpression.objects.filter(
            date__gte=sample_cutoff,
            advertisement=ad,
        ).aggregate(
            total_views=Sum("views"),
            total_clicks=Sum("clicks"),
        )
        # These can be `None` if there are NO results in the timeframe
        total_views = result["total_views"] or 0
        total_clicks = result["total_clicks"] or 0

        if total_views >= min_views:
            ad.sampled_ctr = calculate_ctr(total_clicks, total_views)
            ad.save()


@app.task()
def refresh_flight_denormalized_totals():
    """
    Refresh denormalized total_views and total_clicks fields for all live flights.

    This task should be run periodically (e.g., every 5-10 minutes) to update
    the denormalized fields without causing lock contention on the Flight table.
    """
    start_time = timezone.now()
    log.info("Starting refresh of denormalized totals for live flights")

    # Only refresh active flights to avoid unnecessary work
    flights = Flight.objects.filter(live=True)
    if not settings.ADSERVER_COUNT_PUBLISHER_HOUSE_DELIVERY:
        flights = flights.exclude(campaign__campaign_type=PUBLISHER_HOUSE_CAMPAIGN)
    total_flights = flights.count()

    for flight in flights:
        flight.refresh_denormalized_totals()

    # Update cache with last successful run timestamp
    cache.set(
        "health.flight_totals_last_refresh",
        timezone.now().isoformat(),
        timeout=None,  # Never expire
    )

    duration = (timezone.now() - start_time).total_seconds()
    log.info(
        "Finished refreshing denormalized totals: %d flights, took %.2fs",
        total_flights,
        duration,
    )


@app.task()
def notify_on_ad_image_change(advertisement_id):
    ad = Advertisement.objects.filter(id=advertisement_id).first()
    if not ad or not ad.image:
        log.warning("Invalid ad passed to 'notify_on_ad_image_change'")
        return

    ad_url = generate_absolute_url(ad.get_absolute_url())
    message = f"{ad.name} ({ad_url}) image uploaded: {ad.image.url}"

    log.info(message)
    slack_message(
        "adserver/slack/generic-message.slack",
        {"text": message},
    )


@app.task()
def notify_of_first_flight_launched():
    """Notify when an advertiser's first ever flight launches."""
    start_date = get_ad_day().date() - datetime.timedelta(days=1)
    site = get_current_site(request=None)

    # Get advertisers who launched today and
    # exclude advertisers with flights launched before today
    advertisers_launched_today = Flight.objects.filter(
        live=True,
        start_date=start_date,
    ).values("campaign__advertiser")
    advertisers_launched_before_today = Flight.objects.filter(
        start_date__lt=start_date,
    ).values("campaign__advertiser")

    for advertiser in Advertiser.objects.filter(
        pk__in=advertisers_launched_today
    ).exclude(pk__in=advertisers_launched_before_today):
        log.debug(
            "Advertiser with first flights launched today. advertiser=%s", advertiser
        )

        flights = Flight.objects.filter(
            live=True,
            start_date=start_date,
            campaign__advertiser=advertiser,
        ).select_related()

        if settings.FRONT_ENABLED:
            to_addresses = [
                u.email for u in advertiser.user_set.all() if u.flight_notifications
            ]

            context = {
                "site": site,
                "flights": flights,
                "advertiser": advertiser,
            }

            with mail.get_connection(
                settings.FRONT_BACKEND,
                sender_name=f"{site.name} Flight Tracker",
            ) as connection:
                message = mail.EmailMessage(
                    _("Advertising campaign launched - %(name)s") % {"name": site.name},
                    render_to_string("adserver/email/flights-launched.html", context),
                    from_email=settings.DEFAULT_FROM_EMAIL,  # Front doesn't use this
                    to=to_addresses,
                    connection=connection,
                )
                message.send()


@app.task()
def notify_of_autorenewing_flights(completion_threshold=80):
    """Send a note to flights set to renew automatically."""
    for flight in Flight.objects.filter(
        live=True,
        auto_renew=True,
        auto_renew_notified=False,
    ).select_related():
        # Flight must be at least 80% complete to receive the notification
        # By both duration AND actual spend/fill
        if (
            flight.percent_complete() < completion_threshold
            or flight.duration_percent_complete() < completion_threshold
        ):
            continue

        log.info("Notifying about flight %s auto-renewing", flight)
        if settings.FRONT_ENABLED:
            advertiser = flight.campaign.advertiser
            site = get_current_site(request=None)

            to_addresses = [
                u.email for u in advertiser.user_set.all() if u.flight_notifications
            ]

            context = {
                "site": site,
                "flight": flight,
                "advertiser": advertiser,
            }

            with mail.get_connection(
                settings.FRONT_BACKEND,
                sender_name=f"{site.name} Flight Tracker",
            ) as connection:
                message = mail.EmailMessage(
                    _("Advertising flight renewing - %(name)s") % {"name": site.name},
                    render_to_string("adserver/email/flight-renewing.html", context),
                    from_email=settings.DEFAULT_FROM_EMAIL,  # Front doesn't use this
                    to=to_addresses,
                    connection=connection,
                )
                message.draft = True  # Only create a draft for now
                message.send()

        flight.auto_renew_notified = True
        flight.save(update_fields=["auto_renew_notified"])


@app.task()
def notify_of_completed_flights():
    """Send a note and close flights which completed in the last day."""
    cutoff = get_ad_day() - datetime.timedelta(days=1)

    completed_flights_by_advertiser = defaultdict(list)
    for flight in Flight.objects.filter(live=True).select_related():
        # Check for hard stopped flights
        # Takeover and fixed-price flights always stop on their end date
        # since they don't stop based on clicks/views sold
        if (
            flight.hard_stop or flight.takeover or flight.fixed_price
        ) and flight.end_date <= cutoff.date():
            log.info("Flight %s is being hard stopped.", flight)
            value_remaining = round(flight.value_remaining(), 2)
            flight_url = generate_absolute_url(flight.get_absolute_url())

            # Send an internal notification about this flight being hard stopped.
            slack_message(
                "adserver/slack/generic-message.slack",
                {
                    "text": f"Flight {flight.name} was hard stopped. There was ${value_remaining:.2f} value remaining. {flight_url}"
                },
            )

            # Mark the flight as no longer live. It was hard stopped
            flight.live = False
            flight.save()

            # Store the change reason in the history
            # See: https://github.com/jazzband/django-simple-history/issues/1181
            # update_change_reason(
            #     flight, f"Hard stopped with ${value_remaining} value remaining."
            # )

            completed_flights_by_advertiser[flight.campaign.advertiser.slug].append(
                flight
            )
        elif (
            not flight.takeover
            and not flight.fixed_price
            and flight.clicks_remaining() == 0
            and flight.views_remaining() == 0
            and AdImpression.objects.filter(
                date__gte=cutoff, advertisement__flight=flight
            ).exists()
        ):
            log.info("Flight %s finished in the last day.", flight)

            # Send an internal notification about this flight
            slack_message(
                "adserver/slack/flight-complete.slack",
                {
                    "flight": flight,
                    "flight_url": generate_absolute_url(flight.get_absolute_url()),
                },
            )

            # Mark the flight as no longer live. It is complete
            flight.live = False
            flight.save()

            completed_flights_by_advertiser[flight.campaign.advertiser.slug].append(
                flight
            )

        if flight.auto_renew and not flight.live:
            # This flight is completed but should be renewed
            # CONSIDER: Breaking this out into a model method
            #  although it's hard to re-use this with the
            #  renewal form since more data is provided there.
            log.info("Auto-renewing flight %s.", flight)

            new_flight_name = f"{flight.campaign.advertiser} - {timezone.now():%b %Y}"
            new_flight_slug = slugify(new_flight_name)

            while Flight.objects.filter(slug=new_flight_slug).exists():
                random_char = get_random_string(1)
                new_flight_slug = slugify(f"{new_flight_slug}-{random_char}")

            new_flight = Flight(
                name=new_flight_name,
                slug=new_flight_slug,
                start_date=timezone.now().today(),
                end_date=timezone.now().today() + (flight.end_date - flight.start_date),
                live=True,
            )

            # Copy flight fields directly
            for field in (
                "targeting_parameters",
                "priority_multiplier",
                "traffic_cap",
                "discount",
                "cpc",
                "cpm",
                "fixed_price",
                "sold_clicks",
                "sold_impressions",
                "takeover",
                "hard_stop",
                "campaign",
                "auto_renew",  # New flight will also auto-renew
                "auto_renew_payment_method",
            ):
                setattr(new_flight, field, getattr(flight, field))

            new_flight.save()

            # Copy niche targeting URLs from previous flight
            new_flight.copy_niche_targeting_urls(flight)

            # Duplicate the active ads into the new flight
            for ad in flight.advertisements.filter(live=True):
                new_ad = ad.__copy__()
                new_ad.flight = new_flight
                new_ad.live = True
                new_ad.save()  # Automatically gets a new slug

            # Create the draft invoice
            try:
                invoice = Flight.create_invoice([new_flight])
            except ValueError:
                # Can't create invoice for this advertiser (no stripe customer attached)
                log.warning(
                    "Could not create invoice for flight %s.",
                    new_flight,
                    exc_info=True,
                )
                invoice = None

            # Send a message about the auto-renewal
            new_flight_url = generate_absolute_url(new_flight.get_absolute_url())
            msg = f"Flight {flight.name} was automatically renewed as { new_flight.name }: {new_flight_url}"
            if invoice:
                invoice_url = invoice.get_stripe_dashboard_url()
                msg += f". Send the invoice {invoice_url}."
            slack_message(
                "adserver/slack/generic-message.slack",
                {
                    "text": msg,
                },
            )

    # Send notification to advertiser - one email even if multiple flights finished
    if settings.FRONT_ENABLED:
        site = get_current_site(request=None)

        for (
            advertiser_slug,
            completed_flights,
        ) in completed_flights_by_advertiser.items():
            advertiser = Advertiser.objects.get(slug=advertiser_slug)

            to_addresses = [
                u.email for u in advertiser.user_set.all() if u.flight_notifications
            ]

            if not to_addresses:
                log.debug("No recipients for the wrapup email. Skipping...")
                continue

            context = {
                "advertiser": advertiser,
                "site": site,
                # Just the flights completed today
                "completed_flights": completed_flights,
                "current_flights": [
                    f
                    for f in Flight.objects.filter(campaign__advertiser=advertiser)
                    if f.state == FLIGHT_STATE_CURRENT
                ],
                "upcoming_flights": [
                    f
                    for f in Flight.objects.filter(campaign__advertiser=advertiser)
                    if f.state == FLIGHT_STATE_UPCOMING
                ],
            }

            with mail.get_connection(
                settings.FRONT_BACKEND,
                sender_name=f"{site.name} Flight Tracker",
            ) as connection:
                message = mail.EmailMessage(
                    _("Advertising flight wrapup - %(name)s") % {"name": site.name},
                    render_to_string("adserver/email/flight_wrapup.html", context),
                    from_email=settings.DEFAULT_FROM_EMAIL,  # Front doesn't use this
                    to=to_addresses,
                    connection=connection,
                )
                message.send()


def check_publisher_metrics_change(
    publishers,
    metric,
    current_start,
    current_end,
    previous_start,
    previous_end,
    difference_threshold,
    min_views,
    check_increase_only=False,
    min_revenue_diff=0,
):
    """
    Check if a group of publishers' metrics have changed significantly between two periods.

    Yields a tuple of (publisher, current_value, previous_value, perc_diff) for
    each publisher that meets the threshold criteria.

    :param publishers: A QuerySet or list of Publisher instances to check
    :param metric: The metric to compare (e.g. "views", "revenue")
    :param current_start: Start date for the current period
    :param current_end: End date for the current period
    :param previous_start: Start date for the previous period
    :param previous_end: End date for the previous period
    :param difference_threshold: Notify of differences larger than this (e.g., 0.25 = 25%)
    :param min_views: Don't notify unless there's at least this many total views
    :param check_increase_only: If True, only notify on increases, not decreases
    :param min_revenue_diff: Don't notify unless revenue changed by at least this many dollars
    """
    for publisher in publishers:
        # Generate a report for the current period
        queryset = AdImpression.objects.filter(
            date__gte=current_start,
            publisher=publisher,
            advertisement__flight__campaign__campaign_type=PAID_CAMPAIGN,
        )
        if current_end:
            queryset = queryset.filter(date__lte=current_end)
        current_report = PublisherReport(queryset)
        current_report.generate()

        # Generate the previous period for comparison
        queryset = AdImpression.objects.filter(
            date__gte=previous_start,
            publisher=publisher,
            advertisement__flight__campaign__campaign_type=PAID_CAMPAIGN,
        )
        if previous_end:
            queryset = queryset.filter(date__lte=previous_end)
        previous_report = PublisherReport(queryset)
        previous_report.generate()

        current_value = current_report.total[metric]
        previous_value = previous_report.total[metric]

        current_views = current_report.total["views"]
        previous_views = previous_report.total["views"]
        total_views = current_views + previous_views

        revenue_diff = abs(
            current_report.total["revenue"] - previous_report.total["revenue"]
        )

        if current_value > 0 and previous_value > 0:
            if check_increase_only:
                metric_diff = (current_value / previous_value) - 1
            else:
                metric_diff = abs((current_value / previous_value) - 1)

            if (
                metric_diff > difference_threshold
                and total_views >= min_views
                and revenue_diff >= min_revenue_diff
            ):
                perc_diff = calculate_percent_diff(current_value, previous_value)
                yield publisher, current_value, previous_value, perc_diff


@app.task()
def notify_of_publisher_changes(
    difference_threshold=0.33, min_views=10_000, min_revenue_diff=50
):
    """
    Send a notification when a publisher's main metrics change week to week.

    :param difference_threshold: Notify of differences larger than this (0.33 = 33%)
    :param min_views: Don't notify unless there's at least this many views (between both weeks)
    :param min_revenue_diff: Don't notify unless revenue changed by at least this many dollars
    """
    a_week_ago = get_ad_day() - datetime.timedelta(days=7)
    two_weeks_ago = a_week_ago - datetime.timedelta(days=7)

    publishers = Publisher.objects.filter(allow_paid_campaigns=True)

    for (
        publisher,
        current_value,
        previous_value,
        perc_diff,
    ) in check_publisher_metrics_change(
        publishers=publishers,
        metric="revenue",
        current_start=a_week_ago,
        current_end=None,
        previous_start=two_weeks_ago,
        previous_end=a_week_ago,
        difference_threshold=difference_threshold,
        min_views=min_views,
        min_revenue_diff=min_revenue_diff,
    ):
        log.info(
            "Publisher %s: %s was %s %s and %s %s.",
            publisher,
            "revenue",
            current_value,
            "last week",
            previous_value,
            "the previous week",
        )

        # Send notification to Slack about this publisher
        slack_message(
            "adserver/slack/publisher-metric.slack",
            {
                "publisher": publisher,
                "metric": "revenue",
                "current_value": current_value,
                "previous_value": previous_value,
                "percent_diff": perc_diff,
                "report_url": generate_absolute_url(publisher.get_absolute_url()),
                "current_period_name": "last week",
                "previous_period_name": "the previous week",
            },
        )


@app.task()
def notify_of_daily_traffic_spikes(
    difference_threshold=2.0, min_views=1_000, min_revenue_diff=10
):
    """
    Send a notification when a publisher's day-over-day traffic spikes.

    :param difference_threshold: Notify of increases larger than this (2.0 = 200%)
    :param min_views: Don't notify unless there's at least this many views in the current day
    :param min_revenue_diff: Don't notify unless revenue changed by at least this many dollars
    """
    yesterday = get_ad_day() - datetime.timedelta(days=1)
    day_before_yesterday = yesterday - datetime.timedelta(days=1)

    publishers = Publisher.objects.filter(allow_paid_campaigns=True)

    for (
        publisher,
        current_value,
        previous_value,
        perc_diff,
    ) in check_publisher_metrics_change(
        publishers=publishers,
        metric="views",
        current_start=yesterday,
        current_end=yesterday,
        previous_start=day_before_yesterday,
        previous_end=day_before_yesterday,
        difference_threshold=difference_threshold,
        min_views=min_views,
        check_increase_only=True,
        min_revenue_diff=min_revenue_diff,
    ):
        log.info(
            "Publisher %s: %s was %s %s and %s %s.",
            publisher,
            "views",
            current_value,
            "yesterday",
            previous_value,
            "the previous day",
        )

        # Send notification to Slack about this publisher
        slack_message(
            "adserver/slack/publisher-metric.slack",
            {
                "publisher": publisher,
                "metric": "views",
                "current_value": current_value,
                "previous_value": previous_value,
                "percent_diff": perc_diff,
                "report_url": generate_absolute_url(publisher.get_absolute_url()),
                "current_period_name": "yesterday",
                "previous_period_name": "the previous day",
            },
        )


@app.task()
def disable_inactive_publishers(days=60, draft_only=False, dry_run=False):
    """Disable publishers who haven't had a paid impression in the specified `days`."""
    if days < 30:
        # Prevent the misstep where days is too short and many publishers are marked inactive
        log.warning("Disabling publishers over too short a timeframe. Task stopped.")
        return

    threshold = get_ad_day() - datetime.timedelta(days=days)
    site = get_current_site(request=None)

    for publisher in Publisher.objects.filter(
        allow_paid_campaigns=True, created__lt=threshold
    ):
        if not PublisherPaidImpression.objects.filter(
            publisher=publisher, date__gte=threshold
        ).exists():
            log.info(
                "Disabling paid ad approval on %s who has not shown a paid ad in at least %s days...",
                publisher,
                days,
            )
            if dry_run:
                log.info("- Not actually disabling due to dry run")
                continue

            publisher.allow_paid_campaigns = False
            publisher.save()

            slack_message(
                "adserver/slack/generic-message.slack",
                {
                    "text": f"Disabled paid ad approval on {publisher} who has not shown a paid ad in at least {days} days."
                },
            )

            to_addresses = [u.email for u in publisher.user_set.all()]
            context = {
                "publisher": publisher,
                "days": days,
                "site": site,
            }

            if settings.FRONT_ENABLED and to_addresses:
                with mail.get_connection(
                    settings.FRONT_BACKEND,
                    sender_name=f"{site.name} Admins",
                ) as connection:
                    message = mail.EmailMessage(
                        _("Publisher account deactivated - %(name)s")
                        % {"name": site.name},
                        render_to_string(
                            "adserver/email/publisher-inactive.html", context
                        ),
                        from_email=settings.DEFAULT_FROM_EMAIL,  # Front doesn't use this
                        to=to_addresses,
                        connection=connection,
                    )

                    if draft_only:
                        # Make this a draft instead of just sending it directly if specified
                        message.draft = True

                    message.send()


@app.task()
def update_flight_traffic_fill():
    """Update a cached value on each paid flight with its fill rate by region/geo/publisher."""
    max_objects = 20
    threshold = 0.01  # Nothing below this percent will be aggregated

    log.info("Updating flight traffic fill")

    # Update the traffic fill rates for each publisher/region/country for each flight
    for flight in Flight.objects.filter(
        live=True, campaign__campaign_type=PAID_CAMPAIGN, total_views__gt=0
    ):
        publisher_traffic_fill = {}
        country_traffic_fill = {}
        region_traffic_fill = {}

        # Publisher (fast)
        for imp in (
            AdImpression.objects.using(settings.REPLICA_SLUG)
            .filter(advertisement__flight=flight)
            .values(
                "publisher__slug",
            )
            .annotate(
                publisher_views=Sum("views"),
            )
            .order_by("-publisher_views")[:max_objects]
        ):
            publisher_slug = imp["publisher__slug"]
            publisher_percentage = imp["publisher_views"] / flight.total_views
            if publisher_percentage >= threshold:
                publisher_traffic_fill[publisher_slug] = publisher_percentage

        # Region (slower)
        for imp in (
            RegionImpression.objects.using(settings.REPLICA_SLUG)
            .filter(advertisement__flight=flight)
            .values(
                "region",
            )
            .annotate(
                region_views=Sum("views"),
            )
            .order_by("-region_views")[:max_objects]
        ):
            region = imp["region"]
            region_percentage = imp["region_views"] / flight.total_views
            if region_percentage >= threshold:
                region_traffic_fill[region] = region_percentage

        # Country (slowest)
        for imp in (
            GeoImpression.objects.using(settings.REPLICA_SLUG)
            .filter(advertisement__flight=flight)
            .values(
                "country",
            )
            .annotate(
                country_views=Sum("views"),
            )
            .order_by("-country_views")[:max_objects]
        ):
            country_code = imp["country"]
            country_percentage = imp["country_views"] / flight.total_views
            if country_percentage >= threshold:
                country_traffic_fill[country_code] = country_percentage

        # Grab the flight from the DB again in case the object has changed
        flight.refresh_from_db()
        if not flight.traffic_fill:
            flight.traffic_fill = {}
        flight.traffic_fill["publishers"] = publisher_traffic_fill
        flight.traffic_fill["countries"] = country_traffic_fill
        flight.traffic_fill["regions"] = region_traffic_fill
        flight.save()

    log.info("Completed updating flight traffic fill")


@app.task()
def run_publisher_importers():
    """
    Run a sync task for all the importers from our various publishers.

    This is done nightly to ensure imported data is up to date.
    """
    # PSF is the only importer for now..
    psf.run_import(sync=True)
