"""Waitinglist (intern "presale"): Anmeldung mit Double-Opt-in, Bestätigung, Abmeldung.

Die Links in den E-Mails tragen signierte Tokens statt gespeicherter
Zufallswerte. Sie lassen sich nicht fälschen, der Bestätigungslink läuft von
selbst ab, und die Datenbank muss keine Geheimnisse aufbewahren.
"""

import asyncio
import logging
import re
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from email_validator import EmailNotValidError, validate_email
from itsdangerous import BadSignature, URLSafeSerializer, URLSafeTimedSerializer
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import async_session_maker
from app.models.presale import PresaleSignup, PresaleStatus

settings = get_settings()
logger = logging.getLogger(__name__)

# So lange gilt der Bestätigungslink, danach wird der Eintrag gelöscht.
CONFIRM_DAYS = 14
# Mindestabstand zwischen zwei Mails an dieselbe Adresse, damit niemand über
# das Formular ein fremdes Postfach fluten kann.
MAIL_COOLDOWN = timedelta(minutes=5)

SIZES = ["XS", "S", "M", "L", "XL"]

# Wortlaut der Einwilligung. Formular und gespeicherter Nachweis nutzen
# dieselben Konstanten, damit beide nicht auseinanderlaufen.
CONSENT_PRESALE = (
    "Mit dem Absenden willigst du ein, dass VAINEA dir E-Mails zur Waitinglist und eine mögliche "
    "Einladung zur Launchparty schickt. "
    "Du kannst dich jederzeit über den Link in jeder E-Mail abmelden."
)
CONSENT_NEWSLETTER = "Schickt mir auch über die Waitinglist hinaus Neuheiten per E-Mail."
# Formular auf der Startseite: ein Feld, eine Einwilligung für beides.
CONSENT_HOME = (
    "Mit dem Absenden willigst du ein, dass VAINEA dir E-Mails zu Neuheiten und zur "
    "Waitinglist schickt. Du kannst dich jederzeit über den Link in jeder E-Mail abmelden."
)
CHANNEL_HOME = "startseite"

_confirm_tokens = URLSafeTimedSerializer(settings.secret_key, salt="presale-confirm")
_manage_tokens = URLSafeSerializer(settings.secret_key, salt="presale-manage")


def consent_text(newsletter: bool, from_home: bool = False) -> str:
    if from_home:
        return CONSENT_HOME
    return f"{CONSENT_PRESALE}\n{CONSENT_NEWSLETTER}" if newsletter else CONSENT_PRESALE


def normalize_email(value: str) -> str | None:
    """Gültige Adresse kleingeschrieben zurückgeben, sonst None."""
    try:
        return validate_email(value.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        return None


def clean_channel(value: str | None) -> str | None:
    """Der Kanal stammt aus der URL und ist damit frei manipulierbar: nur
    harmlose Zeichen behalten (landet im Admin und im CSV-Export)."""
    return re.sub(r"[^a-z0-9_-]", "", (value or "").lower()).lstrip("-")[:40] or None


# ---------- Begrenzung pro IP ----------


class RateLimiter:
    """Gleitendes Zeitfenster im Arbeitsspeicher, je Worker-Prozess.

    Bei zwei Workern ist die Grenze also höchstens doppelt so hoch. Das
    genügt gegen Formular-Spam, und die IP-Adresse wird nirgends gespeichert.
    """

    def __init__(self, limit: int, window_seconds: int):
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        for known in list(self._hits):
            hits = self._hits[known]
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if not hits:
                del self._hits[known]
        hits = self._hits[key]
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def reset(self) -> None:
        self._hits.clear()


# Großzügig bemessen: Mobilfunknetze und Büros teilen sich eine IP-Adresse.
signup_limiter = RateLimiter(limit=20, window_seconds=3600)


# ---------- Tokens ----------


def make_confirm_token(signup: PresaleSignup, newsletter: bool, from_home: bool = False) -> str:
    """Trägt Newsletter-Häkchen und Formular mit: Beides gilt erst, wenn die
    Inhaberin der Adresse genau diese Anmeldung bestätigt."""
    return _confirm_tokens.dumps([str(signup.id), newsletter, from_home])


def make_manage_token(signup: PresaleSignup) -> str:
    return _manage_tokens.dumps(str(signup.id))


async def signup_from_confirm_token(
    db: AsyncSession, token: str
) -> tuple[PresaleSignup | None, bool, bool]:
    try:
        signup_id, newsletter, from_home = _confirm_tokens.loads(token, max_age=CONFIRM_DAYS * 86400)
    except BadSignature:  # schließt abgelaufene Tokens ein
        return None, False, False
    signup = await db.get(PresaleSignup, uuid.UUID(signup_id))
    if signup is None or signup.status == PresaleStatus.UNSUBSCRIBED:
        return None, False, False
    return signup, newsletter, from_home


async def signup_from_manage_token(db: AsyncSession, token: str) -> PresaleSignup | None:
    try:
        signup_id = _manage_tokens.loads(token)
    except BadSignature:
        return None
    return await db.get(PresaleSignup, uuid.UUID(signup_id))


# ---------- Ablauf ----------


async def register(
    db: AsyncSession, *, email: str, state_slug: str | None, channel: str | None, newsletter: bool,
    from_home: bool = False,
) -> tuple[PresaleSignup, bool]:
    """Eintrag anlegen oder auffrischen. Zweiter Rückgabewert: ob jetzt eine
    Mail verschickt werden soll. Speichert noch nicht endgültig (nur flush)."""
    now = datetime.now(timezone.utc)
    signup = (
        await db.execute(select(PresaleSignup).where(PresaleSignup.email == email).with_for_update())
    ).scalar_one_or_none()

    if signup is not None and signup.last_mail_at and now - signup.last_mail_at < MAIL_COOLDOWN:
        return signup, False

    if signup is None:
        signup = PresaleSignup(email=email)
        db.add(signup)

    # Bestätigte Einträge bleiben unangetastet: Das Formular kann jeder mit
    # einer fremden Adresse ausfüllen.
    if signup.status != PresaleStatus.CONFIRMED:
        signup.status = PresaleStatus.PENDING
        signup.state_slug = state_slug
        signup.channel = channel
        signup.newsletter = newsletter
        signup.consent_text = consent_text(newsletter, from_home)
        signup.signed_up_at = now
        signup.confirmed_at = None
        signup.unsubscribed_at = None

    signup.last_mail_at = now
    await db.flush()
    return signup, True


def confirm(signup: PresaleSignup, newsletter: bool, from_home: bool = False) -> bool:
    """Bestätigen. False, wenn sich dadurch nichts ändert (zweiter Klick)."""
    if signup.status == PresaleStatus.CONFIRMED and (signup.newsletter or not newsletter):
        return False
    signup.status = PresaleStatus.CONFIRMED
    signup.newsletter = newsletter
    signup.consent_text = consent_text(newsletter, from_home)
    signup.confirmed_at = datetime.now(timezone.utc)
    return True


def unsubscribe(signup: PresaleSignup) -> None:
    if signup.status != PresaleStatus.UNSUBSCRIBED:
        signup.status = PresaleStatus.UNSUBSCRIBED
        signup.newsletter = False
        signup.unsubscribed_at = datetime.now(timezone.utc)


# ---------- Löschfrist ----------


async def purge_unconfirmed(db: AsyncSession) -> int:
    """Nie bestätigte Anmeldungen nach Ablauf des Links löschen."""
    grenze = datetime.now(timezone.utc) - timedelta(days=CONFIRM_DAYS)
    result = await db.execute(
        delete(PresaleSignup).where(
            PresaleSignup.status == PresaleStatus.PENDING, PresaleSignup.signed_up_at < grenze
        )
    )
    await db.commit()
    return result.rowcount


async def purge_loop() -> None:
    """Läuft im App-Prozess mit (siehe app/main.py), damit die Löschfrist
    nicht von einem Cronjob abhängt, den jemand einrichten müsste."""
    while True:
        try:
            async with async_session_maker() as session:
                await purge_unconfirmed(session)
        except Exception:
            logger.exception("Löschen unbestätigter Presale-Anmeldungen fehlgeschlagen")
        await asyncio.sleep(86400)
