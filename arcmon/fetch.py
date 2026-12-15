"""抓取始祖鸟德国正价站 / 奥莱的数据。

两个站点是同一套系统：
- 商品列表：/api/catalog.getProductListingPage（tRPC 接口，每页最多 100 条，带价格和配色）
- 商品详情：/catalog-pages/_next/data/<buildId>/<国家>/<语言>/shop/<slug>.json
  里面的 variants 有每个 颜色×尺码 的 stockStatus（InStock / LowStock / OutOfStock）
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from urllib.parse import quote

from .config import SITES

log = logging.getLogger(__name__)

AVAILABLE = {"InStock", "LowStock"}
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")


class FetchError(Exception):
    pass


class BlockedError(FetchError):
    """被拦截（403/返回网页而不是数据）。"""


class NotFound(FetchError):
    pass


class Http:
    """优先用 curl_cffi 模拟 Chrome 的 TLS 指纹，装不上就退回 requests。请求之间随机停顿。"""

    def __init__(self, min_delay: float = 0.8, max_delay: float = 1.8):
        self.min_delay, self.max_delay = min_delay, max_delay
        self._last = 0.0
        try:
            from curl_cffi import requests as creq
            self._s = creq.Session(impersonate="chrome")
            self.engine = "curl_cffi"
        except Exception:  # noqa: BLE001
            import requests
            self._s = requests.Session()
            self._s.headers["User-Agent"] = UA
            self.engine = "requests"

    def _pause(self, fast: bool = False):
        lo, hi = (0.2, 0.5) if fast else (self.min_delay, self.max_delay)
        wait = self._last + random.uniform(lo, hi) - time.monotonic()
        if wait > 0:
            time.sleep(wait)

    def get(self, url: str, *, html: bool = False, referer: str | None = None,
            fast: bool = False) -> tuple[int, str]:
        """fast=True：轻量的价格接口，请求间隔短一些。"""
        headers = {
            "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                       if html else "application/json, text/plain, */*"),
            "Accept-Language": "en-GB,en;q=0.9,de;q=0.8",
        }
        if referer:
            headers["Referer"] = referer
        err: Exception | None = None
        for attempt in range(3):
            self._pause(fast)
            try:
                r = self._s.get(url, headers=headers, timeout=20)
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(3 * (attempt + 1))
                continue
            finally:
                self._last = time.monotonic()
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                err = FetchError(f"HTTP {r.status_code}")
                time.sleep(5 * (attempt + 1))
                continue
            try:
                self.last_headers = {k.lower(): v for k, v in r.headers.items()}
            except Exception:  # noqa: BLE001
                self.last_headers = {}
            return r.status_code, r.text
        raise FetchError(f"请求失败：{err}")


def _parse_json(status: int, text: str, url: str):
    if status == 404:
        raise NotFound(url)
    if status in (401, 403, 429):
        raise BlockedError(f"HTTP {status}（可能被反爬拦截）")
    if status != 200:
        raise FetchError(f"HTTP {status}: {text[:200]}")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        if "<html" in text[:500].lower():
            raise BlockedError("返回的是网页而不是数据（可能被反爬拦截）") from None
        raise FetchError(f"无法解析返回内容：{text[:200]}") from None


def _gender(slug: str, name: str) -> str:
    if slug.startswith("mens/") or "Men's" in name:
        return "mens"
    if slug.startswith("womens/") or "Women's" in name:
        return "womens"
    return "unisex"


def _price(x):
    """网站对售罄等商品会给 999999 这种占位价格，当作「没有价格」处理。"""
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x <= 0 or x >= 99999 else (int(x) if x.is_integer() else x)


def norm_listing(p: dict) -> dict:
    pr = {k: _price(v) for k, v in (p.get("priceRange") or {}).items()}
    regular = pr.get("regularPrice")
    lo = pr.get("minDiscountPrice")
    lo = regular if lo is None else lo
    hi = pr.get("maxDiscountPrice")
    hi = lo if hi is None else hi
    opts = p.get("colourOptions") or []
    name = p.get("marketingName") or p.get("analyticsName") or p.get("id")
    img = None
    for c in opts:
        img = (c.get("thumbnail") or {}).get("url")
        if img:
            break
    img = img or (p.get("hoverImage") or {}).get("url")
    return {
        "id": p["id"],
        "name": name,
        "slug": p["slug"],
        "gender": _gender(p["slug"], name),
        "price": regular,
        "min": lo,
        "max": hi,
        "colours": sorted({c["label"] for c in opts if c.get("label")}),
        "is_new": bool(p.get("isNew")),
        "img": img,
    }


def norm_detail(page: dict) -> dict | None:
    props = page.get("pageProps") or {}
    if "__N_REDIRECT" in props:
        return None
    p = props.get("product")
    if isinstance(p, str):
        p = json.loads(p)
    if not p:
        return None
    colours = {str(c.get("id")): c.get("label") for c in p.get("colourOptions") or []}
    sizes = {str(o.get("value")): o.get("label") for o in (p.get("sizeOptions") or {}).get("options") or []}
    variants = []
    for v in p.get("variants") or []:
        cid, sid = str(v.get("colourId")), str(v.get("sizeId"))
        variants.append({
            "colour": colours.get(cid) or cid,
            "size": sizes.get(sid) or ("均码" if not sizes else sid),
            "status": v.get("stockStatus") or "Unknown",
            "price": _price(v.get("discountPrice")) if _price(v.get("discountPrice")) is not None
            else _price(v.get("price")),
            "regular": _price(v.get("price")),
        })
    colour_img: dict[str, str] = {}
    for v in p.get("variants") or []:
        for view in v.get("colourAlternateViews") or []:
            lab, url = view.get("colourLabel"), view.get("url")
            if lab and url and lab not in colour_img:
                colour_img[lab] = url
    return {
        "id": p.get("id"),
        "name": p.get("marketingName") or p.get("name"),
        "slug": p.get("slug"),
        "img": (p.get("mainImage") or {}).get("url"),
        "colour_img": colour_img,
        # 商品页网址加 ?colour=<id> 打开时就选好这个颜色
        "colour_ids": {lab: cid for cid, lab in colours.items() if lab and cid not in ("", "None")},
        "has_sizes": bool(sizes),
        "variants": variants,
    }


class SiteClient:
    def __init__(self, http, site: str, country: str = "de", language: str = "en",
                 build_id: str | None = None):
        self.http = http
        self.site = site
        self.host = SITES[site]["host"]
        self.label = SITES[site]["label"]
        self.country, self.language = country, language
        self.build_id = build_id
        self._build_refreshed = False

    @property
    def base(self) -> str:
        return f"https://{self.host}/{self.country}/{self.language}"

    def product_url(self, slug: str) -> str:
        return f"{self.base}/shop/{slug}"

    # ---------- 商品列表 ----------
    def listing_page(self, category: str, offset: int = 0, limit: int = 100) -> dict:
        page_url = f"{self.base}/c/{category}"
        inp = {
            "json": {"browserUserId": None, "country": self.country, "filters": {},
                     "language": self.language, "limit": limit, "offset": offset,
                     "slug": f"{category}/", "sort": "", "url": page_url},
            "meta": {"values": {"browserUserId": ["undefined"]}},
        }
        url = (f"https://{self.host}/api/catalog.getProductListingPage?input="
               + quote(json.dumps(inp, separators=(",", ":"))))
        status, text = self.http.get(url, referer=page_url)
        data = _parse_json(status, text, url)
        try:
            return data["result"]["data"]["json"]
        except (KeyError, TypeError):
            raise FetchError(f"列表接口返回格式变了：{str(data)[:200]}") from None

    def listing(self, category: str) -> list[dict]:
        items, offset = [], 0
        while True:
            d = self.listing_page(category, offset)
            items.extend(d.get("productList") or [])
            pag = d.get("pagination") or {}
            if not pag.get("hasMore"):
                total = pag.get("totalCount")
                if total is not None and len(items) < total:
                    raise FetchError(f"{category} 只拿到 {len(items)}/{total} 条，数据不完整")
                return items
            offset += pag.get("limit") or 100
            if offset > 3000:
                raise FetchError("分页异常")

    def prices(self, pid: str) -> dict | None:
        """单个商品的实时价格 {price, min, max}。

        列表接口给的价格经常滞后：只有部分颜色打折时，列表里还是全部原价（2026-11 Gamma MX Hoody
        5 个颜色 8 折，列表一直显示 €400）。这个接口和详情页一致。商品不存在返回 None。
        """
        inp = {"json": {"country": self.country, "language": self.language, "modelSku": pid}}
        url = (f"https://{self.host}/api/catalog.getProductPrices?input="
               + quote(json.dumps(inp, separators=(",", ":"))))
        status, text = self.http.get(url, referer=f"{self.base}/c/mens", fast=True)
        try:
            data = _parse_json(status, text, url)
        except NotFound:
            return None
        try:
            pr = data["result"]["data"]["json"]["productPrices"][pid]
        except (KeyError, TypeError):
            return None
        regular, lo, hi = (_price(pr.get(k)) for k in ("regularPrice", "minDiscountPrice", "maxDiscountPrice"))
        if regular is None:
            return None
        lo = regular if lo is None else lo
        hi = lo if hi is None else hi
        return {"price": regular, "min": lo, "max": max(hi, lo)}

    def catalog(self, categories: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for cat in categories:
            for p in self.listing(cat):
                if p.get("id") and p.get("slug"):
                    out.setdefault(p["id"], norm_listing(p))
        if not out:
            raise FetchError("商品列表为空")
        return out

    # ---------- 首页活动横幅 ----------
    def home_banner(self) -> str | None:
        """首页大横幅（标题/副标题/说明）+ 顶部通知条文字。拿不到返回 None。"""
        status, text = self.http.get(f"{self.base}/", html=True)
        if status != 200:
            return None
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
        if not m:
            return None
        try:
            pp = json.loads(m.group(1))["props"]["pageProps"]
        except (json.JSONDecodeError, KeyError, TypeError):
            return None
        parts = []
        hero = pp.get("heroBanner") or {}
        hero_txt = " ".join(str(hero[k]).strip() for k in ("eyebrow", "title", "description")
                            if isinstance(hero.get(k), str) and hero[k].strip())
        if hero_txt:
            parts.append(hero_txt)
        nav = pp.get("navigationData")
        if isinstance(nav, list):
            nav = nav[0] if nav else {}
        promo = (nav or {}).get("promoMessage") or {}
        spans = [c.get("text", "") for block in promo.get("content") or [] if isinstance(block, dict)
                 for c in block.get("children") or [] if isinstance(c, dict)]
        bar = re.sub(r"\s+", " ", "".join(spans)).strip()
        if bar:
            parts.append(bar)
        return " ｜ ".join(parts) or None

    # ---------- 商品详情（尺码库存） ----------
    def refresh_build_id(self) -> str:
        url = f"{self.base}/c/{'mens'}"
        status, text = self.http.get(url, html=True)
        if status in (401, 403, 429):
            raise BlockedError(f"HTTP {status}（可能被反爬拦截）")
        m = re.search(r'"buildId"\s*:\s*"([^"]+)"', text)
        if status != 200 or not m:
            raise FetchError(f"拿不到 buildId（HTTP {status}）")
        self.build_id = m.group(1)
        self._build_refreshed = True
        log.info("%s buildId = %s", self.site, self.build_id)
        return self.build_id

    def _age(self) -> int:
        try:
            return int((getattr(self.http, "last_headers", None) or {}).get("age") or 0)
        except ValueError:
            return 0

    def _detail_html(self, slug: str) -> dict | None:
        """从商品页 HTML 里的 __NEXT_DATA__ 取详情（和数据接口是两份独立的 CDN 缓存）。"""
        # 加一个每次不同的查询参数：CDN 会当成新地址直接回源，拿到的是当下的库存（不加时实测缓存 30 分钟）
        url = f"{self.product_url(slug)}?_t={int(time.time() * 1000)}"
        status, text = self.http.get(url, html=True, referer=f"{self.base}/c/mens")
        if status == 404:
            return None
        if status in (401, 403, 429):
            raise BlockedError(f"HTTP {status} {url}")
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
        if not m:
            raise FetchError(f"商品页里没有 __NEXT_DATA__：{url}")
        nd = json.loads(m.group(1))
        d = norm_detail({"pageProps": (nd.get("props") or {}).get("pageProps") or {}})
        if d is not None:
            d["age"] = self._age()
            d["src"] = "html"
        return d

    def detail(self, slug: str, fresh: bool = False) -> dict | None:
        """返回标准化的详情；商品不存在返回 None。

        数据接口走 CDN 缓存（s-maxage=3600），实测会拿到 47 分钟前的旧数据，而且不同缓存副本新旧不一
        （12-14 同一件 5 秒内一次显示卖完、一次显示有货）。fresh=True 时改取商品页 HTML 并加随机查询参数，
        绕过 CDN 直接拿当下的库存（实测 Age=0）；失败才退回数据接口。d["age"] 是这份数据的缓存秒数。
        """
        if fresh:
            try:
                h = self._detail_html(slug)
                if h is not None and h.get("variants"):
                    log.info("库存 %s：商品页实时数据（缓存 %ss）", slug, h.get("age"))
                    return h
            except (FetchError, ValueError, KeyError) as e:
                log.warning("商品页取实时库存失败 %s：%r，改用数据接口", slug, e)
        return self._detail_data(slug)

    def _detail_data(self, slug: str) -> dict | None:
        if not self.build_id:
            self.refresh_build_id()
        for _ in range(2):
            url = (f"https://{self.host}/catalog-pages/_next/data/{self.build_id}/"
                   f"{self.country}/{self.language}/shop/{slug}.json")
            status, text = self.http.get(url, referer=self.product_url(slug))
            if status == 404 and not self._build_refreshed:
                # 网站重新部署后 buildId 会变，旧的会 404
                self.refresh_build_id()
                continue
            if status == 404:
                return None
            d = norm_detail(_parse_json(status, text, url))
            if d is not None:
                d["age"] = self._age()
                d["src"] = "data"
            return d
        return None
