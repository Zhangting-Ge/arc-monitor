"""临时诊断：商品页 HTML 加查询参数能否绕过 CDN 缓存。"""
import random
import time

from curl_cffi import requests as cr

S = cr.Session(impersonate="chrome")
U = "https://arcteryx.com/de/en/shop/mens/cerium-jacket-0579"
for suffix in ["", "", f"?t={random.randint(1, 10**9)}", f"?t={random.randint(1, 10**9)}",
               "?colour=Black", f"?colour=Black&_={random.randint(1, 10**9)}"]:
    r = S.get(U + suffix, timeout=25, headers={"Accept": "text/html"})
    print(f"{suffix or '(无参数)':32} {r.status_code} age={r.headers.get('age')} x-cache={r.headers.get('x-cache')} len={len(r.text)}")
    time.sleep(2)
