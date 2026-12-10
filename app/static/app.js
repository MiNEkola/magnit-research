"use strict";

const $ = (id) => document.getElementById(id);
const telegram = window.Telegram?.WebApp;
const state = {
  preferences: null, area: null, subscriptions: [],
  results: [], priceResults: null, stores: [], selection: null, selectedResult: null, mapMode: "results",
  map: null, storesLayer: null, areaLayer: null, tileShown: false, picking: false, candidate: null,
};
const money = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB" });
const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const updated = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" });
let areaWrites = Promise.resolve();
let preferenceWrites = Promise.resolve();

function node(tag, text = "", className = "") {
  const item = document.createElement(tag);
  item.textContent = text;
  if (className) item.className = className;
  return item;
}

function control(text, action, className = "secondary") {
  const button = node("button", text, className);
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

function status(id, text) {
  $(id).textContent = text;
}

async function api(path, method = "GET", data) {
  let response;
  try {
    response = await fetch("/api/" + path, {
      method,
      headers: { "X-Telegram-Init-Data": telegram.initData, "Content-Type": "application/json" },
      body: data === undefined ? undefined : JSON.stringify(data),
      cache: "no-store",
    });
  } catch {
    throw new Error("Нет связи с приложением. Повторите попытку.");
  }
  let payload;
  try {
    payload = await response.json();
  } catch {
    throw new Error("Сервер временно недоступен. Повторите попытку.");
  }
  if (!response.ok) throw new Error(payload.error || "Действие не выполнено.");
  return payload;
}

function useTheme() {
  if (!telegram?.colorScheme) return;
  document.documentElement.dataset.theme = telegram.colorScheme;
  for (const [property, name] of [
    ["--bg", "bg_color"], ["--surface", "secondary_bg_color"], ["--text", "text_color"],
    ["--muted", "hint_color"], ["--accent", "button_color"], ["--accent-text", "button_text_color"],
  ]) {
    const value = telegram.themeParams?.[name];
    if (/^#[0-9a-f]{6}$/i.test(value || "")) document.documentElement.style.setProperty(property, value);
  }
  telegram.setHeaderColor?.("#193b30");
}

function checks(id, options, enabled) {
  const labels = Object.entries(options).map(([key, text]) => {
    const label = node("label", "", "chip");
    const input = node("input");
    input.type = "checkbox";
    input.value = key;
    input.checked = enabled.includes(key);
    input.disabled = id === "kinds" && key === "personal";
    label.append(input, node("span", text));
    return label;
  });
  $(id).replaceChildren(...labels);
}

function selected(id) {
  return Array.from($(id).querySelectorAll("input:checked"), (input) => input.value);
}

function networkName(chain) {
  return state.labels.chains[chain] || chain;
}

function storeKey(store) {
  return store.chain + ":" + store.code;
}

function resultKey(hit) {
  return storeKey(hit.store) + ":" + hit.offer.id + ":" + hit.offer.size;
}

function subscribed(store) {
  return state.subscriptions.some((entry) => storeKey(entry) === storeKey(store));
}

function storeText(store) {
  return store.address || "Код магазина " + store.code;
}

function showTab(name) {
  for (const button of document.querySelectorAll("[data-tab]")) {
    const active = button.dataset.tab === name;
    $(button.dataset.tab + "-view").hidden = !active;
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name === "map") {
    ensureMap();
    state.map?.invalidateSize();
    drawArea();
  }
  if (name === "settings") renderSubscriptions();
}

function saveArea() {
  const area = { ...state.area };
  areaWrites = areaWrites.catch(() => {}).then(() => api("area", "PUT", area));
  return areaWrites;
}

function radiusValue() {
  const value = $("radius").valueAsNumber;
  if (!Number.isFinite(value) || value < 0.1 || value > 30) {
    throw new Error("Укажите радиус от 0,1 до 30 км.");
  }
  return value;
}

function renderArea() {
  $("radius").value = state.area.radius;
  status("area-label", state.area.point
    ? state.area.point.map((value) => value.toFixed(5)).join(", ") + " · " + number.format(state.area.radius) + " км"
    : "Выберите точку");
  for (const preset of document.querySelectorAll("[data-radius]")) {
    preset.setAttribute("aria-pressed", Number(preset.dataset.radius) === state.area.radius);
  }
  drawArea();
}

async function setRadius() {
  try {
    state.area.radius = radiusValue();
    renderArea();
    await saveArea();
  } catch (error) {
    status("search-status", error.message);
  }
}

async function usePoint(point) {
  state.area.point = point.map((value) => Number(value.toFixed(5)));
  renderArea();
  try {
    await saveArea();
    status("search-status", "Область сохранена. Можно искать товар.");
  } catch (error) {
    status("search-status", error.message);
  }
}

function getLocation() {
  const manager = telegram.LocationManager;
  const button = $("location");
  button.disabled = true;
  status("search-status", "Запрашиваем местоположение…");
  const failure = () => {
    button.disabled = false;
    status("search-status", "Местоположение недоступно. Укажите точку на карте.");
  };
  const success = (lat, lon) => {
    button.disabled = false;
    if (Math.abs(lat) > 85 || Math.abs(lon) > 180) return failure();
    void usePoint([lat, lon]);
    return undefined;
  };
  const browserLocation = () => {
    if (!navigator.geolocation) return failure();
    return navigator.geolocation.getCurrentPosition(
      ({ coords }) => success(coords.latitude, coords.longitude), failure, { timeout: 10000 },
    );
  };
  if (manager && telegram.isVersionAtLeast?.("8.0")) {
    manager.init(() => {
      if (!manager.isLocationAvailable) return browserLocation();
      return manager.getLocation((data) => data ? success(data.latitude, data.longitude) : failure());
    });
  } else {
    browserLocation();
  }
}

function offerInformation(container, hit) {
  const { offer } = hit;
  const price = node("div", "", "row wrap");
  price.append(node("strong", money.format(Number(offer.price)), "price"));
  if (offer.old_price !== null && Number(offer.old_price) > Number(offer.price)) {
    price.append(node("del", money.format(Number(offer.old_price))));
  } else if (offer.old_price === null) {
    price.append(node("small", "Старая цена не опубликована"));
  }
  const terms = [state.labels.kinds[offer.kind], offer.end_label && "до " + offer.end_label].filter(Boolean).join(" · ");
  if (offer.size && !offer.title.includes(offer.size)) container.append(node("p", offer.size, "muted"));
  container.append(price, node("small", terms));
  if (offer.conditions) {
    const details = node("details");
    details.append(node("summary", "Условия"), node("p", offer.conditions, "fine"));
    container.append(details);
  }
  const stock = { true: "В наличии по данным магазина", false: "Нет в наличии по данным магазина" };
  container.append(node("small", stock[String(offer.in_stock)] || "Наличие неизвестно"));
  if (hit.updated_at) container.append(node("small", "Обновлено " + updated.format(new Date(hit.updated_at))));
}

function hitCard(hit, inMap = false) {
  const card = node("li", "", "card");
  card.dataset.result = resultKey(hit);
  if (state.selectedResult === card.dataset.result) card.classList.add("selected");
  const distance = hit.distance_km == null ? "" : " · " + number.format(hit.distance_km) + " км";
  card.append(node("h3", hit.offer.title), node("p", networkName(hit.store.chain) + " · " + storeText(hit.store) + distance, "muted"));
  offerInformation(card, hit);
  card.append(control(inMap ? "Показать магазин" : "На карте", () => focusHit(hit, !inMap)));
  if (!hit.store.point) card.append(node("small", "Точные координаты магазина недоступны."));
  return card;
}

function sortedResults() {
  if ($("sort").value === "price") {
    return state.priceResults || [...state.results].sort((a, b) =>
      Number(a.offer.price) - Number(b.offer.price) || a.distance_km - b.distance_km);
  }
  return state.results;
}

function renderResults() {
  const hits = sortedResults();
  $("results").replaceChildren(...hits.map((hit) => hitCard(hit)));
  $("result-tools").hidden = hits.length === 0;
  $("results-title").textContent = "Найдено · " + hits.length;
}

function renderSources(sources) {
  const lines = Object.entries(sources).map(([chain, info]) => {
    const messages = [];
    if (info.coverage.includes("promotions")) {
      messages.push(info.coverage.includes("full") ? "часть магазинов публикует только акции" : "только акционные позиции");
    } else if (info.coverage.includes("full")) messages.push("розничный ассортимент");
    if (info.error) messages.push(info.error);
    else if (!info.found) messages.push("нет подтверждённых магазинов в выбранной области");
    else messages.push("проверено магазинов " + info.checked + " из " + info.found);
    if (info.failed) messages.push("каталог недоступен для " + info.failed + " · " + info.catalog_error);
    if (info.incomplete) messages.push("часть данных не подтверждена");
    if (info.limited) messages.push("проверяются ближайшие магазины");
    return node("li", networkName(chain) + " · " + messages.join(" · "));
  });
  $("source-status").replaceChildren(...lines);
}

async function search(event) {
  event.preventDefault();
  const button = $("search-submit");
  try {
    if (!state.area.point) throw new Error("Укажите центр поиска на карте или по геолокации.");
    const chains = selected("chains");
    if (!chains.length) throw new Error("Выберите хотя бы одну сеть.");
    state.area.radius = radiusValue();
    renderArea();
    button.disabled = true;
    state.results = [];
    state.priceResults = null;
    renderResults();
    renderSources({});
    status("search-status", "Проверяем каталоги ближайших магазинов…");
    await areaWrites.catch(() => {});
    const { id } = await api("search", "POST", { ...state.area, chains, query: $("query").value });
    const deadline = Date.now() + 180000;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 1200));
      const outcome = await api("search?id=" + id);
      if (outcome.status !== "done") continue;
      state.results = outcome.results;
      state.priceResults = outcome.price_results || null;
      state.stores = [];
      state.mapMode = "results";
      state.selection = null;
      state.selectedResult = null;
      renderSources(outcome.sources);
      renderResults();
      renderStoreCard();
      renderMapList();
      const description = state.results.length
        ? (outcome.limited ? "Показано до 120 результатов для каждой сортировки." : "")
        : "В проверенных каталогах совпадений нет. Наличие товара в магазине остаётся неизвестным.";
      status("search-status", description);
      return;
    }
    throw new Error("Каталоги отвечают слишком долго. Повторите поиск позже.");
  } catch (error) {
    status("search-status", error.message);
  } finally {
    button.disabled = false;
  }
}

function ensureMap() {
  if (state.map) return;
  if (!window.L) {
    status("map-status", "Библиотека карты не загрузилась. Переоткройте приложение. Поиск по адресу доступен.");
    return;
  }
  state.map = L.map("map", { maxBounds: [[-85, -180], [85, 180]], maxBoundsViscosity: 1 })
    .setView(state.area.point || [55.75, 37.62], state.area.point ? 13 : 4);
  state.map.attributionControl.setPrefix(false);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19, minZoom: 3, noWrap: true,
    attribution: '<a href="https://www.openstreetmap.org/copyright">© OpenStreetMap contributors</a>',
  }).on("tileerror", () => {
    if (!state.tileShown) status("map-status", "Подложка карты пока недоступна. Адреса и координаты магазинов остаются доступны.");
  }).on("tileload", () => { state.tileShown = true; }).addTo(state.map);
  state.storesLayer = L.layerGroup().addTo(state.map);
  state.areaLayer = L.layerGroup().addTo(state.map);
  state.map.on("click", (event) => {
    if (state.picking) choosePoint(event.latlng);
  });
  renderMapList();
}

function choosePoint(latlng) {
  state.candidate = [latlng.lat, latlng.lng];
  $("apply-point").hidden = false;
  status("map-status", "Подтвердите выбранную точку.");
  drawArea();
}

function drawArea() {
  if (!state.areaLayer) return;
  state.areaLayer.clearLayers();
  const point = state.picking ? state.candidate : state.area.point;
  if (!point) return;
  L.circle(point, { radius: state.area.radius * 1000, color: "#237b65", weight: 1, fillOpacity: 0.09, interactive: false })
    .addTo(state.areaLayer);
  L.circleMarker(point, { radius: 5, color: "#237b65", fillOpacity: 1, interactive: false })
    .addTo(state.areaLayer);
}

function startPicking() {
  state.picking = true;
  state.candidate = null;
  $("map").classList.add("picking");
  $("nearby").hidden = true;
  $("apply-point").hidden = true;
  showTab("map");
  status("map-status", state.map ? "Нажмите на карту или выберите точку в её центре." : "Карта недоступна. Переоткройте приложение.");
}

function finishPicking() {
  state.picking = false;
  state.candidate = null;
  $("map").classList.remove("picking");
  $("apply-point").hidden = true;
  $("nearby").hidden = false;
  drawArea();
}

function renderMapList() {
  const hits = state.mapMode === "results" ? sortedResults() : [];
  const list = state.mapMode === "directory" ? state.stores.map((store) => {
    const item = node("li", "", "card");
    item.dataset.store = storeKey(store);
    if (storeKey(state.selection?.store || {}) === item.dataset.store) item.classList.add("selected");
    item.append(node("h3", storeText(store)), node("small", networkName(store.chain)),
      control("Открыть карточку", () => focusStore(store)));
    if (!store.point) item.append(node("small", "Точные координаты недоступны."));
    return item;
  }) : hits.map((hit) => hitCard(hit, true));
  $("map-list").replaceChildren(...list);
  if (!state.storesLayer) return;
  state.storesLayer.clearLayers();
  const points = new Map(state.stores.map((store) => [storeKey(store), { store }]));
  for (const hit of hits) {
    if (!points.has(storeKey(hit.store))) points.set(storeKey(hit.store), hit);
  }
  if (state.selection) points.set(storeKey(state.selection.store), state.selection);
  for (const item of points.values()) {
    if (!item.store.point) continue;
    const active = storeKey(item.store) === storeKey(state.selection?.store || {});
    L.circleMarker(item.store.point, {
      radius: active ? 11 : 8, fillOpacity: 0.95, weight: 3, color: "#ffffff",
      fillColor: item.store.chain === "5ka" ? "#b2373b" : "#255b42",
    }).on("click", () => {
      if (state.picking) return;
      if (item.offer) focusHit(item, false, true);
      else void focusStore(item.store, true);
    }).addTo(state.storesLayer);
  }
}

function focusHit(hit, fromSearch, scroll = false) {
  if (fromSearch) {
    state.stores = [];
    state.mapMode = "results";
  }
  state.selection = hit;
  state.selectedResult = resultKey(hit);
  finishPicking();
  renderResults();
  revealStore(scroll);
}

async function focusStore(store, scroll = false) {
  state.selection = { store };
  state.selectedResult = null;
  revealStore(scroll);
  if (!store.address) {
    const chosen = state.selection;
    try {
      const confirmed = await api("store", "POST", { chain: store.chain, code: store.code });
      if (state.selection === chosen) {
        chosen.store = confirmed;
        revealStore(scroll);
      }
    } catch (error) {
      if (state.selection === chosen) status("map-status", error.message);
    }
  }
}

function revealStore(scroll) {
  showTab("map");
  const { store } = state.selection;
  renderStoreCard();
  renderMapList();
  if (store.point && state.map) state.map.setView(store.point, 16);
  if (!store.point) status("map-status", "Точные координаты этого магазина недоступны.");
  else if (state.map && state.tileShown) status("map-status", "");
  if (scroll) {
    const list = [...$("map-list").children].find((item) => item.dataset.result === state.selectedResult
      || item.dataset.store === storeKey(store));
    list?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}

function renderStoreCard() {
  const container = $("store-card");
  container.replaceChildren();
  if (!state.selection) return;
  const { store, offer } = state.selection;
  const card = node("article", "", "card selected");
  card.append(node("h3", storeText(store)), node("p", networkName(store.chain), "muted"));
  if (offer) {
    card.append(node("strong", offer.title));
    offerInformation(card, state.selection);
  }
  if (!store.point) card.append(node("small", "Точные координаты магазина недоступны."));
  card.append(subscriptionButton(store, "map-status"));
  container.append(card);
}

function subscriptionButton(store, statusId) {
  const remove = subscribed(store);
  const button = control(remove ? "Отписаться" : "Подписаться", async () => {
    button.disabled = true;
    try {
      const { subscribed: enabled } = await api("subscription", "POST", { chain: store.chain, code: store.code, subscribe: !remove });
      state.subscriptions = state.subscriptions.filter((entry) => storeKey(entry) !== storeKey(store));
      if (enabled) state.subscriptions.push(store);
      renderStoreCard();
      renderSubscriptions();
      status(statusId, enabled ? "Подписка добавлена." : "Подписка удалена.");
    } catch (error) {
      status(statusId, error.message);
    } finally {
      button.disabled = false;
    }
  }, remove ? "secondary" : "primary");
  return button;
}

function renderSubscriptions() {
  const entries = state.subscriptions.map((store) => {
    const item = node("li", "", "card");
    item.append(node("strong", networkName(store.chain) + " · " + storeText(store)));
    const buttons = node("div", "", "row wrap");
    buttons.append(control("На карте", () => void focusStore(store)), subscriptionButton(store, "settings-status"));
    item.append(buttons);
    return item;
  });
  if (!entries.length) entries.push(node("li", "Подписок пока нет. Найдите магазин на карте или по коду.", "notice"));
  $("subscriptions").replaceChildren(...entries);
}

async function lookupStores(filters) {
  const chains = selected("chains");
  if (!chains.length) return status("map-status", "Выберите сеть на вкладке поиска.");
  finishPicking();
  status("map-status", "Ищем магазины…");
  const { stores, errors } = await api("stores", "POST", { chains, ...filters });
  state.stores = stores;
  state.mapMode = "directory";
  state.selection = null;
  state.selectedResult = null;
  renderStoreCard();
  renderMapList();
  const messages = stores.length ? [] : ["Магазинов по запросу нет."];
  for (const [chain, error] of Object.entries(errors)) messages.push(networkName(chain) + " · " + error);
  status("map-status", messages.join(" "));
  const points = stores.filter((store) => store.point).map((store) => store.point);
  if (points.length && state.map) state.map.fitBounds(points, { maxZoom: 16, padding: [18, 18] });
  return undefined;
}

function savePreferences(patch) {
  preferenceWrites = preferenceWrites.catch(() => {}).then(async () => {
    const { preferences } = await api("settings", "PATCH", patch);
    state.preferences = preferences;
  });
  return preferenceWrites;
}

function bind() {
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.addEventListener("click", () => showTab(button.dataset.tab));
  }
  $("search-form").addEventListener("submit", search);
  $("sort").addEventListener("change", () => { renderResults(); renderMapList(); });
  $("radius").addEventListener("change", setRadius);
  for (const button of document.querySelectorAll("[data-radius]")) {
    button.addEventListener("click", () => {
      $("radius").value = button.dataset.radius;
      void setRadius();
    });
  }
  $("chains").addEventListener("change", async (event) => {
    const chains = selected("chains");
    if (!chains.length) {
      event.target.checked = true;
      status("search-status", "Выберите хотя бы одну сеть.");
      return;
    }
    try {
      await savePreferences({ chains });
    } catch (error) {
      status("search-status", error.message);
    }
  });
  $("location").addEventListener("click", getLocation);
  $("pick-point").addEventListener("click", startPicking);
  $("use-map-center").addEventListener("click", () => {
    if (state.map) {
      if (!state.picking) startPicking();
      choosePoint(state.map.getCenter());
    }
  });
  $("apply-point").addEventListener("click", () => {
    if (!state.candidate) return;
    void usePoint(state.candidate);
    finishPicking();
    showTab("search");
  });
  $("nearby").addEventListener("click", async () => {
    try {
      if (!state.map) throw new Error("Карта недоступна. Попробуйте поиск по адресу.");
      const { lat, lng } = state.map.getCenter();
      await lookupStores({ point: [lat, lng], radius: state.area.radius });
    } catch (error) {
      status("map-status", error.message);
    }
  });
  $("address-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await lookupStores({ query: $("address").value.trim() });
    } catch (error) {
      status("map-status", error.message);
    }
  });
  $("code-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const store = await api("store", "POST", { chain: $("code-chain").value, code: $("code").value.trim() });
      status("code-status", "");
      await focusStore(store);
    } catch (error) {
      status("code-status", error.message);
    }
  });
  $("settings-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    try {
      await savePreferences({
        threshold: $("threshold").valueAsNumber, categories: selected("categories"), kinds: selected("kinds"),
      });
      status("settings-status", "Настройки сохранены.");
    } catch (error) {
      status("settings-status", error.message);
    } finally {
      button.disabled = false;
    }
  });
}

async function start() {
  useTheme();
  telegram?.onEvent?.("themeChanged", useTheme);
  telegram?.ready?.();
  telegram?.expand?.();
  if (!telegram?.initData) {
    status("startup", "Откройте приложение кнопкой «Открыть приложение» в меню Telegram-бота.");
    return;
  }
  try {
    const initial = await api("state");
    state.labels = { chains: initial.chains, kinds: initial.kinds };
    state.preferences = initial.preferences;
    state.area = initial.area;
    state.subscriptions = initial.subscriptions;
    checks("chains", initial.chains, initial.preferences.chains);
    checks("categories", initial.categories, initial.preferences.categories);
    checks("kinds", initial.kinds, initial.preferences.kinds);
    $("threshold").value = initial.preferences.threshold;
    for (const [key, label] of Object.entries(initial.chains)) $("code-chain").add(new Option(label, key));
    renderArea();
    bind();
    $("workspace").hidden = false;
    $("startup").hidden = true;
    const token = new URLSearchParams(location.search).get("notice");
    if (token) {
      showTab("map");
      try {
        focusHit(await api("notice?token=" + encodeURIComponent(token)), true);
      } catch (error) {
        status("map-status", error.message);
      }
    }
  } catch (error) {
    status("startup", error.message);
  }
}

void start();
