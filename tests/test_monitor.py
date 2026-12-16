"""用真实抓到的接口数据（tests/fixtures/capture.json）模拟多次运行，检查对比和推送逻辑。

运行：python -m pytest tests -q   （或 python tests/test_monitor.py）
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from arcmon.config import load_config  # noqa: E402
from arcmon.monitor import digest, run  # noqa: E402
from arcmon.notify import Bark  # noqa: E402
from arcmon.state import State  # noqa: E402

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "capture.json"), encoding="utf-8"))
BUILD = FIX["buildId"]
SIZES = ["XS", "S", "M", "L", "XL"]


class FakeSite:
    """把抓到的真实数据当成"网站"，可以随意修改来模拟上新、降价、补货。"""

    def __init__(self):
        self.plp = {}  # host|cat -> list of raw items
        for k, pages in FIX["plp"].items():
            self.plp[k] = [copy.deepcopy(x) for p in pages for x in p["productList"]]
        self.pdp_raw = {k: json.loads(v["pageProps"]["product"]) for k, v in FIX["pdp"].items()}
        self.stock_override = {}  # (host, slug, colour, size) -> status
        self.blocked = set()
        self.requests = []
        self.banner = "Just landed"
        self.data_age = 0       # 详情数据接口返回的 Age（CDN 缓存秒数）
        self.colour_price = {}  # (host, slug, colour) -> 详情页里这个颜色的折后价
        self.real_price = {}  # (host, id) -> {"regularPrice", "minDiscountPrice", "maxDiscountPrice"}；不设就和列表一致

    # ---- 模拟修改 ----
    def find(self, host, slug):
        for k, items in self.plp.items():
            if k.startswith(host + "|"):
                for x in items:
                    if x["slug"] == slug:
                        return x
        raise KeyError(slug)

    def remove(self, host, slug):
        for k in self.plp:
            if k.startswith(host + "|"):
                self.plp[k] = [x for x in self.plp[k] if x["slug"] != slug]

    def add_copy(self, host, cat, src_slug, new_id, new_slug, name, price=None):
        x = copy.deepcopy(self.find(host, src_slug))
        x.update(id=new_id, slug=new_slug, marketingName=name, analyticsName=name)
        if price:
            x["priceRange"].update(minDiscountPrice=price, maxDiscountPrice=price)
        self.plp[f"{host}|{cat}/"].insert(0, x)

    def set_price(self, host, slug, price):
        for k, items in self.plp.items():
            if k.startswith(host + "|"):
                for x in items:
                    if x["slug"] == slug:
                        x["priceRange"].update(minDiscountPrice=price, maxDiscountPrice=price)

    # ---- 模拟 HTTP ----
    def _product(self, host, slug):
        key = f"{host}|{slug}"
        if key in self.pdp_raw:
            p = copy.deepcopy(self.pdp_raw[key])
        else:
            x = self.find(host, slug)
            cols = [c["label"] for c in x["colourOptions"]]
            pr = x["priceRange"]
            name = x["marketingName"]
            if any(w in name for w in ("Shoe", "Boot")):
                sizes = ["41 1/3", "42", "42 2/3", "43 1/3"]          # 鞋码
            elif any(w in name for w in ("Hat", "Cap", "Toque", "Beanie", "Glove")):
                sizes = ["SM", "LXL"]
            elif any(w in name for w in ("Backpack", "Pack", "Bag")):
                sizes = []                                            # 均码
            else:
                sizes = SIZES
            p = {"id": x["id"], "marketingName": name, "slug": slug,
                 "mainImage": {"url": "https://img/x.jpg"},
                 "colourOptions": [{"id": str(i), "label": c} for i, c in enumerate(cols)],
                 "sizeOptions": {"options": [{"label": s, "value": s} for s in sizes]},
                 "variants": []}
            for i, c in enumerate(cols):
                for s in (sizes or [None]):
                    h = int(hashlib.md5(f"{slug}{c}{s}".encode()).hexdigest(), 16) % 3
                    p["variants"].append({"colourId": str(i), "sizeId": s,
                                          "stockStatus": ["InStock", "LowStock", "OutOfStock"][h],
                                          "price": pr["regularPrice"],
                                          "discountPrice": self.colour_price.get((host, slug, c),
                                                                                 pr["minDiscountPrice"])})
        cmap = {str(c["id"]): c["label"] for c in p["colourOptions"]}
        smap = {str(o["value"]): o["label"] for o in p["sizeOptions"]["options"]}
        for v in p["variants"]:
            k = (host, slug, cmap[str(v["colourId"])], smap.get(str(v["sizeId"])) if v["sizeId"] else None)
            if k in self.stock_override:
                v["stockStatus"] = self.stock_override[k]
        return p

    def get(self, url, *, html=False, referer=None, fast=False):
        self.requests.append(url)
        self.last_headers = {"age": str(self.data_age)} if "/_next/data/" in url else {}
        u = urlparse(url)
        host = u.netloc
        if host in self.blocked:
            return 403, "<html>blocked</html>"
        if u.path == "/api/catalog.getProductListingPage":
            inp = json.loads(parse_qs(u.query)["input"][0])["json"]
            items = self.plp.get(f"{host}|{inp['slug']}", [])
            off, lim = inp["offset"], inp["limit"]
            page = items[off:off + lim]
            body = {"result": {"data": {"json": {"productList": page, "pagination": {
                "hasMore": off + lim < len(items), "limit": lim, "offset": off, "totalCount": len(items)}}}}}
            return 200, json.dumps(body)
        if u.path == "/api/catalog.getProductPrices":
            sku = json.loads(parse_qs(u.query)["input"][0])["json"]["modelSku"]
            pr = self.real_price.get((host, sku))
            if pr is None:
                for k, items in self.plp.items():
                    if k.startswith(host + "|"):
                        pr = next((x["priceRange"] for x in items if x["id"] == sku), None)
                        if pr:
                            break
            if pr is None:
                return 404, json.dumps({"error": {"json": {"message": f"Product {sku} not found."}}})
            return 200, json.dumps({"result": {"data": {"json": {"productPrices": {sku: pr}}}}})
        if "/_next/data/" in u.path:
            bid = u.path.split("/_next/data/")[1].split("/")[0]
            if bid != BUILD:
                return 404, "not found"
            slug = unquote(u.path.split("/shop/", 1)[1][:-len(".json")])
            try:
                prod = self._product(host, slug)
            except KeyError:
                return 404, "not found"
            return 200, json.dumps({"pageProps": {"product": json.dumps(prod)}})
        if html and u.path.rstrip("/") == "/de/en":
            nd = {"buildId": "HOME", "props": {"pageProps": {
                "heroBanner": {"eyebrow": None, "title": self.banner, "description": None},
                "navigationData": [{"promoMessage": {"content": [{"children": [
                    {"text": "Free Shipping | Free "}, {"text": "Returns"}]}]}}]}}}
            return 200, f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></html>'
        if html:
            return 200, f'<html><script id="__NEXT_DATA__">{{"buildId":"{BUILD}"}}</script></html>'
        return 404, ""


CONFIG = """
sites: [main, outlet]
max_detail_pages: 40
subscribers:
  - name: 我
    admin: true
    feed:
      new_products: [outlet, main]
      new_colours: [main]
      price_drops: [outlet, main]
      back_in_catalog: [outlet]
      promo: [outlet, main]
      banner: [outlet]
      gender: mens
      sizes: [M]
    watch:
      - name: 奥莱 Beta 外套 M
        site: outlet
        keywords: [beta, jacket]
        gender: mens
        sizes: [M]
        max_price: 450
      - name: Gamma MX 黑色 M
        url: https://arcteryx.com/de/en/shop/mens/gamma-mx-hoody-8485
        colours: [Black]
        sizes: [M]
  - name: 朋友A
    daily_digest: false
    feed:
      new_products: [outlet]
      gender: womens
    watch:
      - name: Atom 女款 S
        site: outlet
        keywords: [atom]
        gender: womens
        sizes: [S]
"""


def _setup():
    d = tempfile.mkdtemp()
    cfg_path = os.path.join(d, "config.yaml")
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(CONFIG)
    os.environ.pop("MONITOR_CONFIG", None)
    return load_config(cfg_path), os.path.join(d, "state")


def _titles(bark, who=None):
    return [p.title for n, p in bark.sent if who is None or n == who]


def test_full_cycle():
    cfg, sdir = _setup()
    site = FakeSite()
    t0 = datetime(2026, 11, 20, 10, 3, tzinfo=timezone.utc)

    # ---- 第 1 次：建立基线 ----
    b1 = Bark(dry_run=True)
    s1 = run(cfg, State(sdir), site, b1, now=t0)
    assert s1["sites"] == {"main": 405, "outlet": 173}, s1
    assert s1["events"] == 0
    assert "始祖鸟监控已启动" in _titles(b1, "我") and "始祖鸟监控已启动" in _titles(b1, "朋友A")
    assert "📋 关注清单已生效" in _titles(b1, "我")
    assert "📋 关注清单已生效" in _titles(b1, "朋友A")
    assert not any("补货" in t or "上新" in t for t in _titles(b1))
    assert os.path.exists(os.path.join(sdir, "catalog_main.json"))

    # ---- 第 2 次：没变化 → 不推送、状态文件不变 ----
    b2 = Bark(dry_run=True)
    s2 = run(cfg, State(sdir), site, b2, now=t0 + timedelta(minutes=10))
    assert s2["events"] == 0 and b2.sent == [], [p.title for _, p in b2.sent]
    assert s2["changed_files"] == [], s2["changed_files"]

    # ---- 第 3 次：模拟各种变化 ----
    O, M = "outlet.arcteryx.com", "arcteryx.com"
    site.add_copy(O, "mens", "mens/beta-jacket-0511", "X999000001", "mens/beta-lt-jacket-9990",
                  "Beta LT Jacket Men's", price=320)                          # 奥莱上新，且符合 Beta 规则
    site.set_price(O, "mens/squamish-hoody-0276", 120)                        # 奥莱再降价 140 -> 120
    site.set_price(M, "mens/atom-hoody-9556", 196)                            # 正价站打折
    site.find(M, "mens/beta-jacket-0868")["colourOptions"].append(
        {"label": "Test Green", "badges": [{"code": "newcolour"}], "selected": False})  # 新配色
    site.remove(O, "mens/alpha-jacket-9898")                                  # 奥莱下架
    site.add_copy(O, "womens", "womens/atom-hoody-9452", "X999000002", "womens/atom-lt-hoody-9991",
                  "Atom LT Hoody Women's", price=150)                         # 女款上新（朋友A）
    # Gamma MX 黑色 M：先看现在什么状态，然后翻转成有货 / 无货
    gm = site._product(M, "mens/gamma-mx-hoody-8485")
    black = [c["label"] for c in gm["colourOptions"] if c["label"] == "Black"][0]
    site.stock_override[(M, "mens/gamma-mx-hoody-8485", black, "M")] = "OutOfStock"   # 先卖空

    b3 = Bark(dry_run=True)
    run(cfg, State(sdir), site, b3, now=t0 + timedelta(minutes=20))
    me = _titles(b3, "我")
    friend = _titles(b3, "朋友A")
    print("\n我 收到：", me, "\n朋友A 收到：", friend)
    types = [json.loads(ln)["type"] for ln in open(os.path.join(sdir, "events.jsonl"), encoding="utf-8")]
    assert {"new_product", "price_drop", "new_colour"} <= set(types), types
    assert "removed" not in types                      # 只少了一次，先不算下架
    # 新上架的 Beta LT 有 M 码 → 我收到「新上架符合条件」（并且不会在上新汇总里重复）
    beta_lt_avail = any(v["stockStatus"] != "OutOfStock" and v["sizeId"] == "M"
                        for v in site._product(O, "mens/beta-lt-jacket-9990")["variants"])
    if beta_lt_avail:
        assert any("新上架符合条件" in t for t in me), me
    feed_bodies = "\n".join(p.body for n, p in b3.sent if n == "我" and "：" in p.title)
    assert "Squamish Hoody Men's €140→€120" in feed_bodies, feed_bodies
    assert "Atom Hoody Men's €280→€196（7折，原价€280）" in feed_bodies, feed_bodies
    assert "Squamish Hoody Men's €140→€120（6折，原价€200）" in feed_bodies, feed_bodies
    assert "M码" in feed_bodies, feed_bodies
    assert "新配色：Test Green" in feed_bodies
    assert "Atom LT Hoody" not in feed_bodies          # 我只看男款
    assert not any("Gamma MX" in (p.subtitle or "") for n, p in b3.sent)   # 卖空只进日报，不推送
    assert any(t.startswith("奥莱：上新") for t in friend), friend
    assert not any("正价站" in t for t in friend)    # 朋友只订了奥莱

    # ---- 第 4 次：Gamma MX 补货；下架的商品连续第二次不在列表，仍不算下架 ----
    site.stock_override[(M, "mens/gamma-mx-hoody-8485", black, "M")] = "LowStock"     # 补货（少量）
    b4 = Bark(dry_run=True)
    run(cfg, State(sdir), site, b4, now=t0 + timedelta(minutes=30))
    types = [json.loads(ln)["type"] for ln in open(os.path.join(sdir, "events.jsonl"), encoding="utf-8")]
    assert "removed" not in types, types
    restock = [p for n, p in b4.sent if n == "我" and "补货了" in p.title]
    assert restock and restock[0].subtitle == "Gamma MX Hoody Men's", [p.title for _, p in b4.sent]
    assert restock[0].level == "timeSensitive" and "M（Black） 有货了（库存紧张）" in restock[0].body, restock[0].body
    assert restock[0].url.startswith("https://arcteryx.com/de/en/shop/mens/gamma-mx-hoody-8485?colour=")

    # ---- 第 5 次：连续第三次不在列表 → 确认下架 ----
    run(cfg, State(sdir), site, Bark(dry_run=True), now=t0 + timedelta(minutes=40))
    types = [json.loads(ln)["type"] for ln in open(os.path.join(sdir, "events.jsonl"), encoding="utf-8")]
    assert "removed" in types, types

    # ---- 8 小时后：下架的商品重新上架 → 推送 ----
    alpha = copy.deepcopy(
        [x for p in FIX["plp"][f"{O}|mens/"] for x in p["productList"] if x["slug"] == "mens/alpha-jacket-9898"][0])
    site.plp[f"{O}|mens/"].append(alpha)
    T = t0 + timedelta(hours=8)
    b5 = Bark(dry_run=True)
    run(cfg, State(sdir), site, b5, now=T)
    assert any("重新上架" in p.body for n, p in b5.sent if n == "我"), [p.body for _, p in b5.sent]

    # ---- 被拦截：连续 3 次失败才提醒一次，恢复后再提醒一次；故障期间状态文件不再变化 ----
    site.blocked.add(M)
    alerts = []
    for i in range(5):
        b = Bark(dry_run=True)
        r = run(cfg, State(sdir), site, b, now=T + timedelta(minutes=10 + i * 10))
        assert "main" in r["failures"]
        alerts += [p.body for n, p in b.sent if "系统" in p.title]
        if i >= 3:
            assert r["changed_files"] == [], r["changed_files"]
    assert len(alerts) == 1 and "正价站已连续 3 次" in alerts[0], alerts
    site.blocked.clear()
    b = Bark(dry_run=True)
    run(cfg, State(sdir), site, b, now=T + timedelta(minutes=60))
    assert any("恢复正常" in p.body for _, p in b.sent)
    # 失败期间正价站没有被误判成"全部下架"
    b = Bark(dry_run=True)
    r = run(cfg, State(sdir), site, b, now=T + timedelta(minutes=70))
    assert r["events"] == 0, r

    # ---- 每日汇总 ----
    b6 = Bark(dry_run=True)
    n = digest(cfg, State(sdir), b6, now=t0 + timedelta(hours=10))
    assert n == 1  # 朋友A 关了日报
    body = b6.sent[0][1].body
    print("\n日报：\n" + body)
    assert "奥莱：" in body and "正价站：" in body and "你的关注" in body


def test_build_id_refresh():
    """网站重新部署导致 buildId 变化时，能自动拿新的。"""
    cfg, sdir = _setup()
    site = FakeSite()
    st = State(sdir)
    st.meta["build_id"] = {"main": "OLD", "outlet": "OLD"}
    st.save()
    b = Bark(dry_run=True)
    run(cfg, State(sdir), site, b, now=datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert State(sdir).meta["build_id"]["outlet"] == BUILD


def test_detail_budget_rotation():
    """关注的商品超过 max_detail_pages 时分批检查，初始清单等全部检查完才发。"""
    cfg, sdir = _setup()
    cfg.max_detail_pages = 3
    site = FakeSite()
    t0 = datetime(2026, 11, 20, tzinfo=timezone.utc)
    sent_initial = []
    for i in range(8):
        b = Bark(dry_run=True)
        run(cfg, State(sdir), site, b, now=t0 + timedelta(minutes=10 * i))
        sent_initial += [n for n, p in b.sent if p.title == "📋 关注清单已生效"]
        n_details = sum("/_next/data/" in u for u in site.requests)
        site.requests.clear()
        assert n_details <= 3 + 1, n_details
    assert sent_initial.count("我") == 1 and sent_initial.count("朋友A") == 1, sent_initial
    for k, v in State(sdir).watch.items():
        assert v["ready_sites"] and v["announced"], k


def _baseline(cfg=None, sdir=None, site=None, runs=1, t0=datetime(2026, 11, 20, tzinfo=timezone.utc)):  # noqa: B008
    if cfg is None:
        cfg, sdir = _setup()
    site = site or FakeSite()
    for i in range(runs):
        run(cfg, State(sdir), site, Bark(dry_run=True), now=t0 + timedelta(minutes=10 * i))
    return cfg, sdir, site, t0 + timedelta(minutes=10 * runs)


def _pushes_after(cfg, sdir, site, t, n=1):
    out = []
    for i in range(n):
        b = Bark(dry_run=True)
        run(cfg, State(sdir), site, b, now=t + timedelta(minutes=10 * i))
        out += [(who, p) for who, p in b.sent]
    return out


def test_category_blip_no_false_push():
    """某个分类偶发返回空列表一次：不能误报下架，也不能在恢复后误报「重新上架 / 符合条件」。"""
    cfg, sdir, site, t = _baseline()
    saved = site.plp["outlet.arcteryx.com|womens/"]
    site.plp["outlet.arcteryx.com|womens/"] = []
    sent = _pushes_after(cfg, sdir, site, t)
    site.plp["outlet.arcteryx.com|womens/"] = saved
    sent += _pushes_after(cfg, sdir, site, t + timedelta(minutes=10), n=2)
    assert sent == [], [(w, p.title, p.body) for w, p in sent]


def test_anomaly_hold_then_accept():
    """一半商品突然消失：前两次忽略（关注状态不动），持续第三次才接受新基线并提醒管理员。"""
    cfg, sdir, site, t = _baseline()
    for k in list(site.plp):
        if k.startswith("outlet.arcteryx.com|"):
            site.plp[k] = site.plp[k][: len(site.plp[k]) // 4]
    w_before = json.dumps(State(sdir).watch, sort_keys=True)
    sent = _pushes_after(cfg, sdir, site, t, n=2)
    assert sent == [], [(w, p.title) for w, p in sent]
    assert json.dumps(State(sdir).watch, sort_keys=True) == w_before
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=20))
    assert [p.title for _, p in sent] == ["始祖鸟监控 · 系统"], [(w, p.title, p.body) for w, p in sent]


def test_detail_404_kept_not_soldout():
    """列表里还在卖但详情页 404：保持上次状态，恢复后不误报补货；持续失败要报警。"""
    cfg, sdir, site, t = _baseline()
    orig = site._product
    site._product = lambda host, slug: (_ for _ in ()).throw(KeyError(slug))   # 所有详情页 404
    sent = _pushes_after(cfg, sdir, site, t, n=3)
    assert any("详情页大量失败" in p.body for _, p in sent), [(p.title, p.body) for _, p in sent]
    site._product = orig
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=30))
    assert not any("补货" in p.title for _, p in sent), [(p.title, p.body) for _, p in sent]


def test_malformed_detail_no_crash():
    cfg, sdir, site, t = _baseline()
    real_get = site.get
    site.get = lambda url, **kw: (200, "{not json") if "/_next/data/" in url else real_get(url, **kw)
    r = run(cfg, State(sdir), site, Bark(dry_run=True), now=t)
    assert r["sites"]["outlet"] == 173


def test_rule_ready_per_site_when_other_site_blocked():
    """规则同时看两个站，其中一个站一直被拦：另一个站的新上架照样要提醒。"""
    cfg, sdir = _setup()
    cfg.subscribers[0].watch[0].sites = ["main", "outlet"]
    site = FakeSite()
    site.blocked.add("arcteryx.com")
    cfg, sdir, site, t = _baseline(cfg, sdir, site)
    site.add_copy("outlet.arcteryx.com", "mens", "mens/beta-jacket-0511", "X999000003",
                  "mens/beta-zz-jacket-9993", "Beta ZZ Jacket Men's", price=300)
    site.stock_override[("outlet.arcteryx.com", "mens/beta-zz-jacket-9993", "Dk Shincha", "M")] = "InStock"
    sent = _pushes_after(cfg, sdir, site, t)
    assert any("新上架符合条件" in p.title and p.subtitle == "Beta ZZ Jacket Men's" for _, p in sent), \
        [(p.title, p.subtitle) for _, p in sent]


def test_rotation_covers_everything():
    """预算不够时轮流检查，若干次运行后每个候选商品都要被检查到。"""
    cfg, sdir = _setup()
    cfg.max_detail_pages = 2
    cfg.subscribers[0].watch = cfg.subscribers[0].watch[:1]      # 只留 Beta 规则（奥莱约 4 款）
    cfg.subscribers = cfg.subscribers[:1]
    site = FakeSite()
    seen = set()
    t0 = datetime(2026, 11, 20, tzinfo=timezone.utc)
    for i in range(12):
        site.requests.clear()
        run(cfg, State(sdir), site, Bark(dry_run=True), now=t0 + timedelta(minutes=10 * i))
        seen |= {u.split("/shop/")[1] for u in site.requests if "/_next/data/" in u}
    rkey = next(iter(State(sdir).watch))
    targets = {k.split(":", 1)[1] + ".json" for k in State(sdir).watch[rkey]["items"]}
    assert targets and targets <= seen, (targets, seen)


def test_colour_flap_and_null_price():
    from arcmon.fetch import norm_detail, norm_listing
    cfg, sdir, site, t = _baseline()
    x = site.find("arcteryx.com", "mens/beta-jacket-0868")
    gone = x["colourOptions"].pop()
    _pushes_after(cfg, sdir, site, t)
    x["colourOptions"].append(gone)                     # 售罄颜色回到列表，不算新配色
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=10))
    assert not any("新配色" in p.body for _, p in sent), [p.body for _, p in sent]
    p = norm_listing({"id": "X", "slug": "a", "marketingName": "A",
                      "priceRange": {"regularPrice": 100, "minDiscountPrice": None, "maxDiscountPrice": None}})
    assert p["min"] == 100 and p["max"] == 100
    d = norm_detail({"pageProps": {"product": json.dumps({
        "id": "X", "slug": "a", "colourOptions": [{"id": 1, "label": "Black"}], "sizeOptions": {"options": []},
        "variants": [{"colourId": 1, "sizeId": None, "stockStatus": "InStock", "price": 80, "discountPrice": None}]})}})
    assert d["variants"][0]["price"] == 80 and d["variants"][0]["size"] == "均码"


def test_outlet_promo_extra_discount():
    """奥莱全场在折扣价上再打 85 折（可能分两轮生效）→ 一条「折上折开始」，列男款 M 码有货的；之后恢复 → 「结束」。"""
    cfg, sdir, site, t = _baseline()
    O = "outlet.arcteryx.com"
    keys = [k for k in site.plp if k.startswith(O + "|")]
    items = {x["id"]: x for k in keys for x in site.plp[k]}
    ids = sorted(items)
    orig = {i: dict(items[i]["priceRange"]) for i in ids}

    def apply(sel, f):
        for k in keys:
            for x in site.plp[k]:
                if x["id"] in sel:
                    pr = x["priceRange"]
                    pr["minDiscountPrice"] = round(orig[x["id"]]["minDiscountPrice"] * f, 2)
                    pr["maxDiscountPrice"] = round(orig[x["id"]]["maxDiscountPrice"] * f, 2)
    half = set(ids[: len(ids) // 5])
    apply(half, 0.85)                                  # 第一轮只有 20% 生效：还不算活动
    s1 = _pushes_after(cfg, sdir, site, t)
    assert not any("折上折" in p.title for _, p in s1), [p.title for _, p in s1]
    apply(set(ids), 0.85)                              # 第二轮全部生效
    s2 = _pushes_after(cfg, sdir, site, t + timedelta(minutes=10))
    promo = [p for w, p in s2 if w == "我" and "折上折开始" in p.title]
    assert len(promo) == 1, [(w, p.title) for w, p in s2]
    print("\n" + promo[0].title + "\n" + promo[0].body)
    assert "8.5折" in promo[0].title and "M码有货" in promo[0].body
    assert "Women's" not in promo[0].body
    assert promo[0].level == "timeSensitive"
    assert not any(t.startswith("奥莱：降价") for t in [p.title for w, p in s2 if w == "我"])   # 不再逐条刷降价
    # 活动期间奥莱上新：带颜色和 M 码
    site.add_copy(O, "mens", "mens/squamish-hoody-0276", "X999000009", "mens/squamish-bf-hoody-9999",
                  "Squamish BF Hoody Men's", price=120)
    s3 = _pushes_after(cfg, sdir, site, t + timedelta(minutes=20))
    feed = [p for w, p in s3 if w == "我" and p.title.startswith("奥莱：上新")]
    assert feed and "颜色：" in feed[0].body and "M码" in feed[0].body and "6折" in feed[0].body, \
        [(p.title, p.body) for _, p in s3]
    b = Bark(dry_run=True)
    digest(cfg, State(sdir), b, now=t + timedelta(minutes=30))
    assert "折上折进行中" in b.sent[0][1].body, b.sent[0][1].body
    apply(set(ids), 1.0)                               # 活动真的结束：价格持续回升
    s4 = _pushes_after(cfg, sdir, site, t + timedelta(minutes=40), n=6)
    ends = [p for _, p in s4 if "折上折结束" in p.title]
    assert len(ends) == 1, [p.title for _, p in s4]


def test_promo_flapping_like_black_friday_2026():
    """复现 11/23 的情况：活动价出现后，CDN 新旧价格来回跳。不能推「结束」再推「开始」。"""
    cfg, sdir, site, t = _baseline()
    O = "outlet.arcteryx.com"
    keys = [k for k in site.plp if k.startswith(O + "|")]
    orig = {x["id"]: dict(x["priceRange"]) for k in keys for x in site.plp[k]}

    def prices(f):
        for k in keys:
            for x in site.plp[k]:
                o = orig[x["id"]]
                x["priceRange"].update(minDiscountPrice=round(o["minDiscountPrice"] * f, 2),
                                       maxDiscountPrice=round(o["maxDiscountPrice"] * f, 2))
    seq = [0.8, 1.0, 1.0, 0.8, 0.8, 1.0, 0.8, 0.8, 0.8]      # 10 分钟一次，新旧价格来回
    titles = []
    for i, f in enumerate(seq):
        prices(f)
        titles += [p.title for w, p in _pushes_after(cfg, sdir, site, t + timedelta(minutes=10 * i)) if w == "我"]
    assert sum("折上折开始" in x for x in titles) == 1, titles
    assert not any("折上折结束" in x for x in titles), titles


def test_banner_change():
    cfg, sdir, site, t = _baseline()
    site.banner = "Black Friday: extra 15% off outlet"
    sent = _pushes_after(cfg, sdir, site, t)
    b = [p for w, p in sent if "首页活动" in p.title]
    assert b and "Black Friday" in b[0].body and "Just landed" in b[0].body, [(p.title, p.body) for _, p in sent]
    assert _pushes_after(cfg, sdir, site, t + timedelta(minutes=10)) == []    # 没再变就不重复推


def test_placeholder_price_ignored():
    """售罄商品价格变成 999999 再恢复：不能被当成「降价」推送。"""
    cfg, sdir, site, t = _baseline()
    x = site.find("outlet.arcteryx.com", "mens/squamish-hoody-0276")
    real = dict(x["priceRange"])
    x["priceRange"].update(minDiscountPrice=999999, maxDiscountPrice=999999)
    s1 = _pushes_after(cfg, sdir, site, t)
    x["priceRange"].update(real)
    s2 = _pushes_after(cfg, sdir, site, t + timedelta(minutes=10))
    assert not any("降价" in p.title for _, p in s1 + s2), [(p.title, p.body) for _, p in s1 + s2]


def test_colour_level_sale_and_new_colour_on_main():
    """某个颜色原来是原价、后来也打折（最低价不变）要推；正价站新配色要带价格。"""
    M = "arcteryx.com"
    site = FakeSite()
    items = [x for x in site.plp[f"{M}|mens/"]]
    mixed = next(x for x in items if "Men's" in x["marketingName"])
    reg = mixed["priceRange"]["regularPrice"]
    lo = round(reg * 0.8, 2)
    for k in site.plp:                                   # 基线时：一个颜色 8 折，其他颜色原价
        if k.startswith(M + "|"):
            for x in site.plp[k]:
                if x["id"] == mixed["id"]:
                    x["priceRange"].update(minDiscountPrice=lo, maxDiscountPrice=reg)
    cfg, sdir, site, t = _baseline(site=site)
    for k in site.plp:
        if k.startswith(M + "|"):
            for x in site.plp[k]:
                if x["id"] == mixed["id"]:
                    x["priceRange"]["maxDiscountPrice"] = lo          # 原价的颜色也降到折扣价
    plain = next(x for x in items if x["id"] != mixed["id"] and "Men's" in x["marketingName"]
                 and x["priceRange"]["minDiscountPrice"] == x["priceRange"]["regularPrice"])
    plain["colourOptions"].append({"label": "Brand New Teal", "badges": [], "selected": False})
    sent = _pushes_after(cfg, sdir, site, t)
    body = "\n".join(p.body for w, p in sent if w == "我")
    print("\n" + body)
    assert f"{mixed['marketingName']} 更多颜色打折" in body, body
    assert f"{plain['marketingName']} 新配色：Brand New Teal（原价 {_eur(plain['priceRange']['regularPrice'])}）" in body, body
    assert _pushes_after(cfg, sdir, site, t + timedelta(minutes=10)) == []      # 不重复推


def _eur(x):
    return f"€{x:.0f}" if float(x).is_integer() else f"€{x:.2f}"


def test_new_colour_at_full_price_on_discounted_product():
    """2026-11-30 真实情况：Gamma MX Hoody 5 个颜色 8 折，新上的 Night Shade 是原价。
    推送不能说新配色打 8 折（之前拿整款最低价当新配色价格）。"""
    M = "arcteryx.com"
    cfg, sdir = _no_url_rules()
    site = FakeSite()
    hoody = site.find(M, "mens/gamma-mx-hoody-8485")
    for i, c in enumerate([c["label"] for c in hoody["colourOptions"]] + ["Night Shade", "Ultima"]):
        site.colour_price[(M, hoody["slug"], c)] = 320 if i < 5 else 400
    hoody["priceRange"].update(minDiscountPrice=320, maxDiscountPrice=400)
    cfg, sdir, site, t = _baseline(cfg, sdir, site=site)
    hoody["colourOptions"].append({"label": "Night Shade", "badges": [{"code": "newcolour"}], "selected": False})
    sent = _pushes_after(cfg, sdir, site, t)
    body = "\n".join(p.body for w, p in sent if w == "我")
    print("\n" + body)
    line = next(x for x in body.splitlines() if "Gamma MX Hoody Men's 新配色" in x)
    assert line.endswith("新配色：Night Shade（原价 €400）"), line
    assert "原价：" in body and "Night Shade" in body.split("原价：")[1].splitlines()[0], body

    # 详情页没查到时：只给整款的价格区间，明说新配色价格不确定
    cfg.max_detail_pages = 0
    hoody["colourOptions"].append({"label": "Ultima", "badges": [{"code": "newcolour"}], "selected": False})
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=10))
    body = "\n".join(p.body for w, p in sent if w == "我")
    assert "新配色：Ultima（这款各颜色 €320–€400，新配色的价格没查到）" in body, body


def _no_url_rules():
    cfg, sdir = _setup()
    for sub in cfg.subscribers:
        sub.watch = [w for w in sub.watch if not w.slug]
    return cfg, sdir


def test_stale_listing_partial_colour_sale():
    """2026-11-30 真实情况：Gamma MX Hoody 5 个颜色 8 折，列表接口一直显示全部 €400。
    要靠价格接口发现降价，推送里写出哪些颜色打折；之后不重复推，列表价追上来也不再推。"""
    M = "arcteryx.com"
    cfg, sdir = _no_url_rules()
    cfg, sdir, site, t = _baseline(cfg, sdir)
    hoody = site.find(M, "mens/gamma-mx-hoody-8485")
    cols = [c["label"] for c in hoody["colourOptions"]]
    sale, full = cols[:-2], cols[-2:]
    site.real_price[(M, hoody["id"])] = {"currency": "EUR", "regularPrice": 400,
                                          "minDiscountPrice": 320, "maxDiscountPrice": 400}
    for c in sale:
        site.colour_price[(M, hoody["slug"], c)] = 320
    sent = _pushes_after(cfg, sdir, site, t, n=8)                  # 轮一圈
    body = "\n".join(p.body for w, p in sent if w == "我")
    print("\n" + body)
    assert "Gamma MX Hoody Men's €400→€320（8折，原价€400）" in body, body
    assert "8折：" + "、".join(sale) in body and "原价：" + "、".join(full) in body, body
    assert not any("折上折" in p.title for w, p in sent)
    t += timedelta(minutes=80)
    assert _pushes_after(cfg, sdir, site, t, n=8) == []             # 不重复
    hoody["priceRange"].update(minDiscountPrice=320)                # 列表价追上来了
    t += timedelta(minutes=80)
    assert _pushes_after(cfg, sdir, site, t, n=4) == []


def test_price_source_switch_is_not_a_promo():
    """第一次用价格接口校正时，一大批商品「变便宜」是换数据来源造成的：推降价，但不能当成全场打折开始。
    校正完之后网站真的全场降价，仍然要识别出来。"""
    M = "arcteryx.com"
    cfg, sdir = _no_url_rules()
    cfg, sdir, site, t = _baseline(cfg, sdir)
    st = State(sdir)
    st.prices = {}                                                  # 模拟旧版本状态：还没有价格缓存
    st.save()
    os.remove(os.path.join(sdir, "prices.json"))
    mens = list({x["id"]: x for k, items in site.plp.items() if k.startswith(M + "|") for x in items
                 if "Women's" not in x["marketingName"]
                 and x["priceRange"]["minDiscountPrice"] == x["priceRange"]["regularPrice"]}.values())
    for x in mens:
        r = x["priceRange"]["regularPrice"]
        site.real_price[(M, x["id"])] = {"regularPrice": r, "minDiscountPrice": round(r * 0.8, 2),
                                          "maxDiscountPrice": r}
    sent = _pushes_after(cfg, sdir, site, t, n=8)
    titles = [p.title for w, p in sent]
    assert any("降价" in x for x in titles), titles
    assert not any("折上折开始" in x for x in titles), titles      # 换数据来源不算全场打折
    t += timedelta(minutes=80)
    for x in mens:                                                  # 真正的全场 7 折
        r = x["priceRange"]["regularPrice"]
        site.real_price[(M, x["id"])] = {"regularPrice": r, "minDiscountPrice": round(r * 0.7, 2),
                                          "maxDiscountPrice": round(r * 0.7, 2)}
    sent = _pushes_after(cfg, sdir, site, t, n=8)
    assert any("正价站折上折开始" in p.title for w, p in sent), [p.title for w, p in sent]


def test_rediscount_after_black_friday():
    """黑五 8 折结束回到原价后，过一阵又打折（哪怕没低过黑五价）要推，并注明 60 天内最低价；
    原价只持续一小会儿就又降回来（CDN 价格来回跳）不推。"""
    M = "arcteryx.com"
    cfg, sdir = _no_url_rules()
    cfg, sdir, site, t = _baseline(cfg, sdir)
    x = next(x for x in site.plp[f"{M}|mens/"]
             if x["priceRange"]["minDiscountPrice"] == x["priceRange"]["regularPrice"] == x["priceRange"]["maxDiscountPrice"]
             and "Men's" in x["marketingName"])
    reg = x["priceRange"]["regularPrice"]
    name = x["marketingName"]

    def price(lo):
        x["priceRange"].update(minDiscountPrice=lo, maxDiscountPrice=lo)

    def body_at(when, n=1):
        return "\n".join(p.body for w, p in _pushes_after(cfg, sdir, site, when, n=n) if w == "我")

    price(reg * 0.8)                                         # 黑五 8 折：新低，推
    assert f"{name} {_eur(reg)}→{_eur(reg * 0.8)}（8折" in body_at(t)
    price(reg)                                               # 黑五结束
    assert body_at(t + timedelta(days=1)) == ""
    price(reg * 0.8)                                         # 原价才 1 小时就又 8 折：价格抖动，不推
    assert body_at(t + timedelta(days=1, hours=1)) == ""
    price(reg)
    assert body_at(t + timedelta(days=1, hours=2)) == ""
    price(reg * 0.9)                                         # 原价两天后 9 折：没低过黑五价，也要推
    b = body_at(t + timedelta(days=3))
    print("\n" + b)
    assert f"{name} {_eur(reg)}→{_eur(reg * 0.9)}（9折，原价{_eur(reg)}），重新打折（60天内最低{_eur(reg * 0.8)}）" in b, b
    assert body_at(t + timedelta(days=3, hours=1), n=3) == ""   # 不重复


def test_big_outlet_drop_is_pushed():
    """奥莱一次进一大批货（新增超过现有的六成）：先观察两次确认不是数据错误，然后照常推上新，
    分几条推送列出来，不能当成异常静默吞掉。"""
    import copy
    O = "outlet.arcteryx.com"
    cfg, sdir = _no_url_rules()
    cfg, sdir, site, t = _baseline(cfg, sdir)
    mens = site.plp[f"{O}|mens/"]
    n_old = sum(len(v) for k, v in site.plp.items() if k.startswith(O + "|"))
    tmpl = next(x for x in mens if "Men's" in x["marketingName"])
    for i in range(int(n_old * 0.7)):
        x = copy.deepcopy(tmpl)
        x["id"] = f"X9{i:08d}"
        x["slug"] = f"mens/new-batch-jacket-{i}"
        x["marketingName"] = f"New Batch Jacket {i} Men's"
        x["analyticsName"] = x["marketingName"]
        mens.append(x)
    held = _pushes_after(cfg, sdir, site, t, n=2)
    assert not any("上新" in p.title for w, p in held), [p.title for w, p in held]
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=20))
    titles = [p.title for w, p in sent if w == "我"]
    print(titles)
    assert titles[0].startswith("奥莱：上新") and titles[0].endswith("（1/4）"), titles
    assert len([x for x in titles if x.startswith("奥莱：上新")]) == 4, titles
    last = [p for w, p in sent if w == "我" and p.title.endswith("（4/4）")][0]
    assert "款没列出，点开看完整列表" in last.body and last.url.endswith("outlet.arcteryx.com/de/en/c/mens"), (last.body, last.url)
    assert not any("重新建立基线" in p.body for w, p in sent)


def test_discount_glitch_is_not_a_promo():
    """2026-12-02 真实情况：奥莱 92 款的折扣价短暂消失（列表显示原价），10–20 分钟后恢复，来回跳了几次。
    恢复不是「折上折开始」。之后真的全场再打 8 折，仍然要识别。"""
    cfg, sdir, site, t = _baseline()
    O = "outlet.arcteryx.com"
    keys = [k for k in site.plp if k.startswith(O + "|")]
    items = {x["id"]: x for k in keys for x in site.plp[k]}
    orig = {i: dict(x["priceRange"]) for i, x in items.items()}
    glitchy = sorted(i for i in items if orig[i]["minDiscountPrice"] < orig[i]["regularPrice"])[: int(len(items) * 0.55)]

    def set_all(f=None, full=False):
        for k in keys:
            for x in site.plp[k]:
                pr, o = x["priceRange"], orig[x["id"]]
                if full and x["id"] in glitchy:
                    pr["minDiscountPrice"] = pr["maxDiscountPrice"] = o["regularPrice"]
                else:
                    pr["minDiscountPrice"] = round(o["minDiscountPrice"] * (f or 1), 2)
                    pr["maxDiscountPrice"] = round(o["maxDiscountPrice"] * (f or 1), 2)

    sent = []
    for i, full in enumerate([True, False, True, False, False, True, False]):   # 跳几次
        set_all(full=full)
        sent += _pushes_after(cfg, sdir, site, t + timedelta(minutes=10 * i))
    assert not any("折上折" in p.title for w, p in sent), [p.title for w, p in sent]
    assert not (State(sdir).meta.get("promo") or {}).get("outlet", {}).get("active")
    set_all(f=0.8)                                                              # 真的再打 8 折
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=90))
    assert any("奥莱折上折开始" in p.title for w, p in sent), [p.title for w, p in sent]


def test_restock_flapping_pushed_once():
    """最后几件库存时状态几分钟内来回跳：20 分钟内只推一次补货；
    隔了 20 分钟以上再补货要照常推（12-14 Cerium Jacket 黑 M 第二次补货被 3 小时静默压下，没抢到）。"""
    cfg, sdir, site, t = _baseline()
    M = "arcteryx.com"
    slug = "mens/gamma-mx-hoody-8485"
    black = [c["label"] for c in site._product(M, slug)["colourOptions"] if c["label"] == "Black"][0]
    pushes = []
    for i, st in enumerate(["OutOfStock", "LowStock", "OutOfStock", "LowStock", "OutOfStock", "LowStock"]):
        site.stock_override[(M, slug, black, "M")] = st
        pushes += [p.title for w, p in _pushes_after(cfg, sdir, site, t + timedelta(minutes=3 * i)) if w == "我"]
    assert sum("补货了" in x for x in pushes) == 1, pushes
    site.stock_override[(M, slug, black, "M")] = "OutOfStock"
    _pushes_after(cfg, sdir, site, t + timedelta(minutes=30))
    site.stock_override[(M, slug, black, "M")] = "LowStock"
    later = [p.title for w, p in _pushes_after(cfg, sdir, site, t + timedelta(minutes=33)) if w == "我"]
    assert any("补货了" in x for x in later), later        # 20 分钟后又补货（22:12 → 22:32 那种），照常提醒


def test_price_only_watch_for_bought_items():
    """已经买了的（12-03 奥莱三件）：补货、尺码变化不推；降价（折上折）立刻推。"""
    from arcmon.config import WatchRule
    M = "arcteryx.com"
    slug = "mens/gamma-mx-hoody-8485"
    cfg, sdir = _no_url_rules()
    me = next(s for s in cfg.subscribers if s.name == "我")
    me.watch.append(WatchRule(name="已买", sites=["main"], slug=slug, price_only=True, rid="bought1"))
    cfg, sdir, site, t = _baseline(cfg, sdir)
    black = [c["label"] for c in site._product(M, slug)["colourOptions"] if c["label"] == "Black"][0]
    site.stock_override[(M, slug, black, "M")] = "OutOfStock"
    _pushes_after(cfg, sdir, site, t)
    site.stock_override[(M, slug, black, "M")] = "InStock"
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=10))
    assert not any("补货" in p.title for w, p in sent), [p.title for w, p in sent]
    hoody = site.find(M, slug)
    hoody["priceRange"].update(minDiscountPrice=hoody["priceRange"]["regularPrice"] * 0.8,
                               maxDiscountPrice=hoody["priceRange"]["regularPrice"] * 0.8)
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=20))
    assert any("关注商品降价" in p.title for w, p in sent if w == "我"), [p.title for w, p in sent]


def test_skip_types_and_popular_series():
    """12-03 用户反馈：一下推太多太杂，错过了想要的冷帽。短袖、裤子不推，只推热门系列；
    没推的在末尾提一句数量。"""
    O = "outlet.arcteryx.com"
    cfg, sdir = _no_url_rules()
    me = next(s for s in cfg.subscribers if s.name == "我")
    from arcmon.config import Feed
    f = me.feed
    me.feed = Feed(new_products=f.new_products, new_colours=f.new_colours, price_drops=f.price_drops,
                   promo=f.promo, gender=f.gender, sizes=f.sizes, skip=["短袖", "裤子"],
                   series=["Beta", "Atom", "Toque"])
    cfg, sdir, site, t = _baseline(cfg, sdir)
    src = "mens/squamish-hoody-0276"
    for i, name in enumerate(["Kragg SL Cotton Shirt SS Men's", "Norvan Downword Logo Tank Men's",
                              "Gamma Pant Men's", "Sabre Bib Pant Men's", "Argand Short Men's",
                              "Spere Insulated Jacket Men's", "Beta Insulated Hoody Men's", "Atom SL Jacket Men's",
                              "Bird Word Toque"]):
        site.add_copy(O, "mens", src, f"X95{i:07d}", f"mens/test-{i}", name)
    sent = [p for w, p in _pushes_after(cfg, sdir, site, t) if w == "我" and p.title.startswith("奥莱：上新")]
    body = "\n".join(p.body for p in sent)
    print("\n" + "\n".join(p.title for p in sent) + "\n" + body)
    assert sent and sent[0].title == "奥莱：上新 3", [p.title for p in sent]
    for good in ["Beta Insulated Hoody Men's", "Atom SL Jacket Men's", "Bird Word Toque"]:
        assert good in body
    for bad in ["Shirt SS", "Tank", "Pant", "Short Men", "Spere"]:
        assert bad not in body, bad
    assert "另有 6 款是短袖、裤子或不在关注系列，没推" in body


def test_quick_watch_catches_restock_between_runs():
    """2026-12-14：Cerium Jacket 黑 M 补货不到 10 分钟就没了。完整检查之间的快速复查要能发现补货并推送，
    之后的完整检查不重复推。"""
    from arcmon.config import WatchRule
    from arcmon.monitor import quick_watch
    M = "arcteryx.com"
    slug = "mens/gamma-mx-hoody-8485"
    cfg, sdir = _no_url_rules()
    me = next(s for s in cfg.subscribers if s.name == "我")
    me.watch = [WatchRule(name="快速", sites=["main"], keywords=["Gamma MX Hoody"], gender="mens",
                          colours=["Black"], sizes=["M"], rid="quick1")]
    site = FakeSite()
    site.stock_override[(M, slug, "Black", "M")] = "OutOfStock"
    cfg, sdir, site, t = _baseline(cfg, sdir, site=site, runs=2)
    site.stock_override[(M, slug, "Black", "M")] = "LowStock"
    st = State(sdir)
    b = Bark(dry_run=True)
    site.requests.clear()
    n = quick_watch(cfg, st, site, b, now=t + timedelta(minutes=2))
    st.save()
    titles = [p.title for w, p in b.sent if w == "我"]
    assert n >= 1 and any("补货" in x for x in titles), titles
    assert "（库存紧张）" in "\n".join(p.body for w, p in b.sent)
    restock = next(p for w, p in b.sent if "补货" in p.title)
    assert restock.level == "timeSensitive" and not restock.call            # 只是「库存紧张」：普通提醒
    assert "?colour=" in restock.url, restock.url                           # 点开推送直接是补货的颜色
    assert "已选好颜色 Black" in restock.body or "已选好 Black" in restock.body, restock.body
    assert not any("getProductListingPage" in u for u in site.requests)       # 不抓列表，只抓详情
    assert sum("/_next/data/" in u for u in site.requests) <= 6           # 只有关注清单的几个商品
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=10))
    assert not any("补货" in p.title for w, p in sent), [p.title for w, p in sent]


def test_stale_cached_copy_does_not_fake_a_restock():
    """12-14 23:42：同一件 5 秒内一次拿到新数据（卖完），一次拿到 47 分钟前的缓存（库存紧张），
    结果推了一条假的补货。比上次记录到变化时还旧的缓存副本要忽略。"""
    from arcmon.config import WatchRule
    M = "arcteryx.com"
    slug = "mens/gamma-mx-hoody-8485"
    cfg, sdir = _no_url_rules()
    me = next(s for s in cfg.subscribers if s.name == "我")
    me.watch = [WatchRule(name="假补货", sites=["main"], slug=slug, colours=["Black"], sizes=["M"], rid="stale1")]
    site = FakeSite()
    site.stock_override[(M, slug, "Black", "M")] = "LowStock"
    cfg, sdir, site, t = _baseline(cfg, sdir, site=site, runs=2)
    site.stock_override[(M, slug, "Black", "M")] = "OutOfStock"        # 新数据：卖完了
    _pushes_after(cfg, sdir, site, t)
    site.stock_override[(M, slug, "Black", "M")] = "LowStock"          # 47 分钟前的缓存：还显示有货
    site.data_age = 2851
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=3))
    assert not any("补货" in p.title for w, p in sent), [p.title for w, p in sent]
    site.data_age = 30                                                 # 真的补货了，新数据
    sent = _pushes_after(cfg, sdir, site, t + timedelta(minutes=40))
    assert any("补货" in p.title for w, p in sent), [p.title for w, p in sent]


def test_config_checks():
    from arcmon.config import ConfigError, load_config
    d = tempfile.mkdtemp()
    path = os.path.join(d, "c.yaml")
    with open(path, "w", encoding="utf-8") as f:
        f.write("sites: [outlet]\nsubscribers:\n  - name: a\n    bark: bark_me\n    watch:\n"
                "      - {url: outlet.arcteryx.com/de/en/shop/mens/beta-jacket-0511, sizes: [M]}\n")
    os.environ["SECRETS_JSON"] = json.dumps({"BARK_ME": "https://api.day.app/KEY123/hi"})
    try:
        c = load_config(path)
        r = c.subscribers[0].watch[0]
        assert r.sites == ["outlet"] and r.slug == "mens/beta-jacket-0511"
        assert c.subscribers[0].bark.key == "KEY123"
        with open(path, "w", encoding="utf-8") as f:
            f.write("sites: [outlet]\nsubscribers:\n  - name: a\n    watch:\n      - {site: main, keywords: [x]}\n")
        try:
            load_config(path)
            raise AssertionError("应当报错")
        except ConfigError:
            pass
    finally:
        os.environ.pop("SECRETS_JSON", None)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"✓ {name}")
    print("\n全部通过")


def test_continuous_loop_schedule():
    """2026-12-15：原来 10 分钟一个任务、每个只跑 8 分钟，只有 56% 的时间在监控。
    持续运行 50 分钟：每 10 分钟完整检查一次，其间关注清单每分钟查一次，最后 3 分钟不再开新的完整检查。"""
    import arcmon.monitor as m
    cfg, sdir = _no_url_rules()
    cfg.quick_watch_minutes = 1
    assert any(s.watch for s in cfg.subscribers)
    now = [0.0]
    calls = []
    orig_run, orig_quick = m.run, m.quick_watch
    # 完整检查约 2 分钟，其中关注清单在抓完列表后（约第 110 秒）检查
    m.run = lambda *a, **k: (calls.append(("full", now[0])), calls.append(("watch", now[0] + 110)),
                             now.__setitem__(0, now[0] + 120))[0]
    m.quick_watch = lambda *a, **k: (calls.append(("watch", now[0])), now.__setitem__(0, now[0] + 5), 0)[2]
    try:
        m.run_loop(cfg, State(sdir), None, Bark(dry_run=True), minutes=50,
                   clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    finally:
        m.run, m.quick_watch = orig_run, orig_quick
    fulls = [t for k, t in calls if k == "full"]
    watches = [t for k, t in calls if k == "watch"]
    assert len(fulls) == 5, fulls                                   # 0、10、20、30、40 分钟
    assert all(t <= 47 * 60 for t in fulls)
    times = sorted(watches)
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert max(gaps) <= 120, max(gaps)                               # 关注清单任何时候都不会超过 2 分钟没人查
    assert len(watches) >= 35, len(watches)
    assert now[0] <= 50 * 60 + 70


def test_real_restock_is_critical_alert():
    """关注的商品正常有货（不只是库存紧张）：Bark 重要警告 + 铃声连响，静音也能听到。"""
    from arcmon.config import WatchRule
    from arcmon.monitor import quick_watch
    M = "arcteryx.com"
    slug = "mens/gamma-mx-hoody-8485"
    cfg, sdir = _no_url_rules()
    me = next(s for s in cfg.subscribers if s.name == "我")
    me.watch = [WatchRule(name="快速", sites=["main"], keywords=["Gamma MX Hoody"], gender="mens",
                          colours=["Black"], sizes=["M"], rid="quick2")]
    site = FakeSite()
    site.stock_override[(M, slug, "Black", "M")] = "OutOfStock"
    cfg, sdir, site, t = _baseline(cfg, sdir, site=site, runs=2)
    site.stock_override[(M, slug, "Black", "M")] = "InStock"
    b = Bark(dry_run=True)
    quick_watch(cfg, State(sdir), site, b, now=t + timedelta(minutes=2))
    restock = next(p for w, p in b.sent if w == "我" and "补货" in p.title)
    assert restock.level == "critical" and restock.call, (restock.level, restock.call)
    assert "库存紧张" not in restock.body


def test_ghost_low_stock_not_pushed_again():
    """12-15 Bird Head Toque Mongoose / Rune：官网显示「库存紧张」挂了一小时都没卖掉，加购物车提示
    low inventory 买不了。这种假库存 24 小时内再冒出来不推；几分钟就卖掉的真库存（12-14 Cerium Jacket
    22:12、22:32 两次）照推；多件有货照推。"""
    from arcmon.config import WatchRule
    from arcmon.monitor import quick_watch
    M = "arcteryx.com"
    slug = "mens/gamma-mx-hoody-8485"
    key = (M, slug, "Black", "M")
    cfg, sdir = _no_url_rules()
    me = next(s for s in cfg.subscribers if s.name == "我")
    me.watch = [WatchRule(name="假库存", sites=["main"], keywords=["Gamma MX Hoody"], gender="mens",
                          colours=["Black"], sizes=["M"], rid="ghost")]
    site = FakeSite()
    site.stock_override[key] = "OutOfStock"
    cfg, sdir, site, t = _baseline(cfg, sdir, site=site, runs=2)

    def step(status, minutes):
        site.stock_override[key] = status
        st, b = State(sdir), Bark(dry_run=True)
        quick_watch(cfg, st, site, b, now=t + timedelta(minutes=minutes))
        st.save()
        return [p for w, p in b.sent if w == "我" and "补货" in p.title]

    assert len(step("LowStock", 2)) == 1           # 真库存：推
    assert step("OutOfStock", 6) == []             # 4 分钟就卖掉了
    assert len(step("LowStock", 30)) == 1          # 再补一件：照推（22:32 那种）
    assert step("LowStock", 60) == []
    assert step("OutOfStock", 90) == []            # 挂了一个小时才消失：假库存
    assert step("LowStock", 120) == []             # 假库存又冒出来：不推
    assert step("OutOfStock", 125) == []
    loud = step("InStock", 150)                    # 真的多件有货：照推，而且是重要警告
    assert len(loud) == 1 and loud[0].level == "critical", loud
    assert step("OutOfStock", 200) == []
    assert len(step("LowStock", 26 * 60)) == 1     # 过了 24 小时：再推


def test_loop_runs_once_without_watch_list():
    """关注清单为空时不持续运行，只完整检查一次。"""
    import arcmon.monitor as m
    cfg, sdir = _no_url_rules()
    for sub in cfg.subscribers:
        sub.watch = []
    calls = []
    orig = m.run
    m.run = lambda *a, **k: calls.append("full")
    try:
        n = m.run_loop(cfg, State(sdir), None, Bark(dry_run=True), minutes=50,
                       clock=lambda: 0.0, sleep=lambda s: (_ for _ in ()).throw(AssertionError("不应等待")))
    finally:
        m.run = orig
    assert n == 1 and calls == ["full"]
