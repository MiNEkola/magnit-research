"""Adapters for store-specific retail catalogs and store directories."""
import gzip
import io
import json
import math
import os
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from threading import BoundedSemaphore, Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


class CatalogError(Exception):
    pass


NETWORKS = {"5ka": "Пятёрочка", "magnit": "Магнит"}
FEEDS = {"5ka": "FIVEKA_FEED_URL", "magnit": "MAGNIT_FEED_URL"}
DIRECTORIES = {"5ka": "FIVEKA_STORES_URL", "magnit": "MAGNIT_STORES_URL"}
KINDS = {
    "regular": "обычная", "card": "по карте", "coupon": "по купону",
    "bundle": "за несколько товаров", "personal": "персональная",
}
STORE_CODE = re.compile(r"[A-Za-z0-9-]{1,50}", re.ASCII)


def store_code(value):
    return isinstance(value, str) and STORE_CODE.fullmatch(value) and any(c.isalnum() for c in value)


def normalize(value):
    return " ".join(value.casefold().replace("ё", "е").split())


def coordinates(lat, lon):
    if (type(lat) in (float, int) and type(lon) in (float, int)
            and -85 <= lat <= 85 and -180 <= lon <= 180):
        return float(lat), float(lon)
    return None


@dataclass(frozen=True)
class Store:
    chain: str
    code: str
    address: str
    point: tuple[float, float] | None = None

    def public(self):
        return {"chain": self.chain, "code": self.code, "address": self.address, "point": self.point}


@dataclass(frozen=True)
class Offer:
    id: str
    title: str
    old: Decimal | None
    new: Decimal
    category: str | None
    kind: str
    image: str
    start: datetime | None
    end: datetime | None
    end_label: str
    size: str = ""
    brand: str = ""
    conditions: str = ""
    stock: bool | None = None

    @property
    def discount(self):
        if self.old and self.old > self.new:
            return (self.old - self.new) * 100 / self.old
        return None

    def active(self, now):
        return (not self.start or self.start <= now) and (not self.end or now < self.end)

    def public(self):
        return {
            "id": self.id, "title": self.title, "price": str(self.new),
            "old_price": str(self.old) if self.old is not None else None,
            "size": self.size, "brand": self.brand, "kind": self.kind,
            "conditions": self.conditions, "in_stock": self.stock, "end_label": self.end_label,
        }


@dataclass(frozen=True)
class Catalog:
    store: Store
    offers: list[Offer]
    coverage: str = "promotions"
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    complete: bool = True

    @property
    def address(self):
        return self.store.address


# Both polling and the web app share this bounded cache. Per-key locks also coalesce
# concurrent misses. Short negative caching prevents a failing source being hammered.
_CACHE = OrderedDict()
_CACHE_LOCK = Lock()
_KEY_LOCKS = [Lock() for _ in range(64)]
_HTTP_SLOTS = BoundedSemaphore(4)
_RATE_LOCK = Lock()
_NEXT_REQUEST = {}
_MAX_BODY = 12_000_000


def cached(key, ttl, load):
    with _KEY_LOCKS[hash(key) % len(_KEY_LOCKS)]:
        with _CACHE_LOCK:
            entry = _CACHE.get(key)
            if entry and entry[0] > monotonic():
                _CACHE.move_to_end(key)
                if entry[2]:
                    raise CatalogError(entry[1])
                return entry[1]
        failed = False
        try:
            result = load()
        except (CatalogError, KeyError, ValueError, TypeError, IndexError, ArithmeticError, AttributeError) as exc:
            result = str(exc) if isinstance(exc, CatalogError) else "Источник вернул данные в неожиданном формате."
            failed = True
        with _CACHE_LOCK:
            _CACHE[key] = (monotonic() + (45 if failed else ttl), result, failed)
            _CACHE.move_to_end(key)
            if len(_CACHE) > 512:
                _CACHE.popitem(last=False)
        if failed:
            raise CatalogError(result)
        return result


def fetch(url, accept, *, payload=None, referer=None, shop=None):
    if urlsplit(url).scheme != "https":
        raise CatalogError("Источник должен использовать HTTPS.")
    headers = {"Accept": accept, "User-Agent": "TelegramStoreDeals/1.1"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if referer:
        headers["Referer"] = referer
    if shop:
        headers["Cookie"] = f"shopCode={shop}"
    request = Request(url, data=json.dumps(payload).encode() if payload is not None else None, headers=headers)
    try:
        with _HTTP_SLOTS:
            host = urlsplit(url).hostname
            with _RATE_LOCK:
                scheduled = max(monotonic(), _NEXT_REQUEST.get(host, 0))
                _NEXT_REQUEST[host] = scheduled + 0.4
            sleep(max(0, scheduled - monotonic()))
            with urlopen(request, timeout=12) as response:
                if urlsplit(response.geturl()).scheme != "https":
                    raise CatalogError("Источник перенаправил запрос на адрес без HTTPS.")
                data = response.read(_MAX_BODY + 1)
                if len(data) > _MAX_BODY:
                    raise CatalogError("Ответ каталога слишком большой.")
                if response.headers.get("Content-Encoding") == "gzip" or data.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=io.BytesIO(data)) as decoded:
                        data = decoded.read(_MAX_BODY + 1)
                    if len(data) > _MAX_BODY:
                        raise CatalogError("Ответ каталога слишком большой.")
                return data.decode("utf-8")
    except HTTPError as exc:
        if exc.code in (403, 429):
            with _RATE_LOCK:
                _NEXT_REQUEST[host] = max(_NEXT_REQUEST[host], monotonic() + 2)
        raise CatalogError(f"Источник ответил HTTP {exc.code}.") from None
    except (TimeoutError, URLError, OSError, UnicodeError, EOFError):
        raise CatalogError("Не удалось загрузить данные магазина.") from None


def price(value):
    if value is None:
        return None
    amount = Decimal("".join(str(value).replace(",", ".").split()))
    return amount if amount.is_finite() and 0 <= amount <= 1_000_000_000 else None


def instant(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Timezone required")
    return parsed


PRODUCT_NAMES = {
    "snacks": r"чипс|сухарик|попкорн|начос|крекер|снек|кукурузные палочки|соломка",
    "soda": r"газированн|лимонад|квас|кола",
    "sweets": r"печенье|шоколад|мармелад|конфет|вафл|зефир|пастил|батончик|пирожное|пряник|мороженое|десерт",
    "drinks": r"сок\b|\bнектар|морс|холодный чай|кофе|чай",
}
EXCLUDED = re.compile(r"алкоголь|спиртн|пив[оноеой]|сидр|водка|коньяк|вино\b|табак|игруш|специ|семен", re.I)
AGE_RESTRICTED = re.compile(r"\b(?:водка|коньяк|виски|сидр|пиво|сигарет\w*|табак)\b", re.I)
PACK_SIZE = re.compile(r"\b\d+(?:[,.]\d+)?\s*(?:кг|мл|см|г|л|шт\.?)(?![а-яё])", re.I)


def product_category(title):
    if EXCLUDED.search(title):
        return None
    return next((key for key, pattern in PRODUCT_NAMES.items() if re.search(pattern, title, re.I)), None)


def text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def feed_store(row, chain):
    code = row["store"]
    address = text(row["address"], 400)
    if not store_code(code) or not address:
        raise CatalogError("Источник не подтвердил код и адрес магазина.")
    return Store(chain, code, address, coordinates(row.get("lat"), row.get("lon")))


def make_offer(row):
    title = text(row.get("title"), 350)
    if (not title or not row.get("id") or row.get("kind") == "personal" or row.get("personal")
            or row.get("channel", "in_store") != "in_store" or row.get("adult") or AGE_RESTRICTED.search(title)):
        return None
    new = price(row.get("price"))
    if new is None:
        return None
    old = price(row.get("old_price"))
    kind = row.get("kind", "regular")
    if kind not in KINDS:
        return None
    matched_size = PACK_SIZE.search(title)
    stock = row.get("in_stock")
    return Offer(
        str(row["id"])[:200], title, old, new,
        row.get("category") or product_category(title), kind, text(row.get("image"), 2000),
        instant(row.get("starts_at")), instant(row.get("ends_at")), text(row.get("end_label"), 80),
        text(row.get("size"), 80) or (matched_size[0] if matched_size else ""),
        text(row.get("brand"), 120), text(row.get("conditions"), 600),
        stock if type(stock) is bool else None,
    )


def feed_catalog(url, chain, store, validate_only):
    data = json.loads(fetch(url.format(store=quote(store, safe="")), "application/json"))
    if data["store"] != store or data["chain"] != chain or data["channel"] != "in_store":
        raise CatalogError("Источник вернул каталог другого магазина или канала продаж.")
    coverage = data.get("coverage", "promotions")
    if coverage not in ("promotions", "full"):
        raise CatalogError("В источнике не определён охват ассортимента.")
    rows = data.get("offers", data.get("products"))
    if not isinstance(rows, list):
        raise CatalogError("Источник не вернул список товаров.")
    offers = [] if validate_only else [offer for row in rows if (offer := make_offer(row))]
    return Catalog(feed_store(data, chain), offers, coverage,
                   instant(data.get("updated_at")) or datetime.now(timezone.utc))


def magnit_page(html, store):
    match = re.search(r'<script\b[^>]*\bid="__NUXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not match:
        raise CatalogError("Формат каталога «Магнита» изменился.")
    nodes = json.loads(match[1])

    def value(index):
        return nodes[index] if type(index) is int and index >= 0 else None

    points = set()
    addresses = set()
    for node in nodes:
        if not isinstance(node, dict) or "address" not in node:
            continue
        identity = value(node.get("externalId"))
        if not isinstance(identity, dict) or str(value(identity.get("storeCode"))) != store:
            continue
        address = text(value(node["address"]), 400)
        if address:
            addresses.add(address)
        point = value(node.get("coordinates"))
        if isinstance(point, dict):
            exact = coordinates(value(point.get("latitude")), value(point.get("longitude")))
            if exact:
                points.add(exact)
    if len(addresses) != 1:
        raise CatalogError("Каталог «Магнита» не подтвердил адрес выбранного магазина.")
    promo = next((node for node in nodes if isinstance(node, dict) and {"goods", "pagination"} <= node.keys()), None)
    if not promo:
        raise CatalogError("Каталог «Магнита» не содержит списка акций.")
    rows = [
        {key: value(index) for key, index in value(item).items()}
        for item in value(promo["goods"])
    ]
    pagination = {key: value(index) for key, index in value(promo["pagination"]).items()}
    location = Store("magnit", store, addresses.pop(), points.pop() if len(points) == 1 else None)
    return location, rows, pagination


def magnit_offer(row, store):
    title = text(row.get("title"), 350)
    link = urlsplit(row.get("link") or "")
    codes = parse_qs(link.query).get("shopCode")
    if not link.path.startswith("/promo-product/") or codes != [store]:
        return None
    desc = (row.get("description") or "").lower()
    if any(word in desc for word in ("доставк", "бонус", "персональн")):
        return None
    if row.get("progressiveDiscountType") or re.search(r"(?:от|при покупке)\s+\d+\s*(?:шт|товар)", desc):
        kind = "bundle"
    elif "купон" in desc or "промокод" in desc:
        kind = "coupon"
    elif re.search(r"\bкарт(?:а|е|ой|у|ы|ами|ам|ах)?\b", desc):
        kind = "card"
    elif str(row.get("promoType")) == "1":
        kind = "regular"
    else:
        return None
    if row.get("price") is None:
        return None
    start = date.fromisoformat(row["startDate"]) if row.get("startDate") else None
    end = date.fromisoformat(row["endDate"]) if row.get("endDate") else None
    zone = ZoneInfo(os.environ.get("MAGNIT_TIMEZONE", "Europe/Moscow"))
    return make_offer({
        "id": f"{row['id']}:{start or ''}:{end or ''}", "title": title,
        "old_price": row.get("oldPrice"), "price": row["price"], "kind": kind,
        "image": row.get("image"), "adult": row.get("adult"), "conditions": row.get("description"),
        "starts_at": datetime.combine(start, time.min, zone).isoformat() if start else None,
        "ends_at": datetime.combine(end + timedelta(days=1), time.min, zone).isoformat() if end else None,
        "end_label": end.strftime("%d.%m.%Y") if end else "",
    })


def magnit_catalog(store, *, validate_only=False):
    offers = {}
    location = None
    complete = True
    for page in range(1, 25):
        url = f"https://magnit.ru/promo-catalog?shopCode={quote(store, safe='')}&page={page}"
        try:
            current, rows, info = magnit_page(fetch(url, "text/html", shop=store), store)
            if info["page"] != page or info["pageSize"] <= 0 or info["total"] < 0:
                raise CatalogError("Каталог «Магнита» вернул неверную страницу.")
            if location and current.address != location.address:
                raise CatalogError("Адрес магазина различается на страницах каталога.")
        except CatalogError:
            if location is None:
                raise
            complete = False
            break
        if location and current.point != location.point:
            current = Store(current.chain, current.code, current.address)
        location = current
        if validate_only:
            return Catalog(location, [])
        for row in rows:
            if offer := magnit_offer(row, store):
                offers[offer.id] = offer
        if page * info["pageSize"] >= info["total"]:
            break
        if not rows:
            complete = False
            break
    else:
        complete = False
    return Catalog(location, list(offers.values()), complete=complete)


def get_catalog(chain, store, *, validate_only=False):
    if chain not in NETWORKS or not store_code(store):
        raise CatalogError("Проверьте сеть и код магазина.")
    endpoint = os.environ.get(FEEDS[chain])

    def load():
        if endpoint:
            return feed_catalog(endpoint, chain, store, validate_only)
        if chain == "magnit":
            return magnit_catalog(store, validate_only=validate_only)
        raise CatalogError("Источник розничных цен «Пятёрочки» ещё не подключён.")

    return cached(("catalog", chain, store, endpoint, validate_only), 900, load)


def distance_km(origin, point):
    a, b = map(math.radians, origin)
    c, d = map(math.radians, point)
    half = math.sin((c - a) / 2) ** 2 + math.cos(a) * math.cos(c) * math.sin((d - b) / 2) ** 2
    return 12742 * math.asin(math.sqrt(min(1, max(0, half))))


def bounds(center, radius):
    lat, lon = center
    delta = radius / 110
    longitude_delta = delta / math.cos(math.radians(min(85, abs(lat) + delta)))
    step = 0.025
    return (
        max(-85, round(math.floor((lat - delta) / step) * step, 3)),
        max(-180, round(math.floor((lon - longitude_delta) / step) * step, 3)),
        min(85, round(math.ceil((lat + delta) / step) * step, 3)),
        min(180, round(math.ceil((lon + longitude_delta) / step) * step, 3)),
    )


MAGNIT_FORMATS = ["MM", "ME", "MF", "MC", "MN", "MO"]


def magnit_locations(payload, *, detail):
    path = "search/detail" if detail else "search"
    data = json.loads(fetch(
        f"https://magnit.ru/webgate/v1/stores-facade/{path}", "application/json",
        payload=payload, referer="https://magnit.ru/shops",
    ))
    rows = data["data"] if detail else data["items"]["items"]
    stores = {}
    ambiguous = set()
    for row in rows:
        identity, point = row.get("externalId") or {}, row.get("coordinates") or {}
        code = identity.get("storeCode")
        if (identity.get("owner") != "OWNER_MAGNIT" or not row.get("isActive")
                or row.get("storeTypeV2") not in MAGNIT_FORMATS or not store_code(code)):
            continue
        store = Store("magnit", code, text(row.get("address"), 400),
                      coordinates(point.get("latitude"), point.get("longitude")))
        if code in stores and store != stores[code]:
            ambiguous.add(code)
        stores[code] = store
    return [Store(s.chain, s.code, s.address) if s.code in ambiguous else s for s in stores.values()]


def discover(chain, *, center=None, radius=5, query=""):
    endpoint = os.environ.get(DIRECTORIES[chain])
    if endpoint:
        def load():
            data = json.loads(fetch(endpoint, "application/json"))
            if data["chain"] != chain:
                raise CatalogError("Справочник вернул другую сеть.")
            stores = [feed_store(row, chain) for row in data["stores"]]
            if len(stores) != len({store.code for store in stores}):
                raise CatalogError("В справочнике есть неоднозначные коды магазинов.")
            return stores

        stores = cached(("directory", chain, endpoint), 1800, load)
    elif chain != "magnit":
        raise CatalogError("Справочник магазинов «Пятёрочки» ещё не подключён.")
    elif query:
        term = normalize(query)
        stores = cached(("address", chain, term), 1800, lambda: magnit_locations(
            {"filters": {"query": term, "storeTypeListV2": MAGNIT_FORMATS}, "pagination": {"size": 20}},
            detail=True,
        ))
    else:
        south, west, north, east = bounds(center, radius)
        stores = cached(("area", chain, south, west, north, east), 1800, lambda: magnit_locations(
            {"filters": {"storeTypeListV2": MAGNIT_FORMATS, "geo": {"typeName": "box",
                                 "leftTopPoint": {"latitude": north, "longitude": west},
                                 "rightBottomPoint": {"latitude": south, "longitude": east}}}},
            detail=False,
        ))
    if query and endpoint:
        words = normalize(query).split()
        stores = [store for store in stores if all(word in normalize(store.address) for word in words)]
    if center is not None:
        stores = [store for store in stores if store.point and distance_km(center, store.point) <= radius]
        stores.sort(key=lambda store: (distance_km(center, store.point), store.code))
    return stores
