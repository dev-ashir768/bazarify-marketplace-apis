"""Admin-chosen store order for browsing: first-listed stores lead, others follow."""

from sqlalchemy import Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class StoreOrder(Base):
    __tablename__ = "store_order"

    slug: Mapped[str] = mapped_column(String(220), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, index=True)
