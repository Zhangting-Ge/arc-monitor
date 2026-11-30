"""临时诊断：打印列表接口里某个关键词的原始条目，以及同一商品 id 是否出现多次。

用法：python tools/dump_listing.py "gamma mx"
"""
import json
import sys
from collections import defaultdict

sys.path.insert(0, ".")
from arcmon.fetch import Http, SiteClient  # noqa: E402

kw = (sys.argv[1] if len(sys.argv) > 1 else "gamma mx").lower()
http = Http(0.3, 0.6)
for site in ("main", "outlet"):
    c = SiteClient(http, site)
    seen = defaultdict(list)
    for cat in ("mens", "womens", "accessories", "packs", "footwear"):
        try:
            items = c.listing(cat)
        except Exception as e:  # noqa: BLE001
            print(f"[{site}] {cat} 失败: {e}")
            continue
        for p in items:
            seen[p.get("id")].append(cat)
            name = (p.get("marketingName") or p.get("analyticsName") or "")
            if kw in name.lower():
                opts = [(o.get("label"), o.get("badges")) for o in p.get("colourOptions") or []]
                print(f"[{site}/{cat}] {p.get('id')} {name} slug={p.get('slug')} "
                      f"price={json.dumps(p.get('priceRange'))} colours={json.dumps(opts, ensure_ascii=False)}")
                extra = {k: v for k, v in p.items() if k not in ("colourOptions", "priceRange", "hoverImage")}
                print("    keys:", json.dumps(extra, ensure_ascii=False)[:800])
    dups = {k: v for k, v in seen.items() if len(v) > 1}
    same_cat = {k: v for k, v in dups.items() if len(set(v)) < len(v)}
    print(f"[{site}] 总条目 {sum(len(v) for v in seen.values())}，不同 id {len(seen)}，"
          f"跨类重复 {len(dups)}，同一类里重复 {len(same_cat)}: {list(same_cat.items())[:20]}")

    # 详情页：每个颜色的价格
    if site == "main":
        for slug in ("mens/gamma-mx-hoody-8485", "mens/gamma-mx-jacket-8486"):
            try:
                d = c.detail(slug)
            except Exception as e:  # noqa: BLE001
                print(f"  详情 {slug} 失败: {e}")
                continue
            if not d:
                print(f"  详情 {slug}: 没有")
                continue
            by = defaultdict(set)
            for v in d["variants"]:
                by[v["colour"]].add((v["price"], v["regular"]))
            print(f"  详情 {slug}: " + "; ".join(f"{k}={sorted(map(str, s))}" for k, s in sorted(by.items(), key=lambda x: str(x[0]))))
