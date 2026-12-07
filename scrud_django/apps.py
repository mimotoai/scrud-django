from django.apps import AppConfig

from scrud_django.core.signals import ScrudSignalProcessor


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
            check_drf_registrations_routed,
            check_drf_settings_on_ninja,
            check_governed_versions,
            check_isolation_level,
            check_list_filters,
            check_overlong_contexts,
            check_rbac_context_versions,
            check_request_fields_hook,
            check_reserved_fact_names,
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
        checks.register(check_default_workflow_policies)
        checks.register(check_default_policy_conditions, checks.Tags.database)
        checks.register(check_stored_workflow_policies, checks.Tags.database)
        checks.register(check_overlong_contexts, checks.Tags.database)
        checks.register(check_context_drift, checks.Tags.database)
        checks.register(check_write_routing)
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

        self.processor = ScrudSignalProcessor()
