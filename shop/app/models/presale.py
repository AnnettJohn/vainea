import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, String, Text, func
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PresaleStatus(str, enum.Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    UNSUBSCRIBED = "unsubscribed"


class PresaleSignup(Base):
    """Eintrag auf der Presale-Liste (Double-Opt-in).

    Angeschrieben werden darf nur, wer auf CONFIRMED steht. Zeitpunkte und
    der Wortlaut der Einwilligung werden mitgespeichert, weil die
    Einwilligung im Streitfall nachgewiesen werden muss (Art. 7 DSGVO).
    Eine IP-Adresse wird bewusst nicht gespeichert.
    """

    __tablename__ = "presale_signups"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Immer kleingeschrieben, siehe app.core.presale.normalize_email().
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    status: Mapped[PresaleStatus] = mapped_column(
        SAEnum(PresaleStatus, name="presale_status"), default=PresaleStatus.PENDING, nullable=False
    )

    state_slug: Mapped[str | None] = mapped_column(String(20), nullable=True)
    size: Mapped[str | None] = mapped_column(String(10), nullable=True)
    channel: Mapped[str | None] = mapped_column(String(40), nullable=True)

    # Gesonderte Einwilligung: auch nach dem Presale anschreiben.
    newsletter: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    consent_text: Mapped[str] = mapped_column(Text, nullable=False)
    signed_up_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_mail_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unsubscribed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __str__(self) -> str:
        return self.email
