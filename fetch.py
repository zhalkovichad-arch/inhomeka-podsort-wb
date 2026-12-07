#!/usr/bin/env python3
"""
INHOMEKA · WB: выгрузка остатков и скоростей продаж для инструмента подсорта.

Что делает:
  1. Остатки — отчёт WB «Остатки на складах» (warehouse_remains, по баркодам).
     По правилу с осени 2026 остаток WB = ТОЛЬКО «Склад WB РФ».
     Если отчёт недоступен — запасной путь через statistics /supplier/stocks.
  2. Заказы — statistics /supplier/orders за последние N дней (по умолчанию 30),
     по дням и по баркоду. FBO = warehouseType «Склад WB», FBS = «Склад продавца».
  3. Пишет snapshot.json в компактном формате, который читает страница.

Ключ: переменная из credentials.env (категории «Статистика» и «Аналитика»).
WB: INHOMEKA_WB_TOKEN (раздел INHOMEKA). МойСклад: первая переменная раздела с MOYSKLAD/MS в имени.

Запуск:
  CREDENTIALS="$(cat credentials.env)" python3 fetch.py --out ../data.json
  python3 fetch.py --env credentials.env --ms-key-var INHOMEKA_MOYSKLAD_TOKEN
"""
import argparse, json, os, re, sys, time, urllib.request, urllib.error
from collections import defaultdict
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
STAT = "https://statistics-api.wildberries.ru"
ANALYTICS = "https://seller-analytics-api.wildberries.ru"
WB_RF = "Склад WB РФ"
# служебные строки отчёта — не склады
NOT_WH = {"Всего находится на складах", "В пути до получателей", "В пути возвраты на склад WB"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def load_env(path=None):
    """Ключи — из переменной CREDENTIALS (секрет GitHub) или из файла credentials.env.
    Берётся раздел «# === INHOMEKA ===» (строки до первого заголовка тоже считаются INHOMEKA)."""
    text = os.environ.get("CREDENTIALS")
    if not text:
        text = open(path or "credentials.env", encoding="utf-8-sig").read()
    env, sec = {}, "INHOMEKA"
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"#\s*===\s*(\w+)\s*===", line)
        if m:
            sec = m.group(1).upper(); continue
        if sec != "INHOMEKA" or not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip().removeprefix("export ").strip()] = v.strip().strip('"').strip("'")
    return env


def pick_key(env, key_var):
    if not key_var and env.get("INHOMEKA_WB_TOKEN"):
        key_var = "INHOMEKA_WB_TOKEN"
    if key_var:
        if key_var not in env:
            sys.exit(f"Нет переменной {key_var} в credentials.env. Есть: {', '.join(env)}")
        return env[key_var], key_var
    cands = [k for k in env if "WB" in k.upper() and ("INHOMEKA" in k.upper() or "INHOME" in k.upper())]
    if not cands:
        sys.exit("Не нашла ключ WB INHOMEKA. Укажи --key-var. Переменные: " + ", ".join(env))
    return env[cands[0]], cands[0]


def http(method, url, key, body=None, tries=6):
    data = json.dumps(body).encode() if body is not None else None
    for i in range(tries):
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                hdr = e.headers.get("X-Ratelimit-Retry") or e.headers.get("Retry-After")
                wait = (int(float(hdr)) + 1 if hdr else 65) if e.code == 429 else 20
                log(f"  {e.code} на {url.split('?')[0]} — жду {wait} с")
                time.sleep(wait)
                continue
            raise RuntimeError(f"{e.code} {url}: {e.read()[:300]!r}")
        except urllib.error.URLError as e:
            log(f"  сеть: {e} — повтор через 15 с")
            time.sleep(15)
    raise RuntimeError(f"Не удалось получить {url}")


# ---------- остатки ----------
def stocks_via_report(key):
    q = "groupByBrand=false&groupBySubject=true&groupBySa=true&groupByNm=true&groupByBarcode=true&groupBySize=true"
    task = http("GET", f"{ANALYTICS}/api/v1/warehouse_remains?{q}", key)
    tid = (task or {}).get("data", {}).get("taskId")
    if not tid:
        raise RuntimeError(f"нет taskId: {task}")
    log(f"  отчёт об остатках создан, task {tid}")
    for _ in range(30):
        time.sleep(6)
        st = http("GET", f"{ANALYTICS}/api/v1/warehouse_remains/tasks/{tid}/status", key)
        status = (st or {}).get("data", {}).get("status")
        if status == "done":
            break
        if status in ("canceled", "purged"):
            raise RuntimeError(f"отчёт {status}")
    rows = http("GET", f"{ANALYTICS}/api/v1/warehouse_remains/tasks/{tid}/download", key) or []
    out = {}
    names = set()
    for r in rows:
        bc = str(r.get("barcode") or "").strip()
        if not bc:
            continue
        wh = {w.get("warehouseName"): w.get("quantity") or 0 for w in r.get("warehouses") or []}
        names.update(wh)
        out[bc] = {
            "w": {n: int(q) for n, q in wh.items() if n and n not in NOT_WH and q},
            "a": r.get("vendorCode") or "", "n": r.get("nmId"), "sub": r.get("subjectName") or "",
            "s": r.get("techSize") or "",
            # «Склад WB РФ» и его разбивка по округам («Склад WB РФ ЦФО» и т.д.); отдельные склады не берём
            "st": int(sum(q or 0 for n, q in wh.items() if n and (n == WB_RF or n.startswith(WB_RF + " ")))),
            "sa": int(wh.get("Всего находится на складах", 0)),
            "tc": int(wh.get("В пути до получателей", 0)),
            "fc": int(wh.get("В пути возвраты на склад WB", 0)),
        }
    if not any(n and n.startswith(WB_RF) for n in names) and rows:
        log(f"  ВНИМАНИЕ: в отчёте нет колонки «{WB_RF}». Склады: {sorted(n for n in names if n)}")
    return out


def stocks_via_statistics(key):
    rows = http("GET", f"{STAT}/api/v1/supplier/stocks?dateFrom=2019-06-20", key) or []
    out = {}
    for r in rows:
        bc = str(r.get("barcode") or "").strip()
        if not bc:
            continue
        it = out.setdefault(bc, {"a": r.get("supplierArticle") or "", "n": r.get("nmId"),
                                 "sub": r.get("subject") or "", "s": r.get("techSize") or "",
                                 "st": 0, "sa": 0, "tc": 0, "fc": 0})
        it["sa"] += int(r.get("quantity") or 0)
        if wn and r.get("quantity"):
            it.setdefault("w", {})
            it["w"][wn] = it["w"].get(wn, 0) + int(r["quantity"])
        wn = r.get("warehouseName") or ""
        if wn == WB_RF or wn.startswith(WB_RF + " "):
            it["st"] += int(r.get("quantity") or 0)
        it["tc"] += int(r.get("inWayToClient") or 0)
        it["fc"] += int(r.get("inWayFromClient") or 0)
    return out


# ---------- МойСклад: свободный остаток Томилино ----------
MS = "https://api.moysklad.ru/api/remap/1.2"


def ms_get(path, token):
    import gzip
    url = path if path.startswith("http") else MS + path
    for i in range(5):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                                   "Accept-Encoding": "gzip", "Accept": "application/json;charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503):
                time.sleep(3 + i * 3); continue
            raise RuntimeError(f"МойСклад {e.code} {url}: {e.read()[:300]!r}")
    raise RuntimeError(f"МойСклад не ответил: {url}")


def ms_all(path, token):
    rows, off = [], 0
    sep = "&" if "?" in path else "?"
    while True:
        d = ms_get(f"{path}{sep}limit=1000&offset={off}", token)
        rows += d.get("rows", [])
        if len(d.get("rows", [])) < 1000:
            return rows
        off += 1000


def tomilino_stock(token, store_word):
    stores = ms_all("/entity/store", token)
    st = [s for s in stores if store_word.lower() in (s.get("name") or "").lower()]
    if not st:
        raise RuntimeError(f"нет склада «{store_word}». Склады: {[s.get('name') for s in stores]}")
    store = st[0]
    log(f"  склад МойСклада: {store['name']}")
    href = store["meta"]["href"]
    stock = ms_all(f"/report/stock/all?filter=store={href};stockMode=all", token)
    # баркоды товаров и модификаций
    bc_of, known = {}, set()
    for ent in ("product", "variant"):
        for p in ms_all(f"/entity/{ent}", token):
            codes = [str(v) for b in p.get("barcodes") or [] for v in b.values()]
            bc_of[p["id"]] = codes
            known.update(codes)
    by_bc, by_art = {}, {}
    for r in stock:
        eid = r["meta"]["href"].split("?")[0].rstrip("/").split("/")[-1]
        free = max(0, int((r.get("stock") or 0) - (r.get("reserve") or 0)))
        for bc in bc_of.get(eid, []):
            by_bc[bc] = (eid, free)
        art = (r.get("article") or "").strip().lower()
        if art:
            by_art[art] = by_art.get(art, 0) + free
    return by_bc, by_art, store["name"], known


# ---------- поставки FBW, ещё не принятые ----------
SUP = "https://supplies-api.wildberries.ru/api/v1"
SUP_STATUS = {1: "Не запланирована", 2: "Запланирована", 3: "Отгрузка разрешена",
              4: "Идёт приёмка", 6: "Отгружена на воротах"}


def planned_supplies(key, days_back=120):
    """Поставки в статусах 1,2,3,4,6 → список поставок и {баркод: [[№ поставки, шт], ...]}.
    Для «Идёт приёмка» берётся только ещё не принятое (quantity − acceptedQuantity)."""
    today = datetime.now(MSK).date()
    body = {"dates": [{"from": (today - timedelta(days=days_back)).isoformat(), "till": today.isoformat(),
                       "type": "createDate"}], "statusIDs": list(SUP_STATUS)}
    rows, off = [], 0
    while True:
        page = http("POST", f"{SUP}/supplies?limit=1000&offset={off}", key, body) or []
        rows += page
        if len(page) < 1000:
            break
        off += 1000; time.sleep(2)
    # черновики («Не запланирована») — только созданные за последние 30 дней
    draft_from = (today - timedelta(days=30)).isoformat()
    rows = [s for s in rows if s.get("statusID") != 1 or (s.get("createDate") or "")[:10] >= draft_from]
    sups, by_bc = [], {}
    for s in rows:
        sid, pre = (s["supplyID"], False) if s.get("supplyID") else (s.get("preorderID"), True)
        if not sid:
            continue
        q = "isPreorderID=true&" if pre else ""
        wh = ""
        try:
            if s.get("statusID") != 1:
                det = http("GET", f"{SUP}/supplies/{sid}?{q}".rstrip("?&"), key) or {}
                wh = det.get("warehouseName") or ""
                time.sleep(2.1)
            gs = http("GET", f"{SUP}/supplies/{sid}/goods?{q}limit=1000", key) or []
            time.sleep(2.1)
        except Exception as e:
            log(f"  поставка {sid}: {e}"); continue
        idx, total = len(sups), 0
        for g in gs:
            left = int(g.get("quantity") or 0)
            if s.get("statusID") == 4:
                left -= int(g.get("acceptedQuantity") or 0)
            bc = str(g.get("barcode") or "").strip()
            if left > 0 and bc:
                by_bc.setdefault(bc, []).append([idx, left]); total += left
        sups.append({"id": sid, "pre": pre, "st": s.get("statusID"), "date": (s.get("supplyDate") or "")[:10],
                     "created": (s.get("createDate") or "")[:10], "wh": wh, "qty": total})
    return sups, by_bc


# ---------- заказы ----------
def fetch_orders(key, date_from):
    seen, rows, cursor = set(), [], date_from
    while True:
        part = http("GET", f"{STAT}/api/v1/supplier/orders?dateFrom={cursor}&flag=0", key) or []
        new = 0
        for r in part:
            sid = r.get("srid") or f"{r.get('gNumber')}-{r.get('barcode')}-{r.get('date')}"
            if sid in seen:
                continue
            seen.add(sid); rows.append(r); new += 1
        log(f"  заказы: +{new} (всего {len(rows)})")
        if len(part) < 60000 or new == 0:
            break
        cursor = part[-1]["lastChangeDate"]
        time.sleep(61)  # лимит statistics — 1 запрос в минуту
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=None, help="путь к credentials.env (если нет секрета CREDENTIALS)")
    ap.add_argument("--key-var", default=None)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--out", default="snapshot.json")
    ap.add_argument("--ms-key-var", default=None, help="ключ МойСклада INHOMEKA в credentials.env")
    ap.add_argument("--store", default="Томилино", help="часть названия склада в МойСкладе")
    a = ap.parse_args()

    env = load_env(a.env)
    key, var = pick_key(env, a.key_var)
    log(f"Ключ: {var}")
    today = datetime.now(MSK).date()
    # последний полный день — вчера; сегодня отдельно (неполный)
    dates = [(today - timedelta(days=i)).isoformat() for i in range(a.days, 0, -1)]
    idx = {d: i for i, d in enumerate(dates)}

    log("Остатки…")
    try:
        stock = stocks_via_report(key); src = "warehouse_remains"
    except Exception as e:
        log(f"  отчёт об остатках не вышел ({e}); беру statistics/stocks")
        stock = stocks_via_statistics(key); src = "statistics_stocks"

    log("Поставки в пути…")
    try:
        sups, plan_bc = planned_supplies(key)
        log(f"  не принятых поставок: {len(sups)}")
    except Exception as e:
        sups, plan_bc = None, {}
        log(f"  поставки не получилось: {e}")

    log("Заказы…")
    orders = fetch_orders(key, dates[0])

    items = {bc: dict(v, b=bc, o=[0] * len(dates), t=0, f=0) for bc, v in stock.items()}
    for r in orders:
        bc = str(r.get("barcode") or "").strip()
        d = (r.get("date") or "")[:10]
        if not bc:
            continue
        it = items.get(bc)
        if it is None:
            it = items[bc] = {"a": r.get("supplierArticle") or "", "n": r.get("nmId"),
                              "sub": r.get("subject") or "", "s": r.get("techSize") or "",
                              "b": bc, "st": 0, "sa": 0, "tc": 0, "fc": 0, "o": [0] * len(dates), "t": 0, "f": 0}
        if not it.get("sub") and r.get("subject"):
            it["sub"] = r["subject"]
        fbs = (r.get("warehouseType") or "") == "Склад продавца"
        if d == today.isoformat():
            if not fbs:
                it["t"] += 1
        elif d in idx:
            if fbs:
                it["f"] += 1
            else:
                it["o"][idx[d]] += 1

    # Склейка по товару (артикул WB + размер): у карточки бывает несколько баркодов,
    # и WB пишет остаток на один, а заказы на другой.
    groups = {}
    for bc, v in items.items():
        size = "" if str(v.get("s") or "") in ("", "0") else str(v["s"])
        key = (v["n"], size) if v.get("n") else ("bc", bc)
        groups.setdefault(key, []).append(v)
    merged, bc2key = {}, {}
    for key, vs in groups.items():
        m = dict(vs[0]); m["bs"] = [v["b"] for v in vs]
        if len(vs) > 1:
            for f in ("st", "sa", "tc", "fc", "t", "f"):
                m[f] = sum(v.get(f) or 0 for v in vs)
            m["o"] = [sum(x) for x in zip(*(v["o"] for v in vs))]
            w = {}
            for v in vs:
                for n, q in (v.get("w") or {}).items():
                    w[n] = w.get(n, 0) + q
            m["w"] = w
            m["sub"] = next((v["sub"] for v in vs if v.get("sub")), "")
            # основной баркод — где больше остатка, иначе где больше заказов
            m["b"] = max(vs, key=lambda v: (v.get("sa") or v.get("st") or 0, sum(v["o"])))["b"]
        for b in m["bs"]:
            bc2key[b] = key
        merged[key] = m
    items = merged
    log(f"  товаров после склейки баркодов: {len(items)}")

    for bc, lst in plan_bc.items():
        if bc in bc2key:
            items[bc2key[bc]].setdefault("pl", []).extend(lst)

    # Томилино из МойСклада
    tm_src = None
    ms_var = a.ms_key_var or os.environ.get("MS_KEY_VAR") or next(
        (k for k in env if re.search(r"MOYSKLAD|MOY_SKLAD|(^|_)MS(_|$)", k.upper())), None)
    if ms_var and env.get(ms_var):
        log(f"Томилино (МойСклад, {ms_var})…")
        try:
            by_bc, by_art, tm_src, known = tomilino_stock(env[ms_var], a.store)
            miss = 0
            for v in items.values():
                ents = {by_bc[b][0]: by_bc[b][1] for b in v["bs"] if b in by_bc}
                if ents:
                    v["tm"] = sum(ents.values())
                elif any(b in known for b in v["bs"]):
                    v["tm"] = 0
                elif (v.get("s") in ("", "0", "A", None)) and v["a"].strip().lower() in by_art:
                    v["tm"] = by_art[v["a"].strip().lower()]; v["tmArt"] = 1
                else:
                    v["tm"] = 0; v["tmMiss"] = 1; miss += 1
            log(f"  не нашла в МойСкладе: {miss} баркодов")
        except Exception as e:
            log(f"  Томилино не получилось: {e}")
    else:
        log("Ключ МойСклада INHOMEKA не найден — подсорт без учёта Томилино (укажи --ms-key-var)")

    # убрать мёртвые позиции: ни остатка, ни заказов
    rows = [v for v in items.values() if v["st"] or v.get("sa") or v["tc"] or sum(v["o"]) or v["t"] or v["f"]]
    rows.sort(key=lambda v: (v["a"], v["s"]))
    if tm_src:
        log(f"  без пары в МойСкладе среди продающихся: {sum(1 for v in rows if v.get('tmMiss') and sum(v['o']))}")
    # остатки по складам: общий список складов + у товара пары [индекс склада, шт]
    whs = sorted({n for v in rows for n in (v.get("w") or {})})
    wi = {n: i for i, n in enumerate(whs)}
    for v in rows:
        v["w"] = [[wi[n], q] for n, q in (v.get("w") or {}).items()]
    snap = {
        "whs": whs, "sups": sups,
        "cabinet": "INHOMEKA", "updatedAt": datetime.now(MSK).isoformat(timespec="minutes"),
        "stockSource": src, "tomilino": tm_src, "dates": dates, "demo": False, "items": rows,
    }
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
    log(f"Готово: {len(rows)} баркодов, заказов {len(orders)} → {a.out}")


if __name__ == "__main__":
    main()
