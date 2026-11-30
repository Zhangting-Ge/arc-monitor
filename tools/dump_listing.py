"""临时诊断：catalog.getProductPrices 能否一次查多个商品（modelSku 用逗号拼接）。"""
import json
import sys
import time
from urllib.parse import quote

sys.path.insert(0, ".")
from arcmon.fetch import Http, SiteClient  # noqa: E402

http = Http(0.3, 0.6)
for site in ("main", "outlet"):
    c = SiteClient(http, site)
    ref = f"{c.base}/c/mens"

    def call(sku: str):
        inp = {"json": {"country": "de", "language": "en", "modelSku": sku}}
        url = f"https://{c.host}/api/catalog.getProductPrices?input=" + quote(json.dumps(inp, separators=(",", ":")))
        t = time.time()
        st, text = http.get(url, referer=ref)
        print(f"--- [{site}] n={sku.count(',') + 1} status={st} len={len(text)} {time.time()-t:.1f}s urllen={len(url)}")
        try:
            return (json.loads(text)["result"]["data"]["json"]["productPrices"]) or {}
        except Exception as e:  # noqa: BLE001
            print("    解析失败", e, text[:300])
            return {}

    r = call("X000008485,X000008486,X000010695")
    print("   ", json.dumps(r)[:800])
    listing = {p["id"]: p for p in c.listing("mens")}
    ids = list(listing)
    for n in (50, 100, len(ids)):
        r = call(",".join(ids[:n]))
        print(f"    返回 {len(r)} 个")
        diff = [(k, listing[k].get("marketingName"), listing[k]["priceRange"], v) for k, v in r.items()
                if k in listing and (v.get("minDiscountPrice"), v.get("maxDiscountPrice"))
                != (listing[k]["priceRange"].get("minDiscountPrice"), listing[k]["priceRange"].get("maxDiscountPrice"))]
        print(f"    与列表价不一致 {len(diff)} 个:")
        for d in diff[:40]:
            print("     ", d[0], d[1], "列表", d[2].get("minDiscountPrice"), d[2].get("maxDiscountPrice"),
                  "→ 实际", d[3].get("minDiscountPrice"), d[3].get("maxDiscountPrice"), "原价", d[3].get("regularPrice"))
