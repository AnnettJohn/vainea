import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.admin import register_admin
from app.core.config import get_settings
from app.core.presale import purge_loop
from app.core.users import auth_backend, fastapi_users
from app.db.session import engine
from app.routers import (
    account,
    cart,
    checkout,
    consent,
    home,
    legal,
    presale,
    products,
    seo,
    shop,
    states,
    story,
)
from app.schemas.user import UserCreate, UserRead, UserUpdate

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    purge = asyncio.create_task(purge_loop())
    yield
    purge.cancel()


app = FastAPI(title="VAINEA", lifespan=lifespan)

app.add_middleware(SessionMiddleware, secret_key=settings.admin_session_secret)


@app.get("/healthz")
async def healthz():
    """Für Docker HEALTHCHECK / Caddy / Monitoring - bewusst ohne DB-Zugriff,
    damit der Check schnell bleibt und nicht selbst zur Fehlerquelle wird."""
    return {"status": "ok"}


STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Öffentliche Seiten (serverseitig gerendert, HTMX-Fragmente über HX-Request-Header)
app.include_router(home.router)
app.include_router(states.router)
app.include_router(shop.router)
app.include_router(products.router)
app.include_router(story.router)
app.include_router(cart.router)
app.include_router(checkout.router)
app.include_router(account.router)
app.include_router(legal.router)
app.include_router(presale.router)
app.include_router(presale.legacy_router)
app.include_router(consent.router)
app.include_router(seo.router)

# FastAPI-Users: Auth/Registrierung/Nutzerverwaltung
app.include_router(fastapi_users.get_auth_router(auth_backend), prefix="/auth/jwt", tags=["auth"])
app.include_router(fastapi_users.get_register_router(UserRead, UserCreate), prefix="/auth", tags=["auth"])
app.include_router(fastapi_users.get_users_router(UserRead, UserUpdate), prefix="/users", tags=["users"])

register_admin(app, engine)
