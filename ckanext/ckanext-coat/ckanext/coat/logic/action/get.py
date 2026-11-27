import ckan.logic as logic
import ckan.model as model
import ckan.plugins.toolkit as toolkit
from ckan.logic.action.get import package_search as ckan_package_search
from ckan.logic.action.get import resource_show as ckan_resource_show

from ckanext.coat import auth


@toolkit.side_effect_free
def package_search(context, data_dict):
    data_dict.setdefault("fq_list", [])
    data_dict["fq_list"].append("{!collapse field=base_name max=version_i}")
    result = ckan_package_search(context, data_dict)
    if auth.is_authenticated(context):
        result["results"] = [
            toolkit.get_action("package_show")(context, {"id": pkg["id"]})
            if auth.is_masked(pkg)
            else pkg
            for pkg in result["results"]
        ]
    return result


@toolkit.chained_action
def package_show(original_action, context, data_dict):
    package = original_action(context, data_dict)
    if auth.is_authenticated(context) and auth.is_masked(package):
        package = original_action({**context, "use_cache": False}, data_dict)
    context["package"] = model.Package.get(package["name"])
    try:
        auth.embargo_access(context, data_dict)
    except logic.NotAuthorized:
        for resource in package["resources"]:
            resource["url"] = auth.EMBARGO_PLACEHOLDER
    return package


@toolkit.side_effect_free
def resource_show(context, data_dict):
    resource = ckan_resource_show(context, data_dict)
    auth.embargo_access(context, resource)
    return resource
