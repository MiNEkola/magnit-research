"""Read store-specific in-store promotions."""
import gzip
import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


class CatalogError(Exception):
    pass


@dataclass(frozen=True)
class Offer:
    id: str
    title: str
    old: Decimal
    new: Decimal
    category: str
    kind: str
    image: str
    start: datetime | None
    end: datetime | None
    end_label: str

    @property
    def discount(self):
        return (self.old - self.new) * 100 / self.old


@dataclass(frozen=True)
class Catalog:
    address: str
    offers: list[Offer]


def fetch(url, accept):
    request = Request(url, headers={"Accept": accept, "User-Agent": "TelegramStoreDeals/1.0"})
    try:
        with urlopen(request, timeout=15) as response:
            data = response.read(12_000_001)
            if len(data) > 12_000_000:
                raise CatalogError("Ответ каталога слишком большой.")
            if response.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return data.decode("utf-8")
    except HTTPError as exc:
        raise CatalogError(f"Каталог ответил HTTP {exc.code}.") from None
    except (TimeoutError, URLError, OSError, UnicodeError):
        raise CatalogError("Не удалось загрузить каталог магазина.") from None


def price(value):
    return Decimal(str(value).replace(",", ".").replace(" ", ""))


def instant(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Timezone required")
    return parsed


def make_offer(row):
    old, new = price(row["old_price"]), price(row["price"])
    if not (old.is_finite() and new.is_finite() and old > new >= 0):
        return None
    return Offer(
        str(row["id"]), str(row["title"])[:350], old, new, row["category"],
        row["kind"], row.get("image") or "", instant(row.get("starts_at")),
        instant(row.get("ends_at")), row.get("end_label", ""),
    )


def feed_catalog(url, chain, store):
    data = json.loads(fetch(url.format(store=store), "application/json"))
    if data["store"] != store or data["chain"] != chain or data["channel"] != "in_store":
        raise CatalogError("Источник вернул каталог другого магазина или канала продаж.")
    offers = [offer for row in data["offers"] if (offer := make_offer(row))]
    return Catalog(data["address"], offers)


PRODUCT_NAMES = {
    "snacks": r"чипс|сухарик|попкорн|начос|крекер|снек|кукурузные палочки|соломка",
    "soda": r"газированн|лимонад|квас|кола",
    "sweets": r"печенье|шоколад|мармелад|конфет|вафл|зефир|пастил|батончик|пирожное|пряник|мороженое|десерт",
    "drinks": r"сок\b|\bнектар|морс|холодный чай|кофе|чай",
}
EXCLUDED = re.compile(r"алкоголь|спиртн|пив[оноеой]|сидр|водка|коньяк|вино\b|табак|игруш|специ|семен", re.I)


def product_category(title):
    if EXCLUDED.search(title):
        return None
    return next((key for key, pattern in PRODUCT_NAMES.items() if re.search(pattern, title, re.I)), None)


def magnit_page(html, store):
    match = re.search(r'<script\b[^>]*\bid="__NUXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not match:
        raise CatalogError("Формат каталога «Магнита» изменился.")
    nodes = json.loads(match[1])

    def value(index):
        return nodes[index] if type(index) is int and index >= 0 else None

    storefront = next((
        node for node in nodes if isinstance(node, dict) and "address" in node
        and isinstance(identity := value(node.get("externalId")), dict)
        and str(value(identity.get("storeCode"))) == store
    ), None)
    if not storefront:
        raise CatalogError("Каталог «Магнита» не подтвердил код выбранного магазина.")
    promo = next((node for node in nodes if isinstance(node, dict) and {"goods", "pagination"} <= node.keys()), None)
    if not promo:
        raise CatalogError("Каталог «Магнита» не содержит списка акций.")
    rows = [
        {key: value(index) for key, index in value(item).items()}
        for item in value(promo["goods"])
    ]
    pagination = {key: value(index) for key, index in value(promo["pagination"]).items()}
    return value(storefront["address"]), rows, pagination


def magnit_offer(row):
    title = row["title"].strip()
    category = product_category(title)
    if not category or row["adult"] or not row["link"].startswith("/promo-product/"):
        return None
    desc = (row["description"] or "").lower()
    if "доставк" in desc or "бонус" in desc:
        return None
    if row["oldPrice"] is None or row["price"] is None:
        return None
    if "персональн" in desc:
        kind = "personal"
    elif "купон" in desc or "промокод" in desc:
        kind = "coupon"
    elif "от 2 штук" in desc or row["progressiveDiscountType"]:
        kind = "bundle"
    elif "карт" in desc:
        kind = "card"
    elif str(row["promoType"]) == "1":
        kind = "regular"
    else:
        return None
    start = date.fromisoformat(row["startDate"]) if row["startDate"] else None
    end = date.fromisoformat(row["endDate"]) if row["endDate"] else None
    zone = ZoneInfo(os.environ.get("MAGNIT_TIMEZONE", "Europe/Moscow"))
    return make_offer({
        "id": f"{row['id']}:{start or ''}:{end or ''}", "title": title,
        "old_price": row["oldPrice"], "price": row["price"], "category": category,
        "kind": kind, "image": row["image"] or "",
        "starts_at": datetime.combine(start, time.min, zone).isoformat() if start else None,
        "ends_at": datetime.combine(end + timedelta(days=1), time.min, zone).isoformat() if end else None,
        "end_label": end.strftime("%d.%m.%Y") if end else "",
    })


def magnit_catalog(store, *, validate_only=False):
    offers = {}
    page = 1
    while True:
        url = f"https://magnit.ru/promo-catalog?shopCode={store}&page={page}"
        address, rows, info = magnit_page(fetch(url, "text/html"), store)
        if info["page"] != page or info["pageSize"] <= 0:
            raise CatalogError("Каталог «Магнита» вернул неверную страницу.")
        if validate_only:
            return Catalog(address, [])
        for row in rows:
            if offer := magnit_offer(row):
                offers[offer.id] = offer
        if not rows or page * info["pageSize"] >= info["total"]:
            return Catalog(address, list(offers.values()))
        page += 1


def get_catalog(chain, store, *, validate_only=False):
    endpoint = os.environ.get({"5ka": "FIVEKA_FEED_URL", "magnit": "MAGNIT_FEED_URL"}[chain])
    try:
        if endpoint:
            return feed_catalog(endpoint, chain, store)
        if chain == "magnit":
            return magnit_catalog(store, validate_only=validate_only)
        raise CatalogError("Источник цен «Пятёрочки» ещё не подключён.")
    except (KeyError, ValueError, TypeError, IndexError, ArithmeticError):
        raise CatalogError("Каталог вернул данные в неожиданном формате.") from None
