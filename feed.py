"""Meta каталог (XML feed) за AutoGeorge от autogeorge.com.

Кои коли влизат: nastroiki.json (модели, от коя година, до колко км, по колко на модел).
ID на всяка кола = content_ids, който сайтът праща към Meta Pixel (ViewContent):
номерът на обявата при източника (Encar / китайския сайт), не номерът /product/N/ на сайта.

    python -X utf8 feed.py            -> autogeorge-feed.xml + otchet.txt
    python -X utf8 feed.py --proba    -> само Kia и BYD, по 3 модела (бърз тест)
"""
import argparse
import html as htmllib
import json
import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from xml.sax.saxutils import escape

BASE = "https://autogeorge.com"
HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"}
LOG = []


def log(*a):
    s = " ".join(str(x) for x in a)
    print(s, flush=True)
    LOG.append(s)


def get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            return urllib.request.urlopen(req, timeout=240).read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                log(f"  ! грешка при {url}: {e}")
                return None
            time.sleep(5 * (i + 1))


def clean(s):
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def num(s):
    d = re.sub(r"\D", "", s or "")
    return int(d) if d else None


def sp(n):
    return f"{n:,}".replace(",", " ")


def encar_image(src):
    """Снимка от Encar без воден знак, в голям размер."""
    return src.split("?")[0] + "?impolicy=widthRate&rw=1600"


def parse_cards(page, cat, origin):
    out = []
    for m in re.finditer(r'<a class="product__card" href="([^"]+)">(.*?)</a>\s*<script', page or "", re.S):
        b = m.group(2)
        info = {clean(k): clean(v) for k, v in
                re.findall(r"<p>([^<]*)</p>\s*<div class=\"dash__border\"></div>\s*<span>([^<]*)</span>", b)}
        img = htmllib.unescape((re.search(r'<img src="([^"]+)"', b) or [None, ""])[1])
        car = {
            "url": BASE + m.group(1), "cat": cat, "origin": origin,
            "name": clean((re.search(r"<h3>(.*?)</h3>", b, re.S) or [None, ""])[1]),
            "sub": clean((re.search(r"</h3>\s*<p>(.*?)</p>", b, re.S) or [None, ""])[1]),
            "price": num((re.search(r'product__price">\s*<p>(.*?)</p>', b, re.S) or [None, ""])[1]),
            "km": num(info.get("Пробег")),
            "date": info.get("Дата на първа регистрация", ""),
            "fuel": info.get("Вид гориво", ""),
            "trans": info.get("Трансмисия", ""),
            "id": None, "image": "",
        }
        # Корея: номерът на Encar е в името на снимката (.../43282446_002.jpg) -> без отваряне на страницата
        enc = re.search(r"ci\.encar\.com/.+?/(\d+)_\d+\.jpg", img)
        if enc:
            car["id"], car["image"] = enc.group(1), encar_image(img)
        out.append(car)
    return out


def details(car):
    """ID от Pixel събитието и главната снимка от страницата на колата (за Китай)."""
    h = get(car["url"])
    if not h:
        return car
    m = re.search(r'"ViewContent",\s*\{"content_ids":\["([^"]+)"\]', h)
    car["id"] = m.group(1) if m else None
    img = re.search(r'og:image" content="([^"]+)"', h)
    img = htmllib.unescape(img.group(1)) if img else ""
    if "ci.encar.com" in img:
        img = encar_image(img)
    elif "image-proxy" in img and "url=" in img:
        # Китай: проксито на сайта дава WebP; без ".webp" дава JPG (Meta иска JPG/PNG)
        inner = urllib.parse.parse_qs(urllib.parse.urlparse(img).query)["url"][0]
        inner = re.sub(r"\.webp$", "", inner)
        img = f"{BASE}/ajax/image-proxy-cached.php?url={urllib.parse.quote(inner, safe='')}"
    car["image"] = img
    return car


def list_url(cat, model, params, cfg, sort):
    q = dict(params)
    q.update({"year_from": cfg["year_from"], "mileage_to": cfg["mileage_to"], "sort": sort})
    return f"{BASE}/{cat}/{model}/?{urllib.parse.urlencode(q)}"


def skip(cfg, c):
    t = f"{c['name']} {c['sub']}".lower()
    # цели думи: „van“ не бива да хваща Hyundai „Avante“
    return any(re.search(rf"(?<![a-z]){re.escape(w.lower())}(?![a-z])", t) for w in cfg["skip_words"])


def fuel_ok(g, c):
    """Китай: само електрически и хибриди; празен списък = всички горива."""
    if not g.get("fuels"):
        return True
    f = c["fuel"].lower()
    return any(w in f for w in g["fuels"]) and not any(w in f for w in g.get("fuels_skip", []))


OPT = r'data-value="([^"]+)" data-text="([^"]+)"\s*data-code="([^"]+)"'


def brand_models(cat, code, all_brands):
    """Моделите на марката от падащото меню на страницата ѝ (без марките и числовите филтри)."""
    h = get(f"{BASE}/{cat}/{code}/?model=") or ""  # без „?model=“ корейската част не показва моделите
    return [m for _, _, m in re.findall(OPT, h) if m not in all_brands and not m.isdigit()]


def collect(cfg, proba=False):
    # 1) моделите на всяка избрана марка
    model_jobs = []
    for g in cfg["groups"]:
        all_brands = {c for _, _, c in re.findall(OPT, get(f"{BASE}/{g['catalog']}/") or "")}
        for label, codes in g["brands"].items():
            for code in codes:
                model_jobs.append((g, label, code, all_brands))
    if proba:
        model_jobs = [j for j in model_jobs if j[2] in ("kia", "byd")]
    with ThreadPoolExecutor(6) as ex:
        models = list(ex.map(lambda j: brand_models(j[0]["catalog"], j[2], j[3]), model_jobs))

    # 2) най-евтините коли от всеки модел; 3) най-новите — само за модели, които имат коли
    skip_models = set(cfg.get("exclude_models", []))
    cheap = []
    for (g, label, code, _), ms in zip(model_jobs, models):
        if not ms:
            log(f"  - {code}: не намерих модели (грешен код на марката?)")
        for m in ms[:3] if proba else ms:
            if f"{code}/{m}" not in skip_models:
                cheap.append((g, label, f"{code}/{m}", "price-asc",
                              list_url(g["catalog"], f"{code}/{m}", {}, cfg, "price-asc")))
    with ThreadPoolExecutor(8) as ex:
        cheap_pages = list(ex.map(lambda j: get(j[4]), cheap))
    newest = [(g, label, model, "id-desc", list_url(g["catalog"], model, {}, cfg, "id-desc"))
              for (g, label, model, _, _), p in zip(cheap, cheap_pages) if p and 'product__card"' in p]
    with ThreadPoolExecutor(8) as ex:
        new_pages = list(ex.map(lambda j: get(j[4]), newest))
    jobs, pages = cheap + newest, cheap_pages + new_pages
    log(f"Модели: {len(cheap)}, с коли: {len(newest)}; прочетени страници: {len(jobs)}")

    chosen, per_brand = {}, {}
    for (g, label, model, sort, _), page in zip(jobs, pages):
        n = cfg["cheapest"] if sort == "price-asc" else cfg["newest"]
        ok = [c for c in parse_cards(page, g["catalog"], g["origin"])
              if c["price"] and c["km"] is not None and not skip(cfg, c) and fuel_ok(g, c)]
        for c in ok[:n]:
            if c["url"] not in chosen:
                c["brand"] = label
                chosen[c["url"]] = c
                key = f"{g['origin']} {label}"
                per_brand[key] = per_brand.get(key, 0) + 1
    return list(chosen.values()), per_brand


def item_xml(c):
    year = (re.search(r"(\d{4})\s*$", c["date"]) or [None, ""])[1]
    title = re.sub(r"\s+", " ", f"{c['name']} {c['sub']} {year}").strip()
    title = re.sub(r"^(\S+) \1\b", r"\1", title, flags=re.I)  # „Denza Denza N7“ -> „Denza N7“
    parts = [f"{sp(c['km'])} км", c["fuel"], c["trans"]]
    desc = (f"{title}, " + ", ".join(p for p in parts if p) +
            f". Внос от {c['origin']}, цена до ключ {sp(c['price'])} €. AutoGeorge 0886 967 005")
    brand = c.get("brand") or c["name"].split(" ")[0]
    f = {
        "g:id": c["id"], "g:title": title[:150], "g:description": desc,
        "g:link": c["url"], "g:image_link": c["image"], "g:brand": brand,
        "g:condition": "used", "g:availability": "in stock",
        "g:price": f"{c['price']} EUR", "g:product_type": f"Внос от {c['origin']} > {brand}",
        "g:custom_label_0": c["origin"], "g:custom_label_1": year,
    }
    return "  <item>\n" + "".join(f"    <{k}>{escape(str(v))}</{k}>\n" for k, v in f.items()) + "  </item>\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--proba", action="store_true", help="само по 2 модела от група")
    ap.add_argument("--out", default=os.path.join(HERE, "autogeorge-feed.xml"))
    a = ap.parse_args()
    with open(os.path.join(HERE, "nastroiki.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)

    t0 = time.time()
    cars, per_model = collect(cfg, a.proba)
    need = [c for c in cars if not c["id"]]
    log(f"Избрани {len(cars)} коли; отварям {len(need)} страници за номера/снимка…")
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(details, need))

    seen, items = set(), []
    for c in cars:
        if c["id"] and c["image"] and c["id"] not in seen:
            seen.add(c["id"])
            items.append(c)
    items.sort(key=lambda c: (c["origin"], c["name"], c["price"]))

    # Защита: ако сайтът не е отговорил и колите са твърде малко, не пишем нов файл.
    # Иначе Meta ще махне всички липсващи коли от каталога.
    if not a.proba and len(items) < cfg.get("min_cars", 300):
        log(f"СПИРАМ: само {len(items)} коли (минимум {cfg.get('min_cars', 300)}). Каталогът не е обновен.")
        raise SystemExit(1)

    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<rss xmlns:g="http://base.google.com/ns/1.0" version="2.0">\n<channel>\n'
           '  <title>AutoGeorge</title>\n  <link>https://autogeorge.com</link>\n'
           '  <description>Коли за внос от Корея и Китай</description>\n'
           + "".join(item_xml(c) for c in items) + "</channel>\n</rss>\n")
    with open(a.out, "w", encoding="utf-8") as fh:
        fh.write(xml)

    by_origin = {}
    for c in items:
        by_origin[c["origin"]] = by_origin.get(c["origin"], 0) + 1
    log(f"Готово за {time.time() - t0:.0f} сек.: {len(items)} коли в каталога "
        + ", ".join(f"{k} {v}" for k, v in by_origin.items()) + f" -> {a.out}")
    log("По марки: " + ", ".join(f"{m} {n}" for m, n in sorted(per_model.items())))
    with open(os.path.join(HERE, "otchet.txt"), "w", encoding="utf-8") as fh:
        fh.write(datetime.now().strftime("%d.%m.%Y %H:%M") + "\n" + "\n".join(LOG) + "\n")


if __name__ == "__main__":
    main()
