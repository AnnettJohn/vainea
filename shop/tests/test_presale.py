"""Waitinglist (intern "presale"): Anmeldung, Double-Opt-in, Abmeldung, Löschfrist, Admin."""

import email as email_lib
import re
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi_users.password import PasswordHelper
from sqlalchemy import delete, select

from app.core import presale
from app.db.session import async_session_maker
from app.models.presale import PresaleSignup, PresaleStatus
from app.models.user import User

ADRESSE = "erika@example.com"


@pytest_asyncio.fixture(autouse=True)
async def _clean_presale():
    presale.signup_limiter.reset()
    yield
    async with async_session_maker() as session:
        await session.execute(delete(PresaleSignup))
        await session.commit()


async def _signup(client, **data):
    return await client.post("/waitinglist", data={"email": ADRESSE, **data})


async def _entries() -> list[PresaleSignup]:
    async with async_session_maker() as session:
        return list((await session.execute(select(PresaleSignup))).scalars().all())


async def _end_cooldown():
    async with async_session_maker() as session:
        for entry in (await session.execute(select(PresaleSignup))).scalars().all():
            entry.last_mail_at = datetime.now(timezone.utc) - timedelta(hours=1)
        await session.commit()


def _link(message: dict, path: str) -> str:
    parsed = email_lib.message_from_string(message["content"])
    text = next(p for p in parsed.walk() if p.get_content_type() == "text/plain")
    body = text.get_payload(decode=True).decode()
    return re.search(rf"http://testserver(/waitinglist/{path}\?t=\S+)", body).group(1)


async def _confirm(client, smtp_messages):
    return await client.post(_link(smtp_messages[-1], "bestaetigen"), follow_redirects=True)


async def test_page_has_form_without_navigation_or_cookies(client):
    response = await client.get("/waitinglist?kanal=Instagram")

    assert response.status_code == 200
    assert 'name="email"' in response.text
    assert 'value="instagram"' in response.text
    assert "nav-main" not in response.text
    assert "consent-banner" not in response.text
    assert "set-cookie" not in response.headers
    assert "fonts.googleapis.com" not in response.text


async def test_signup_stores_pending_entry_and_sends_confirmation(client, smtp_messages):
    response = await _signup(client, email="  Erika@Example.com ", state="sea", channel="instagram")

    assert response.status_code == 303
    [entry] = await _entries()
    assert entry.email == ADRESSE
    assert entry.status == PresaleStatus.PENDING
    assert (entry.state_slug, entry.channel, entry.newsletter) == ("sea", "instagram", False)
    assert entry.consent_text == presale.CONSENT_PRESALE
    assert smtp_messages[0]["rcpt_tos"] == [ADRESSE]
    assert "List-Unsubscribe" not in smtp_messages[0]["content"]


async def test_following_the_link_alone_does_not_confirm(client, smtp_messages):
    await _signup(client)

    response = await client.get(_link(smtp_messages[0], "bestaetigen"))

    assert "Anmeldung bestätigen" in response.text
    assert (await _entries())[0].status == PresaleStatus.PENDING


async def test_confirm_then_choose_size(client, smtp_messages):
    await _signup(client, newsletter="true")

    done = await _confirm(client, smtp_messages)

    assert "Du bist dabei." in done.text
    [entry] = await _entries()
    assert entry.status == PresaleStatus.CONFIRMED
    assert entry.newsletter is True
    assert presale.CONSENT_NEWSLETTER in entry.consent_text
    assert entry.confirmed_at is not None
    assert "List-Unsubscribe-Post" in smtp_messages[1]["content"]

    action = re.search(r'action="(/waitinglist/groesse\?t=[^"]+)"', done.text).group(1)
    saved = await client.post(action, data={"size": "M"}, follow_redirects=True)
    assert "Gespeichert" in saved.text
    await client.post(action, data={"size": "<script>"})
    assert (await _entries())[0].size == "M"


async def test_unsubscribe_needs_a_post(client, smtp_messages):
    await _signup(client, newsletter="true")
    await _confirm(client, smtp_messages)
    url = _link(smtp_messages[-1], "abmelden")

    await client.get(url)
    assert (await _entries())[0].status == PresaleStatus.CONFIRMED

    response = await client.post(url, data={"List-Unsubscribe": "One-Click"})
    assert "abgemeldet" in response.text
    [entry] = await _entries()
    assert entry.status == PresaleStatus.UNSUBSCRIBED
    assert entry.newsletter is False


async def test_old_confirm_link_cannot_undo_unsubscribe(client, smtp_messages):
    await _signup(client)
    confirm_url = _link(smtp_messages[0], "bestaetigen")
    await _confirm(client, smtp_messages)
    await client.post(_link(smtp_messages[-1], "abmelden"))

    response = await client.post(confirm_url)

    assert response.status_code == 410
    assert (await _entries())[0].status == PresaleStatus.UNSUBSCRIBED


async def test_stranger_cannot_change_a_confirmed_entry(client, smtp_messages):
    await _signup(client, state="sun")
    await _confirm(client, smtp_messages)
    await _end_cooldown()

    response = await _signup(client, state="sea", newsletter="true")

    assert response.status_code == 303
    [entry] = await _entries()
    assert (entry.status, entry.state_slug, entry.newsletter) == (PresaleStatus.CONFIRMED, "sun", False)
    # Erst die Bestätigung aus dem Postfach aktiviert den Newsletter.
    await _confirm(client, smtp_messages)
    assert (await _entries())[0].newsletter is True


async def test_repeated_signup_looks_the_same_and_sends_no_second_mail(client, smtp_messages):
    first = await _signup(client)
    second = await _signup(client)

    assert first.headers["location"] == second.headers["location"]
    assert len(smtp_messages) == 1
    assert len(await _entries()) == 1


async def test_invalid_address_is_rejected(client, smtp_messages):
    response = await _signup(client, email="erika@@example")

    assert response.status_code == 422
    assert "scheint nicht zu stimmen" in response.text
    assert await _entries() == [] and smtp_messages == []


async def test_honeypot_swallows_bots(client, smtp_messages):
    response = await _signup(client, website="http://spam.example")

    assert response.status_code == 303
    assert await _entries() == [] and smtp_messages == []


async def test_rate_limit_per_ip(client, monkeypatch):
    monkeypatch.setattr(presale.signup_limiter, "limit", 2)
    for number in range(2):
        assert (await _signup(client, email=f"a{number}@example.com")).status_code == 303

    assert (await _signup(client, email="a3@example.com")).status_code == 429


async def test_failed_mail_leaves_no_entry(client, monkeypatch):
    async def _broken(*args, **kwargs):
        raise OSError("SMTP nicht erreichbar")

    monkeypatch.setattr("app.core.email.send_email", _broken)

    response = await _signup(client)

    assert response.status_code == 503
    assert await _entries() == []


@pytest.mark.parametrize("path", ["bestaetigen", "dabei", "abmelden"])
async def test_forged_token_is_rejected(client, path):
    assert (await client.get(f"/waitinglist/{path}?t=gefaelscht")).status_code == 410


async def test_purge_removes_only_old_unconfirmed_entries():
    old = datetime.now(timezone.utc) - timedelta(days=presale.CONFIRM_DAYS + 1)
    async with async_session_maker() as session:
        for name, status, date in (
            ("alt", PresaleStatus.PENDING, old),
            ("neu", PresaleStatus.PENDING, datetime.now(timezone.utc)),
            ("fest", PresaleStatus.CONFIRMED, old),
        ):
            session.add(PresaleSignup(email=f"{name}@example.com", status=status, consent_text="x", signed_up_at=date))
        await session.commit()
        assert await presale.purge_unconfirmed(session) == 1

    assert sorted(e.email for e in await _entries()) == ["fest@example.com", "neu@example.com"]


async def test_admin_export_contains_only_confirmed(client, db_session):
    db_session.add(
        User(
            email="admin@example.com",
            hashed_password=PasswordHelper().hash("adminpass123"),
            is_active=True,
            is_superuser=True,
            is_verified=True,
        )
    )
    db_session.add_all(
        [
            PresaleSignup(email="ja@example.com", status=PresaleStatus.CONFIRMED, consent_text="x"),
            PresaleSignup(email="offen@example.com", status=PresaleStatus.PENDING, consent_text="x"),
            PresaleSignup(email="weg@example.com", status=PresaleStatus.UNSUBSCRIBED, consent_text="x"),
        ]
    )
    await db_session.commit()
    await client.post("/admin/login", data={"username": "admin@example.com", "password": "adminpass123"})

    listing = await client.get("/admin/presale-signup/list")
    assert "offen@example.com" in listing.text and "unbestätigt" in listing.text
    filtered = await client.get("/admin/presale-signup/list?status=CONFIRMED")
    assert "ja@example.com" in filtered.text and "offen@example.com" not in filtered.text

    export = await client.get("/admin/presale-signup/export/csv")
    assert export.status_code == 200
    assert "ja@example.com" in export.text
    assert "offen@example.com" not in export.text and "weg@example.com" not in export.text


async def test_home_form_posts_to_the_list(client):
    response = await client.get("/")

    assert 'action="/waitinglist/newsletter"' in response.text
    assert presale.CONSENT_HOME.split()[-1] in response.text


async def test_home_signup_needs_confirmation_and_keeps_its_consent(client, smtp_messages):
    response = await client.post("/waitinglist/newsletter", data={"email": ADRESSE}, headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "bestätige deine Adresse" in response.text
    [entry] = await _entries()
    assert (entry.status, entry.channel, entry.newsletter) == (PresaleStatus.PENDING, "startseite", True)

    done = await _confirm(client, smtp_messages)

    assert "Neuheiten kommen ab jetzt" in done.text
    [entry] = await _entries()
    assert (entry.status, entry.newsletter) == (PresaleStatus.CONFIRMED, True)
    assert entry.consent_text == presale.CONSENT_HOME


async def test_home_signup_adds_newsletter_to_confirmed_presale_entry(client, smtp_messages):
    await _signup(client, state="sea")
    await _confirm(client, smtp_messages)
    await _end_cooldown()

    await client.post("/waitinglist/newsletter", data={"email": ADRESSE})
    assert (await _entries())[0].newsletter is False
    await _confirm(client, smtp_messages)

    [entry] = await _entries()
    assert (entry.newsletter, entry.state_slug) == (True, "sea")
    assert entry.consent_text == presale.CONSENT_HOME


async def test_home_signup_shows_error_and_keeps_the_form(client, smtp_messages):
    response = await client.post("/waitinglist/newsletter", data={"email": "kaputt"}, headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert 'role="alert"' in response.text
    assert 'name="email"' in response.text
    assert await _entries() == []
    assert smtp_messages == []


async def test_alte_presale_adresse_leitet_weiter(client):
    response = await client.get("/presale/abmelden?t=abc")
    assert response.status_code == 308
    assert response.headers["location"] == "/waitinglist/abmelden?t=abc"
    assert (await client.get("/presale")).headers["location"] == "/waitinglist"


async def test_rechtsseiten_ohne_wege_in_den_shop_solange_er_nicht_live_ist(client):
    html = (await client.get("/legal/impressum")).text
    assert "presale-header" in html
    assert 'id="siteHeader"' not in html and 'class="footer"' not in html
    assert 'href="/"' not in html and 'href="/shop"' not in html
