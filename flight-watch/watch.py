#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
机票价格监控（自用，多平台）
数据源：
  - 同程：机票价格日历接口（直飞航线逐日最低价，一次请求覆盖整段日期）
  - 携程：H5 最低价日历接口（逐日最低价；非直飞日会是中转组合价，入库前会过滤）
存储：SQLite（data/prices.db），每条价格带 source 字段标明平台
推送：企业微信群机器人 / PushPlus（环境变量配置）

用法：
  python watch.py                 # 抓取一次 -> 入库 -> 分析 -> 控制台输出（可推送）
  python watch.py --report        # 不联网，看本地最新快照并刷新看板
  python watch.py --history HGH-YLX 2027-01-28   # 查看某天各平台价格历史
  python watch.py --no-push       # 本次只打印，不推送
  python watch.py --open          # 跑完自动打开看板
"""

import argparse
import json
import os
import random
import sqlite3
import sys
import time
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

TONGCHENG_API = "https://www.ly.com/flights/api/getpricecalendar"
CTRIP_API = ("https://m.ctrip.com/restapi/soa2/15380/bjjson/"
             "FlightIntlAndInlandLowestPriceSearch")
# 携程 H5 会话参数：从真实页面请求中抓取；若失效，脚本会明确报"抓取失败"
CTRIP_CID = "09031067315704423432"
CTRIP_SESSION = "b8e5fed-8a5b-436b-825a-199debca49ce"
CTRIP_VID = "1795746728273.b458PdcktgR9"
CTRIP_VERSION = "2026.11.26"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
BASE_DIR = Path(__file__).resolve().parent

SOURCE_NAMES = {"tongcheng": "同程", "ctrip": "携程"}
WEEK_CN = "一二三四五六日"

SCHEMA = """
CREATE TABLE IF NOT EXISTS price_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    route      TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'tongcheng',
    fetched_at TEXT NOT NULL,
    fly_date   TEXT NOT NULL,
    price      INTEGER NOT NULL,
    flightno   TEXT,
    dep_time   TEXT,
    arr_time   TEXT,
    discount   REAL
);
CREATE INDEX IF NOT EXISTS idx_ph_route_date ON price_history(route, source, fly_date);
CREATE INDEX IF NOT EXISTS idx_ph_fetched ON price_history(fetched_at);

CREATE TABLE IF NOT EXISTS alerts (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    route    TEXT NOT NULL,
    source   TEXT NOT NULL DEFAULT 'tongcheng',
    fly_date TEXT NOT NULL,
    kind     TEXT NOT NULL,
    price    INTEGER NOT NULL,
    sent_at  TEXT NOT NULL,
    UNIQUE(route, source, fly_date, kind, price)
);
"""


def log(msg=""):
    print(msg, flush=True)


def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def source_name(source):
    return SOURCE_NAMES.get(source, source)


def week_cn(iso_date):
    return "周" + WEEK_CN[date.fromisoformat(iso_date).weekday()]


def post_json(url, payload, headers=None, timeout=25):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    h = {"Content-Type": "application/json;charset=utf-8", "User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


# ---------- 数据源：同程 ----------

def fetch_tongcheng(route, cfg):
    payload = {
        "StartPort": route["from"],
        "EndPort": route["to"],
        "QueryBegDate": date.today().isoformat(),
        "QueryEndDate": cfg["query"]["end_date"],
        "QueryType": 1,
        "travelTypes": [1],
        "flat": 1,
        "plat": 1,
        "isFromKylin": 1,
        "refid": "0",
    }
    headers = {"Origin": "https://www.ly.com", "Referer": "https://www.ly.com/flights/"}
    last_err = None
    for attempt in range(1, 4):
        try:
            data = post_json(TONGCHENG_API, payload, headers)
            if data.get("resCode") != 0:
                raise RuntimeError(f"resCode={data.get('resCode')} {data.get('resDesc')}")
            rows = (data.get("body") or {}).get("fzpriceinfos") or []
            log(f"  {route['label']} / 同程：返回 {len(rows)} 个有航班的日期")
            return rows
        except Exception as e:  # noqa: BLE001
            last_err = e
            log(f"  同程第 {attempt} 次请求失败：{e}")
            time.sleep(2 * attempt)
    raise RuntimeError(f"{route['label']} / 同程抓取失败：{last_err}")


# ---------- 数据源：携程 ----------

def _ctrip_date(value):
    try:
        ms = int(str(value).split("(")[1].split("+")[0])
        return datetime.fromtimestamp(ms / 1000, tz=timezone(timedelta(hours=8))).date().isoformat()
    except Exception:  # noqa: BLE001
        return None


def _ctrip_head():
    return {
        "cid": CTRIP_CID, "ctok": "", "cver": "", "lang": "01", "sid": "8888",
        "syscode": "09", "auth": "", "xsid": "",
        "extension": [
            {"name": "Flt_SubChannel", "value": ""},
            {"name": "mystery", "value": "MDkwMzEwNjczMTU3MDQ0MjM0MzIu"},
            {"name": "sessionId", "value": CTRIP_SESSION},
            {"name": "Flt_SessionId", "value": "1"},
            {"name": "vid", "value": CTRIP_VID},
            {"name": "pageName", "value": "FIRST"},
            {"name": "aId", "value": ""},
            {"name": "sId", "value": ""},
            {"name": "ouId", "value": ""},
            {"name": "sourceId", "value": ""},
            {"name": "exmktID", "value": ""},
            {"name": "env", "value": "h5"},
            {"name": "version", "value": CTRIP_VERSION},
            {"name": "platform.source", "value": "H5"},
            {"name": "aid"},
            {"name": "sid"},
            {"name": "protocal", "value": "https"},
            {"name": "flt_app_session_transactionId", "value": ""},
        ],
    }


def fetch_ctrip(route, cfg):
    payload = {
        "searchType": 1,
        "departNewCityCode": route["from"],
        "arriveNewCityCode": route["to"],
        "passengerList": [{"passengerCount": 1, "passengerType": "Adult"}],
        "grade": 1,
        "calendarSelections": [{"selectionType": 8, "selectionContent": ["1"]}],
        "startDate": date.today().isoformat(),
        "flag": 0,
        "channelName": "MobileH5",
        "lowPriceExtendInfo": [],
        "head": _ctrip_head(),
    }
    url = (f"{CTRIP_API}?_fxpcqlniredt={CTRIP_CID}"
           f"&x-traceID={CTRIP_CID}-{int(time.time() * 1000)}-{random.randint(100000, 999999)}")
    headers = {"Origin": "https://m.ctrip.com",
               "Referer": "https://m.ctrip.com/html5/flight/taro/first"}
    last_err = None
    for attempt in range(1, 4):
        try:
            data = post_json(url, payload, headers)
            ack = (data.get("responseStatus") or {}).get("Ack")
            if ack != "Success":
                raise RuntimeError(f"Ack={ack}")
            rows = []
            for item in data.get("priceList") or []:
                d = _ctrip_date(item.get("departDate"))
                p = parse_price(item.get("price"))
                if not d or p is None:
                    continue
                rows.append({
                    "flydate": d, "week": week_cn(d), "price": p,
                    "flightno": "", "flytime": "", "arrtime": "", "discount": None,
                })
            log(f"  {route['label']} / 携程：返回 {len(rows)} 天价格")
            return rows
        except Exception as e:  # noqa: BLE001
            last_err = e
            log(f"  携程第 {attempt} 次请求失败：{e}")
            time.sleep(2 * attempt)
    raise RuntimeError(f"{route['label']} / 携程抓取失败：{last_err}")


# ---------- 存储 ----------

def migrate(con):
    cols = [r[1] for r in con.execute("PRAGMA table_info(price_history)")]
    if "source" not in cols:
        con.execute("ALTER TABLE price_history ADD COLUMN source TEXT NOT NULL DEFAULT 'tongcheng'")
    acols = [r[1] for r in con.execute("PRAGMA table_info(alerts)")]
    if "source" not in acols:
        con.executescript("""
        ALTER TABLE alerts RENAME TO alerts_old;
        CREATE TABLE alerts (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            route    TEXT NOT NULL,
            source   TEXT NOT NULL DEFAULT 'tongcheng',
            fly_date TEXT NOT NULL,
            kind     TEXT NOT NULL,
            price    INTEGER NOT NULL,
            sent_at  TEXT NOT NULL,
            UNIQUE(route, source, fly_date, kind, price)
        );
        INSERT INTO alerts(route, source, fly_date, kind, price, sent_at)
            SELECT route, 'tongcheng', fly_date, kind, price, sent_at FROM alerts_old;
        DROP TABLE alerts_old;
        """)
    con.commit()


def db_connect(cfg, config_dir):
    db_path = Path(cfg.get("db_path", "data/prices.db"))
    if not db_path.is_absolute():
        db_path = config_dir / db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)
    migrate(con)
    return con, db_path


def route_key(route):
    return f"{route['from']}-{route['to']}"


def parse_price(value):
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def discount_text(value):
    try:
        d = float(value)
    except (TypeError, ValueError):
        return ""
    if d > 10:
        d = d / 10.0
    return f"{d:.1f}折"


def clock(value):
    if not value:
        return ""
    parts = str(value).split()
    return parts[-1][:5] if parts else ""


def store_rows(con, key, source, fetched_at, rows):
    payload = []
    for r in rows:
        p = parse_price(r.get("price"))
        if p is None or not r.get("flydate"):
            continue
        try:
            disc = float(r.get("discount")) if r.get("discount") not in (None, "") else None
        except (TypeError, ValueError):
            disc = None
        payload.append((key, source, fetched_at, r["flydate"], p, r.get("flightno"),
                        r.get("flytime"), r.get("arrtime"), disc))
    con.executemany(
        "INSERT INTO price_history(route, source, fetched_at, fly_date, price, flightno, dep_time, arr_time, discount) "
        "VALUES (?,?,?,?,?,?,?,?,?)", payload)
    con.commit()
    return len(payload)


def previous_snapshot(con, key, source, before_ts):
    row = con.execute(
        "SELECT MAX(fetched_at) FROM price_history WHERE route=? AND source=? AND fetched_at<?",
        (key, source, before_ts)).fetchone()
    prev_ts = row[0]
    if not prev_ts:
        return {}
    cur = con.execute(
        "SELECT fly_date, MIN(price) FROM price_history "
        "WHERE route=? AND source=? AND fetched_at=? GROUP BY fly_date",
        (key, source, prev_ts))
    return {d: p for d, p in cur}


def historical_min(con, key, source, fly_date, lookback_days, before_ts):
    since = (datetime.now() - timedelta(days=lookback_days)).isoformat(timespec="seconds")
    row = con.execute(
        "SELECT MIN(price), COUNT(DISTINCT fetched_at) FROM price_history "
        "WHERE route=? AND source=? AND fly_date=? AND fetched_at>=? AND fetched_at<?",
        (key, source, fly_date, since, before_ts)).fetchone()
    return row[0], row[1] or 0


def record_alert(con, key, source, fly_date, kind, price):
    cur = con.execute(
        "INSERT OR IGNORE INTO alerts(route, source, fly_date, kind, price, sent_at) "
        "VALUES (?,?,?,?,?,?)",
        (key, source, fly_date, kind, price, datetime.now().isoformat(timespec="seconds")))
    con.commit()
    return cur.rowcount == 1


def analyze_route(con, route, source, data, fetched_at, cfg):
    """单一来源：记录基线并触发规则提醒，返回窗口内明细。"""
    key = route_key(route)
    win = cfg["monitor_window"]
    rules = cfg["rules"]
    prev = previous_snapshot(con, key, source, fetched_at)
    baseline = not prev

    by_date = {}
    for r in data:
        d = r.get("flydate")
        p = parse_price(r.get("price"))
        if not d or p is None:
            continue
        by_date[d] = {
            "date": d,
            "week": r.get("week") or week_cn(d),
            "flightno": r.get("flightno", ""),
            "dep": clock(r.get("flytime")),
            "arr": clock(r.get("arrtime")),
            "price": p,
            "discount": discount_text(r.get("discount")),
        }

    window = {d: v for d, v in sorted(by_date.items()) if win["begin"] <= d <= win["end"]}
    alerts = []
    alerted_dates = set()
    for d, item in (window.items() if not baseline else []):
        p = item["price"]
        if p <= rules["below_price"]:
            if record_alert(con, key, source, d, "target", p):
                alerts.append({**item, "source": source, "kind": "target",
                               "desc": f"低于目标价 ¥{rules['below_price']}"})
                alerted_dates.add(d)
        if d in prev and prev[d] > p and p <= prev[d] * (1 - rules["drop_pct"]):
            if record_alert(con, key, source, d, "drop", p):
                alerts.append({**item, "source": source, "kind": "drop",
                               "desc": f"较上次下降 ¥{prev[d] - p}（原 ¥{prev[d]}）"})
                alerted_dates.add(d)
        low, samples = historical_min(con, key, source, d, rules["lookback_days"], fetched_at)
        if low is not None and p < low and samples >= 3 and d not in alerted_dates:
            if record_alert(con, key, source, d, "low", p):
                alerts.append({**item, "source": source, "kind": "low", "desc": "近段历史新低"})

    today = date.today().isoformat()
    for d in sorted(prev):
        if not (win["begin"] <= d <= win["end"]) or d < today or d in by_date:
            continue
        if record_alert(con, key, source, d, "gone", 0):
            alerts.append({"date": d, "week": "", "flightno": "", "dep": "", "arr": "",
                           "price": 0, "discount": "", "source": source, "kind": "gone",
                           "desc": "该日期已查不到航班（可能售罄或调整）"})

    return window, alerts


# ---------- 汇总与展示 ----------

def merge_sources(latest):
    """{source: window_dict} -> {date: {prices: {source: price}, ...}}"""
    merged = {}
    for source, window in latest.items():
        for d, it in window.items():
            m = merged.setdefault(d, {"date": d, "week": it["week"], "flightno": it["flightno"],
                                      "dep": it["dep"], "arr": it["arr"],
                                      "prices": {}, "discounts": {}})
            m["prices"][source] = it["price"]
            if it["discount"]:
                m["discounts"][source] = it["discount"]
            if source == "tongcheng":
                m.update({"week": it["week"], "flightno": it["flightno"],
                          "dep": it["dep"], "arr": it["arr"]})
    return dict(sorted(merged.items()))


def best_of(merged_item, sources):
    avail = [(merged_item["prices"][s], s) for s in sources if s in merged_item["prices"]]
    if not avail:
        return None, []
    low = min(p for p, _ in avail)
    return low, [s for p, s in avail if p == low]


def est_total(route, price):
    return price + route.get("surcharge", 190) + route.get("connect_cost", 0)


def fmt_console(route, merged, alerts, cfg):
    win = cfg["monitor_window"]
    srcs = route.get("sources", ["tongcheng"])
    names = [source_name(s) for s in srcs]
    lines = [f"\n=== {route['label']}（{route_key(route)}） 窗口 {win['begin']} ~ {win['end']} ==="]
    if not merged:
        lines.append("  窗口期内没有可用航班。")
        return "\n".join(lines)
    head = "  日期       周几  航班      起飞   降落  " + "".join(f"{n:>7}" for n in names) + "   更低"
    lines.append(head)
    for d, m in merged.items():
        cells = "".join(
            f"{('¥' + str(m['prices'][s])) if s in m['prices'] else '—':>7}" for s in srcs)
        low, winners = best_of(m, srcs)
        if low is None:
            best_txt = "—"
        elif len(winners) == len(srcs) and len(srcs) > 1:
            best_txt = "持平"
        elif len(winners) > 1:
            best_txt = "持平(" + "/".join(source_name(s) for s in winners) + ")"
        else:
            best_txt = source_name(winners[0])
        lines.append(f"  {d}  {m['week']}  {(m['flightno'] or ''):<8} {m['dep'] or '--:--'}  "
                     f"{m['arr'] or '--:--'}  {cells}   {best_txt}")
    low_all = None
    for m in merged.values():
        p, winners = best_of(m, srcs)
        if p is not None and (low_all is None or p < low_all[0]):
            low_all = (p, winners, m["date"])
    if low_all:
        p, winners, d = low_all
        who = "/".join(source_name(s) for s in winners)
        note = f"  窗口最低：{d} ¥{p}（{who}），总价约 ¥{est_total(route, p)}"
        if route.get("connect_note"):
            note += f"，另加{route['connect_note']}约 ¥{route.get('connect_cost', 0)}"
        lines.append(note)
    if alerts:
        lines.append("  触发提醒：")
        for a in alerts:
            price_txt = f"¥{a['price']}  " if a["kind"] != "gone" else ""
            week_txt = f"（{a['week']}）" if a["week"] else ""
            lines.append(f"    - [{source_name(a['source'])}] {a['date']}{week_txt}{price_txt}{a['desc']}")
    else:
        lines.append("  本次无新提醒。")
    return "\n".join(lines)


def fmt_push(all_results, cfg):
    now = datetime.now().strftime("%m-%d %H:%M")
    lines = [f"### 机票监控 {now}"]
    any_alert = False
    for route, merged, alerts in all_results:
        srcs = route.get("sources", ["tongcheng"])
        lines.append(f"\n**{route['label']}**")
        if not merged:
            lines.append("窗口内无航班")
            continue
        low_all = None
        for m in merged.values():
            p, winners = best_of(m, srcs)
            if p is not None and (low_all is None or p < low_all[0]):
                low_all = (p, winners, m)
        if low_all:
            p, winners, m = low_all
            who = "/".join(source_name(s) for s in winners)
            lines.append(f"窗口最低 ¥{p}（{m['date']} {m['week']} · {who}，"
                         f"总价约 ¥{est_total(route, p)}）")
        for a in alerts[:6]:
            any_alert = True
            price_txt = f"¥{a['price']}，" if a["kind"] != "gone" else ""
            lines.append(f"> [{source_name(a['source'])}] {a['date']} {price_txt}{a['desc']}")
        if len(alerts) > 6:
            any_alert = True
            lines.append(f"> 另有 {len(alerts) - 6} 条提醒，用 --report 查看")
    if not any_alert:
        lines.append("\n（本次无触发规则的变动）")
    return "\n".join(lines)


# ---------- 推送 ----------

def push_wecom(webhook, text):
    body = {"msgtype": "markdown", "markdown": {"content": text}}
    req = urllib.request.Request(
        webhook, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", "replace")


def push_pushplus(token, title, text):
    body = {"token": token, "title": title, "content": text, "template": "txt"}
    req = urllib.request.Request(
        "https://www.pushplus.plus/send",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", "replace")


def maybe_push(cfg, text, has_alerts, no_push):
    if no_push:
        return
    if not has_alerts and not cfg.get("push_daily", False):
        return
    wecom = os.environ.get(cfg["push"].get("wecom_webhook_env", "WECOM_WEBHOOK"), "").strip()
    token = os.environ.get(cfg["push"].get("pushplus_env", "PUSHPLUS_TOKEN"), "").strip()
    title = "机票提醒"
    if wecom:
        try:
            log(f"  企业微信推送：{push_wecom(wecom, text)}")
        except Exception as e:  # noqa: BLE001
            log(f"  企业微信推送失败：{e}")
    if token:
        try:
            log(f"  PushPlus 推送：{push_pushplus(token, title, text)}")
        except Exception as e:  # noqa: BLE001
            log(f"  PushPlus 推送失败：{e}")
    if not wecom and not token:
        log("  （未配置推送渠道，本次只打印。参见 README 配置 PUSHPLUS_TOKEN 或 WECOM_WEBHOOK）")


# ---------- HTML 看板 ----------

KIND_LABEL = {"target": "低于目标价", "drop": "降价", "low": "新低", "gone": "航班消失"}

CSS = """
.fw{max-width:1000px;margin:0 auto;padding:28px 20px 60px;background:#f4f6fa;color:#1f2733;
    font:14px/1.6 -apple-system,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;border-radius:16px}
.fw *{box-sizing:border-box}
.fw h1{font-size:22px;margin:0 0 6px}
.fw h2{font-size:17px;margin:0}
.fw .meta{color:#6b7684;font-size:13px}
.fw .card{background:#fff;border:1px solid #e6ebf2;border-radius:14px;padding:18px 20px;
    margin-top:18px;box-shadow:0 1px 2px rgba(16,24,40,.04)}
.fw .card-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.fw .pill{font-size:12px;color:#3154a5;background:#eef3ff;border:1px solid #dbe6ff;border-radius:999px;padding:2px 10px}
.fw .snap{font-size:12px;color:#8894a6;margin-left:auto}
.fw .summary{margin:6px 0 10px;color:#3d4a5c}
.fw .summary b{color:#111827}
.fw table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
.fw th,.fw td{padding:7px 8px;border-bottom:1px solid #edf1f6;text-align:left;white-space:nowrap}
.fw th{font-weight:600;color:#6b7684;font-size:12px}
.fw tr:last-child td{border-bottom:0}
.fw .num{text-align:right}
.fw .price{font-weight:700}
.fw .wk{color:#8894a6;font-size:12px}
.fw .best{background:#f2fbf6}
.fw .tag{display:inline-block;font-size:12px;color:#0e9f6e;background:#eafaf2;border-radius:6px;padding:0 6px}
.fw .tie{display:inline-block;font-size:12px;color:#8894a6}
.fw .plus{display:inline-block;font-size:12px;color:#b45309}
.fw .note{color:#8894a6;font-size:12px;margin:10px 0 0}
.fw .empty{color:#8894a6;padding:6px 0;margin:0}
.fw svg{width:100%;height:auto;margin-top:12px}
.fw .tick{font-size:11px;fill:#8894a6}
.fw .tickx{font-size:11px;fill:#8894a6}
.fw .bandlabel{font-size:11px;fill:#b45309}
.fw .spring{font-size:11px;fill:#d33}
.fw .minlabel{font-size:11px;fill:#0e9f6e}
.fw .foot{color:#8894a6;font-size:12px;margin-top:26px;text-align:center}
"""


def esc(value):
    return escape(str(value if value is not None else ""))


def _latest_two(con, key, source):
    ts = con.execute(
        "SELECT MAX(fetched_at) FROM price_history WHERE route=? AND source=?",
        (key, source)).fetchone()[0]
    if not ts:
        return None, [], {}
    rows = con.execute(
        "SELECT fly_date, price, flightno, dep_time, arr_time, discount "
        "FROM price_history WHERE route=? AND source=? AND fetched_at=? ORDER BY fly_date",
        (key, source, ts)).fetchall()
    prev_ts = con.execute(
        "SELECT MAX(fetched_at) FROM price_history WHERE route=? AND source=? AND fetched_at<?",
        (key, source, ts)).fetchone()[0]
    prev = {}
    if prev_ts:
        prev = {d: p for d, p in con.execute(
            "SELECT fly_date, MIN(price) FROM price_history "
            "WHERE route=? AND source=? AND fetched_at=? GROUP BY fly_date",
            (key, source, prev_ts))}
    return ts, rows, prev


def _svg_chart(points, win_begin, win_end, spring="2027-01-22"):
    if len(points) < 2:
        return ""
    W, H, L, R, T, B = 920, 300, 58, 18, 20, 46
    d0 = date.fromisoformat(points[0][0])
    d1 = date.fromisoformat(points[-1][0])
    span = max((d1 - d0).days, 1)
    prices = [p for _, p in points]
    lo, hi = min(prices), max(prices)
    pad = max(50, int((hi - lo) * 0.15))
    lo2, hi2 = max(0, lo - pad), hi + pad

    def x_of(s):
        return L + (date.fromisoformat(s) - d0).days / span * (W - L - R)

    def y_of(p):
        return T + (1 - (p - lo2) / (hi2 - lo2)) * (H - T - B)

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="价格走势">']
    out.append(f'<rect x="{L}" y="{T}" width="{W - L - R}" height="{H - T - B}" fill="#fbfcfe" stroke="#e6ebf2"/>')
    for i in range(5):
        p = lo2 + (hi2 - lo2) * i / 4
        y = y_of(p)
        out.append(f'<line x1="{L}" y1="{y:.1f}" x2="{W - R}" y2="{y:.1f}" stroke="#eef2f7"/>')
        out.append(f'<text x="{L - 8}" y="{y + 4:.1f}" text-anchor="end" class="tick">¥{int(round(p))}</text>')

    win_start = max(d0, date.fromisoformat(win_begin))
    win_end_d = min(d1, date.fromisoformat(win_end))
    if win_end_d >= win_start:
        x1, x2 = x_of(win_start.isoformat()), x_of(win_end_d.isoformat())
        out.append(f'<rect x="{x1:.1f}" y="{T}" width="{max(x2 - x1, 2):.1f}" height="{H - T - B}" '
                   f'fill="#f59e0b" opacity="0.08"/>')
        out.append(f'<text x="{x1 + 4:.1f}" y="{T + 14}" class="bandlabel">监控窗口</text>')

    try:
        spring_d = date.fromisoformat(spring)
        if d0 <= spring_d <= d1:
            sx = x_of(spring)
            out.append(f'<line x1="{sx:.1f}" y1="{T}" x2="{sx:.1f}" y2="{H - B}" '
                       f'stroke="#e02424" stroke-dasharray="4 4" opacity="0.6"/>')
            out.append(f'<text x="{sx + 4:.1f}" y="{T + 28}" class="spring">春运约 {spring_d.strftime("%m-%d")}</text>')
    except ValueError:
        pass

    pts = " ".join(f"{x_of(d):.1f},{y_of(p):.1f}" for d, p in points)
    out.append(f'<polyline points="{pts}" fill="none" stroke="#2f6bff" stroke-width="2"/>')
    for d, p in points:
        out.append(f'<circle cx="{x_of(d):.1f}" cy="{y_of(p):.1f}" r="2.6" fill="#2f6bff">'
                   f'<title>{d} ¥{p}</title></circle>')

    min_d, min_p = min(points, key=lambda item: item[1])
    out.append(f'<circle cx="{x_of(min_d):.1f}" cy="{y_of(min_p):.1f}" r="5" fill="none" '
               f'stroke="#0e9f6e" stroke-width="2"/>')
    out.append(f'<text x="{x_of(min_d) + 8:.1f}" y="{y_of(min_p) - 8:.1f}" class="minlabel">'
               f'最低 ¥{min_p}（{min_d[5:]}）</text>')

    n = len(points)
    step = max(1, n // 6)
    for i in range(0, n, step):
        if n - 1 - i < max(1, step // 2):
            continue
        d = points[i][0]
        out.append(f'<text x="{x_of(d):.1f}" y="{H - B + 18}" text-anchor="middle" class="tickx">{d[5:]}</text>')
    last = points[-1][0]
    out.append(f'<text x="{x_of(last):.1f}" y="{H - B + 18}" text-anchor="middle" class="tickx">{last[5:]}</text>')
    out.append("</svg>")
    return "".join(out)


def _route_section(route, key, con, cfg):
    win = cfg["monitor_window"]
    srcs = route.get("sources", ["tongcheng"])
    names = [source_name(s) for s in srcs]
    latest = {}
    stamps = []
    chart_points = []
    for source in srcs:
        ts, rows, prev = _latest_two(con, key, source)
        if not ts:
            continue
        stamps.append(ts)
        latest[source] = {r[0]: {"date": r[0], "week": week_cn(r[0]), "flightno": r[2],
                                 "dep": clock(r[3]), "arr": clock(r[4]), "price": r[1],
                                 "discount": discount_text(r[5])}
                          for r in rows if win["begin"] <= r[0] <= win["end"]}
        if source == "tongcheng":
            chart_points = [(r[0], r[1]) for r in rows if r[0] >= date.today().isoformat()]

    merged = merge_sources(latest)
    ts_txt = max(stamps) if stamps else "—"
    parts = [f'<section class="card"><div class="card-head"><h2>{esc(route["label"])}</h2>'
             f'<span class="pill">{esc(route.get("tag", ""))}</span>'
             f'<span class="snap">快照 {esc(ts_txt)}</span></div>']
    if merged:
        low_all = None
        for m in merged.values():
            p, winners = best_of(m, srcs)
            if p is not None and (low_all is None or p < low_all[0]):
                low_all = (p, winners, m["date"])
        if low_all:
            p, winners, d = low_all
            who = "/".join(source_name(s) for s in winners)
            parts.append(f'<p class="summary">窗口最低 <b>¥{p}</b>（{d[5:]} {week_cn(d)} · {who}），'
                         f'总价约 <b>¥{est_total(route, p)}</b></p>')
        parts.append('<table><thead><tr><th>日期</th><th>平台</th><th>航班</th><th>时刻</th>'
                     '<th class="num">裸票价</th><th>折扣</th><th class="num">总价约</th><th>对比</th>'
                     '</tr></thead><tbody>')
        low_price = low_all[0] if low_all else None
        tg_detail = latest.get("tongcheng", {})
        for d, m in merged.items():
            avail = [s for s in srcs if s in m["prices"]]
            if not avail:
                continue
            minp = min(m["prices"][s] for s in avail)
            tie = sum(1 for s in avail if m["prices"][s] == minp) > 1
            first = True
            for s in avail:
                detail = latest.get(s, {}).get(d) or {}
                fno = detail.get("flightno") or ""
                dep = detail.get("dep") or ""
                arr = detail.get("arr") or ""
                disc = detail.get("discount") or ""
                star = ""
                if not fno and route.get("single_flight") and d in tg_detail:
                    fb = tg_detail[d]
                    fno, dep, arr, disc = (fb.get("flightno") or "", fb.get("dep") or "",
                                           fb.get("arr") or "", fb.get("discount") or "")
                    star = "*"
                p = m["prices"][s]
                if p == minp:
                    cmp_txt = '<span class="tie">持平</span>' if tie else '<span class="tag">最低</span>'
                else:
                    cmp_txt = f'<span class="plus">+¥{p - minp}</span>'
                row_cls = ' class="best"' if low_price is not None and p == low_price else ""
                date_td = (f'<td rowspan="{len(avail)}">{d}<br>'
                           f'<span class="wk">{m["week"]}</span></td>' if first else "")
                first = False
                if fno or dep:
                    flight_td = f'<td>{esc(fno)}{star}</td><td>{esc(dep)} → {esc(arr)}</td>'
                else:
                    flight_td = '<td>—</td><td>—</td>'
                parts.append(
                    f'<tr{row_cls}>{date_td}<td>{esc(source_name(s))}</td>{flight_td}'
                    f'<td class="num price">¥{p}</td><td>{esc(disc) or "—"}</td>'
                    f'<td class="num">¥{est_total(route, p)}</td><td>{cmp_txt}</td></tr>')
        parts.append('</tbody></table>')
        extra_desc = f"票价 + 机建燃油约 ¥{route.get('surcharge', 190)}"
        if route.get("connect_cost"):
            extra_desc += f" + 动车约 ¥{route['connect_cost']}"
        note_extra = ("带 * 的航班/时刻取自同程（该航线每日一班）；" if route.get("single_flight")
                      else "— 表示该平台日历未提供航班明细；")
        parts.append(f'<p class="note">总价约 = {extra_desc}；{note_extra}'
                     f'各平台价格为当日渠道最低价，燃油费以出票时为准。</p>')
    else:
        parts.append('<p class="empty">窗口期内没有可用航班。</p>')

    if chart_points:
        chart = _svg_chart(chart_points, win["begin"], win["end"])
        if chart:
            parts.append('<p class="note">曲线：同程整季每日最低价</p>')
            parts.append(chart)
    parts.append("</section>")
    return "".join(parts)


def _alerts_section(con, cfg):
    rows = con.execute(
        "SELECT route, source, fly_date, kind, price, sent_at FROM alerts "
        "ORDER BY id DESC LIMIT 14").fetchall()
    parts = ['<section class="card"><div class="card-head"><h2>最近提醒</h2></div>']
    if not rows:
        parts.append('<p class="empty">暂无提醒记录。首次运行只记录基线，之后价格变化才会提醒。</p>')
    else:
        labels = {route_key(r): r["label"] for r in cfg["routes"]}
        parts.append('<table><thead><tr><th>时间</th><th>航线</th><th>来源</th><th>日期</th>'
                     '<th>类型</th><th class="num">价格</th></tr></thead><tbody>')
        for key, source, fly_date, kind, p, sent in rows:
            price_txt = f"¥{p}" if kind != "gone" else "—"
            parts.append(
                f'<tr><td>{esc(sent)}</td><td>{esc(labels.get(key, key))}</td>'
                f'<td>{esc(source_name(source))}</td><td>{esc(fly_date)}</td>'
                f'<td>{esc(KIND_LABEL.get(kind, kind))}</td><td class="num">{price_txt}</td></tr>')
        parts.append('</tbody></table>')
    parts.append("</section>")
    return "".join(parts)


def build_report(cfg, con):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    win = cfg["monitor_window"]
    content = [
        f'<div class="fw"><header><h1>机票监控看板</h1>'
        f'<div class="meta">更新 {now} · 数据源 同程 + 携程 · 监控窗口 {win["begin"]} ~ {win["end"]} · '
        f'提醒阈值 ¥{cfg["rules"]["below_price"]} / 单日降幅 ≥{int(cfg["rules"]["drop_pct"] * 100)}%</div></header>'
    ]
    for route in cfg["routes"]:
        if not route.get("enabled", True):
            continue
        content.append(_route_section(route, route_key(route), con, cfg))
    content.append(_alerts_section(con, cfg))
    content.append('<p class="foot">flight-watch · 自用工具 · 各平台价格均为其渠道展示价，以实际下单为准</p></div>')
    body = "".join(content)
    fragment = f"<style>{CSS}</style>{body}"
    full = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>机票监控看板</title><style>{CSS}</style></head><body style="margin:0;background:#f4f6fa">'
            f'{body}</body></html>')
    return full, fragment


def write_report(cfg, con, config_dir):
    full, fragment = build_report(cfg, con)
    path = config_dir / "report.html"
    path.write_text(full, encoding="utf-8")
    (config_dir / "report_fragment.html").write_text(fragment, encoding="utf-8")
    return path


# ---------- 命令 ----------

def cmd_once(cfg, config_dir, no_push):
    con, db_path = db_connect(cfg, config_dir)
    fetched_at = datetime.now().isoformat(timespec="seconds")
    log(f"抓取时间 {fetched_at}，数据库 {db_path}")
    results = []
    for route in cfg["routes"]:
        if not route.get("enabled", True):
            continue
        key = route_key(route)
        srcs = route.get("sources", ["tongcheng"])
        latest = {}
        all_alerts = []
        tongcheng_dates = set()

        for source in srcs:
            try:
                if source == "tongcheng":
                    data = fetch_tongcheng(route, cfg)
                    tongcheng_dates = {r.get("flydate") for r in data if r.get("flydate")}
                elif source == "ctrip":
                    raw = fetch_ctrip(route, cfg)
                    win = cfg["monitor_window"]
                    data = [r for r in raw
                            if win["begin"] <= r["flydate"] <= win["end"]
                            and (not tongcheng_dates or r["flydate"] in tongcheng_dates)]
                    log(f"  {route['label']} / 携程：窗口内保留 {len(data)} 天（已过滤中转日）")
                else:
                    log(f"  未知数据源 {source}，跳过")
                    continue
            except Exception as e:  # noqa: BLE001
                log(f"  [{source_name(source)}] {e}")
                continue
            n = store_rows(con, key, source, fetched_at, data)
            log(f"  {route['label']} / {source_name(source)}：入库 {n} 条")
            window, alerts = analyze_route(con, route, source, data, fetched_at, cfg)
            latest[source] = window
            all_alerts.extend(alerts)

        merged = merge_sources(latest)
        log(fmt_console(route, merged, all_alerts, cfg))
        if merged or all_alerts:
            results.append((route, merged, all_alerts))

    report_path = write_report(cfg, con, config_dir)
    log(f"\n看板已生成：{report_path}")
    con.close()
    if results:
        text = fmt_push(results, cfg)
        has_alerts = any(a for _, _, a in results)
        maybe_push(cfg, text, has_alerts, no_push)
    return report_path


def cmd_report(cfg, config_dir):
    con, db_path = db_connect(cfg, config_dir)
    log(f"数据库 {db_path}")
    for route in cfg["routes"]:
        if not route.get("enabled", True):
            continue
        key = route_key(route)
        srcs = route.get("sources", ["tongcheng"])
        latest = {}
        for source in srcs:
            ts, rows, prev = _latest_two(con, key, source)
            if not ts:
                continue
            win = cfg["monitor_window"]
            latest[source] = {r[0]: {"date": r[0], "week": week_cn(r[0]), "flightno": r[2],
                                     "dep": clock(r[3]), "arr": clock(r[4]), "price": r[1],
                                     "discount": discount_text(r[5])}
                              for r in rows if win["begin"] <= r[0] <= win["end"]}
        log(fmt_console(route, merge_sources(latest), [], cfg))
    path = write_report(cfg, con, config_dir)
    log(f"\n看板已生成：{path}")
    con.close()
    return path


def cmd_history(cfg, config_dir, key, fly_date):
    con, _ = db_connect(cfg, config_dir)
    rows = con.execute(
        "SELECT source, fetched_at, price, flightno FROM price_history "
        "WHERE route=? AND fly_date=? ORDER BY source, fetched_at", (key, fly_date))
    log(f"{key} {fly_date} 的历史：")
    for source, ts, p, fno in rows:
        log(f"  [{source_name(source)}] {ts}  ¥{p}  {fno or ''}")
    con.close()


def main():
    ap = argparse.ArgumentParser(description="机票价格监控（多平台）")
    ap.add_argument("--config", default=str(BASE_DIR / "config.json"))
    ap.add_argument("--report", action="store_true", help="只看本地最新快照")
    ap.add_argument("--history", nargs=2, metavar=("ROUTE", "DATE"),
                    help="查看价格历史，如 HGH-YLX 2027-01-28")
    ap.add_argument("--no-push", action="store_true", help="本次只打印不推送")
    ap.add_argument("--test-push", action="store_true", help="发送一条测试推送后退出")
    ap.add_argument("--open", action="store_true", help="生成看板后用浏览器打开")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    cfg = load_config(cfg_path)
    config_dir = cfg_path.resolve().parent

    if args.test_push:
        text = ("### 机票监控测试\n\n收到这条消息说明推送配置成功了。\n\n"
                + datetime.now().strftime("%Y-%m-%d %H:%M"))
        maybe_push(cfg, text, True, False)
        return

    path = None
    if args.report:
        path = cmd_report(cfg, config_dir)
    elif args.history:
        cmd_history(cfg, config_dir, args.history[0], args.history[1])
    else:
        path = cmd_once(cfg, config_dir, args.no_push)
    if args.open and path:
        webbrowser.open(path.as_uri())


if __name__ == "__main__":
    main()