from django.apps import AppConfig

from scrud_django.core.signals import ScrudSignalProcessor

#: scrud's ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook (#60).
REQUEST_FIELDS_HOOK = "scrud_django.core.facts.request_fields"


def install_request_fields_default():
    """Make scrud's hook scoped-rbac's default ``REQUEST_FIELDS``, so that
    every install supplies the operation's facts to every condition (spec
    ``2026-12-06-requester-grant-conditions-design``, Part 2 §1) and a
    project that leaves the setting out never lets a body set a fact.

    scoped-rbac takes a hook from the last settings source naming it, else
    from ``scoped_rbac.conf.DEFAULTS``: scrud replaces that default, never a
    project's settings, so a project's own value still wins (and the check
    ``scrud_django.E020`` refuses one that is not scrud's and does not
    extend it). Settings resolved before now (none should be) are resolved
    again, as scoped-rbac does when ``SCOPED_RBAC`` changes."""
    from scoped_rbac import conf

    conf.DEFAULTS["REQUEST_FIELDS"] = REQUEST_FIELDS_HOOK
    conf.RESOLVED_SETTINGS = None


class ScrudConfig(AppConfig):
    name = "scrud_django"
    default_auto_field = "django.db.models.AutoField"

    def ready(self):
        from django.core import checks
        from scoped_rbac.conf import register_cel_function, register_operator

        from scrud_django.checks import (
            check_api_namespaces,
            check_api_versions,
            check_base_url_for_ninja,
            check_code_claims_under_families,
            check_context_drift,
            check_default_policy_conditions,
            check_default_workflow_policies,
            check_domain_policy_properties,
            check_drf_registrations_routed,
            check_drf_settings_on_ninja,
            check_governed_versions,
            check_haystack_adapter,
            check_haystack_index,
            check_isolation_level,
            check_list_filters,
            check_overlong_contexts,
            check_rbac_context_versions,
            check_request_fields_hook,
            check_reserved_fact_names,
            check_role_workflow_references,
            check_stored_type_versions,
            check_stored_workflow_policies,
            check_version_routes,
            check_version_slugs,
            check_workflow_action_types,
            check_workflow_actions,
            check_write_routing,
        )
        from scrud_django.core.authz import authorized_transitions
        from scrud_django.core.cel_functions import changed_decl

        register_operator("scrud_workflow", authorized_transitions)
        register_cel_function("changed", changed_decl)
        install_request_fields_default()
        checks.register(check_default_workflow_policies)
        checks.register(check_default_policy_conditions, checks.Tags.database)
        checks.register(check_stored_workflow_policies, checks.Tags.database)
        checks.register(check_overlong_contexts, checks.Tags.database)
        checks.register(check_context_drift, checks.Tags.database)
        checks.register(check_write_routing)
        checks.register(check_haystack_adapter)
        checks.register(check_haystack_index)
        checks.register(check_isolation_level, checks.Tags.database)
        checks.register(check_list_filters, checks.Tags.urls)
        checks.register(check_api_namespaces, checks.Tags.urls)
        checks.register(check_api_versions, checks.Tags.urls)
        checks.register(check_version_slugs, checks.Tags.urls)
        checks.register(check_version_routes, checks.Tags.urls)
        checks.register(check_stored_type_versions, checks.Tags.urls)
        checks.register(check_governed_versions, checks.Tags.urls)
        checks.register(check_rbac_context_versions, checks.Tags.urls)
        checks.register(check_drf_registrations_routed, checks.Tags.urls)
        checks.register(
            check_drf_settings_on_ninja, checks.Tags.urls, checks.Tags.security
        )
        checks.register(check_base_url_for_ninja, checks.Tags.urls)
        checks.register(check_workflow_actions)
        checks.register(check_workflow_action_types, checks.Tags.database)
        checks.register(check_code_claims_under_families, checks.Tags.database)
        checks.register(check_request_fields_hook, checks.Tags.security)
        checks.register(check_reserved_fact_names, checks.Tags.database)
        checks.register(check_role_workflow_references, checks.Tags.database)
        checks.register(check_domain_policy_properties, checks.Tags.database)

        self.processor = ScrudSignalProcessor()
