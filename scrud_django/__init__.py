"""
SCRUD-Django - Semantic Create, Read, Update and Delete Django application.
"""

import functools
import hashlib
import json
from importlib.metadata import PackageNotFoundError, version
from urllib import parse

from django.conf import settings
from django.urls import NoReverseMatch
from django.urls import reverse as django_reverse
from django.utils.encoding import force_str

try:
    __version__ = version("scrud-django")
except PackageNotFoundError:
    # Imported from a source tree that is not installed (e.g. a checkout on
    # PYTHONPATH): there is no distribution metadata to read the version from.
    __version__ = "0+unknown"


def reverse(viewname, args=None, kwargs=None, request=None, format=None, **extra):
    """DRF's ``rest_framework.reverse.reverse``, without importing DRF:
    ``django.urls.reverse``, absolute when given a `request`; through the
    request's versioning scheme when it has one (``request.versioning_scheme``,
    which DRF's views set from ``DEFAULT_VERSIONING_CLASS``), falling back
    to the plain route when the scheme cannot reverse it; and the request's
    format override query parameter (``?format=``) kept."""
    scheme = getattr(request, "versioning_scheme", None)
    if scheme is not None:
        try:
            url = scheme.reverse(viewname, args, kwargs, request, format, **extra)
        except NoReverseMatch:
            # As DRF: a scheme that cannot reverse it falls back to the plain
            # route.
            url = _reverse(viewname, args, kwargs, request, format, **extra)
    else:
        url = _reverse(viewname, args, kwargs, request, format, **extra)
    return _preserve_builtin_query_params(url, request)


def _reverse(viewname, args=None, kwargs=None, request=None, format=None, **extra):
    """DRF's ``_reverse``: ``django.urls.reverse`` (`format` as the route's
    ``format`` keyword), absolute when given a `request`."""
    if format is not None:
        kwargs = kwargs or {}
        kwargs["format"] = format
    url = django_reverse(viewname, args=args, kwargs=kwargs, **extra)
    if request:
        return request.build_absolute_uri(url)
    return url


def _preserve_builtin_query_params(url, request=None):
    """DRF's ``preserve_builtin_query_params``: `url` with `request`'s format
    override query parameter (``REST_FRAMEWORK["URL_FORMAT_OVERRIDE"]``,
    ``format`` by default) set to the request's value, the query's
    parameters then sorted (DRF's ``replace_query_param``)."""
    if request is None:
        return url
    param = getattr(settings, "REST_FRAMEWORK", {}).get("URL_FORMAT_OVERRIDE", "format")
    if param and param in request.GET:
        scheme, netloc, path, query, fragment = parse.urlsplit(force_str(url))
        params = parse.parse_qs(query, keep_blank_values=True)
        params[force_str(param)] = [force_str(request.GET[param])]
        query = parse.urlencode(sorted(params.items()), doseq=True)
        url = parse.urlunsplit((scheme, netloc, path, query, fragment))
    return url


class ScrudServices:
    """The service catalog (``services/``): type URI -> a function of the
    request giving the URL of its list, within the URL namespace the request
    was resolved under first (``core.urls.absolute_reverse``: on a ninja
    API, its own routes). Its validator is `etag_for`, a hash of the
    catalog as served, the same in every process that registered the same
    services; there is no modification time (entries are added by code at
    startup, which records none that every process shares)."""

    services: dict
    # Each API version's own catalog (`add_service` with a `label`), by
    # label: type URI -> list URL function, as `services`.
    versioned: dict

    def __init__(self):
        self.services = {}
        self.versioned = {}

    def add_service(self, type_uri, value, *, label=None):
        """Register `type_uri`'s list: `value` is a route name prefix (its
        ``-list`` route), a sequence of them (the first the serving API
        names, `core.urls.first_absolute_reverse`: one per front end
        naming the route differently), or a function ``f(request=None)``
        returning a URL. With a `label` (an API version's), it is
        that version's entry (its slug for the type), apart from the
        unversioned ones; a `label` no version could have is a
        ``ValueError`` (``core.versions.check_version_label``), nothing
        added."""
        from scrud_django.core.versions import check_version_label

        check_version_label(label, what=f"add_service({type_uri!r})")
        if callable(value):
            url_func = value
        elif isinstance(value, str):
            url_func = functools.partial(_list_url, (value,))
        else:
            url_func = functools.partial(_list_url, tuple(value))
        if label is None:
            self.services[type_uri] = url_func
        else:
            self.versioned.setdefault(label, {})[type_uri] = url_func

    def forget_version(self, label):
        """Forget the API version `label`'s entries, the unversioned ones
        kept (``scrud_django.ninja.api._forget_version``: a test's reset, or
        the label's first build failing). A version built again keeps them,
        adding again in place those it adds."""
        self.versioned.pop(label, None)

    def catalog(self, request=None):
        """The catalog as served to `request`: type URI -> list URL, for each
        service whose list a route names. The catalog holds every type the
        process registered, whichever API serves it: one no route names
        (``NoReverseMatch``: another API's type, a UI type on a ninja API)
        is not a service of this API, and is left out. Serving an API
        version (`scrud_django.core.versions.serving_label`), that version's
        entries are read; outside any, the unversioned ones."""
        from scrud_django.core.versions import serving_label

        label = serving_label()
        entries = self.services if label is None else self.versioned.get(label, {})
        catalog = {}
        for type_uri, url_func in list(entries.items()):
            try:
                catalog[type_uri] = url_func(request=request)
            except NoReverseMatch:
                continue
        if request is not None:
            self._add_family_types(catalog, label, request)
        return catalog

    @staticmethod
    def _add_family_types(catalog, label, request):
        """Add to `catalog` the types the serving API serves through its
        family router (`scrud_django.core.families.served_family_types`),
        each at its list route (`core.urls.type_reverse`: the family
        route, within the serving version). A registered type is not
        replaced; one whose list the serving API does not route (a front
        end with no family router) is left out, as above. The stored
        types are read per request, so a type defined is listed at once;
        a catalog asked for outside a request (a process's ETag of its
        registered services) lists none and reads no database, and so does
        one of an API that mounts no family router
        (`core.urls.mounts_family_router`: ``api(families=False)``)."""
        from scrud_django.core.families import database_guarded, served_family_types
        from scrud_django.core.urls import mounts_family_router, type_reverse

        if not mounts_family_router(request, label=label):
            return
        for row in database_guarded(served_family_types, [], label=label):
            if row.type_uri in catalog:
                continue
            try:
                catalog[row.type_uri] = type_reverse(row, "list", request=request)
            except NoReverseMatch:
                continue

    def etag_for(self, request=None):
        """The ETag of `catalog` for `request` (`etag_of`)."""
        return self.etag_of(self.catalog(request))

    @staticmethod
    def etag_of(catalog):
        """The ETag of the served `catalog`: a hash of its content."""
        content = json.dumps(catalog, sort_keys=True)
        return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _list_url(prefixes, request=None):
    """The URL of the list route of the first of `prefixes` (route name
    prefixes) the serving API names, else of the first reversible."""
    from scrud_django.core.urls import first_absolute_reverse

    return first_absolute_reverse(
        [f"{prefix}-list" for prefix in prefixes], request=request
    )


services = ScrudServices()


def collection_type_uri_for(type_uri):
    return f"https://api.openteams.com/json-schema/ResourceCollection?contents_type={type_uri}"  # noqa: E501
