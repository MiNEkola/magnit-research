import hashlib
import hmac
import json
import sqlite3
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, urlopen
from unittest.mock import patch

from app import main, sources
from app.web import serve


TOKEN = "fixture-test-token"
POINT = [45.067, 38.973]
CODE = "fixture-001"
NOW = datetime.now(timezone.utc)
OFFER = {
    "id": "test-offer", "title": "Печенье Ёлочка", "brand": "Пример",
    "size": "100 г", "price": "90.50", "old_price": "200",
    "category": "sweets", "kind": "regular", "ends_at": (NOW + timedelta(hours=12)).isoformat(),
}


def sign(user, *, age=0, **extra):
    fields = {"user": json.dumps({"id": user}), "auth_date": str(int(time.time()) - age), **extra}
    data = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def fixture_catalog(store=CODE, chain="magnit"):
    return sources.Catalog(
        sources.Store(chain, store, "Проверочный адрес", tuple(POINT)),
        [sources.make_offer(OFFER)], "full",
    )


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "existing.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE settings(chat INTEGER PRIMARY KEY, preferences TEXT NOT NULL);
                CREATE TABLE subscriptions(chat INTEGER NOT NULL, chain TEXT NOT NULL, store TEXT NOT NULL,
                                           PRIMARY KEY(chat, chain, store));
                CREATE TABLE sent(chat INTEGER, chain TEXT, store TEXT, offer TEXT, kind TEXT,
                                  PRIMARY KEY(chat, chain, store, offer, kind));
                INSERT INTO settings VALUES (101, '{"threshold":35,"kinds":["regular"],"categories":["sweets"]}');
                INSERT INTO subscriptions VALUES (101, 'magnit', 'fixture-001');
                INSERT INTO sent VALUES (101, 'magnit', 'fixture-001', 'before-upgrade', 'new');
            """)
        with closing(main.open_db(self.path)):
            pass
        self.server = serve(0, self.path, TOKEN, set(), Event())
        worker = Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def api(self, path, *, user=101, credentials=None, method="GET", data=None):
        headers = {"Content-Type": "application/json", "X-Telegram-Init-Data": credentials or sign(user)}
        request = Request(self.base + path, headers=headers,
                          method=method, data=json.dumps(data).encode() if data is not None else None)
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def test_auth_and_allowlist(self):
        for credentials in (sign(101, age=3700), sign(101).replace("101", "102"), sign(101) + "&user=1"):
            with self.assertRaises(HTTPError) as error:
                self.api("/api/state", credentials=credentials)
            self.assertEqual(error.exception.code, 401)
        self.assertEqual(self.api("/api/state", credentials=sign(101, signature="third-party"))["preferences"]["threshold"], 35)
        self.server.allowed = {101}
        with self.assertRaises(HTTPError) as error:
            self.api("/api/state", user=102)
        self.assertEqual(error.exception.code, 403)

    def test_existing_database_shared_settings_and_user_isolation(self):
        first = self.api("/api/state")
        self.assertEqual(first["subscriptions"], [{"chain": "magnit", "code": CODE}])
        self.assertEqual(first["preferences"]["threshold"], 35)
        self.api("/api/settings", method="PATCH", data={"threshold": 70, "user": 102})
        self.assertEqual(self.api("/api/state", user=102)["preferences"]["threshold"], 40)
        with closing(main.open_db(self.path)) as db:
            self.assertEqual(main.preferences(db, 101)["threshold"], 70)
            self.assertEqual(db.execute("SELECT offer FROM sent WHERE chat=101").fetchone()[0], "before-upgrade")
            main.handle(db, 101, "/types regular card")
        self.assertEqual(self.api("/api/state")["preferences"]["kinds"], ["regular", "card"])
        with patch("app.web.get_catalog", return_value=fixture_catalog()):
            subscription = {"chain": "magnit", "code": CODE, "subscribe": True}
            self.api("/api/subscription", user=102, method="POST", data=subscription)
            subscription["subscribe"] = False
            self.api("/api/subscription", user=102, method="POST", data=subscription)
        self.assertEqual(self.api("/api/state")["subscriptions"], first["subscriptions"])
        self.assertEqual(self.api("/api/state", user=102)["subscriptions"], [])

    def test_search_radius_packages_partial_network_and_stock(self):
        close = fixture_catalog()
        close.offers.append(sources.make_offer({**OFFER, "id": "test-small", "size": "50 г", "in_stock": False}))
        distant = sources.Store("magnit", "fixture-002", "Второй проверочный адрес", (45.09, 38.973))
        far = sources.Catalog(distant, [sources.make_offer(OFFER)], "promotions")

        def discover(chain, *, center, radius):
            if chain == "5ka":
                raise sources.CatalogError("Источник ответил HTTP 403.")
            return [close.store, distant] if radius > 2.6 else [close.store]

        with patch.dict("os.environ", {"FIVEKA_FEED_URL": "https://example.invalid/{store}"}), \
                patch("app.search.discover", side_effect=discover), \
                patch("app.search.get_catalog", side_effect=lambda _, code: close if code == CODE else far):
            self.api("/api/area", method="PUT", data={"point": POINT, "radius": 4})
            self.assertEqual(self.api("/api/state")["area"], {"point": POINT, "radius": 4})
            self.assertIsNone(self.api("/api/state", user=102)["area"]["point"])
            payload = {"query": "  ЕЛОЧ  ПРимер ", "point": POINT, "radius": 1.1, "chains": ["magnit", "5ka"]}
            answer = self.search(payload)
            self.assertEqual(answer["sources"]["magnit"]["found"], 1)
            self.assertIn("403", answer["sources"]["5ka"]["error"])
            self.assertEqual({hit["offer"]["size"] for hit in answer["results"]}, {"50 г", "100 г"})
            self.assertEqual({hit["offer"]["in_stock"] for hit in answer["results"]}, {None, False})
            self.assertEqual(self.api("/api/state")["area"]["radius"], 1.1)
            self.assertEqual(len(self.search({**payload, "radius": 4}, user=103)["results"]), 3)

    def search(self, payload, user=101):
        key = self.api("/api/search", user=user, method="POST", data=payload)["id"]
        with self.assertRaises(HTTPError) as error:
            self.api("/api/search?id=" + key, user=102)
        self.assertEqual(error.exception.code, 404)
        for _ in range(40):
            answer = self.api("/api/search?id=" + key, user=user)
            if answer["status"] == "done":
                return answer
            time.sleep(0.01)
        self.fail("Background search did not complete")

    def test_notifications_map_and_restart_deduplication(self):
        with patch.dict("os.environ", {"MINI_APP_URL": "https://mini.example.invalid"}), \
                patch("app.main.get_catalog", return_value=fixture_catalog()), patch("app.main.telegram") as send:
            for _ in range(3):
                with closing(main.open_db(self.path)) as db:
                    main.scan(db)
        self.assertEqual([call.args[0] for call in send.call_args_list], ["sendMessage", "sendMessage"])
        first, second = [call.kwargs for call in send.call_args_list]
        self.assertIn("Новая скидка", first["text"])
        self.assertIn("Скоро закончится", second["text"])
        web_url = first["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        token = dict(parse_qsl(urlsplit(web_url).query))["notice"]
        details = self.api("/api/notice?token=" + token)
        self.assertEqual(details["store"]["point"], POINT)
        self.assertEqual(details["offer"]["price"], OFFER["price"])
        with self.assertRaises(HTTPError) as error:
            self.api("/api/notice?token=" + token, user=102)
        self.assertEqual(error.exception.code, 404)

    def test_timeout_deduplication_and_unknown_old_price(self):
        catalog = fixture_catalog()
        catalog.offers.append(sources.make_offer({**OFFER, "id": "no-old", "old_price": None}))
        with patch("app.main.get_catalog", return_value=catalog), \
                patch("app.main.telegram", side_effect=main.TelegramError(None)) as send:
            for _ in range(3):
                with closing(main.open_db(self.path)) as db:
                    main.scan(db)
                    claimed = list(db.execute("SELECT offer FROM sent WHERE offer != 'before-upgrade'"))
        self.assertEqual(send.call_count, 2)
        self.assertEqual(claimed, [("test-offer",), ("test-offer",)])

    def test_retail_feed_only_and_compatibility(self):
        document = {
            "store": CODE, "chain": "5ka", "channel": "in_store",
            "address": "Проверочный адрес", "lat": POINT[0], "lon": POINT[1],
            "offers": [OFFER, {**OFFER, "id": "delivery", "channel": "delivery"},
                       {**OFFER, "id": "private", "kind": "personal"},
                       {**OFFER, "id": "retail", "old_price": None, "in_stock": True}],
        }
        with patch("app.sources.fetch", return_value=json.dumps(document)):
            actual = sources.feed_catalog("https://example.invalid/{store}", "5ka", CODE, False)
            self.assertEqual(actual.store.point, tuple(POINT))
            self.assertEqual(actual.coverage, "promotions")
            self.assertEqual([offer.id for offer in actual.offers], ["test-offer", "retail"])
            self.assertIsNone(actual.offers[1].old)
            self.assertTrue(actual.offers[1].stock)
            with self.assertRaises(sources.CatalogError):
                sources.feed_catalog("https://example.invalid/{store}", "5ka", "other", False)

    def test_health_and_assets(self):
        self.assertEqual(self.api("/healthz"), {"ok": True, "polling": False})
        with urlopen(self.base + "/") as response:
            self.assertIn(b"/app.js", response.read())
        with self.assertRaises(HTTPError) as error:
            urlopen(self.base + "/api/state")
        self.assertEqual(error.exception.code, 401)


if __name__ == "__main__":
    unittest.main()
