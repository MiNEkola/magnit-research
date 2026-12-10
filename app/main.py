import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from .sources import CatalogError, KINDS, NETWORKS as CHAINS, get_catalog, store_code

INTERVAL = 7200
REMINDER = timedelta(hours=24)
CATEGORIES = {
    "snacks": "снеки", "soda": "газировка", "sweets": "сладости",
    "drinks": "другие безалкогольные напитки",
}
DEFAULT = {"threshold": 40, "kinds": ["regular"], "categories": list(CATEGORIES)}
FILTERS = {
    "categories": ("Категории товаров", CATEGORIES),
    "kinds": ("Типы акций", KINDS),
}


def mini_app_url():
    return os.environ.get("MINI_APP_URL", "").rstrip("/")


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
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            chat INTEGER PRIMARY KEY, preferences TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subscriptions (
            chat INTEGER NOT NULL, chain TEXT NOT NULL, store TEXT NOT NULL,
            PRIMARY KEY (chat, chain, store)
        );
        CREATE TABLE IF NOT EXISTS menu_input (
            chat INTEGER PRIMARY KEY, field TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sent (
            chat INTEGER, chain TEXT, store TEXT, offer TEXT, kind TEXT,
            PRIMARY KEY (chat, chain, store, offer, kind)
        );
        CREATE TABLE IF NOT EXISTS search_area (
            chat INTEGER PRIMARY KEY, area TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notification_maps (
            chat INTEGER NOT NULL, token TEXT NOT NULL, details TEXT NOT NULL,
            PRIMARY KEY (chat, token)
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


def save_preferences(db, chat, prefs):
    db.execute("""
        INSERT INTO settings VALUES (?,?)
        ON CONFLICT(chat) DO UPDATE SET preferences=json_patch(settings.preferences, ?)
    """, (chat, json.dumps(DEFAULT | prefs), json.dumps(prefs)))


def add_store(db, chat, chain, store):
    catalog = get_catalog(chain, store, validate_only=True)
    db.execute("INSERT OR IGNORE INTO subscriptions VALUES (?,?,?)", (chat, chain, store))
    return f"Добавлен магазин: {CHAINS[chain]} · {catalog.address} ({store})."


def remove_store(db, chat, chain, store):
    db.execute("DELETE FROM subscriptions WHERE chat=? AND chain=? AND store=?", (chat, chain, store))
    return f"Подписка на магазин {store} удалена."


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
        if len(args) != 2 or args[0] not in CHAINS or not store_code(args[1]):
            return f"Пример: {command} magnit 123456"
        chain, store = args
        if command == "/add":
            try:
                return add_store(db, chat, chain, store)
            except CatalogError as exc:
                return str(exc)
        return remove_store(db, chat, chain, store)
    if command == "/discount":
        if len(args) != 1 or args[0] not in {str(n) for n in range(1, 101)}:
            return "Введи целый процент от 1 до 100. Пример: /discount 40"
        prefs = {"threshold": int(args[0])}
    elif command in ("/types", "/categories"):
        key, labels = ("kinds", KINDS) if command == "/types" else ("categories", CATEGORIES)
        if not args or any(value not in labels for value in args):
            return f"Доступные значения: {choices(labels)}."
        prefs = {key: list(dict.fromkeys(args))}
    else:
        return "Используй /help, чтобы посмотреть команды." if command.startswith("/") else None
    save_preferences(db, chat, prefs)
    return "Настройки сохранены. Посмотреть их можно командой /settings."


def button(text, action):
    return {"text": text, "callback_data": action}


def keyboard(*rows):
    return {"inline_keyboard": list(rows)}


def app_button(label, path=""):
    return {"text": label, "web_app": {"url": f"{mini_app_url()}/{path}"}}


def menu(db, chat):
    prefs = preferences(db, chat)
    return (
        "Настройки скидок\nПроверяю магазины каждые два часа. "
        "Если у акции указана дата окончания, напомню в последние сутки.",
        keyboard(
            *([[app_button("Открыть приложение")]] if mini_app_url() else []),
            [button("Мои магазины", "stores")],
            [button(f"Порог скидки · {prefs['threshold']}%", "discount")],
            [button("Категории товаров", "categories"), button("Типы акций", "kinds")],
        ),
    )


def stores_menu(db, chat, page=0, notice=""):
    page_size = 8
    rows = db.execute(
        "SELECT chain, store FROM subscriptions WHERE chat=? ORDER BY chain,store LIMIT ? OFFSET ?",
        (chat, page_size + 1, page * page_size),
    ).fetchall()
    buttons = [
        [button(f"Убрать {CHAINS[chain]} · {store}", f"remove:{chain}:{store}")]
        for chain, store in rows[:page_size]
    ]
    navigation = []
    if page:
        navigation.append(button("←", f"stores:{page - 1}"))
    if len(rows) > page_size:
        navigation.append(button("→", f"stores:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    buttons += [[button("Добавить магазин", "chains")], [button("Главное меню", "menu")]]
    title = "Мои магазины" if rows or page else "У тебя пока нет выбранных магазинов."
    return "\n".join(filter(None, (notice, title))), keyboard(*buttons)


def filter_menu(db, chat, field):
    title, labels = FILTERS[field]
    enabled = preferences(db, chat)[field]
    rows = [
        [button(
            f"{'✅' if value in enabled else '⬜'} {label}",
            f"filter:{field}:{value}:{int(value not in enabled)}",
        )] for value, label in labels.items()
    ]
    rows.append([button("Готово", "menu")])
    hint = " Сейчас все пункты выключены." if not enabled else ""
    return f"{title}\nКнопки включают и выключают пункты.{hint}", keyboard(*rows)


def discount_menu(db, chat):
    threshold = preferences(db, chat)["threshold"]
    return (
        f"Минимальная скидка сейчас {threshold}%.",
        keyboard(
            [button(f"{value}%", f"threshold:{value}") for value in (20, 30, 40)],
            [button(f"{value}%", f"threshold:{value}") for value in (50, 60, 70)],
            [button("Свой процент", "custom"), button("Главное меню", "menu")],
        ),
    )


def chain_menu():
    return "Выбери сеть.", keyboard(
        [button(label, f"add:{chain}") for chain, label in CHAINS.items()],
        [button("Назад", "stores")],
    )


def set_input(db, chat, field):
    db.execute("INSERT OR REPLACE INTO menu_input VALUES (?,?)", (chat, field))


def clear_input(db, chat):
    db.execute("DELETE FROM menu_input WHERE chat=?", (chat,))


def add_prompt(chain, notice=""):
    rows = []
    if chain == "magnit":
        instructions = "Выбери магазин на сайте «Магнита» и пришли сюда ссылку на его каталог с shopCode или сам код."
        rows.append([{"text": "Открыть каталог «Магнита»", "url": "https://magnit.ru/promo-catalog"}])
    else:
        instructions = "Пришли код магазина из подключённого каталога розничных цен."
    rows.append([button("Отмена", "chains")])
    return "\n".join(filter(None, (notice, instructions))), keyboard(*rows)


def callback_menu(db, chat, action):
    clear_input(db, chat)
    if action == "stores":
        return stores_menu(db, chat)
    if action == "chains":
        return chain_menu()
    if action in FILTERS:
        return filter_menu(db, chat, action)
    if action == "discount":
        return discount_menu(db, chat)
    if action == "custom":
        set_input(db, chat, "threshold")
        return "Пришли целое число от 1 до 100.", keyboard([button("Отмена", "discount")])

    name, *args = action.split(":")
    prefs = preferences(db, chat)
    if name == "stores" and len(args) == 1 and re.fullmatch(r"[0-9]{1,7}", args[0]):
        return stores_menu(db, chat, int(args[0]))
    if name == "add" and len(args) == 1 and args[0] in CHAINS:
        chain = args[0]
        if chain == "5ka" and not os.environ.get("FIVEKA_FEED_URL"):
            return "Для «Пятёрочки» ещё нужно подключить каталог розничных цен.", keyboard(
                [button("Назад", "chains")]
            )
        set_input(db, chat, chain)
        return add_prompt(chain)
    if name == "remove" and len(args) == 2 and args[0] in CHAINS and store_code(args[1]):
        return stores_menu(db, chat, notice=remove_store(db, chat, *args))
    if name == "threshold" and len(args) == 1 and re.fullmatch(r"(?:[1-9][0-9]?|100)", args[0]):
        save_preferences(db, chat, {"threshold": int(args[0])})
        return discount_menu(db, chat)
    if name == "filter" and len(args) == 3:
        field, value, enabled = args
        if field in FILTERS and value in FILTERS[field][1] and enabled in ("0", "1"):
            selected = set(prefs[field])
            (selected.add if enabled == "1" else selected.discard)(value)
            save_preferences(db, chat, {field: [item for item in FILTERS[field][1] if item in selected]})
            return filter_menu(db, chat, field)
    return menu(db, chat)


def magnit_store_input(message):
    if store_code(message):
        return message
    try:
        link = urlsplit(message)
        if link.scheme == "https" and link.hostname in ("magnit.ru", "www.magnit.ru"):
            return parse_qs(link.query).get("shopCode", [""])[0]
    except ValueError:
        pass
    return ""


def message_menu(db, chat, message):
    message = message.strip()
    command = message.split(maxsplit=1)[0].split("@", 1)[0].lower() if message else ""
    if command.startswith("/"):
        clear_input(db, chat)
        if command in ("/start", "/menu"):
            return menu(db, chat)
        if command == "/stores":
            return stores_menu(db, chat)
        if command == "/discount" and message.split() == [command]:
            return discount_menu(db, chat)
        return handle(db, chat, message), keyboard([button("Главное меню", "menu")])
    if not message:
        return None
    pending = db.execute("SELECT field FROM menu_input WHERE chat=?", (chat,)).fetchone()
    if not pending:
        return menu(db, chat)
    field = pending[0]
    if field == "threshold":
        if not re.fullmatch(r"(?:[1-9][0-9]?|100)", message):
            return "Пришли целое число от 1 до 100.", keyboard([button("Отмена", "discount")])
        return callback_menu(db, chat, f"threshold:{message}")
    code = magnit_store_input(message) if field == "magnit" else message
    if not store_code(code):
        return add_prompt(field, "Не удалось распознать код магазина.")
    try:
        result = add_store(db, chat, field, code)
    except CatalogError as exc:
        return add_prompt(field, str(exc))
    clear_input(db, chat)
    return stores_menu(db, chat, notice=result)


def process_update(db, update, allowed):
    callback = update.get("callback_query")
    message = callback.get("message", {}) if callback else update.get("message", {})
    chat = message.get("chat", {})
    if chat.get("type") != "private" or (allowed and chat["id"] not in allowed):
        if callback:
            telegram("answerCallbackQuery", callback_query_id=callback["id"])
        return
    chat_id = chat["id"]
    if callback:
        telegram("answerCallbackQuery", callback_query_id=callback["id"])
        with db:
            text, markup = callback_menu(db, chat_id, callback.get("data", "menu"))
        if message.get("text") == text and message.get("reply_markup") == markup:
            return
        if callback.get("data") == "open":
            telegram("sendMessage", chat_id=chat_id, text=text, reply_markup=markup)
        else:
            telegram("editMessageText", chat_id=chat_id, message_id=message["message_id"],
                     text=text, reply_markup=markup)
        return
    with db:
        reply = message_menu(db, chat_id, message.get("text", ""))
    if reply:
        text, markup = reply
        telegram("sendMessage", chat_id=chat_id, text=text, reply_markup=markup)


def notify(chat, chain, address, offer, event, map_token=None):
    heading = "Скоро закончится" if event == "reminder" else "Новая скидка"
    label = KINDS[offer.kind]
    price = f"{offer.old:.2f} ₽ → {offer.new:.2f} ₽ · скидка {offer.discount:.1f}%"
    end_label = offer.end_label or (offer.end.strftime("%d.%m.%Y") if offer.end else "")
    expiry = f"\nДо {end_label}" if end_label else ""
    caption = f"{heading}\n{offer.title}\n{price}\n{CHAINS[chain]} · {address}\n{label}{expiry}"
    buttons = [button("Настройки", "open")]
    if map_token:
        buttons.insert(0, app_button("На карте", f"?notice={map_token}"))
    markup = keyboard(buttons)
    if offer.image and urlsplit(offer.image).scheme == "https":
        try:
            telegram("sendPhoto", chat_id=chat, photo=offer.image, caption=caption, reply_markup=markup)
            return
        except TelegramError as exc:
            if exc.code != 400:
                raise
    telegram("sendMessage", chat_id=chat, text=caption, reply_markup=markup)


def save_notification_map(db, chat, catalog, offer):
    if not mini_app_url():
        return None
    store = catalog.store
    identity = json.dumps([store.chain, store.code, offer.id], ensure_ascii=False)
    token = hashlib.sha256(identity.encode()).hexdigest()[:32]
    db.execute("INSERT OR REPLACE INTO notification_maps VALUES (?,?,?)", (
        chat, token, json.dumps({"store": store.public(), "offer": offer.public(),
                                 "updated_at": catalog.updated_at.isoformat()}),
    ))
    return token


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
            discount = offer.discount
            if discount is None or not offer.active(now) or offer.stock is False or offer.kind == "personal":
                continue
            for chat, prefs in chats:
                if (
                    offer.category not in prefs["categories"]
                    or offer.kind not in prefs["kinds"]
                    or discount < prefs["threshold"]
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
                # Claim before sending. Telegram gives sendMessage no idempotency key.
                # Keep the claim if delivery is ambiguous to avoid duplicate notices.
                claim = db.execute("INSERT OR IGNORE INTO sent VALUES (?,?,?,?,?)", (*key, event))
                if not claim.rowcount:
                    continue
                try:
                    notify(chat, chain, catalog.address, offer, event, save_notification_map(db, chat, catalog, offer))
                except TelegramError as exc:
                    logging.warning("Доставка уведомления: Telegram %s", exc.code)
                    if type(exc.code) is int and 400 <= exc.code < 500:
                        db.execute("DELETE FROM sent WHERE chat=? AND chain=? AND store=? AND offer=? AND kind=?",
                                   (*key, event))


def scan_periodically(path, stop):
    with closing(open_db(path)) as db:
        while not stop.is_set():
            started = time.monotonic()
            try:
                scan(db)
            except Exception:
                logging.exception("Проверка каталогов прервана.")
            stop.wait(max(0, started + INTERVAL - time.monotonic()))


def poll(path, allowed, ready):
    with closing(open_db(path)) as db:
        offset = 0
        while True:
            try:
                updates = telegram("getUpdates", offset=offset, timeout=25,
                                   allowed_updates=["message", "callback_query"])
                if not ready.is_set():
                    logging.info("Telegram подтвердил подключение.")
                    ready.set()
                for update in updates:
                    offset = update["update_id"] + 1
                    try:
                        process_update(db, update, allowed)
                    except TelegramError as exc:
                        logging.warning("Обновление Telegram: %s", exc.code)
            except TelegramError as exc:
                ready.clear()
                logging.warning("Telegram: %s", exc.code)
                time.sleep(5)


def main():
    from .web import serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Задай TELEGRAM_TOKEN или BOT_TOKEN в переменных окружения.")
    os.environ["TELEGRAM_TOKEN"] = token
    if mini_app_url():
        url = urlsplit(mini_app_url())
        if url.scheme != "https" or not url.hostname or url.username or url.path or url.query or url.fragment:
            raise SystemExit("MINI_APP_URL должен указывать на корень публичного HTTPS-домена.")
    data_dir = Path(os.environ.get("DATA_DIR") or ".")
    database_path = Path(os.environ.get("DATABASE_PATH") or data_dir / "deals.sqlite3")
    database_path.parent.mkdir(parents=True, exist_ok=True)
    allowed = {int(value) for value in os.environ.get("TELEGRAM_ALLOWED_IDS", "").split()}
    with closing(open_db(database_path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("ROLLBACK")
    ready, stop = Event(), Event()
    def terminate(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    with serve(int(os.environ.get("PORT") or 8080), database_path, token, allowed, ready) as server:
        Thread(target=server.serve_forever, name="web", daemon=True).start()
        Thread(target=scan_periodically, args=(database_path, stop), name="scan", daemon=True).start()
        logging.info("База SQLite открыта. HTTP слушает порт %s. Запускаю опрос Telegram.", server.server_port)
        try:
            poll(database_path, allowed, ready)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            server.shutdown()


if __name__ == "__main__":
    main()
