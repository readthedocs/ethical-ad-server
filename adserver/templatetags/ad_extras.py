"""Custom template tags for advertisements."""

import logging
import urllib.parse

from django import template
from django.utils.safestring import mark_safe


log = logging.getLogger(__name__)  # noqa
register = template.Library()


@register.simple_tag
def advertisement_preview(ad, ad_type=None):
    """Render an ad preview with the given ad type (or the first of that ads types)."""
    if not ad_type:
        ad_type = ad.ad_types.first()

    return mark_safe(ad.render_ad(ad_type, preview=True))  # noqa: S308


@register.simple_tag
def advertiser_manager_role(user, advertiser):
    """
    Returns True if the user has manager or higher role on this advertiser and False otherwise.

    Return True for staff.
    """
    return user.is_staff or user.has_advertiser_manager_permission(advertiser)


@register.simple_tag
def advertiser_admin_role(user, advertiser):
    """
    Returns True if the user has admin role on this advertiser and False otherwise.

    Return True for staff.
    """
    return user.is_staff or user.has_advertiser_admin_permission(advertiser)


@register.simple_tag
def publisher_manager_role(user, publisher):
    """
    Returns True if the user has manager or higher role on this publisher and False otherwise.

    Return True for staff.
    """
    return user.is_staff or user.has_publisher_manager_permission(publisher)


@register.simple_tag
def publisher_admin_role(user, publisher):
    """
    Returns True if the user has admin role on this publisher and False otherwise.

    Return True for staff.
    """
    return user.is_staff or user.has_publisher_admin_permission(publisher)


@register.filter
def url_query_params(url):
    """
    Split a URL's query string into a list of (name, value) pairs.

    Used to show an ad's link with its UTM codes (and other GET args) broken out.
    Blank values and repeated names are kept so the list matches the URL.
    """
    if not url:
        return []
    query = urllib.parse.urlsplit(url).query
    return urllib.parse.parse_qsl(query, keep_blank_values=True)


@register.filter
def url_without_query(url):
    """Return the URL without its query string or fragment."""
    if not url:
        return url
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
