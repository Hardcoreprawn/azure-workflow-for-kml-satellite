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


assert_type(require_auth(endpoint, policy="skip"), AuthEndpoint)
assert_type(require_auth(policy="required"), Callable[[AuthEndpoint], AuthEndpoint])
assert_type(require_auth(policy="optional")(endpoint), AuthEndpoint)
assert_type(require_auth(endpoint, policy="required"), AuthEndpoint)
