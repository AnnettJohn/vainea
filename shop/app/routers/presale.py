import logging

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import presale
from app.core.email import send_presale_confirm_email, send_presale_welcome_email
from app.core.nav import get_nav_states
from app.core.templates import templates
from app.db.session import get_db
from app.models.presale import PresaleSignup, PresaleStatus

# Bewusst ohne get_base_context: Die Seite zeigt weder Warenkorb noch Konto
# und setzt keine Cookies, braucht also auch keinen Cookie-Banner.
router = APIRouter(prefix="/waitinglist")
# Alte Adresse: bereits geteilte Links und Links in verschickten Mails.
legacy_router = APIRouter()


@legacy_router.api_route("/presale", methods=["GET", "POST"], include_in_schema=False)
@legacy_router.api_route("/presale/{rest:path}", methods=["GET", "POST"], include_in_schema=False)
async def old_address(request: Request, rest: str = ""):
    target = "/waitinglist" + (f"/{rest}" if rest else "")
    if request.url.query:
        target += f"?{request.url.query}"
    return RedirectResponse(target, status_code=status.HTTP_308_PERMANENT_REDIRECT)
logger = logging.getLogger(__name__)

FEHLER_ADRESSE = "Diese E-Mail-Adresse scheint nicht zu stimmen. Bitte prüfe sie noch einmal."
FEHLER_ZU_VIELE = "Das waren gerade sehr viele Anmeldungen. Bitte versuche es in einer Stunde noch einmal."
FEHLER_VERSAND = "Wir konnten dir gerade keine E-Mail schicken. Bitte versuche es gleich noch einmal."


def _url(request: Request, name: str, token: str) -> str:
    return str(request.url_for(name).include_query_params(t=token))


def _unsubscribe_url(request: Request, signup: PresaleSignup) -> str:
    return _url(request, "presale_unsubscribe", presale.make_manage_token(signup))


def _done_redirect(request: Request, signup: PresaleSignup, **params: str) -> RedirectResponse:
    url = request.url_for("presale_done").include_query_params(t=presale.make_manage_token(signup), **params)
    return RedirectResponse(str(url), status_code=status.HTTP_303_SEE_OTHER)


def _message(request: Request, step: str, status_code: int = 200, **context):
    """Kurze Folgeseiten (E-Mail prüfen, bestätigen, abmelden ...)."""
    return templates.TemplateResponse(
        request, "presale_message.html", {"step": step, **context}, status_code=status_code
    )


async def _render_form(request: Request, db: AsyncSession, *, values: dict, error: str = "", status_code: int = 200):
    context = {
        "states": await get_nav_states(db),
        "consent_presale": presale.CONSENT_PRESALE,
        "consent_newsletter": presale.CONSENT_NEWSLETTER,
        "values": values,
        "error": error,
        "canonical_url": str(request.url_for("presale_page")),
    }
    return templates.TemplateResponse(request, "presale.html", context, status_code=status_code)


async def _register_and_mail(
    request: Request,
    db: AsyncSession,
    address: str,
    *,
    state_slug: str | None,
    channel: str | None,
    newsletter: bool,
    from_home: bool = False,
) -> str:
    """Eintragen und die passende Mail schicken. Gibt eine Fehlermeldung
    zurück, sonst einen leeren Text."""
    try:
        signup, send_mail = await presale.register(
            db,
            email=address,
            state_slug=state_slug,
            channel=channel,
            newsletter=newsletter,
            from_home=from_home,
        )
    except IntegrityError:
        # Doppelklick: Die parallele Anfrage hat den Eintrag schon angelegt.
        await db.rollback()
        return ""

    if not send_mail:
        return ""

    try:
        if signup.status == PresaleStatus.CONFIRMED and (signup.newsletter or not newsletter):
            # Schon auf der Liste. Die Seite verrät das nicht, nur die Mail.
            await send_presale_welcome_email(signup.email, _unsubscribe_url(request, signup), from_home)
        else:
            token = presale.make_confirm_token(signup, newsletter, from_home)
            await send_presale_confirm_email(
                signup.email, _url(request, "presale_confirm_page", token), from_home
            )
    except Exception:
        # Ohne Mail keine Bestätigung - dann lieber ehrlich scheitern, als
        # die Person auf eine Nachricht warten zu lassen, die nie kommt.
        logger.exception("Presale-Mail konnte nicht verschickt werden")
        await db.rollback()
        return FEHLER_VERSAND

    await db.commit()
    return ""


@router.get("")
async def presale_page(request: Request, kanal: str = "", db: AsyncSession = Depends(get_db)):
    return await _render_form(request, db, values={"channel": presale.clean_channel(kanal) or ""})


@router.post("")
async def presale_signup(
    request: Request,
    email: str = Form(""),
    state: str = Form(""),
    channel: str = Form(""),
    newsletter: bool = Form(False),
    website: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    success = RedirectResponse(
        str(request.url_for("presale_check_mail")), status_code=status.HTTP_303_SEE_OTHER
    )
    # Unsichtbares Feld, das nur Bots ausfüllen. Sie sehen denselben Erfolg.
    if website:
        return success

    values = {"email": email, "state": state, "channel": channel, "newsletter": newsletter}

    address = presale.normalize_email(email)
    if address is None:
        return await _render_form(request, db, values=values, error=FEHLER_ADRESSE, status_code=422)

    if not presale.signup_limiter.allow(request.client.host if request.client else "unbekannt"):
        return await _render_form(request, db, values=values, error=FEHLER_ZU_VIELE, status_code=429)

    known_states = {s.slug for s in await get_nav_states(db)}
    error = await _register_and_mail(
        request,
        db,
        address,
        state_slug=state if state in known_states else None,
        channel=presale.clean_channel(channel),
        newsletter=newsletter,
    )
    if error:
        return await _render_form(request, db, values=values, error=error, status_code=503)
    return success


def _newsletter_result(request: Request, error: str = ""):
    """Antwort für das Startseiten-Formular. Mit HTMX ersetzt sie das Formular
    an Ort und Stelle (Status 200, sonst tauscht HTMX nichts aus)."""
    if request.headers.get("hx-request"):
        return templates.TemplateResponse(request, "partials/newsletter_result.html", {"error": error})
    if error:
        return _message(request, "newsletter_error", status_code=422, error=error)
    return RedirectResponse(
        str(request.url_for("presale_check_mail")), status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/newsletter")
async def newsletter_signup(
    request: Request,
    email: str = Form(""),
    website: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    """Das Formular auf der Startseite trägt in dieselbe Liste ein."""
    if website:
        return _newsletter_result(request)
    address = presale.normalize_email(email)
    if address is None:
        return _newsletter_result(request, FEHLER_ADRESSE)
    if not presale.signup_limiter.allow(request.client.host if request.client else "unbekannt"):
        return _newsletter_result(request, FEHLER_ZU_VIELE)

    error = await _register_and_mail(
        request, db, address, state_slug=None, channel=presale.CHANNEL_HOME, newsletter=True, from_home=True
    )
    return _newsletter_result(request, error)


@router.get("/postfach")
async def presale_check_mail(request: Request):
    return _message(request, "check_mail")


@router.get("/bestaetigen")
async def presale_confirm_page(request: Request, t: str = "", db: AsyncSession = Depends(get_db)):
    """Nur eine Seite mit Knopf: Virenscanner rufen Links in E-Mails
    automatisch auf und würden sonst ungewollt bestätigen."""
    signup, _, from_home = await presale.signup_from_confirm_token(db, t)
    if signup is None:
        return _message(request, "expired", status_code=410)
    return _message(request, "confirm", token=t, from_home=from_home)


@router.post("/bestaetigen")
async def presale_confirm(request: Request, t: str = "", db: AsyncSession = Depends(get_db)):
    signup, newsletter, from_home = await presale.signup_from_confirm_token(db, t)
    if signup is None:
        return _message(request, "expired", status_code=410)

    if presale.confirm(signup, newsletter, from_home):
        await db.commit()
        try:
            await send_presale_welcome_email(signup.email, _unsubscribe_url(request, signup), from_home)
        except Exception:
            logger.exception("Presale-Willkommensmail konnte nicht verschickt werden")
    return _done_redirect(request, signup)


@router.get("/dabei")
async def presale_done(request: Request, t: str = "", ok: str = "", db: AsyncSession = Depends(get_db)):
    signup = await presale.signup_from_manage_token(db, t)
    if signup is None or signup.status != PresaleStatus.CONFIRMED:
        return _message(request, "expired", status_code=410)
    return _message(request, "done", token=t, sizes=presale.SIZES, selected_size=signup.size,
                    saved=bool(ok), from_home=signup.consent_text == presale.CONSENT_HOME)


@router.post("/groesse")
async def presale_size(request: Request, t: str = "", size: str = Form(""), db: AsyncSession = Depends(get_db)):
    signup = await presale.signup_from_manage_token(db, t)
    if signup is None or signup.status != PresaleStatus.CONFIRMED:
        return _message(request, "expired", status_code=410)
    if size not in presale.SIZES:
        return _done_redirect(request, signup)
    signup.size = size
    await db.commit()
    return _done_redirect(request, signup, ok="1")


@router.get("/abmelden")
async def presale_unsubscribe_page(request: Request, t: str = "", db: AsyncSession = Depends(get_db)):
    signup = await presale.signup_from_manage_token(db, t)
    if signup is None:
        return _message(request, "unknown", status_code=410)
    if signup.status == PresaleStatus.UNSUBSCRIBED:
        return _message(request, "unsubscribed")
    return _message(request, "unsubscribe", token=t)


@router.post("/abmelden")
async def presale_unsubscribe(request: Request, t: str = "", db: AsyncSession = Depends(get_db)):
    """Auch Ziel des Abmelde-Knopfs von Gmail & Co. (List-Unsubscribe-Post)."""
    signup = await presale.signup_from_manage_token(db, t)
    if signup is None:
        return _message(request, "unknown", status_code=410)
    presale.unsubscribe(signup)
    await db.commit()
    return _message(request, "unsubscribed")
