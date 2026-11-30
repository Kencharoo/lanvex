import uuid

from sqlalchemy import Index, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from lanvex.core.db import Base, TimestampMixin


class DnsBlockList(TimestampMixin, Base):
    """Domains a DNS filter can block by the list's name. Networks refer to it by name in their access
    rules; Lanvex puts its domains in the filter when it prepares a change."""

    __tablename__ = "dns_block_lists"
    # Names are compared without case: "Games" and "games" are one list.
    __table_args__ = (Index("ix_dns_block_lists_lower_name", func.lower(text("name")), unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    domains: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(150))
