import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from sources import get_catalog, CatalogError

INTERVAL = 7200
REMINDER = timedelta(hours=24)
KINDS = {
    "regular": "обычная", "card": "по карте", "coupon": "по купону",
    "bundle": "за несколько товаров", "personal": "персональная",
}
CATEGORIES = {
    "snacks": "снеки", "soda": "газировка", "sweets": "сладости",
    "drinks": "другие безалкогольные напитки",
}
CHAINS = {"5ka": "Пятёрочка", "magnit": "Магнит"}
DEFAULT = {"threshold": 40, "kinds": ["regular"], "categories": list(CATEGORIES)}


class TelegramError(Exception):
    def __init__(self, code):
        self.code = code


def telegram(method, **params):
    payload = json.dumps(params).encode()
    request = Request(
        f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{method}",
        data=payload, headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=40) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise TelegramError(exc.code) from None
    except (URLError, TimeoutError, ValueError):
        raise TelegramError(None) from None
    if not result.get("ok"):
        raise TelegramError(result.get("error_code"))
    return result["result"]


def open_db(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            chat INTEGER PRIMARY KEY, preferences TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subscriptions (
            chat INTEGER NOT NULL, chain TEXT NOT NULL, store TEXT NOT NULL,
            PRIMARY KEY (chat, chain, store)
        );
        CREATE TABLE IF NOT EXISTS sent (
            chat INTEGER, chain TEXT, store TEXT, offer TEXT, kind TEXT,
            PRIMARY KEY (chat, chain, store, offer, kind)
        );
    """)
    return db


HELP = """Добавь магазин командой /add сеть код
Сети: 5ka (Пятёрочка), magnit (Магнит).
Для «Магнита» скопируй значение shopCode из ссылки на каталог выбранного магазина.
 /stores — выбранные магазины
 /remove сеть код — убрать магазин
 /discount 40 — минимальная скидка в процентах
 /types regular card — типы акций
 /categories snacks soda sweets drinks — категории
 /settings — текущие настройки
 /help — эта справка""".replace("\n ", "\n")


def preferences(db, chat):
    row = db.execute("SELECT preferences FROM settings WHERE chat=?", (chat,)).fetchone()
    return json.loads(row[0]) if row else DEFAULT.copy()


def choices(labels):
    return ", ".join(f"{key} — {label}" for key, label in labels.items())


def handle(db, chat, message):
    parts = message.strip().split()
    if not parts:
        return None
    command = parts[0].split("@", 1)[0].lower()
    args = parts[1:]
    prefs = preferences(db, chat)
    if command in ("/start", "/help"):
        return HELP
    if command == "/settings":
        return (
            f"Порог: {prefs['threshold']}%\n"
            f"Типы: {', '.join(KINDS[key] for key in prefs['kinds'])}\n"
            f"Категории: {', '.join(CATEGORIES[key] for key in prefs['categories'])}\n"
            "Проверка каждые два часа. Напоминание за сутки до окончания акции."
        )
    if command == "/stores":
        rows = db.execute(
            "SELECT chain, store FROM subscriptions WHERE chat=? ORDER BY chain,store",
            (chat,),
        )
        return "\n".join(f"{CHAINS[chain]} · {store}" for chain, store in rows) or "Добавь магазин с помощью /add."
    if command in ("/add", "/remove"):
        if (len(args) != 2 or args[0] not in CHAINS
                or not args[1].isascii() or not args[1].replace("-", "").isalnum()
                or len(args[1]) > 50):
            return f"Пример: {command} magnit 123456"
        chain, store = args
        if command == "/add":
            try:
                catalog = get_catalog(chain, store, validate_only=True)
            except CatalogError as exc:
                return str(exc)
            db.execute("INSERT OR IGNORE INTO subscriptions VALUES (?,?,?)", (chat, chain, store))
            return f"Добавлен магазин: {CHAINS[chain]} · {catalog.address} ({store})."
        db.execute("DELETE FROM subscriptions WHERE chat=? AND chain=? AND store=?", (chat, chain, store))
        return f"Подписка на магазин {store} удалена."
    if command == "/discount":
        if len(args) != 1 or args[0] not in {str(n) for n in range(1, 101)}:
            return "Введи целый процент от 1 до 100. Пример: /discount 40"
        prefs["threshold"] = int(args[0])
    elif command in ("/types", "/categories"):
        key, labels = ("kinds", KINDS) if command == "/types" else ("categories", CATEGORIES)
        if not args or any(value not in labels for value in args):
            return f"Доступные значения: {choices(labels)}."
        prefs[key] = list(dict.fromkeys(args))
    else:
        return "Используй /help, чтобы посмотреть команды." if command.startswith("/") else None
    db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (chat, json.dumps(prefs)))
    return "Настройки сохранены. Посмотреть их можно командой /settings."


def notify(chat, chain, address, offer, event):
    heading = "Скоро закончится" if event == "reminder" else "Новая скидка"
    label = KINDS[offer.kind]
    price = f"{offer.old:.2f} ₽ → {offer.new:.2f} ₽ · скидка {offer.discount:.1f}%"
    end_label = offer.end_label or (offer.end.strftime("%d.%m.%Y") if offer.end else "")
    expiry = f"\nДо {end_label}" if end_label else ""
    caption = f"{heading}\n{offer.title}\n{price}\n{CHAINS[chain]} · {address}\n{label}{expiry}"
    if offer.image and urlsplit(offer.image).scheme == "https":
        try:
            telegram("sendPhoto", chat_id=chat, photo=offer.image, caption=caption)
            return
        except TelegramError as exc:
            if exc.code != 400:
                raise
    telegram("sendMessage", chat_id=chat, text=caption)


def scan(db):
    stores = {}
    for chat, chain, store in db.execute("SELECT chat, chain, store FROM subscriptions"):
        stores.setdefault((chain, store), []).append((chat, preferences(db, chat)))
    for (chain, store), chats in stores.items():
        try:
            catalog = get_catalog(chain, store)
        except CatalogError as exc:
            logging.warning("%s/%s: %s", chain, store, exc)
            continue
        now = datetime.now(timezone.utc)
        for offer in catalog.offers:
            if (offer.start and offer.start > now) or (offer.end and offer.end <= now):
                continue
            for chat, prefs in chats:
                if (
                    offer.category not in prefs["categories"]
                    or offer.kind not in prefs["kinds"]
                    or (offer.old - offer.new) * 100 < offer.old * Decimal(prefs["threshold"])
                ):
                    continue
                key = (chat, chain, store, offer.id)
                sent = {
                    row[0] for row in db.execute(
                        "SELECT kind FROM sent WHERE chat=? AND chain=? AND store=? AND offer=?", key
                    )
                }
                event = None
                if "new" not in sent:
                    event = "new"
                elif offer.end and offer.end - now <= REMINDER and "reminder" not in sent:
                    event = "reminder"
                if not event:
                    continue
                try:
                    notify(chat, chain, catalog.address, offer, event)
                except TelegramError as exc:
                    logging.warning("Доставка уведомления: Telegram %s", exc.code)
                    continue
                with db:
                    db.execute("INSERT INTO sent VALUES (?,?,?,?,?)", (*key, event))


def main():
    if not os.environ.get("TELEGRAM_TOKEN"):
        raise SystemExit("Задай TELEGRAM_TOKEN в переменных окружения.")
    allowed = {int(value) for value in os.environ.get("TELEGRAM_ALLOWED_IDS", "").split()}
    with open_db(os.environ.get("DATABASE_PATH", "deals.sqlite3")) as db:
        next_scan = 0
        offset = 0
        while True:
            if time.monotonic() >= next_scan:
                next_scan = time.monotonic() + INTERVAL
                scan(db)
            timeout = max(0, min(25, int(next_scan - time.monotonic())))
            try:
                updates = telegram("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message"])
                for update in updates:
                    message = update.get("message", {})
                    chat = message.get("chat", {})
                    offset = update["update_id"] + 1
                    if chat.get("type") != "private" or (allowed and chat["id"] not in allowed):
                        continue
                    with db:
                        reply = handle(db, chat["id"], message.get("text", ""))
                    if reply:
                        telegram("sendMessage", chat_id=chat["id"], text=reply)
            except TelegramError as exc:
                logging.warning("Telegram: %s", exc.code)
                time.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
