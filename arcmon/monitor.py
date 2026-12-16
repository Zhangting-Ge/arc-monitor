"""核心逻辑：抓全站列表 → 和上次对比 → 抓关注商品的尺码库存 → 按订阅人推送。"""
from __future__ import annotations

import logging
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .config import SITES, Config, discount_pct
from .fetch import AVAILABLE, BlockedError, FetchError, SiteClient
from .notify import (Bark, Push, banner_push, category_url, eur, feed_pushes, initial_push, promo_push, sizes_text,
                     watch_pushes, zhe)
from .state import State

log = logging.getLogger(__name__)

FAIL_ALERT_AFTER = 3        # 连续失败几次才提醒（避免偶发网络抖动刷屏）
ANOMALY_HOLD_RUNS = 2       # 商品数量剧变时先忽略几次，持续如此才接受为新基线
DETAIL_TIME_BUDGET = 300    # 每次运行抓详情页最多花几秒（GitHub job 上限 10 分钟）
WATCH_MIN_DETAILS = 15      # 关注清单至少保留这么多详情页名额：奥莱进一大批货那天也不能把它挤掉
PRICE_TIME_BUDGET = 150     # 每个站每次运行查实时价格最多花几秒
DETAIL_MAX_CONSEC_ERR = 3   # 同一站点详情页连续出错几次就停止本次抓取
REDISCOUNT_AFTER_HOURS = 24  # 原价卖了至少这么久之后再打折，即使没低过近期最低价也推（黑五后的再次打折）
LOW_PRICE_MEMORY_DAYS = 60  # 「新低价」的记忆期
PROMO_SHARE = 0.3           # 多少比例的商品同时降价/涨价算「全场活动」开始/结束
PROMO_MIN_COUNT = 10
PROMO_WINDOW_HOURS = 3      # 活动改价可能分几轮生效，在这个时间窗内累计
PROMO_END_CONFIRM_MIN = 35  # 活动价回升要持续这么久才算结束（改价后 CDN 新旧价格会来回跳十几分钟）
PROMO_REANNOUNCE_HOURS = 48 # 活动结束后这么久内又「开始」，视为同一场活动，不再推送
MISS_TO_REMOVE = 3          # 连续几次不在列表里才算下架
BRIEF_GONE_HOURS = 6        # 下架不到这么久又回来，多半是数据抖动或短暂售罄，不推「重新上架」
GHOST_MINUTES = 45           # 「库存紧张」挂了这么久才消失 → 判定为买不了的假库存
GHOST_HOURS = 24             # 假库存在这么久内再冒出来不推送
RESTOCK_QUIET_MINUTES = 20  # 同一件关注商品补货提醒后，这么久内又「卖空→补货」不再重复推送
                            # （原来是 3 小时：12-14 Cerium Jacket 黑 M 22:12 补货推了，22:32 又补货却被压下，没抢到）
BANNER_SITES = ("outlet",)  # 监控首页横幅的站点
# 查尺码时服装优先：这些通常没有 S/M/L 尺码
NON_APPAREL = re.compile(r"\b(shoe|boot|hat|cap|toque|beanie|glove|mitten|sock|backpack|pack|bag|belt|"
                         r"bottle|sling|tote|duffel|duffle|headband|neck gaiter)s?\b", re.I)

try:
    from zoneinfo import ZoneInfo
    BERLIN = ZoneInfo("Europe/Berlin")
except Exception:  # noqa: BLE001
    BERLIN = timezone.utc


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ev(now: datetime, type_: str, site: str, p: dict, **extra) -> dict:
    return {"t": now.isoformat(timespec="seconds"), "type": type_, "site": site, "id": p.get("id"),
            "name": p.get("name"), "slug": p.get("slug"), "gender": p.get("gender"), "img": p.get("img"),
            "price": p.get("price"), "min": p.get("min"), "max": p.get("max"),
            "colours": p.get("colours"), **extra}


# ======================= 全站目录对比 =======================
def _at_full_price(p: dict) -> bool:
    return p.get("min") is not None and p.get("price") is not None and p["min"] >= p["price"] - 0.005


def _fresh(p: dict, today: str, now: datetime) -> dict:
    p["since"] = today
    p["seen"] = list(p["colours"])
    p["low"], p["low_d"] = p.get("min"), today
    p["low_max"], p["low_max_d"] = p.get("max"), today
    if _at_full_price(p):
        p["up_since"] = now.isoformat(timespec="seconds")
    return p


def diff_catalog(site: str, prev: dict | None, cur: dict[str, dict], now: datetime, force: bool = False):
    """返回 (事件列表, 备注, 新快照)。备注: baseline / anomaly / ''。

    - 列表里少了的商品先标记 miss=1，连续两次都不在才算下架（防止接口偶发漏数据导致误报）
    - 新配色：只有从没见过的颜色才算（售罄颜色从列表消失又回来不算）
    - 降价：只有低于近 60 天最低价才推（避免价格来回跳反复推送）
    """
    today = now.astimezone(BERLIN).date().isoformat()
    if prev is None:
        return [], "baseline", {"products": {k: _fresh(p, today, now) for k, p in cur.items()}, "removed": {}}

    old: dict = prev.get("products") or {}
    confirmed_old = {k for k, v in old.items() if not v.get("miss")}
    added = cur.keys() - old.keys()
    gone = confirmed_old - cur.keys()
    if not force and len(confirmed_old) >= 20 and (len(gone) > 0.4 * len(confirmed_old)
                                                   or len(added) > 0.6 * len(confirmed_old)):
        return [], "anomaly", None

    removed: dict = dict(prev.get("removed") or {})
    products: dict = {}
    events = []
    low_cutoff = (now - timedelta(days=LOW_PRICE_MEMORY_DAYS)).date().isoformat()

    for pid in sorted(cur):
        n = cur[pid]
        o = old.get(pid)
        if o is None:
            if pid in removed:
                back = removed.pop(pid)
                _fresh(n, today, now)
                n["since"] = back.get("since", today)
                n["seen"] = sorted(set(back.get("seen") or []) | set(n["colours"]))
                gone_h = None
                if back.get("removed_at"):
                    gone_h = (now - datetime.fromisoformat(back["removed_at"])).total_seconds() / 3600
                events.append(_ev(now, "back_in_catalog", site, n, gone_since=back.get("removed"),
                                  brief=gone_h is not None and gone_h < BRIEF_GONE_HOURS))
            else:
                _fresh(n, today, now)
                events.append(_ev(now, "new_product", site, n))
            products[pid] = n
            continue
        n["since"] = o.get("since", today)
        seen = set(o.get("seen") or o.get("colours") or [])
        new_cols = sorted(set(n["colours"]) - seen)
        if new_cols and seen:
            events.append(_ev(now, "new_colour", site, n, new_colours=new_cols))
        n["seen"] = sorted(seen | set(n["colours"]))
        low, low_d = o.get("low", o.get("min")), o.get("low_d", today)
        if low_d < low_cutoff:
            low, low_d = o.get("min"), today
        n["low"], n["low_d"] = low, low_d
        min_dropped = False
        if n.get("min") is not None and low is not None and n["min"] < low - 0.005:
            if o.get("min") is not None and n["min"] < o["min"] - 0.005:
                events.append(_ev(now, "price_drop", site, n, old_min=o["min"]))
                min_dropped = True
            n["low"], n["low_d"] = n["min"], today
        # 重新打折：原价卖了一天以上又打折。没低过近 60 天最低价（比如黑五价）也推，并注明之前的最低价。
        # 原价持续不到一天就又降回来的（CDN 价格来回跳）不推。
        if _at_full_price(n):
            n["up_since"] = o.get("up_since") or now.isoformat(timespec="seconds")
        else:
            n.pop("up_since", None)
            up = o.get("up_since")
            if (not min_dropped and up and n.get("min") is not None and o.get("min") is not None
                    and n["min"] < o["min"] - 0.005
                    and now - datetime.fromisoformat(up) >= timedelta(hours=REDISCOUNT_AFTER_HOURS)):
                events.append(_ev(now, "price_drop", site, n, old_min=o["min"], again=True, prev_low=low))
                min_dropped = True
        # 更多颜色打折：最低价没变、最高价创近期新低，说明原价的颜色也开始打折了
        low_max, low_max_d = o.get("low_max", o.get("max")), o.get("low_max_d", today)
        if low_max_d < low_cutoff:
            low_max, low_max_d = o.get("max"), today
        n["low_max"], n["low_max_d"] = low_max, low_max_d
        if n.get("max") is not None and low_max is not None and n["max"] < low_max - 0.005:
            if not min_dropped and o.get("max") is not None and n["max"] < o["max"] - 0.005:
                events.append(_ev(now, "colour_sale", site, n, old_max=o["max"]))
            n["low_max"], n["low_max_d"] = n["max"], today
        products[pid] = n

    for pid in sorted(old.keys() - cur.keys()):
        o = old[pid]
        miss = int(o.get("miss") or 0) + 1
        if miss >= MISS_TO_REMOVE:
            removed[pid] = {k: v for k, v in o.items() if k != "miss"} | {
                "removed": today, "removed_at": now.isoformat(timespec="seconds")}
            events.append(_ev(now, "removed", site, o))
        else:
            products[pid] = {**o, "miss": miss}

    cutoff = (now - timedelta(days=90)).date().isoformat()
    removed = {k: v for k, v in removed.items() if v.get("removed", "") >= cutoff}
    return events, "", {"products": products, "removed": removed}


# ======================= 实时价格校正 =======================
def _triple(p: dict) -> list:
    return [p.get("price"), p.get("min"), p.get("max")]


def refresh_prices(cfg: Config, state: State, client: SiteClient, site: str, cur: dict[str, dict],
                   prev: dict | None, now: datetime) -> set[str]:
    """列表接口的价格不可靠：只有部分颜色打折时它不更新。用价格接口校正有人关心的商品。

    - 每次运行查一批：列表价变了的、还没查过的优先，其余按固定顺序轮流，几次运行覆盖全部
    - 没轮到的商品沿用上次查到的实时价（前提是列表价没变），价格就不会在两种数据之间来回跳
    - 第一次建立基线时把范围内的商品全部查一遍
    返回「第一次查到、且和列表价不同」的商品：这是换了数据来源，不是网站此刻在改价，不计入全场活动判断。
    """
    feeds = cfg.price_scope(site)
    if not feeds or cfg.price_checks_per_run <= 0:
        return set()
    cache: dict = state.prices.setdefault(site, {})
    scope = sorted(pid for pid, p in cur.items()
                   if any(f.gender is None or p.get("gender") in (f.gender, "unisex") for f in feeds))
    prio = [pid for pid in scope if pid not in cache or cache[pid].get("l") != _triple(cur[pid])]
    prio_set = set(prio)
    rest = [pid for pid in scope if pid not in prio_set]
    n = len(scope) if prev is None else cfg.price_checks_per_run
    plan = prio[:n]
    room = n - len(plan)
    if rest and 0 < room < len(rest):
        slot = int(os.environ.get("GITHUB_RUN_NUMBER") or now.timestamp() // 600)
        cursor = (slot * room) % len(rest)
        rest = rest[cursor:] + rest[:cursor]
    plan += rest[:max(0, room)]

    deadline = time.monotonic() + PRICE_TIME_BUDGET
    checked, first = set(), set()
    consec = 0
    for pid in plan:
        if time.monotonic() > deadline:
            log.warning("%s 实时价格本次只查了 %d/%d 个（超时）", site, len(checked), len(plan))
            break
        try:
            r = client.prices(pid)
        except BlockedError as e:
            log.warning("%s 价格接口被拦：%s", site, e)
            break
        except Exception as e:  # noqa: BLE001
            consec += 1
            log.warning("%s 查 %s 价格出错：%r", site, pid, e)
            if consec >= DETAIL_MAX_CONSEC_ERR:
                break
            continue
        consec = 0
        checked.add(pid)
        lt = _triple(cur[pid])
        rt = None if r is None else _triple(r)
        old = cache.get(pid) or {}
        if rt is not None and rt != lt and old.get("r") is None:
            first.add(pid)
        cache[pid] = {"l": lt, "r": rt}

    fixed = 0
    for pid in scope:
        c = cache.get(pid)
        if not c or c.get("r") is None:
            continue
        if pid not in checked and c.get("l") != _triple(cur[pid]):
            continue                                     # 列表价变了、本次没轮到复查：先用列表价
        if c["r"] != _triple(cur[pid]):
            fixed += 1
        cur[pid]["price"], cur[pid]["min"], cur[pid]["max"] = c["r"]
    known = set(cur) | set((prev or {}).get("products") or {})
    for pid in [k for k in cache if k not in known]:
        del cache[pid]
    log.info("%s 实时价格：查了 %d 个，%d 个和列表价不同", site, len(checked), fixed)
    return first


# ======================= 全场活动（折上折）=======================
def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def detect_promo(site: str, old: dict, cur: dict, meta: dict, now: datetime,
                 ignore: set | None = None) -> list[dict]:
    """同一时段大量商品同时降价 → 全场活动开始；活动价持续回升 → 结束。

    - 开始：改价可能分几轮生效，在 PROMO_WINDOW_HOURS 内累计降价商品，够三成就算开始
    - 结束：记下每个商品的活动价，一半以上回升 5% 以上、并持续 PROMO_END_CONFIRM_MIN 分钟才算结束。
      改价后十几分钟内，不同 CDN 节点会新旧价格来回返回，单次回升不作数
    - 结束后 PROMO_REANNOUNCE_HOURS 内又识别到开始：视为同一场活动，只记录不推送
    只在有价格变化或状态变化时才写状态，免得每次运行都产生提交。
    """
    common = [k for k, o in old.items() if not o.get("miss") and k in cur and o.get("min") and cur[k].get("min")]
    if len(common) < 20:
        return []
    t = now.isoformat(timespec="seconds")
    promos = meta.get("promo") or {}
    st = dict(promos.get(site) or {"active": False})
    ignore = set(ignore or ())
    # 数据抖动：折扣价短暂消失、显示成原价，下一次又恢复（2026-12-02 奥莱 92 款一起这样跳了一次，
    # 恢复时被当成「再打 7 折」）。记下「从折扣价跳回原价」的商品，几小时内降回原来的价格不算降价。
    rises: dict = dict((meta.get("promo_rise") or {}).get(site) or {})
    cutoff = (now - timedelta(hours=PROMO_WINDOW_HOURS)).isoformat(timespec="seconds")
    rises = {k: v for k, v in rises.items() if v[1] >= cutoff}
    for k in common:
        o, c = old[k], cur[k]
        if (c["min"] > o["min"] * 1.03 and c.get("price") and c["min"] >= c["price"] - 0.005
                and o["min"] < c["price"] - 0.005):
            rises[k] = [o["min"], t]
        elif k in rises and c["min"] < o["min"] * 0.97 and c["min"] >= rises[k][0] - 0.005:
            ignore.add(k)                                # 只是恢复到跳动前的价格
            rises.pop(k)
    if rises != ((meta.get("promo_rise") or {}).get(site) or {}):
        if rises:
            meta.setdefault("promo_rise", {})[site] = rises
        else:
            (meta.get("promo_rise") or {}).pop(site, None)
    down = {k: round(cur[k]["min"] / old[k]["min"], 3) for k in common
            if cur[k]["min"] < old[k]["min"] * 0.97 and k not in ignore}
    events: list[dict] = []

    if st.get("active"):
        prices = dict(st.get("prices") or {})
        changed = False
        if not prices:                                   # 旧版状态没有记录活动价：用当前价格补上
            prices = {k: cur[k]["min"] for k in common}
            changed = True
        for k in down:                                   # 活动期间新一批降价：并入活动价
            if k not in prices or cur[k]["min"] < prices[k] - 0.005:
                prices[k] = cur[k]["min"]
                changed = True
        tracked = [k for k in prices if k in cur and cur[k].get("min")]
        back = [k for k in tracked if cur[k]["min"] > prices[k] * 1.05]
        if tracked and len(back) >= max(PROMO_MIN_COUNT, 0.5 * len(tracked)):
            since = st.get("end_since")
            if not since:
                st["end_since"] = t
                changed = True
            elif since <= (now - timedelta(minutes=PROMO_END_CONFIRM_MIN)).isoformat(timespec="seconds"):
                events.append({"t": t, "type": "promo_end", "site": site, "ratio": st.get("ratio", 1),
                               "count": len(back), "total": len(tracked)})
                st = {"active": False, "ended": t, "last_ratio": st.get("ratio")}
                prices = {}
                changed = True
        elif st.get("end_since"):
            st.pop("end_since")                          # 只是抖动，活动还在
            changed = True
        if changed:
            if st.get("active"):
                st["prices"] = prices
            meta.setdefault("promo", {})[site] = st
            meta.setdefault("promo_acc", {}).pop(site, None)
        return events

    acc = (meta.get("promo_acc") or {}).get(site)
    if acc and acc.get("since", "") < (now - timedelta(hours=PROMO_WINDOW_HOURS)).isoformat(timespec="seconds"):
        acc = None
    if not acc and not down:
        if site in (meta.get("promo_acc") or {}):
            del meta["promo_acc"][site]
        return []
    acc = acc or {"since": t, "down": {}}
    acc.setdefault("down", {})
    for k, r in down.items():
        acc["down"][k] = round(acc["down"].get(k, 1) * r, 3)
    for k in [k for k in acc["down"] if k in cur and k in old and cur[k].get("min") and old[k].get("min")
              and cur[k]["min"] > old[k]["min"] * 1.03]:
        acc["down"].pop(k)                               # 价格又回去了，不算
    need = max(PROMO_MIN_COUNT, PROMO_SHARE * len(common))
    if len(acc["down"]) >= need:
        ratio = _median(list(acc["down"].values()))
        recent = st.get("ended") and st["ended"] >= (now - timedelta(hours=PROMO_REANNOUNCE_HOURS)).isoformat(
            timespec="seconds")
        st = {"active": True, "ratio": ratio, "since": now.astimezone(BERLIN).date().isoformat(),
              "prices": {k: cur[k]["min"] for k in acc["down"] if k in cur and cur[k].get("min")}}
        events.append({"t": t, "type": "promo_start", "site": site, "ratio": ratio, "quiet": bool(recent),
                       "count": len(acc["down"]), "total": len(common), "pids": sorted(acc["down"])})
        meta.setdefault("promo", {})[site] = st
        meta.setdefault("promo_acc", {}).pop(site, None)
    else:
        meta.setdefault("promo_acc", {})[site] = acc
    return events


def check_banner(client: SiteClient, meta: dict, now: datetime) -> list[dict]:
    try:
        text = client.home_banner()
    except Exception as e:  # noqa: BLE001  横幅只是辅助信息，失败不影响主流程
        log.warning("%s 首页横幅读取失败：%r", client.site, e)
        return []
    if not text:
        return []
    banners = meta.setdefault("banner", {})
    old = banners.get(client.site)
    banners[client.site] = text
    if old is None or old == text:
        return []
    return [{"t": now.isoformat(timespec="seconds"), "type": "banner_change", "site": client.site,
             "old": old, "new": text}]


# ======================= 关注规则 =======================
def _plan_details(cfg: Config, state: State, catalogs: dict, new_ids: set, now: datetime,
                  budget: int, done: set):
    """确定每条规则的候选商品，以及本次要抓哪些详情页（有预算上限，超出的轮流抓）。"""
    rule_targets = {}
    priority, rest = [], []
    seen: set = set()
    n_url = 0
    for sub in cfg.subscribers:
        for rule in sub.watch:
            rkey = f"{sub.name}|{rule.rid}"
            items = (state.watch.get(rkey) or {}).get("items") or {}
            if rule.slug:
                targets = [(s, rule.slug) for s in rule.sites if s in cfg.sites]
                n_url += len(targets)
            else:
                targets = []
                for site in rule.sites:
                    cat = catalogs.get(site)
                    if cat is not None:
                        targets += [(site, p["slug"]) for p in cat.values() if rule.matches_listing(site, p)]
            rule_targets[rkey] = (sub, rule, targets)
            for site, slug in targets:
                key = (site, slug)
                if key in done:
                    continue
                urgent = bool(rule.slug) or f"{site}:{slug}" not in items or key in new_ids
                if key in seen:
                    if urgent and key in rest:
                        rest.remove(key)
                        priority.append(key)
                    continue
                seen.add(key)
                (priority if urgent else rest).append(key)
    budget = max(0, budget)
    if n_url >= budget:
        log.warning("商品链接规则有 %d 条，已占满 max_detail_pages=%d，关键词规则的商品检查不到", n_url, budget)
    rest.sort()
    room = max(0, budget - len(priority))
    if rest and room < len(rest):
        # 每次运行起点前移 room 个，保证轮一圈能覆盖全部（不写状态文件，免得每次都产生提交）
        slot = int(os.environ.get("GITHUB_RUN_NUMBER") or now.timestamp() // 600)
        cursor = (slot * room) % len(rest)
        rest = rest[cursor:] + rest[:cursor]
    return rule_targets, priority[:budget] + rest[:room]


def _fetch_details(plan, clients, catalogs, failures, deadline, fresh: bool = False):
    fetched: dict = {}
    listed = {s: {p["slug"] for p in c.values()} for s, c in catalogs.items() if c is not None}
    tries, errs, consec = defaultdict(int), defaultdict(int), defaultdict(int)
    stopped: set = set()
    for site, slug in plan:
        if site in stopped or site not in clients:
            continue
        if time.monotonic() > deadline:
            log.warning("详情页抓取超出时间预算，剩余的下次再查")
            break
        tries[site] += 1
        try:
            d = clients[site].detail(slug, fresh=fresh) if fresh else clients[site].detail(slug)
        except BlockedError as e:
            stopped.add(site)
            failures.setdefault(site, f"详情页：{e}")
            continue
        except Exception as e:  # noqa: BLE001  任何异常都不能让整次运行崩掉
            errs[site] += 1
            consec[site] += 1
            log.warning("详情页失败 %s %s: %r", site, slug, e)
            if consec[site] >= DETAIL_MAX_CONSEC_ERR:
                stopped.add(site)
            continue
        consec[site] = 0
        if d is None and slug in listed.get(site, ()):
            # 列表里还在卖，详情却 404：多半是临时问题，保持上次状态，别当成无货
            errs[site] += 1
            continue
        fetched[(site, slug)] = d
    for site, n in tries.items():
        if errs[site] >= 3 and errs[site] * 2 >= n:
            failures.setdefault(site, f"详情页大量失败（{errs[site]}/{n}）")
    return fetched


def _seed_low_history(state: State, site: str, slug: str, prev: dict, now: datetime, cache: dict) -> dict:
    """旧状态没有假库存记录：从最近 24 小时的推送记录推算（只在升级后第一次用到）。"""
    if "events" not in cache:
        cache["events"] = [e for e in state.read_events(now - timedelta(hours=GHOST_HOURS))
                           if e.get("type") in ("watch_restock", "watch_soldout")]
    lows, ghost, since = {}, {}, {}
    for e in cache["events"]:
        if e.get("site") != site or e.get("slug") != slug:
            continue
        if e["type"] == "watch_restock" and e.get("low") and len(e.get("gained") or []) == 1:
            since[e["gained"][0]] = e["t"]
        elif e["type"] == "watch_soldout":
            for g, t0 in since.items():
                if datetime.fromisoformat(e["t"]) - datetime.fromisoformat(t0) >= timedelta(minutes=GHOST_MINUTES):
                    ghost[g] = e["t"]
            since = {}
    for g in prev.get("low") or []:
        lows[g] = since.get(g) or prev.get("obs") or now.isoformat(timespec="seconds")
    return {"lows": lows, "ghost": ghost}


def process_watch(cfg: Config, state: State, clients: dict, catalogs: dict,
                  new_ids: set, now: datetime, failures: dict, deadline: float,
                  prefetched: dict | None = None, budget: int | None = None):
    prefetched = prefetched or {}
    budget = cfg.max_detail_pages if budget is None else budget
    rule_targets, plan = _plan_details(cfg, state, catalogs, new_ids, now, budget, set(prefetched))
    fetched = {**prefetched, **_fetch_details(plan, clients, catalogs, failures, deadline, fresh=True)}

    events, initial = [], defaultdict(list)
    t = now.isoformat(timespec="seconds")
    stale_skipped = 0
    seed_cache: dict = {}         # 旧状态里没有假库存记录时，从最近 24 小时的推送记录补上（只读一次）
    for rkey, (sub, rule, targets) in rule_targets.items():
        entry = state.watch.get(rkey) or {}
        items = dict(entry.get("items") or {})
        ready_before = set(entry.get("ready_sites") or [])
        alive = set()
        for site, slug in targets:
            ekey = f"{site}:{slug}"
            alive.add(ekey)
            if (site, slug) not in fetched:
                continue  # 本次没轮到 / 抓取失败，保持原状态
            d = fetched[(site, slug)]
            prev = items.get(ekey)
            # 这份数据反映的是什么时候的库存（CDN 缓存了 age 秒）
            age = int((d or {}).get("age") or 0)
            obs = (now - timedelta(seconds=age)).isoformat(timespec="seconds")
            if prev and prev.get("obs") and obs < prev["obs"]:
                # 比上次记录到变化时还旧的缓存副本：用它会把刚卖完的又当成有货（12-14 Cerium Jacket 误报）
                stale_skipped += 1
                continue
            if d is None:
                cur = {"site": site, "slug": slug, "name": (prev or {}).get("name", slug),
                       "img": (prev or {}).get("img"), "a": [], "low": [], "p": None, "r": None}
            else:
                wanted = [v for v in d["variants"] if rule.wants_variant(v, d["has_sizes"])]
                av = [v for v in wanted if v["status"] in AVAILABLE]
                cur = {
                    "site": site, "slug": slug, "name": d["name"], "img": (prev or {}).get("img") or d["img"],
                    "a": sorted({f"{v['colour']}|{v['size']}" for v in av}),
                    "low": sorted({f"{v['colour']}|{v['size']}" for v in av if v["status"] == "LowStock"}),
                    "p": min((v["price"] for v in av if v["price"] is not None), default=None),
                    "r": max((v["regular"] for v in av if v["regular"] is not None), default=None),
                }
            # 假库存识别：「库存紧张」的颜色尺码从出现到消失的时长。真能买的最后一件几分钟就被抢走；
            # 挂了很久都没人买走的（12-15 Bird Head Toque Mongoose / Rune 挂了一小时，加购物车提示
            # 「due to low inventory」）是买不了的假库存，24 小时内它再冒出来就不推。
            if prev is not None and "lows" not in prev:
                prev = {**prev, **_seed_low_history(state, site, slug, prev, now, cache=seed_cache)}
            lows = dict((prev or {}).get("lows") or {})        # 正在「库存紧张」的颜色尺码 → 出现时间
            ghost_cut = (now - timedelta(hours=GHOST_HOURS)).isoformat(timespec="seconds")
            ghost = {k: v for k, v in ((prev or {}).get("ghost") or {}).items() if v >= ghost_cut}
            for g in list(lows):
                if g not in cur["a"]:
                    if now - datetime.fromisoformat(lows[g]) >= timedelta(minutes=GHOST_MINUTES):
                        ghost[g] = t
                    del lows[g]
                elif g not in cur["low"]:
                    del lows[g]                               # 变成正常有货了：是真库存
            for g in cur["low"]:
                lows.setdefault(g, t)
            cur["lows"], cur["ghost"] = lows, ghost
            same = prev is not None and all(cur.get(k) == prev.get(k) for k in ("a", "low", "p"))
            if same and prev.get("obs"):
                cur["obs"] = prev["obs"]                  # 没变化就不改时间，免得每次都改状态文件
            elif not same:
                cur["obs"] = obs
            items[ekey] = cur
            base = dict(site=site, slug=slug, name=cur["name"], img=cur["img"], rule=rule.name,
                        sub=sub.name, url=clients[site].product_url(slug), price=cur["p"],
                        regular=cur["r"], avail=cur["a"], low=bool(cur["low"]), age=age)
            if prev is None:
                # 规则在这个站刚建立时静默记录；之后新出现的符合商品才提醒
                if site in ready_before and cur["a"] and not rule.price_only:
                    events.append({"t": t, "type": "watch_match", **base})
                continue
            gained = sorted(set(cur["a"]) - set(prev.get("a") or []))
            if prev.get("pushed_at"):
                cur["pushed_at"] = prev["pushed_at"]
            if rule.price_only:
                gained = []                              # 已经买了：补货不提醒，只看降价
            if gained:
                # 最后几件库存时，加购/取消会让状态在有货、无货之间来回跳，几小时内只推一次
                quiet = bool(prev.get("pushed_at")) and prev["pushed_at"] >= (
                    now - timedelta(minutes=RESTOCK_QUIET_MINUTES)).isoformat(timespec="seconds")
                solid = any(g not in cur["low"] for g in gained)
                if not solid and all(g in ghost for g in gained):
                    quiet = True                              # 之前挂了很久都没卖掉的假库存又冒出来
                if not quiet:
                    cur["pushed_at"] = t
                first_colour = gained[0].split("|", 1)[0]
                colour_img = ((d or {}).get("colour_img") or {}).get(first_colour)
                colour_id = ((d or {}).get("colour_ids") or {}).get(first_colour)
                n_colours = len({v["colour"] for v in (d or {}).get("variants") or []})
                ev = {"t": t, "type": "watch_restock", "gained": gained, **base, "quiet": quiet,
                      "low": any(g in cur["low"] for g in gained),
                      "solid": solid,   # 至少有一个是正常有货
                      "img": colour_img or cur["img"], "multi_colour": n_colours > 1}
                if colour_id:
                    ev["url"] = f"{base['url']}?colour={colour_id}"   # 点开推送直接是补货的颜色
                    ev["colour_preset"] = first_colour
                events.append(ev)
            elif cur["a"] and prev.get("p") and cur["p"] and cur["p"] < prev["p"] - 0.005:
                events.append({"t": t, "type": "watch_price", "old_price": prev["p"], **base})
            if prev.get("a") and not cur["a"]:
                events.append({"t": t, "type": "watch_soldout", **base})

        # 确认下架 / 不再符合条件的移除；以后重新出现会按「新上架符合条件」提醒
        for ekey in list(items):
            site = ekey.split(":", 1)[0]
            if ekey not in alive and catalogs.get(site) is not None:
                del items[ekey]

        ready_now = set(ready_before)
        for s in rule.sites:
            if s not in cfg.sites or (not rule.slug and catalogs.get(s) is None):
                continue
            if all(f"{s}:{g}" in items for ss, g in targets if ss == s):
                ready_now.add(s)
        announced = bool(entry.get("announced"))
        if not announced and ready_now:
            initial[sub.name].append((rule.name, [e for e in items.values() if e["a"]]))
            announced = True
        state.watch[rkey] = {"sub": sub.name, "rule": rule.name, "ready_sites": sorted(ready_now),
                             "announced": announced, "items": items}

    for k in list(state.watch):
        if k not in rule_targets:
            del state.watch[k]
    if stale_skipped:
        log.info("关注清单：%d 份缓存旧数据已忽略", stale_skipped)
    return events, initial


# ======================= 主流程 =======================
def run(cfg: Config, state: State, http, bark: Bark, now: datetime | None = None) -> dict:
    now = now or _now()
    started = time.monotonic()
    clients = {s: SiteClient(http, s, cfg.country, cfg.language,
                             build_id=(state.meta.get("build_id") or {}).get(s)) for s in cfg.sites}
    catalogs: dict[str, dict | None] = {}
    events: list[dict] = []
    failures: dict[str, str] = {}
    sys_msgs: list[str] = []
    baseline_sites = []
    new_ids = set()
    anomaly = state.meta.setdefault("anomaly", {})

    for site in cfg.sites:
        label = SITES[site]["label"]
        try:
            cur = clients[site].catalog(cfg.categories)
        except Exception as e:  # noqa: BLE001
            log.error("%s 列表抓取失败：%r", site, e, exc_info=not isinstance(e, FetchError))
            failures[site] = str(e) if isinstance(e, FetchError) else f"{type(e).__name__}: {e}"
            catalogs[site] = None
            continue
        prev = state.get_catalog(site)
        try:
            first_priced = refresh_prices(cfg, state, clients[site], site, cur, prev, now)
        except Exception:  # noqa: BLE001
            log.exception("%s 实时价格校正出错，本次用列表价", site)
            first_priced = set()
        evs, note, snap = diff_catalog(site, prev, cur, now)
        if note == "anomaly":
            anomaly[site] = anomaly.get(site, 0) + 1
            if anomaly[site] <= ANOMALY_HOLD_RUNS:
                log.warning("%s 商品变化异常大，本次忽略（第 %d 次）", site, anomaly[site])
                catalogs[site] = prev["products"]   # 关注规则继续用旧快照，不误删
                continue
            old_ok = {k for k, v in prev["products"].items() if not v.get("miss")}
            if len(old_ok - cur.keys()) <= 0.1 * len(old_ok):
                # 老商品基本都在、只是一下子多了很多：奥莱进了一大批货。持续了几次说明不是数据抖动，照常推上新
                log.warning("%s 一次新增 %d 款，确认是真的进货", site, len(cur.keys() - old_ok))
                evs, _, snap = diff_catalog(site, prev, cur, now, force=True)
            else:
                # 持续异常 → 接受为新基线，关注规则在这个站重新静默初始化
                _, _, snap = diff_catalog(site, None, cur, now)
                for w in state.watch.values():
                    w["ready_sites"] = [s for s in w.get("ready_sites") or [] if s != site]
                sys_msgs.append(f"⚠️ {label}商品列表变化异常大且持续，已重新建立基线（本次不推送上新/下架）")
                evs = []
        anomaly.pop(site, None)
        state.catalog[site] = snap
        catalogs[site] = snap["products"]
        if note == "baseline":
            baseline_sites.append(f"{label} {len(cur)} 款")
        elif not note:
            evs += detect_promo(site, prev["products"], snap["products"], state.meta, now, ignore=first_priced)
        events += evs
        new_ids |= {(site, e["slug"]) for e in evs if e["type"] in ("new_product", "back_in_catalog")}

    # ----- 首页活动横幅（有人订阅才抓） -----
    for site in BANNER_SITES:
        if site in clients and catalogs.get(site) is not None and any(
                site in s.feed.banner for s in cfg.subscribers):
            events += check_banner(clients[site], state.meta, now)

    # ----- 给全站动态补充尺码库存（feed 里设置了 sizes 的人才需要） -----
    deadline = started + DETAIL_TIME_BUDGET
    promo_sites = {e["site"] for e in events if e["type"] == "promo_start"}
    feed_keys = []
    for sub in cfg.subscribers:
        if not sub.feed.sizes:
            continue
        wanted = [e for e in events
                  if e["type"] in ("new_product", "back_in_catalog", "price_drop", "colour_sale", "new_colour")
                  and sub.feed.wants(e)
                  and not (e["type"] == "price_drop" and e["site"] in promo_sites)]
        # 各颜色价格不一样的新配色 / 上新优先查详情：不查就说不清新颜色本身打不打折
        wanted.sort(key=lambda e: not (e["type"] in ("new_colour", "new_product")
                                       and (e.get("max") or 0) > (e.get("min") or 0) + 0.005))
        feed_keys += [(e["site"], e["slug"]) for e in wanted]
        for e in events:
            if e["type"] == "promo_start" and e["site"] in sub.feed.promo:
                prods = catalogs[e["site"]]
                cands = [prods[k] for k in e["pids"] if k in prods and sub.feed.passes_filters(prods[k])]
                cands.sort(key=lambda p: (bool(NON_APPAREL.search(p["name"])),
                                          (p.get("min") or 0) / p["price"] if p.get("price") else 1))
                feed_keys += [(e["site"], p["slug"]) for p in cands[:30]]
    feed_keys = list(dict.fromkeys(feed_keys))[:max(0, cfg.max_detail_pages)]
    feed_details = _fetch_details(feed_keys, clients, catalogs, failures, deadline) if feed_keys else {}

    try:
        watch_events, initial = process_watch(cfg, state, clients, catalogs, new_ids, now, failures,
                                              deadline=deadline, prefetched=feed_details,
                                              budget=max(cfg.max_detail_pages - len(feed_keys),
                                                         min(WATCH_MIN_DETAILS, cfg.max_detail_pages)))
    except Exception as e:  # noqa: BLE001
        log.exception("关注规则处理出错")
        watch_events, initial = [], {}
        sys_msgs.append(f"⚠️ 关注清单处理出错：{type(e).__name__}: {e}")
    events += watch_events

    # ----- 失败计数 / 拦截提醒（计数封顶，避免故障期间每次运行都改状态文件） -----
    fails = state.meta.setdefault("fail", {})
    alerted = state.meta.setdefault("fail_alerted", {})
    for site in cfg.sites:
        label = SITES[site]["label"]
        if site in failures:
            fails[site] = min(fails.get(site, 0) + 1, FAIL_ALERT_AFTER)
            if fails[site] >= FAIL_ALERT_AFTER and not alerted.get(site):
                alerted[site] = True
                sys_msgs.append(f"⚠️ {label}已连续 {FAIL_ALERT_AFTER} 次抓取失败：{failures[site]}\n"
                                "如果一直这样，多半是 GitHub 机房 IP 被网站拦了，见 README「被拦截怎么办」")
        else:
            if alerted.get(site):
                sys_msgs.append(f"✅ {label}抓取已恢复正常")
            fails.pop(site, None)
            alerted.pop(site, None)
    state.meta["build_id"] = {s: c.build_id for s, c in clients.items() if c.build_id}

    # ----- 推送 -----
    if baseline_sites:
        msg = "✅ 监控已启动：" + "、".join(baseline_sites) + "\n已记录当前状态，之后有上新/降价/补货才会推送。"
        for sub in cfg.subscribers:
            bark.send(sub, Push(title="始祖鸟监控已启动", body=msg))
    for sub in cfg.admins:
        for m in sys_msgs:
            bark.send(sub, Push(title="始祖鸟监控 · 系统", body=m, level="passive"))

    for sub in cfg.subscribers:
        if initial.get(sub.name):
            bark.send(sub, initial_push(initial[sub.name]))
        mine = [e for e in watch_events if e["sub"] == sub.name and e["type"] != "watch_soldout"
                and not e.get("quiet")]
        for p in watch_pushes(mine):
            bark.send(sub, p)
        watched = {(e["site"], e["slug"]) for e in mine}
        wanted = [e for e in events if sub.feed.wants(e) and (e["site"], e.get("slug")) not in watched]
        my_promo_sites = {e["site"] for e in wanted if e["type"] == "promo_start"}
        for e in wanted:
            if e["type"] in ("promo_start", "promo_end"):
                bark.send(sub, promo_push(e, catalogs.get(e["site"]) or {}, cfg.country, cfg.language,
                                          sub.feed, feed_details))
            elif e["type"] == "banner_change":
                bark.send(sub, banner_push(e, cfg.country, cfg.language))
        feed = [e for e in wanted if e["type"] in ("new_product", "back_in_catalog", "price_drop", "colour_sale",
                                                   "new_colour")
                and not (e["type"] == "price_drop" and e["site"] in my_promo_sites)]   # 折上折时降价已在活动推送里
        # 因为短袖 / 裤子 / 不在关注系列而没推的，按站点计数，在推送末尾提一句
        hidden: dict[str, int] = defaultdict(int)
        for e in events:
            if (e["type"] in ("new_product", "back_in_catalog", "price_drop", "colour_sale", "new_colour")
                    and sub.feed.wants(e, by_name=False) and not sub.feed.wants(e)):
                hidden[e["site"]] += 1
        hint = ""
        for p in feed_pushes(feed, cfg.country, cfg.language, hint, sizes=sub.feed.sizes, details=feed_details,
                             gender=sub.feed.gender, hidden=hidden):
            bark.send(sub, p)

    state.log_events(events)
    changed = state.save()
    summary = {
        "sites": {s: (len(c) if c is not None else None) for s, c in catalogs.items()},
        "events": len(events), "failures": failures, "changed_files": changed,
        "pushes": len(bark.sent), "seconds": round(time.monotonic() - started, 1),
    }
    log.info("完成：%s", summary)
    return summary


# ======================= 关注清单快速复查 =======================
def quick_watch(cfg: Config, state: State, http, bark: Bark, now: datetime | None = None) -> int:
    """只查关注清单：用上次保存的商品列表找到目标商品，抓详情页，有补货 / 降价就推。

    热门尺码补货常常只有一两件，几分钟就被买走（2026-12-14 Cerium Jacket 黑 M 补货不到 10 分钟就没了），
    所以在 10 分钟一次的完整检查之间，再穿插几次只看关注清单的轻量检查（每次只抓几个详情页）。
    """
    now = now or _now()
    clients = {s: SiteClient(http, s, cfg.country, cfg.language,
                             build_id=(state.meta.get("build_id") or {}).get(s)) for s in cfg.sites}
    catalogs = {s: ((state.get_catalog(s) or {}).get("products")) for s in cfg.sites}
    failures: dict[str, str] = {}
    try:
        events, initial = process_watch(cfg, state, clients, catalogs, set(), now, failures,
                                        deadline=time.monotonic() + 90, budget=WATCH_MIN_DETAILS)
    except Exception:  # noqa: BLE001
        log.exception("快速复查关注清单出错")
        return 0
    for sub in cfg.subscribers:
        if initial.get(sub.name):
            bark.send(sub, initial_push(initial[sub.name]))
        mine = [e for e in events if e["sub"] == sub.name and e["type"] != "watch_soldout" and not e.get("quiet")]
        for p in watch_pushes(mine):
            bark.send(sub, p)
    state.meta["build_id"] = {**(state.meta.get("build_id") or {}),
                              **{s: c.build_id for s, c in clients.items() if c.build_id}}
    state.log_events(events)
    log.info("快速复查关注清单：%d 个事件%s", len(events), f"，失败 {failures}" if failures else "")
    return len(events)


def commit_state(path: str = "state") -> None:
    """持续运行时把状态及时提交回仓库：任务中途被 GitHub 停掉，下一个任务也能接着用最新状态，不会重复推送。
    只在 GitHub Actions 里（设置了 ARCMON_GIT_COMMIT=1）才提交。"""
    if os.environ.get("ARCMON_GIT_COMMIT") != "1":
        return
    import subprocess

    # 提交和 rebase 都要有作者信息（12-15 第一次持续运行时 rebase 因为没设身份失败，状态拖到任务结束才保存）
    bot = "github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com"
    env = {**os.environ, "GIT_AUTHOR_NAME": bot[0], "GIT_AUTHOR_EMAIL": bot[1],
           "GIT_COMMITTER_NAME": bot[0], "GIT_COMMITTER_EMAIL": bot[1]}

    def git(*args: str) -> bool:
        r = subprocess.run(["git", *args], capture_output=True, text=True, env=env)
        if r.returncode != 0 and args[0] not in ("diff",):
            log.warning("git %s 失败：%s", args[0], (r.stderr or r.stdout).strip()[:300])
        return r.returncode == 0

    try:
        git("add", "-A", path)
        if git("diff", "--cached", "--quiet"):
            return
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        git("commit", "-m", f"state: {stamp} [skip ci]")
        branch = os.environ.get("GITHUB_REF_NAME", "main")
        for _ in range(3):
            if git("pull", "--rebase", "-X", "theirs", "origin", branch) and git("push"):
                return
            time.sleep(5)
        log.warning("状态提交失败，任务结束时会再试")
    except Exception:  # noqa: BLE001
        log.exception("状态提交出错")


def run_loop(cfg: Config, state: State, http, bark: Bark, minutes: float = 0,
             full_every: float = 10, clock=time.monotonic, sleep=time.sleep) -> int:
    """持续运行 minutes 分钟：每 full_every 分钟完整检查一次（上新、降价、活动），
    其间每 quick_watch_minutes 分钟查一次关注清单。minutes=0 时只完整检查一次。

    2026-12-15 统计：原来每次任务只跑约 8 分钟，两次任务之间常有 2～18 分钟没人查，只有 56% 的时间在监控。
    现在一个任务连续跑 50 分钟，下一个任务排队等着接班，空档只剩任务启动的一分钟左右。
    """
    start = clock()
    step = cfg.quick_watch_minutes * 60 if any(sub.watch for sub in cfg.subscribers) else 0
    if minutes <= 0 or not step:
        # 没有关注清单就不需要持续运行：上新、降价每 10 分钟由新任务完整检查一次就够了，也少占 GitHub 资源
        run(cfg, state, http, bark)
        return 1
    end = start + minutes * 60
    full_step = full_every * 60
    next_full, next_watch, fulls = start, start + step, 0
    while True:
        t = clock()
        if t >= end:
            break
        if t >= next_full and end - t > 3 * 60:      # 剩下不到 3 分钟就不开始新的完整检查，留给下一个任务
            # 完整检查要先抓列表、校正价格，两分钟左右才轮到关注清单；先用上次的列表快速查一遍关注清单
            if step:
                quick_watch(cfg, state, http, bark)
            run(cfg, state, http, bark)
            commit_state()
            fulls += 1
            next_full = max(next_full + full_step, clock() + 60)
            next_watch = clock() + step if step else end
            continue
        if step and t >= next_watch:
            if quick_watch(cfg, state, http, bark):
                state.save()
                commit_state()
            next_watch = max(next_watch + step, clock() + 20)
            continue
        wake = min(next_watch if step else end, next_full if end - next_full > 3 * 60 else end, end)
        sleep(max(1.0, wake - clock()))
    state.save()
    log.info("持续监控结束：%.1f 分钟，完整检查 %d 次", (clock() - start) / 60, fulls)
    return fulls


# ======================= 每日汇总 =======================
def digest(cfg: Config, state: State, bark: Bark, now: datetime | None = None) -> int:
    now = now or _now()
    events = state.read_events(now - timedelta(hours=24))
    local = now.astimezone(BERLIN)
    names = {"new_product": "上新", "new_colour": "新配色", "price_drop": "降价", "colour_sale": "更多颜色打折",
             "back_in_catalog": "重新上架", "removed": "下架"}
    count = 0
    for sub in cfg.subscribers:
        if not sub.digest:
            continue
        mine = [e for e in events if e["type"] in names and sub.feed.passes_filters(e)]
        blocks = []
        for site in cfg.sites:
            evs = [e for e in mine if e["site"] == site]
            c = defaultdict(int)
            for e in evs:
                c[e["type"]] += 1
            parts = [f"{names[t]} {c[t]}" for t in names if c[t]]
            blocks.append(f"{SITES[site]['label']}：" + (" · ".join(parts) if parts else "无变化"))
            pr = (state.meta.get("promo") or {}).get(site) or {}
            if pr.get("active"):
                blocks.append(f"🔥 {SITES[site]['label']}折上折进行中（约再打 {round(pr['ratio'] * 10, 1):g}折，"
                              f"{pr.get('since', '')} 开始）")

        hi = [e for e in mine if e["type"] in ("new_product", "price_drop", "back_in_catalog")]
        hi.sort(key=lambda e: -discount_pct(e.get("min"), e.get("price")))
        if hi:
            blocks.append("—— 今日值得看 ——")
            for e in hi[:6]:
                z = zhe(e.get("min"), e.get("price"))
                blocks.append(f"• [{SITES[e['site']]['label']}{names[e['type']]}] {e['name']} {eur(e['min'])}"
                              + (f" {z}" if z else ""))

        if sub.watch:
            blocks.append("—— 你的关注 ——")
            hits = [e for e in events if e.get("sub") == sub.name and e["type"].startswith("watch_")
                    and e["type"] != "watch_soldout"]
            if hits:
                blocks.append(f"今天共提醒 {len(hits)} 次")
            for rule in sub.watch:
                items = (state.watch.get(f"{sub.name}|{rule.rid}") or {}).get("items") or {}
                have = sorted((i for i in items.values() if i.get("a")), key=lambda i: i.get("p") or 0)
                if not have:
                    blocks.append(f"【{rule.name}】暂无货")
                    continue
                first = have[0]
                more = f" 等 {len(have)} 款" if len(have) > 1 else ""
                blocks.append(f"【{rule.name}】{first['name']} {sizes_text(first['a'])} {eur(first['p'])}{more}")

        site0 = "outlet" if "outlet" in cfg.sites else cfg.sites[0]
        bark.send(sub, Push(
            title=f"始祖鸟日报 {local:%m-%d}",
            body="\n".join(blocks)[:1800],
            url=category_url(site0, cfg.country, cfg.language, sub.feed.gender),
            group="始祖鸟·日报",
        ))
        count += 1
    return count


# ======================= 连通性测试 =======================
def selftest(cfg: Config, http, bark: Bark) -> bool:
    lines, ok_all = [f"抓取方式：{getattr(http, 'engine', '?')}"], True
    for site in cfg.sites:
        c = SiteClient(http, site, cfg.country, cfg.language)
        label = SITES[site]["label"]
        try:
            d = c.listing_page(cfg.categories[0], 0, 5)
            total = (d.get("pagination") or {}).get("totalCount")
            first = (d.get("productList") or [{}])[0]
            line = f"✅ {label} 列表：{cfg.categories[0]} 共 {total} 款"
            det = c.detail(first["slug"]) if first.get("slug") else None
            if det:
                n_av = sum(v["status"] in AVAILABLE for v in det["variants"])
                line += f"；详情页 ✓（{det['name']}：{n_av}/{len(det['variants'])} 个颜色尺码有货）"
            else:
                line += "；详情页 ✗"
                ok_all = False
        except Exception as e:  # noqa: BLE001
            line = f"❌ {label}：{e}"
            ok_all = False
        lines.append(line)
    body = "\n".join(lines)
    print(body)
    for sub in cfg.subscribers:
        bark.send(sub, Push(title="🧪 始祖鸟监控 · 连接测试", body=body))
    return ok_all
