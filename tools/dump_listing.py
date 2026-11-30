"""临时诊断：看 catalog.getProductPrices 返回什么、能不能批量调用。

用法：python tools/dump_listing.py
"""
import json
import sys
import time
from urllib.parse import quote

sys.path.insert(0, ".")
from arcmon.fetch import Http, SiteClient  # noqa: E402

http = Http(0.3, 0.6)
c = SiteClient(http, "main")
ref = f"{c.base}/c/mens"


def call(path, inp):
    url = f"https://{c.host}/api/{path}?" + inp
    t = time.time()
    st, text = http.get(url, referer=ref)
    print(f"--- {path[:80]} status={st} len={len(text)} {time.time()-t:.1f}s urllen={len(url)}")
    return st, text


one = {"json": {"country": "de", "language": "en", "modelSku": "X000008485"}}
st, text = call("catalog.getProductPrices", "input=" + quote(json.dumps(one, separators=(",", ":"))))
print(text[:4000])

skus = ["X000008485", "X000008486", "X000010695"]
batch = {str(i): {"json": {"country": "de", "language": "en", "modelSku": s}} for i, s in enumerate(skus)}
st, text = call(",".join(["catalog.getProductPrices"] * len(skus)),
                "batch=1&input=" + quote(json.dumps(batch, separators=(",", ":"))))
print(text[:2500])

# 大批量：取正价站男款前 60 个 id
ids = [p["id"] for p in c.listing("mens")][:60]
batch = {str(i): {"json": {"country": "de", "language": "en", "modelSku": s}} for i, s in enumerate(ids)}
st, text = call(",".join(["catalog.getProductPrices"] * len(ids)),
                "batch=1&input=" + quote(json.dumps(batch, separators=(",", ":"))))
try:
    arr = json.loads(text)
    print("批量条数", len(arr), "示例:", json.dumps(arr[-1], ensure_ascii=False)[:600])
except Exception as e:  # noqa: BLE001
    print("解析失败", e, text[:300])

for alt in ({"json": {"country": "de", "language": "en", "modelSkus": skus}},
            {"json": {"country": "de", "language": "en", "modelSku": skus}}):
    st, text = call("catalog.getProductPrices", "input=" + quote(json.dumps(alt, separators=(",", ":"))))
    print(text[:600])
