import hmac
from dataclasses import dataclass, field

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import Settings, get_settings

# Full claim name .NET writes for ClaimTypes.Role
ROLE_CLAIM = "http://schemas.microsoft.com/ws/2008/06/identity/claims/role"

ADMIN = "Admin"
MANAGER = "Manager"
STAFF = "Staff"

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class User:
    id: str
    roles: frozenset[str]
    employee_id: str | None = None
    # Only used to forward to the backend; never logged or stored
    token: str = field(default="", repr=False)

    def has_any_role(self, *roles: str) -> bool:
        return bool(self.roles.intersection(roles))


def _unauthorized() -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "The token is invalid or has expired.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def decode_token(token: str, settings: Settings) -> User:
    try:
        claims = jwt.decode(
            token,
            # The backend uses the UTF-8 SigningKey string as the key, without base64 decoding
            settings.jwt_signing_key.encode("utf-8"),
            algorithms=["HS256"],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            leeway=30,
            options={"require": ["exp", "sub", "iss", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise _unauthorized() from exc

    roles = claims.get(ROLE_CLAIM) or []
    if isinstance(roles, str):
        roles = [roles]
    return User(
        id=claims["sub"],
        roles=frozenset(roles),
        employee_id=claims.get("employeeId"),
        token=token,
    )


def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    settings: Settings = Depends(get_settings),
) -> User:
    if credentials is None:
        raise _unauthorized()
    return decode_token(credentials.credentials, settings)


def require_roles(*roles: str):
    def dependency(user: User = Depends(current_user)) -> User:
        if not user.has_any_role(*roles):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have permission.")
        return user

    return dependency


async def admin_or_webhook(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    settings: Settings = Depends(get_settings),
) -> str:
    """Return the uploader: the Admin's id, or "webhook"."""
    key = request.headers.get("X-Webhook-Key")
    expected = settings.ingestion_webhook_key
    if key is not None and expected:
        if hmac.compare_digest(key.encode(), expected.encode()):
            return "webhook"
        raise _unauthorized()
    user = current_user(credentials, settings)
    if ADMIN not in user.roles:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only Admin can manage documents.")
    return user.id


def allowed_warehouses(user: User) -> list[str] | None:
    """None = all warehouses. JWT and Employee do not link users to warehouses yet."""
    return None
