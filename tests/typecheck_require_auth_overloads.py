from collections.abc import Callable
from typing import Any, assert_type

import azure.functions as func

from blueprints._helpers import AuthEndpoint, require_auth


def endpoint(
    req: func.HttpRequest,
    *,
    auth_claims: dict[str, Any],
    user_id: str,
) -> func.HttpResponse:
    return func.HttpResponse()


assert_type(require_auth(endpoint), AuthEndpoint)
assert_type(require_auth(org_lookup="fail_closed"), Callable[[AuthEndpoint], AuthEndpoint])
assert_type(require_auth(org_lookup="best_effort")(endpoint), AuthEndpoint)
assert_type(require_auth(endpoint, org_lookup="best_effort"), AuthEndpoint)
