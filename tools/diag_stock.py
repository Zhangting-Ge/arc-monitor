"""临时诊断 3：catalog.getVariantStockStatus 的调用方式和返回。"""
import json
import re
import time
from urllib.parse import quote

from curl_cffi import requests as cr

S = cr.Session(impersonate="chrome")
BASE = "https://arcteryx.com"
URL = f"{BASE}/de/en/shop/mens/cerium-jacket-0579"
HK = ["age", "cache-control", "x-cache", "date"]

html = S.get(URL, timeout=25).text
srcs = sorted(set(re.findall(r'src="(/[^"]+?\.js)"', html)))
for s in srcs:
    js = S.get(BASE + s, timeout=25).text
    for name in ("getVariantStockStatus", "getVariantPrices"):
        for m in re.finditer(name, js):
            print(f"--- {name} in {s.rsplit('/', 1)[-1]}:")
            print(js[max(0, m.start() - 700): m.end() + 500].replace("\n", " "))

# 找变体 sku 的样子
m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
nd = json.loads(m.group(1))
prod = nd["props"]["pageProps"]["product"]
prod = json.loads(prod) if isinstance(prod, str) else prod
v0 = (prod.get("variants") or [])[:2]
print("variant keys:", json.dumps(v0, ensure_ascii=False)[:800])
skus = [v.get("id") or v.get("sku") or v.get("variantSku") for v in prod.get("variants") or []]
print("skus sample:", skus[:6])


def call(inp):
    u = f"{BASE}/api/catalog.getVariantStockStatus?input=" + quote(json.dumps({"json": inp}, separators=(",", ":")))
    r = S.get(u, timeout=25, headers={"referer": URL})
    print("TRY", json.dumps(inp)[:200], "→", r.status_code, {k: r.headers.get(k) for k in HK if r.headers.get(k)})
    print("    ", r.text[:700])


tries = [
    {"country": "de", "language": "en", "modelSku": "X000010579"},
    {"country": "de", "language": "en", "skus": skus[:3]},
    {"country": "de", "language": "en", "variantSkus": skus[:3]},
    {"country": "de", "language": "en", "sku": skus[0]},
    {"country": "de", "skus": skus[:3]},
]
for t in tries:
    call(t)
    time.sleep(1)
