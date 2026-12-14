"""临时诊断：打印几个商品详情页里每个颜色/尺码的库存状态。"""
import sys
from collections import defaultdict

sys.path.insert(0, ".")
from arcmon.fetch import Http, SiteClient  # noqa: E402

c = SiteClient(Http(0.5, 1.0), "main")
for slug in ["bird-head-toque", "grotto-toque-0980", "mens/cerium-hoody-0521",
             "mens/cerium-jacket-0579", "mens/cerium-vest-0531"]:
    d = c.detail(slug)
    if not d:
        print(slug, "→ 没有详情")
        continue
    by = defaultdict(list)
    for v in d["variants"]:
        by[v["colour"]].append(f"{v['size']}:{v['status']}")
    print(slug, f"变体 {len(d['variants'])} 个")
    for col, xs in by.items():
        print("   ", col, " ".join(xs))
