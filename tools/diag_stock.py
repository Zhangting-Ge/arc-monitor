"""临时诊断：详情页数据的缓存情况，以及页面前端用到的 tRPC 接口名（找实时库存接口）。"""
import json
import re
import sys
import time

from curl_cffi import requests as cr

S = cr.Session(impersonate="chrome")
BASE = "https://arcteryx.com"
PDP = f"{BASE}/de/en/shop/mens/cerium-jacket-0579"


def get(url, **kw):
    r = S.get(url, timeout=25, **kw)
    return r


r = get(PDP)
html = r.text
print("PDP", r.status_code, len(html))
bid = re.search(r'"buildId":"([^"]+)"', html).group(1)
print("buildId", bid)

# 1) 数据接口缓存：连续取几次，看响应头和 Black M 的状态
data_url = f"{BASE}/catalog-pages/_next/data/{bid}/de/en/shop/mens/cerium-jacket-0579.json"
def black_m(text):
    try:
        prod = json.loads(json.loads(text)["pageProps"]["product"])
    except Exception as e:  # noqa: BLE001
        return f"parse fail {e}"
    cols = {c.get("id") or c.get("colourId"): c.get("label") for c in prod.get("colourOptions") or []}
    out = []
    for v in prod.get("variants") or []:
        lab = cols.get(v.get("colourId"), v.get("colourId"))
        if lab in ("Black", "Black Sapphire"):
            out.append(f"{lab}/{v.get('sizeId')}:{v.get('stockStatus')}")
    return " ".join(sorted(out))
hdr_keys = ["age", "cache-control", "x-cache", "x-cache-hits", "x-served-by", "date", "last-modified", "etag", "x-nextjs-cache", "surrogate-control", "x-timer"]
for i, u in enumerate([data_url, data_url, data_url + f"?t={int(time.time())}", data_url + f"?t={int(time.time())+1}"]):
    r = get(u, headers={"x-nextjs-data": "1", "referer": PDP})
    h = {k: r.headers.get(k) for k in hdr_keys if r.headers.get(k)}
    print(f"data#{i} {r.status_code}", h)
    print("   ", black_m(r.text)[:600])
    time.sleep(1)

# PDP 里内嵌的数据
m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
if m:
    nd = json.loads(m.group(1))
    print("PDP html headers:", {k: r.headers.get(k) for k in hdr_keys})
    try:
        print("PDP html black:", black_m(json.dumps(nd["props"])))
    except Exception as e:  # noqa: BLE001
        print("PDP html parse", e)

# 2) 前端 JS 里的 tRPC 过程名
srcs = sorted(set(re.findall(r'src="(/catalog-pages/_next/static/[^"]+\.js)"', html)))
print("chunks", len(srcs))
names = set()
for s in srcs[:80]:
    try:
        js = get(BASE + s).text
    except Exception:  # noqa: BLE001
        continue
    for n in re.findall(r'["\'`]((?:catalog|inventory|product|cart|stock|pdp|availability)\.[A-Za-z]{3,60})["\'`]', js):
        names.add(n)
    for n in re.findall(r'/api/([A-Za-z]+\.[A-Za-z]{3,60})', js):
        names.add(n)
print("tRPC names:", sorted(names))
