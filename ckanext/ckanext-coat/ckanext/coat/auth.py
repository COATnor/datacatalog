import ckan.plugins.toolkit as toolkit

import ckanext.coat.helpers as h

EMBARGO_PLACEHOLDER = "#resource-under-embargo"


def is_authenticated(context):
    auth_user = context.get("auth_user_obj")
    if auth_user is None:
        # No user object (index rebuild, CLI): hide embargoed URLs, same as anonymous users.
        return False
    return auth_user.is_authenticated


def is_masked(package):
    return any(r.get("url") == EMBARGO_PLACEHOLDER for r in package.get("resources") or [])


def embargo_access(context, data_dict):
    package = h.get_package(data_dict, context)
    if not is_authenticated(context):
        # has_active_embargo fails closed: an unreadable embargo value keeps
        # the data restricted rather than releasing it.
        embargo = h.embargo_end_date(package)
        if h.has_active_embargo(package):
            raise toolkit.NotAuthorized(f"The dataset is under embargo until {embargo}.")
