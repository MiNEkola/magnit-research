"""Area search across independent sources."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from .sources import CatalogError, FEEDS, discover, distance_km, get_catalog, normalize


STORE_LIMIT = 6
RESULT_LIMIT = 120
WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="catalog")


def find_products(query, center, radius, chains):
    directory_jobs = {
        chain: WORKERS.submit(discover, chain, center=center, radius=radius)
        for chain in chains if chain != "5ka" or os.environ.get(FEEDS[chain])
    }
    words = normalize(query).split()
    results = []
    statuses = {}
    pending = {}
    for chain in chains:
        status = statuses[chain] = {"coverage": [], "found": 0, "checked": 0,
                                    "failed": 0, "incomplete": 0, "limited": False}
        if chain not in directory_jobs:
            status["error"] = "Офлайн-каталог «Пятёрочки» ещё не подключён."
            continue
        try:
            stores = directory_jobs[chain].result()
        except CatalogError as exc:
            status["error"] = str(exc)
            continue
        status["found"] = len(stores)
        status["limited"] = len(stores) > STORE_LIMIT
        pending[chain] = stores[:STORE_LIMIT]

    jobs = []
    # Alternate chains so that a slow source doesn't wait for the other chain's whole queue.
    for index in range(STORE_LIMIT):
        for stores in pending.values():
            if index < len(stores):
                store = stores[index]
                jobs.append((store, WORKERS.submit(get_catalog, store.chain, store.code)))

    now = datetime.now(timezone.utc)
    for store, job in jobs:
        status = statuses[store.chain]
        try:
            catalog = job.result()
        except CatalogError as exc:
            status["failed"] += 1
            status.setdefault("catalog_error", str(exc))
            continue
        status["checked"] += 1
        status["incomplete"] += int(not catalog.complete)
        if catalog.coverage not in status["coverage"]:
            status["coverage"].append(catalog.coverage)
        location = catalog.store
        # A conflicting point prevents us from confirming inclusion in this area.
        if location.point and distance_km(location.point, store.point) > 0.075:
            status["incomplete"] += 1
            continue
        point = location.point
        distance = distance_km(center, point or store.point)
        if distance > radius:
            continue
        for offer in catalog.offers:
            searchable = normalize(" ".join((offer.title, offer.brand, offer.size)))
            if offer.active(now) and all(word in searchable for word in words):
                results.append({
                    "store": location.public(), "offer": offer.public(),
                    "distance_km": round(distance, 3), "updated_at": catalog.updated_at.isoformat(),
                })
    results.sort(key=lambda hit: (hit["distance_km"], float(hit["offer"]["price"]), hit["offer"]["title"]))
    response = {"results": results[:RESULT_LIMIT], "sources": statuses, "limited": len(results) > RESULT_LIMIT}
    if response["limited"]:
        response["price_results"] = sorted(results, key=lambda hit: float(hit["offer"]["price"]))[:RESULT_LIMIT]
    return response
