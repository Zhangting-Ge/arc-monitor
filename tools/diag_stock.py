"""临时诊断 2：前端 tRPC 过程名、库存相关接口，以及不同语言/页面缓存副本的新旧。"""
import json
import re
import time
from urllib.parse import quote

from curl_cffi import requests as cr

S = cr.Session(impersonate="chrome")
BASE = "https://arcteryx.com"
SLUG = "mens/cerium-jacket-0579"
HK = ["age", "cache-control", "x-cache", "date"]


def hdr(r):
    return {k: r.headers.get(k) for k in HK if r.headers.get(k)}


def stock(prod):
    cols = {c.get("id") or c.get("colourId"): c.get("label") for c in prod.get("colourOptions") or []}
    sizes = {s.get("id") or s.get("sizeId"): s.get("label") for s in prod.get("sizeOptions") or []}
    out = []
    for v in prod.get("variants") or []:
        lab = cols.get(v.get("colourId"), v.get("colourId"))
        if lab in ("Black", "Black Sapphire"):
            out.append(f"{lab}/{sizes.get(v.get('sizeId'), v.get('sizeId'))}:{v.get('stockStatus')}")
    return " ".join(sorted(out))


pages = {}
for lang in ("en", "de", "fr"):
    url = f"{BASE}/de/{lang}/shop/{SLUG}"
    r = S.get(url, timeout=25)
    pages[lang] = r.text
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
    try:
        nd = json.loads(m.group(1))
        prod = json.loads(nd["props"]["pageProps"]["product"])
        bid = nd["buildId"]
        print(f"HTML de/{lang}", r.status_code, hdr(r))
        print("    ", stock(prod))
    except Exception as e:  # noqa: BLE001
        print(f"HTML de/{lang} parse fail", r.status_code, e)
        continue
    d = S.get(f"{BASE}/catalog-pages/_next/data/{bid}/de/{lang}/shop/{SLUG}.json",
              headers={"x-nextjs-data": "1", "referer": url}, timeout=25)
    try:
        print(f"DATA de/{lang}", d.status_code, hdr(d))
        print("    ", stock(json.loads(json.loads(d.text)["pageProps"]["product"])))
    except Exception as e:  # noqa: BLE001
        print("data parse fail", e)
    time.sleep(1)

inp = quote(json.dumps({"json": {"country": "de", "language": "en", "modelSku": "X000010579"}}, separators=(",", ":")))
r = S.get(f"{BASE}/api/catalog.getProductPrices?input={inp}", timeout=25)
print("PRICES", r.status_code, hdr(r), r.text[:200])

html = pages["en"]
srcs = sorted(set(re.findall(r'src="(/[^"]+?\.js)"', html)))
print("chunks", len(srcs))
procs, urls = set(), set()
for s in srcs:
    try:
        js = S.get(BASE + s, timeout=25).text
    except Exception:  # noqa: BLE001
        continue
    for a, b in re.findall(r'\.([A-Za-z]{3,30})\.([A-Za-z]{3,50})\.(?:useQuery|useSuspenseQuery|useMutation|useInfiniteQuery|query|mutate|fetch|prefetch|ensureData)\b', js):
        procs.add(f"{a}.{b}")
    for u in re.findall(r'["\'`]([^"\'`\s]{0,80}(?:inventor|stock|availab|atp)[^"\'`\s]{0,80})["\'`]', js, re.I):
        if "/" in u or "." in u:
            urls.add(u[:160])
print("procedures:", sorted(procs))
print("stock-ish strings:", sorted(urls)[:80])
