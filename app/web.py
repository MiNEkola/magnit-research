"""Same-origin Mini App API. Telegram is the only source of account identity."""
import hashlib
import hmac
import json
import logging
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic, time
from urllib.parse import parse_qs, parse_qsl, urlsplit

from .main import CATEGORIES, DEFAULT, preferences, open_db, save_preferences
from .search import WORKERS, find_products
from .sources import CatalogError, KINDS, NETWORKS, coordinates, discover, get_catalog, normalize, store_code


AUTH_TTL = 3600
DEFAULT_AREA = {"point": None, "radius": 5}
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
DIRECTORY = Path(__file__).with_name("static")
CSP = (
    "default-src 'self'; script-src 'self' https://telegram.org https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://tile.openstreetmap.org https://cdn.jsdelivr.net; "
    "object-src 'none'; base-uri 'none'; form-action 'none'"
)


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def telegram_user(raw, token, *, now=None):
    if not raw or len(raw) > 8192:
        raise APIError(401, "Откройте приложение из меню бота в Telegram.")
    try:
        pairs = parse_qsl(raw, strict_parsing=True, errors="strict", max_num_fields=40)
        values = dict(pairs)
        if len(pairs) != len(values):
            raise ValueError
        signature = values.pop("hash")
        if not re.fullmatch(r"[a-f0-9]{64}", signature):
            raise ValueError
        data = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        actual = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(actual, signature):
            raise ValueError
        auth_date = int(values["auth_date"])
        age = (time() if now is None else now) - auth_date
        if not -30 <= age <= AUTH_TTL:
            raise APIError(401, "Сеанс истёк. Закройте приложение и откройте его снова.")
        user_id = json.loads(values["user"])["id"]
        if type(user_id) is not int or not 0 < user_id < 2**52:
            raise ValueError
        return user_id
    except (ValueError, KeyError, TypeError):
        raise APIError(401, "Не удалось подтвердить сеанс Telegram.") from None


def require(condition, message):
    if not condition:
        raise APIError(400, message)


def area_input(data, optional_point=False):
    radius = data.get("radius")
    require(type(radius) in (float, int) and 0.1 <= radius <= 30, "Радиус должен быть от 0,1 до 30 км.")
    point = data.get("point")
    if point is None and optional_point:
        return {"point": None, "radius": radius}
    require(isinstance(point, list) and len(point) == 2, "Выберите точку на карте.")
    point = coordinates(*point)
    require(point is not None, "Координаты вне диапазона карты.")
    return {"point": point, "radius": radius}


def selected_chains(data):
    chains = data.get("chains")
    require(isinstance(chains, list) and 1 <= len(chains) <= len(NETWORKS)
            and all(isinstance(chain, str) and chain in NETWORKS for chain in chains), "Выберите хотя бы одну сеть.")
    return list(dict.fromkeys(chains))


def settings_input(data):
    cleaned = {}
    if "threshold" in data:
        value = data["threshold"]
        require(type(value) is int and 1 <= value <= 100, "Введите целый процент от 1 до 100.")
        cleaned["threshold"] = value
    for field, labels in (("categories", CATEGORIES), ("kinds", KINDS)):
        if field in data:
            value = data[field]
            require(isinstance(value, list) and len(value) <= len(labels) and all(
                isinstance(item, str) and item in labels for item in value), "Проверьте выбранные фильтры.")
            cleaned[field] = list(dict.fromkeys(value))
    if "chains" in data:
        cleaned["chains"] = selected_chains(data)
    require(bool(cleaned), "Выберите параметр для сохранения.")
    return cleaned


def save_area(db, user, area):
    db.execute("INSERT OR REPLACE INTO search_area VALUES (?,?)", (user, json.dumps(area)))


class SearchJobs:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="search")
        self.lock = Lock()
        self.pending = {}
        self.recent = {}

    def start(self, user, term, area, chains):
        with self.lock:
            now = monotonic()
            self.recent = {key: job for key, job in self.recent.items() if not job[2].done() or now - job[1] < 600}
            self.pending = {uid: key for uid, key in self.pending.items() if key in self.recent}
            old = self.recent.get(self.pending.get(user))
            if old and (not old[2].done() or now - old[1] < 2):
                raise APIError(429, "Дождитесь окончания предыдущего поиска.")
            if sum(not job[2].done() for job in self.recent.values()) >= 2:
                raise APIError(429, "Сейчас выполняются другие поиски. Повторите через несколько секунд.")
            if len(self.recent) >= 128:
                del self.recent[min(self.recent, key=lambda key: self.recent[key][1])]
            key = secrets.token_hex(16)
            job = self.pool.submit(find_products, term, area["point"], area["radius"], chains)
            self.recent[key] = (user, now, job)
            self.pending[user] = key
            return {"id": key}

    def result(self, user, key):
        with self.lock:
            job = self.recent.get(key)
        if not job or job[0] != user:
            raise APIError(404, "Поиск уже недоступен. Запустите его снова.")
        if not job[2].done():
            return {"status": "loading"}
        return {"status": "done", **job[2].result()}


class WebServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, db_path, token, allowed, polling_ready):
        self.db_path = db_path
        self.token = token
        self.allowed = allowed
        self.polling_ready = polling_ready
        self.jobs = SearchJobs()
        self.slots = BoundedSemaphore(32)
        self.rate_lock = Lock()
        self.lookup_requests = {}
        super().__init__(("0.0.0.0", port), Handler)

    def verify_lookup_rate(self, user, action):
        now = monotonic()
        key = (user, action)
        with self.rate_lock:
            self.lookup_requests = {uid: until for uid, until in self.lookup_requests.items() if until > now}
            if key in self.lookup_requests or len(self.lookup_requests) >= 20:
                raise APIError(429, "Подождите несколько секунд перед новым запросом.")
            self.lookup_requests[key] = now + 2.5

    def process_request(self, connection, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(connection)
            return
        connection.settimeout(15)
        try:
            super().process_request(connection, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, connection, address):
        try:
            super().process_request_thread(connection, address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # Paths may contain a private notification reference. Headers contain initData.
        return

    def send(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, payload):
        self.send(status, json.dumps(payload, ensure_ascii=False).encode(), "application/json")

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 8192 or self.headers.get_content_type() != "application/json":
                raise ValueError
            result = json.loads(self.rfile.read(length))
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, TimeoutError, RecursionError):
            raise APIError(400, "Проверьте параметры запроса.") from None

    def handle_request(self):
        try:
            route = urlsplit(self.path)
            if self.command in ("GET", "HEAD"):
                if route.path == "/healthz":
                    self.send_json(200, {"ok": True, "polling": self.server.polling_ready.is_set()})
                    return
                if route.path in ASSETS:
                    file, mime = ASSETS[route.path]
                    self.send(200, (DIRECTORY / file).read_bytes(), mime)
                    return
            if not route.path.startswith("/api/"):
                raise APIError(404, "Страница не найдена.")
            user = telegram_user(self.headers.get("X-Telegram-Init-Data"), self.server.token)
            if self.server.allowed and user not in self.server.allowed:
                raise APIError(403, "Этот бот недоступен для вашего аккаунта.")
            data = self.read_json() if self.command in ("POST", "PUT", "PATCH") else {}
            with closing(open_db(self.server.db_path)) as db:
                result = self.api(db, user, self.command, route, data)
            self.send_json(200, result)
        except APIError as exc:
            self.send_json(exc.status, {"error": str(exc)})
        except CatalogError as exc:
            self.send_json(503, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except Exception:
            logging.exception("Ошибка Mini App")
            self.send_json(500, {"error": "Сервис временно недоступен. Попробуйте ещё раз."})

    do_GET = do_HEAD = do_POST = do_PATCH = do_PUT = handle_request

    def api(self, db, user, method, route, data):
        params = parse_qs(route.query, max_num_fields=10)
        match method, route.path:
            case "GET", "/api/state":
                row = db.execute("SELECT area FROM search_area WHERE chat=?", (user,)).fetchone()
                prefs = DEFAULT | {"chains": list(NETWORKS)} | preferences(db, user)
                return {
                    "preferences": prefs, "area": json.loads(row[0]) if row else DEFAULT_AREA,
                    "chains": NETWORKS, "categories": CATEGORIES, "kinds": KINDS,
                    "subscriptions": [dict(chain=chain, code=code) for chain, code in db.execute(
                        "SELECT chain, store FROM subscriptions WHERE chat=? ORDER BY chain,store", (user,)
                    )],
                }
            case "PATCH", "/api/settings":
                patch = settings_input(data)
                save_preferences(db, user, patch)
                return {"preferences": {"chains": list(NETWORKS)} | preferences(db, user)}
            case "PUT", "/api/area":
                area = area_input(data, optional_point=True)
                save_area(db, user, area)
                return {"area": area}
            case "POST", "/api/stores":
                chains = selected_chains(data)
                address = data.get("query", "")
                require(isinstance(address, str) and len(address) <= 120, "Адрес слишком длинный.")
                address = normalize(address)
                if address:
                    require(len(address) >= 3, "Введите хотя бы три символа адреса.")
                    filters = {"query": address}
                else:
                    area = area_input(data)
                    filters = {"center": area["point"], "radius": area["radius"]}
                self.server.verify_lookup_rate(user, "directory")
                jobs = {chain: WORKERS.submit(discover, chain, **filters) for chain in chains}
                stores, errors = [], {}
                for chain, job in jobs.items():
                    try:
                        stores.extend(store.public() for store in job.result()[:60])
                    except CatalogError as exc:
                        errors[chain] = str(exc)
                return {"stores": stores, "errors": errors}
            case "POST", "/api/store" | "/api/subscription":
                chain, code = data.get("chain"), data.get("code")
                require(isinstance(chain, str) and chain in NETWORKS and store_code(code), "Проверьте сеть и код.")
                if route.path == "/api/store":
                    self.server.verify_lookup_rate(user, "store")
                    return get_catalog(chain, code, validate_only=True).store.public()
                subscribe = data.get("subscribe")
                require(type(subscribe) is bool, "Выберите действие для подписки.")
                if subscribe:
                    exists = db.execute(
                        "SELECT 1 FROM subscriptions WHERE chat=? AND chain=? AND store=?", (user, chain, code)
                    ).fetchone()
                    if not exists:
                        self.server.verify_lookup_rate(user, "subscribe")
                        get_catalog(chain, code, validate_only=True)
                        db.execute("INSERT OR IGNORE INTO subscriptions VALUES (?,?,?)", (user, chain, code))
                else:
                    db.execute("DELETE FROM subscriptions WHERE chat=? AND chain=? AND store=?", (user, chain, code))
                return {"subscribed": subscribe}
            case "GET", "/api/notice":
                key = params.get("token", [""])[0]
                require(bool(re.fullmatch(r"[a-f0-9]{32}", key)), "Не удалось открыть ссылку из уведомления.")
                row = db.execute("SELECT details FROM notification_maps WHERE chat=? AND token=?", (user, key)).fetchone()
                if not row:
                    raise APIError(404, "Магазин из уведомления недоступен для этого аккаунта.")
                return json.loads(row[0])
            case "POST", "/api/search":
                area = area_input(data)
                chains = selected_chains(data)
                term = data.get("query")
                require(isinstance(term, str) and 2 <= len(normalize(term)) <= 100, "Введите от 2 до 100 символов.")
                save_area(db, user, area)
                return self.server.jobs.start(user, normalize(term), area, chains)
            case "GET", "/api/search":
                return self.server.jobs.result(user, params.get("id", [""])[0])
        raise APIError(404, "Действие недоступно.")


def serve(port, database_path, token, allowed, polling_ready):
    return WebServer(port, database_path, token, allowed, polling_ready)
