"""APIs for the ad server."""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_jsonp.renderers import JSONPRenderer

from ..constants import PAID_CAMPAIGN
from ..decisionengine import get_ad_decision_backend
from ..models import AdImpression
from ..models import Advertisement
from ..models import Advertiser
from ..models import Flight
from ..models import GeoImpression
from ..models import Publisher
from ..reports import AdvertiserGeoReport
from ..reports import AdvertiserPublisherReport
from ..reports import AdvertiserReport
from ..reports import PublisherReport
from ..utils import get_client_id
from ..utils import parse_date_string
from .mixins import GeoIpMixin
from .permissions import AdDecisionPermission
from .serializers import AdDecisionSerializer
from .serializers import AdvertisementSerializer
from .serializers import AdvertiserSerializer
from .serializers import FlightSerializer
from .serializers import PublisherSerializer


log = logging.getLogger(__name__)  # noqa


class AdDecisionView(GeoIpMixin, APIView):
    """
    Make a decision on an `Advertisement` to show.

    The ad decision is based on

    * the publisher (ad campaigns may be publisher specific)
    * the available placements (ad types and priorities)
    * minimal user agent details (browser, mobile, operating system)
    * geography (based on IP)
    * keywords

    .. http:get:: /api/v1/decision/

        Request an advertisement for a specific publisher.

        The publisher must be explicitly permitted to allow unauthenticated requests.
        This is typically used as a JSONP call.

        :<json string publisher: **Required**. The slug of the publisher.
            If using the ethical-ad-client, this comes from ``data-ea-publisher``.
        :<json string div_ids: A ``|`` delimited string of on-page ids.
            The number and order must correspond to the ``ad_types``
        :<json string ad_types: A ``|`` delimited string of ad types.
            The number and order must correspond to the ``div_ids``.
        :<json string priorities: An optional ``|`` delimited string of priorities for different ad types.
            The number and order matter, applying to ``div_ids`` and ``ad_types``.
            The lowest priority is 1 and the maximum priority is 10.
        :<json array keywords: An optional ``|`` delimited string of case-insensitive keywords
            that describe content on the page where the ad is requested (eg. ``python|docker|kubernetes``).
            Used for ad targeting and is additive with any publisher settings.
        :<json array campaign_types: An optional ``|`` delimited string of campaign types (eg. ``paid|publisher-house|community|house``)
            which can be used to limit to just certain types of ads.
            Can only further reduce campaign types, not allow ones prohibited for the publisher.
        :<json string url: The URL of the requesting page. This is where the ad will appear.
        :<json string format: Format can optionally be specified as ``jsonp`` to allow a callback.
        :<json string callback: The name of the callback for a JSONP request (default is ``callback``)
        :<json string force_ad: Limit results to a specific ad. Forcing a specific ad will ignore ad targeting,
            but forced ads are never counted for billing purposes.
        :<json string force_campaign: As with ``force_ad``, limit results to ads from a specific campaign.

        :>json string id: The advertisement slug of the chosen ad
        :>json string text: The HTML text of only the ad without any images (see ``html`` for full HTML)
        :>json string body: The text of the ad, stripped of any HTML.
        :>json object copy: A breakdown of the ad into its ``content``,
            optional ``headline`` and optional call to action (``cta``).
            These fields are always plain text.
        :>json string html: An HTML rendering of the ad
        :>json string link: A click URL for the ad
        :>json string link_domain: The domain where the ad will link to, extracted from the click URL
        :>json string view_url: A view URL to count an ad view
        :>json string view_time_url: A URL endpoint that updates how long the ad was viewed
        :>json string nonce: A one-time nonce used in the URLs so the ad is never double counted
        :>json string display_type: The slug of type of ad (eg. sidebar)
        :>json string div_id: The <div> ID where the ad will be inserted
        :>json string campaign_type: The type of campaign this as is from (eg. house, community, publisher-house, paid)

        An example::

            # Multiple type options
            {
                "ad_types": "readthedocs-fixed-footer|readthedocs-sidebar",
                "div_ids": "text-div|image-div"
                "priorities": "3|5"
            }

            # Simplest case
            {
                "ad_types": "readthedocs-sidebar",
                "div_ids": "sample-div"
            }

    .. http:post:: /api/v1/decision/

        Authentication is required for this endpoint.

        Please set your publisher name in the user agent of the request
        and set the requesting user's user agent in ``user_ua``.
        For example, if you would hit our API with the user agent ``python-requests/2.26.0``,
        instead send something like ``python-requests/2.26.0 +YOURPUBLISHER``.
        The actual end-user's user agent should remain unchanged.

        The POST version of the API is similar to the GET version with only a few changes:

        :<json string publisher: **Required**. The slug of the publisher.
        :<json array placements: **Required**. Various possible ad placements where an ad could go.
            This is a combination of ``div_ids``, ``ad_types``, and ``priorities`` in the GET API.
            Only one ad will be returned but you can prioritize one type of ad over another.
        :<json array keywords: Case-insensitive strings that describe the page where the ad will go for targeting
        :<json array campaign_types: Limit the ad results to certain campaign types.
        :<json string user_ip: User's IP address used for targeting
            (the requestor's IP will be used if not present)
        :<json string user_ua: User's user agent used for targeting
            (the requestor's UA will be used if not present)

        The response is the same as the GET request above.

        An example::

            {
                "publisher": "your-publisher",
                "placements": [
                    {
                        "div_id": "ad-div-1",
                        "ad_type": "image-v1",
                        "priority": 10,
                    }
                ],
                "campaign_types": ["paid"],  # request PAID ads only
                "keywords": [
                    "python",
                    "docker",
                    "kubernetes",
                ],
            }
    """

    permission_classes = (AdDecisionPermission,)
    renderer_classes = (JSONRenderer, JSONPRenderer)

    def _prepare_response(
        self,
        ad,
        placement,
        publisher,
        keywords,
        url,
        forced=False,
        paid_eligible=False,
        rotations=1,
    ):
        """
        Wrap `offer_ad` with the placement for the publisher.

        Data passed to `offer_ad` is cached for use on the View & Click tracking.
        """
        if placement:
            ad_type_slug = placement.get("ad_type")
            div_id = placement.get("div_id")
        else:
            ad_type_slug = None
            div_id = None

        # Check if this client should get a sticky ad decision
        data = None
        if publisher.cache_ads and ad_type_slug:
            cache_key = self._sticky_decision_cache_key(publisher, ad_type_slug)
            data = cache.get(cache_key)

        if not data:
            # Record a decision for every non-sticky call to the API
            if not ad:
                Advertisement.record_null_offer(
                    request=self.request,
                    publisher=publisher,
                    ad_type_slug=ad_type_slug,
                    div_id=div_id,
                    keywords=keywords,
                    url=url,
                    paid_eligible=paid_eligible,
                )
                return {}

            data = ad.offer_ad(
                request=self.request,
                publisher=publisher,
                ad_type_slug=ad_type_slug,
                div_id=div_id,
                keywords=keywords,
                url=url,
                forced=forced,
                paid_eligible=paid_eligible,
                rotations=rotations,
            )
            log.debug(
                "Offering ad. publisher=%s ad_type=%s div_id=%s keywords=%s",
                publisher,
                ad_type_slug,
                div_id,
                keywords,
            )
            if publisher.cache_ads:
                duration = (
                    publisher.cache_ads_duration
                    or settings.ADSERVER_STICKY_DECISION_DURATION
                )
                cache.set(cache_key, data, duration)
        else:
            referrer = url or self.request.headers.get("referer")
            log.info(
                "Using sticky ad decision. publisher=%s ad_type=%s campaign_type=%s, referrer=%s",
                publisher.slug,
                ad_type_slug,
                data.get("campaign_type"),
                referrer,
            )

        # The div where the ad is chosen to go is echoed back to the client
        data.update({"div_id": div_id})
        return data

    def _sticky_decision_cache_key(self, publisher, ad_type):
        client_id = get_client_id(self.request)
        return f"{publisher.slug}-{ad_type}-{client_id}"

    def get(self, request):
        """
        Decision API is called via GET.

        When called via GET the placements array is passed
        as individual fields rather than a JSON dict.

        List fields are passed as pipe (|) separated.
        """
        data = request.query_params.dict()

        placements = []
        div_ids = data.get("div_ids", "").split("|")
        ad_types = data.get("ad_types", "").split("|")
        priorities = data.get("priorities", "").split("|")

        data["keywords"] = [k for k in data.get("keywords", "").split("|") if k]
        data["campaign_types"] = [
            ct for ct in data.get("campaign_types", "").split("|") if ct
        ]

        for i, (div_id, ad_type) in enumerate(zip(div_ids, ad_types)):
            placement = {"div_id": div_id, "ad_type": ad_type}
            if i < len(priorities) and priorities[i]:
                placement["priority"] = priorities[i]

            placements.append(placement)

        data["placements"] = placements
        return self.decision(request, data)

    def post(self, request):
        """
        Decision API called via POST.

        Used for server to server ad requests.

        Depending on the configuration of authentication classes and middleware,
        CSRF protection on POST requests may be enabled.
        See: http://www.django-rest-framework.org/topics/ajax-csrf-cors/#csrf-protection
        """
        return self.decision(request, request.data)

    def decision(self, request, data):
        """
        Makes a decision on what add to display based on info.

        :param request: the HTTP request
        :param data: data needed for the decision (query params, post data, etc.)
        :return: An add decision (JSON) or an empty JSON dict
        """
        serializer = AdDecisionSerializer(data=data)

        if serializer.is_valid():
            publisher = serializer.validated_data["publisher"]
            self.check_object_permissions(request, publisher)
            url = serializer.validated_data.get("url")
            keywords = serializer.validated_data.get("keywords")
            campaign_types = serializer.validated_data.get("campaign_types")
            rotations = serializer.validated_data.get("rotations", 1)

            forced = False
            paid_eligible = False

            # Ignore keywords from the API for certain publishers
            if not publisher.allow_api_keywords:
                keywords = []

            if rotations > 1:
                log.info(
                    "Ad rotation. rotations=%s, publisher=%s, url=%s,",
                    rotations,
                    publisher.slug,
                    url,
                )

            if serializer.validated_data.get(
                "force_ad"
            ) or serializer.validated_data.get("force_campaign"):
                forced = True

            if (
                not forced
                and publisher.allow_paid_campaigns
                and (not campaign_types or PAID_CAMPAIGN in campaign_types)
            ):
                paid_eligible = True

            backend = get_ad_decision_backend()(
                # Required parameters
                request=request,
                placements=serializer.validated_data["placements"],
                publisher=publisher,
                # Optional parameters
                keywords=keywords,
                campaign_types=campaign_types,
                url=url,
                placement_index=serializer.validated_data.get("placement_index"),
                # Debugging parameters
                ad_slug=serializer.validated_data.get("force_ad"),
                campaign_slug=serializer.validated_data.get("force_campaign"),
            )
            ad, placement = backend.get_ad_and_placement()

            return Response(
                self._prepare_response(
                    ad=ad,
                    placement=placement,
                    publisher=publisher,
                    # We need backend.keywords here to get the combined publisher/user/analyzer keywords
                    keywords=backend.keywords,
                    url=url,
                    forced=forced,
                    paid_eligible=paid_eligible,
                    rotations=rotations,
                )
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AdvertiserViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Advertiser API calls.

    .. http:get:: /api/v1/advertisers/

        Return a list of advertisers the user has access to

        :>json int count: The number of advertisers returned
        :>json string next: A URL to the next page of advertisers (if needed)
        :>json string previous: A URL to the previous page of advertisers (if needed)
        :>json array results: An array of advertiser results (see advertiser details call)

    .. http:get:: /api/v1/advertisers/(str:slug)/

        Return a specific advertiser

        :>json string url: The URL to this report
        :>json string name: The name of the advertiser
        :>json string slug: A slug for the advertiser
        :>json date created: An array of advertiser results
        :>json date modified: The date the advertiser was last modified

    .. http:get:: /api/v1/advertisers/(str:slug)/report/

        Return a report of ad performance for this advertiser

        :query date start_date: Start the report on a given day inclusive.
            If not specified, defaults to 30 days ago
        :query date end_date: End the report on a given day inclusive.
            If not specified, no end time is used (up to current)

        :>json array days: An array of advertiser results per day
        :>json object total: An object of aggregated totals for the advertiser
        :>json array flights: An array of flights for this advertiser in the time period

    .. http:get:: /api/v1/advertisers/(str:slug)/report/geos/

        Return a report of ad performance for this advertiser broken down by country.
        This matches the geo report shown in the advertiser dashboard.

        :query date start_date: Start the report on a given day inclusive.
            If not specified, defaults to 30 days ago
        :query date end_date: End the report on a given day inclusive.
            If not specified, no end time is used (up to current)

        :>json array results: An array of advertiser results per country.
            Each result is indexed by the country name in the ``index`` field.
        :>json object total: An object of aggregated totals for the advertiser

    .. http:get:: /api/v1/advertisers/(str:slug)/report/publishers/

        Return a report of ad performance for this advertiser broken down by publisher.
        This matches the publisher report shown in the advertiser dashboard.

        :query date start_date: Start the report on a given day inclusive.
            If not specified, defaults to 30 days ago
        :query date end_date: End the report on a given day inclusive.
            If not specified, no end time is used (up to current)

        :>json array results: An array of advertiser results per publisher.
            Each result is indexed by the publisher name in the ``index`` field.
        :>json object total: An object of aggregated totals for the advertiser
    """

    serializer_class = AdvertiserSerializer
    lookup_field = "slug"

    # Columns returned for breakdown reports.
    # This mirrors ``BaseReportView.fieldnames`` used by the dashboard CSV exports.
    report_fields = ("index", "views", "clicks", "cost", "ctr", "ecpm")

    def get_queryset(self):
        """Returns Advertisers the user has access to."""
        if self.request.user.is_staff:
            return Advertiser.objects.all()

        return self.request.user.advertisers.all()

    def _date_range(self, request):
        """Parse the ``start_date``/``end_date`` query params used by the report actions."""
        start_date = parse_date_string(request.query_params.get("start_date"))
        end_date = parse_date_string(request.query_params.get("end_date"))

        if not start_date:
            start_date = timezone.now() - timedelta(days=30)

        return start_date, end_date

    def _serialize_report_row(self, row):
        """
        Project a report row down to the JSON-serializable report columns.

        This mirrors the dashboard CSV export (``BaseReportView``), which writes
        the same fields and relies on the ``index`` value being stringified --
        for the publisher report the raw index is a ``Publisher`` instance.
        """
        serialized = {field: row.get(field) for field in self.report_fields}
        serialized["index"] = str(serialized["index"])
        return serialized

    def _breakdown_report(self, request, report_class, model):
        """
        Generate a breakdown report for the requested advertiser.

        This powers the granular ``geo_report`` and ``publisher_report``
        actions which break performance down by a single dimension
        (country or publisher).
        """
        # This will raise a 404 if the user doesn't have access to the advertiser
        advertiser = self.get_object()
        start_date, end_date = self._date_range(request)

        queryset = model.objects.filter(
            advertisement__flight__campaign__advertiser=advertiser,
            date__gte=start_date,
        )
        if end_date:
            queryset = queryset.filter(date__lte=end_date)

        report = report_class(queryset)
        report.generate()

        return Response(
            {
                "total": self._serialize_report_row(report.total),
                "results": [
                    self._serialize_report_row(result) for result in report.results
                ],
            }
        )

    # The URL paths match the URL structure of the advertiser dashboard
    # (eg. ``advertiser/<slug>/report/geos/``)
    @action(detail=True, methods=["get"], url_path="report/geos")
    def geo_report(self, request, slug=None):  # pylint: disable=unused-argument
        """Return a report of ad performance for this advertiser broken down by country."""
        return self._breakdown_report(request, AdvertiserGeoReport, GeoImpression)

    @action(detail=True, methods=["get"], url_path="report/publishers")
    def publisher_report(self, request, slug=None):  # pylint: disable=unused-argument
        """Return a report of ad performance for this advertiser broken down by publisher."""
        return self._breakdown_report(request, AdvertiserPublisherReport, AdImpression)

    @action(detail=True, methods=["get"])
    def report(self, request, slug=None):  # pylint: disable=unused-argument
        """Return a report of ad performance for this advertiser."""
        # This will raise a 404 if the user doesn't have access to the advertiser
        advertiser = self.get_object()
        start_date, end_date = self._date_range(request)

        queryset = AdImpression.objects.filter(
            advertisement__flight__campaign__advertiser=advertiser
        ).filter(date__gte=start_date)
        if end_date:
            queryset = queryset.filter(date__lte=end_date)

        advertiser_report = AdvertiserReport(queryset)
        advertiser_report.generate()

        # Add the daily performance of all flights and ads within the timeframe
        flights = []
        for flight in Flight.objects.filter(campaign__advertiser=advertiser):
            flight_queryset = queryset.filter(advertisement__flight=flight)
            report = AdvertiserReport(flight_queryset)
            report.generate()

            if report.total["views"] or report.total["cost"]:
                flight_data = FlightSerializer(flight).data
                flight_data["report"] = {
                    "total": report.total,
                    # Use "days" instead of "results" for backwards compatibility
                    "days": report.results,
                }
                flight_data["advertisements"] = []

                for ad in flight.advertisements.all():
                    ad_queryset = queryset.filter(advertisement=ad)
                    ad_report = AdvertiserReport(ad_queryset)
                    ad_report.generate()

                    if ad_report.total["views"] or ad_report.total["cost"]:
                        ad_data = AdvertisementSerializer(ad).data
                        ad_data["report"] = {
                            "total": ad_report.total,
                            # Use "days" instead of "results" for backwards compatibility
                            "days": ad_report.results,
                        }
                        flight_data["advertisements"].append(ad_data)

                flights.append(flight_data)

        return Response(
            {
                "total": advertiser_report.total,
                # Use "days" instead of "results" for backwards compatibility
                "days": advertiser_report.results,
                "flights": flights,
            }
        )


class PublisherViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Publisher API calls.

    .. http:get:: /api/v1/publishers/

        Return a list of publishers the user has access to

        :>json int count: The number of publisher returned
        :>json string next: A URL to the next page of publisher (if needed)
        :>json string previous: A URL to the previous page of publisher (if needed)
        :>json array results: An array of publisher results (see publisher details call)

    .. http:get:: /api/v1/publishers/(str:slug)/

        Return a specific publisher

        :>json string url: The URL to this report
        :>json string name: The name of the publisher
        :>json string slug: A slug for the publisher
        :>json date created: An array of publisher results
        :>json date modified: The date the publisher was last modified

    .. http:get:: /api/v1/publishers/(str:slug)/report/

        Return a report of ad performance for this publisher

        :query date start_date: Start the report on a given day inclusive.
            If not specified, defaults to 30 days ago
        :query date end_date: End the report on a given day inclusive.
            If not specified, no end time is used (up to current)

        :>json array days: An array of publisher results per day
        :>json object total: An object of aggregated totals for the publisher
    """

    serializer_class = PublisherSerializer
    lookup_field = "slug"

    def get_queryset(self):
        """Returns Publishers the user has access to."""
        if self.request.user.is_staff:
            return Publisher.objects.all()

        return self.request.user.publishers.all()

    @action(detail=True, methods=["get"])
    def report(self, request, slug=None):  # pylint: disable=unused-argument
        """Return a report of ad performance for this publisher."""
        # This will raise a 404 if the user doesn't have access to the publisher
        publisher = self.get_object()
        start_date = parse_date_string(request.query_params.get("start_date"))
        end_date = parse_date_string(request.query_params.get("end_date"))

        if not start_date:
            start_date = timezone.now() - timedelta(days=30)

        queryset = AdImpression.objects.filter(
            publisher=publisher, date__gte=start_date
        )
        if end_date:
            queryset = queryset.filter(date__lte=end_date)

        report = PublisherReport(queryset)
        report.generate()

        return Response(
            {
                "total": report.total,
                # Use "days" instead of "results" for backwards compatibility
                "days": report.results,
            }
        )


class FlightViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Flight API calls.

    .. http:get:: /api/v1/advertisers/(str:advertiser_slug)/flights/

        Return a list of the advertiser's flights the user has access to

        :>json int count: The number of flights returned
        :>json string next: A URL to the next page of flights (if needed)
        :>json string previous: A URL to the previous page of flights (if needed)
        :>json array results: An array of flight results (see flight details call)

    .. http:get:: /api/v1/advertisers/(str:advertiser_slug)/flights/(str:flight_slug)/

        Return a specific flight.
        The fields returned are the same as the flights
        in the advertiser report API.

        :>json string name: The name of the flight
        :>json string slug: A slug identifying the flight
        :>json bool live: Whether the flight is currently shown
        :>json float cpc: The cost per click of the flight
        :>json float cpm: The cost per 1,000 impressions of the flight
        :>json object targeting_parameters: The flight targeting (regions, topics, keywords, etc.)
        :>json date start_date: The date the flight starts being shown
        :>json date end_date: The estimated end date for the flight
        :>json date created: The date the flight was created
        :>json date modified: The date the flight was last modified
    """

    serializer_class = FlightSerializer
    lookup_field = "slug"
    lookup_url_kwarg = "flight_slug"

    def get_queryset(self):
        """Returns Flights the user has access to."""
        queryset = Flight.objects.filter(
            campaign__advertiser__slug=self.kwargs["advertiser_slug"]
        )
        if not self.request.user.is_staff:
            queryset = queryset.filter(
                campaign__advertiser__in=self.request.user.advertisers.all()
            )
        return queryset

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if getattr(self, "action", None) == "list":
            return Flight.order_flights(queryset)
        return queryset


class AdvertisementViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Advertisement API calls.

    .. http:get:: /api/v1/advertisers/(str:advertiser_slug)/flights/(str:flight_slug)/advertisements/

        Return a list of the flight's advertisements the user has access to

        :>json int count: The number of advertisements returned
        :>json string next: A URL to the next page of advertisements (if needed)
        :>json string previous: A URL to the previous page of advertisements (if needed)
        :>json array results: An array of advertisement results (see details call)

    .. http:get:: /api/v1/advertisers/(str:advertiser_slug)/flights/(str:flight_slug)/advertisements/(str:advertisement_slug)/

        Return a specific advertisement.
        The fields returned are the same as the advertisements
        in the advertiser report API.

        :>json string name: The name of the ad (not shown to users)
        :>json string slug: A slug identifying the ad
        :>json string text: The text of the ad (only set on old ads)
        :>json string headline: The headline at the beginning of the ad
        :>json string content: The main text of the ad
        :>json string cta: The call to action at the end of the ad
        :>json string image: A URL of the ad's image (if any)
        :>json string link: The URL of the ad's landing page
        :>json array ad_types: The names of this ad's ad types
        :>json bool live: Whether the ad is enabled
        :>json date created: The date the ad was created
        :>json date modified: The date the ad was last modified
    """

    serializer_class = AdvertisementSerializer
    lookup_field = "slug"
    lookup_url_kwarg = "advertisement_slug"

    def get_queryset(self):
        """Returns Advertisements the user has access to."""
        queryset = Advertisement.objects.filter(
            flight__campaign__advertiser__slug=self.kwargs["advertiser_slug"],
            flight__slug=self.kwargs["flight_slug"],
        )
        if not self.request.user.is_staff:
            queryset = queryset.filter(
                flight__campaign__advertiser__in=self.request.user.advertisers.all()
            )
        return queryset.prefetch_related("ad_types")
