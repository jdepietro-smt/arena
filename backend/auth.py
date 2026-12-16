from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlmodel import Session, select

from .config import settings
from .database import get_session
from .models import Token, TokenData, User, UserCreate, UserRead, UserRole
import secrets

from .services import login_limiter, portal_auth
from .services.rate_limiter import client_ip as rate_limiter_client_ip

# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def validate_password_strength(password: str) -> None:
    """Shared minimum bar for every path that sets a password (register,
    create_user, update_user) — previously only update_user enforced this,
    so an admin creating a new user (or self-registering, when that path is
    reachable) could set a one-character password with no complaint."""
    if len(password) < 8:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must be at least 8 characters",
        )


# ---------------------------------------------------------------------------
# JWT helpers
# ---------------------------------------------------------------------------

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")


def create_access_token(
    data: dict,
    expires_delta: Optional[timedelta] = None,
) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + (
        expires_delta
        if expires_delta is not None
        else timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode["exp"] = expire
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------


def _authenticate_user(session: Session, username: str, password: str) -> Optional[User]:
    user = session.exec(select(User).where(User.username == username)).first()
    if user is None:
        return None
    if not verify_password(password, user.hashed_password):
        return None
    return user


async def _portal_recheck(session: Session, user: User, payload: dict) -> User:
    """A Portal-signed-in user is re-checked against the Portal (at most once a
    minute): removed, or without ArenaHub permission → signed out; a changed
    role takes effect on the next request."""
    if payload.get("src") != "portal" or not portal_auth.enabled():
        return user
    info = await portal_auth.current(user.username)
    if info is None:          # Portal unreachable: keep trusting the token
        return user
    role = info.get("hubRole") or ""
    if not info.get("active") or not role:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your Portal account no longer has ArenaHub access",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if user.role.value != role:
        user.role = UserRole(role)
        session.add(user)
        session.commit()
        session.refresh(user)
    return user


def _portal_user(session: Session, info: dict) -> User:
    """The local row for a Portal account, created or brought up to date. Its
    local password is replaced by a random one, so only the Portal password
    signs it in from now on."""
    username = str(info["username"])
    role = UserRole(info["hubRole"])
    email = (info.get("email") or "").strip() or f"{username}@portal.invalid"
    user = session.exec(select(User).where(User.username == username)).first()
    if user is None:
        user = session.exec(select(User).where(User.username.ilike(username))).first()
    taken = session.exec(select(User).where(User.email == email)).first()
    if taken is not None and (user is None or taken.id != user.id):
        email = f"{username}@portal.invalid"
    if user is None:
        user = User(username=username, email=email, hashed_password=get_password_hash(secrets.token_urlsafe(32)), role=role)
    else:
        user.role = role
        user.is_active = True
        user.hashed_password = get_password_hash(secrets.token_urlsafe(32))
        if info.get("email") and email != user.email:
            user.email = email
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    session: Session = Depends(get_session),
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        username: Optional[str] = payload.get("sub")
        if username is None:
            raise credentials_exception
        token_data = TokenData(username=username, role=payload.get("role"))
    except JWTError:
        raise credentials_exception

    user = session.exec(select(User).where(User.username == token_data.username)).first()
    if user is None:
        raise credentials_exception
    return await _portal_recheck(session, user, payload)


_optional_oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)


async def get_current_user_flexible(
    header_token: Optional[str] = Depends(_optional_oauth2_scheme),
    query_token: Optional[str] = Query(default=None, alias="token"),
    session: Session = Depends(get_session),
) -> User:
    """
    Same validation as get_current_user, but also accepts the JWT via a
    `token` query param. Needed for <video src>/<a href> media playback,
    which can't attach an Authorization header the way fetch/axios can —
    without this, previewing a recording requires blob-fetching the whole
    file up front instead of letting the browser range-request it.
    """
    token = header_token or query_token
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if token is None:
        raise credentials_exception
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        username: Optional[str] = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    user = session.exec(select(User).where(User.username == username)).first()
    if user is None:
        raise credentials_exception
    return await _portal_recheck(session, user, payload)


async def get_current_active_user(
    current_user: User = Depends(get_current_user),
) -> User:
    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user",
        )
    return current_user


async def require_admin(
    current_user: User = Depends(get_current_active_user),
) -> User:
    if current_user.role != UserRole.admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required",
        )
    return current_user


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter(tags=["auth"])


@router.post("/token", response_model=Token)
async def login_for_access_token(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: Session = Depends(get_session),
) -> Token:
    """OAuth2-compatible token endpoint. Exchange username + password for JWT."""
    client_ip = rate_limiter_client_ip(request)

    remaining = login_limiter.seconds_until_unlocked(client_ip)
    if remaining is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed login attempts. Try again in {int(remaining) // 60 + 1} minute(s).",
        )

    if portal_auth.enabled():
        try:
            info = await portal_auth.check(form_data.username, form_data.password, client_ip)
        except portal_auth.TooManyAttempts:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many failed login attempts. Try again in a minute.")
        except portal_auth.PortalUnreachable as e:
            info = "unreachable"
            import logging
            logging.getLogger(__name__).warning("Portal unreachable (%s); trying local ArenaHub accounts", e)
        if info != "unreachable":
            if info is None:
                login_limiter.record_failure(client_ip)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Incorrect username or password",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if not info.get("hubRole"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Your Portal account has no ArenaHub access. Ask a Portal admin to give you an ArenaHub permission.",
                )
            login_limiter.record_success(client_ip)
            user = _portal_user(session, info)
            user.last_login = datetime.utcnow()
            session.add(user)
            session.commit()
            return Token(access_token=create_access_token(
                data={"sub": user.username, "role": user.role.value, "src": "portal"},
                expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
            ))

    user = _authenticate_user(session, form_data.username, form_data.password)
    if user is None:
        login_limiter.record_failure(client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is disabled",
        )
    login_limiter.record_success(client_ip)
    user.last_login = datetime.utcnow()
    session.add(user)
    session.commit()
    access_token = create_access_token(
        data={"sub": user.username, "role": user.role.value},
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return Token(access_token=access_token)


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def register_user(
    user_in: UserCreate,
    session: Session = Depends(get_session),
    _admin: User = Depends(require_admin),
) -> UserRead:
    """Create a new user. Admin only."""
    validate_password_strength(user_in.password)
    existing = session.exec(
        select(User).where(User.username == user_in.username)
    ).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{user_in.username}' is already taken",
        )
    existing_email = session.exec(
        select(User).where(User.email == user_in.email)
    ).first()
    if existing_email:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Email '{user_in.email}' is already registered",
        )
    new_user = User(
        username=user_in.username,
        email=user_in.email,
        hashed_password=get_password_hash(user_in.password),
        role=user_in.role,
    )
    session.add(new_user)
    session.commit()
    session.refresh(new_user)
    return UserRead.model_validate(new_user)


@router.get("/me", response_model=UserRead)
async def read_current_user(
    current_user: User = Depends(get_current_active_user),
) -> UserRead:
    """Return the authenticated user's profile."""
    return UserRead.model_validate(current_user)
