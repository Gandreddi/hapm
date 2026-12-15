"""Database access."""

from sqlalchemy import create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from stock.pricing import current_price

engine = create_engine("postgresql://stock-db/stock")


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "stock_items"

    sku: Mapped[str] = mapped_column(primary_key=True)
    available: Mapped[int]


def add_reservation(sku: str, quantity: int) -> None:
    with Session(engine) as session:
        item = session.get(Item, sku)
        item.available = item.available - quantity
        session.commit()


def all_items() -> list[dict[str, str]]:
    with Session(engine) as session:
        return [{"sku": i.sku} for i in session.scalars(select(Item)).all()]


def bulk_prices() -> list[float]:
    prices = []
    for item in all_items():
        prices.append(current_price(item["sku"]))
    return prices
