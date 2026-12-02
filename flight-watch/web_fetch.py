#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
免费手机版数据生成器（给 GitHub Actions 定时跑）
- 复用 watch.py 的抓取器（同程 + 携程）
- 生成 docs/data.json 给手机页面读取
- 追加 docs/history.jsonl（历史价格）与 docs/alerts.json（提醒去重记录）
- 若配置了 PUSHPLUS_TOKEN 且有触发规则，直接推送微信

本地也可以直接跑：python web_fetch.py
"""

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
import watch  # noqa: E402  复用抓取器与格式工具

DOCS = BASE_DIR / "docs"
LOOKBACK_DAYS = 60


def load_jsonl(path):
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def save_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def main():
    cfg = watch.load_config(BASE_DIR / "config.json")
    DOCS.mkdir(exist_ok=True)
    ts = datetime.now().isoformat(timespec="seconds")
    history = load_jsonl(DOCS / "history.jsonl")
    history_cut = (datetime.now() - timedelta(days=180)).isoformat(timespec="seconds")
    alerts_log = json.loads((DOCS / "alerts.json").read_text(encoding="utf-8")) if (DOCS / "alerts.json").exists() else []
    alert_keys = {(a["route"], a["source"], a["date"], a["kind"], a["price"]) for a in alerts_log}

    out = {
        "generated_at": ts,
        "window": cfg["monitor_window"],
        "below_price": cfg["rules"]["below_price"],
        "routes": [],
        "alerts": [],
    }
    new_history = []
    new_alerts = []

    for route in cfg["routes"]:
        if not route.get("enabled", True):
            continue
        key = watch.route_key(route)
        srcs = route.get("sources", ["tongcheng"])
        latest = {}
        tongcheng_dates = set()

        for source in srcs:
            try:
                if source == "tongcheng":
                    raw = watch.fetch_tongcheng(route, cfg)
                    tongcheng_dates = {r.get("flydate") for r in raw if r.get("flydate")}
                elif source == "ctrip":
                    raw = watch.fetch_ctrip(route, cfg)
                    win = cfg["monitor_window"]
                    raw = [r for r in raw if win["begin"] <= r["flydate"] <= win["end"]
                           and (not tongcheng_dates or r["flydate"] in tongcheng_dates)]
                else:
                    continue
            except Exception as e:  # noqa: BLE001
                print(f"[{watch.source_name(source)}] {e}")
                continue

            window = {}
            for r in raw:
                d = r.get("flydate")
                p = watch.parse_price(r.get("price"))
                if not d or p is None:
                    continue
                window[d] = {
                    "date": d,
                    "week": r.get("week") or watch.week_cn(d),
                    "flightno": r.get("flightno", ""),
                    "dep": watch.clock(r.get("flytime")),
                    "arr": watch.clock(r.get("arrtime")),
                    "price": p,
                    "discount": watch.discount_text(r.get("discount")),
                }
            if window:
                latest[source] = window

        # ---- 历史与提醒比较（只看监控窗口内的日期）----
        win = cfg["monitor_window"]
        for source, window in latest.items():
            prev_entries = [h for h in history if h["route"] == key and h["source"] == source]
            prev_ts = max((h["ts"] for h in prev_entries), default=None)
            prev = {h["date"]: h["price"] for h in prev_entries if h["ts"] == prev_ts}
            baseline = prev is None or not prev_entries
            if baseline:
                prev = {}

            for d, it in window.items():
                if not (win["begin"] <= d <= win["end"]):
                    continue
                p = it["price"]
                if not baseline:
                    if p <= cfg["rules"]["below_price"]:
                        k = (key, source, d, "target", p)
                        if k not in alert_keys:
                            alert_keys.add(k)
                            new_alerts.append({"ts": ts, "route": key, "source": source, "date": d,
                                               "kind": "target", "price": p,
                                               "desc": f"低于目标价 ¥{cfg['rules']['below_price']}"})
                    if d in prev and prev[d] > p and p <= prev[d] * (1 - cfg["rules"]["drop_pct"]):
                        k = (key, source, d, "drop", p)
                        if k not in alert_keys:
                            alert_keys.add(k)
                            new_alerts.append({"ts": ts, "route": key, "source": source, "date": d,
                                               "kind": "drop", "price": p,
                                               "desc": f"较上次下降 ¥{prev[d] - p}（原 ¥{prev[d]}）"})
                    low_rows = [h["price"] for h in prev_entries
                                if h["date"] == d and h["ts"] >= history_cut]
                    if len(set(h["ts"] for h in prev_entries if h["date"] == d)) >= 3 \
                            and low_rows and p < min(low_rows):
                        k = (key, source, d, "low", p)
                        if k not in alert_keys:
                            alert_keys.add(k)
                            new_alerts.append({"ts": ts, "route": key, "source": source, "date": d,
                                               "kind": "low", "price": p, "desc": "近段历史新低"})

            if not baseline:
                today = datetime.now().date().isoformat()
                for d in prev:
                    if d < today or d in window:
                        continue
                    if not (win["begin"] <= d <= win["end"]):
                        continue
                    k = (key, source, d, "gone", 0)
                    if k not in alert_keys:
                        alert_keys.add(k)
                        new_alerts.append({"ts": ts, "route": key, "source": source, "date": d,
                                           "kind": "gone", "price": 0,
                                           "desc": "该日期已查不到航班（可能售罄或调整）"})

        # ---- 组装页面数据（只保留监控窗口内的日期）----
        merged = {d: m for d, m in watch.merge_sources(latest).items()
                  if cfg["monitor_window"]["begin"] <= d <= cfg["monitor_window"]["end"]}
        days = []
        for d, m in merged.items():
            offers = []
            for s in srcs:
                if s not in m["prices"]:
                    continue
                det = latest.get(s, {}).get(d) or {}
                fno = det.get("flightno") or ""
                dep = det.get("dep") or ""
                arr = det.get("arr") or ""
                disc = det.get("discount") or ""
                star = ""
                if not fno and route.get("single_flight") and d in latest.get("tongcheng", {}):
                    fb = latest["tongcheng"][d]
                    fno, dep, arr, disc = fb["flightno"], fb["dep"], fb["arr"], fb.get("discount", "")
                    star = "*"
                offers.append({
                    "source": s, "name": watch.source_name(s),
                    "price": m["prices"][s],
                    "total": watch.est_total(route, m["prices"][s]),
                    "flightno": fno, "dep": dep, "arr": arr,
                    "discount": disc, "star": star,
                })
            if not offers:
                continue
            minp = min(o["price"] for o in offers)
            for o in offers:
                o["diff"] = o["price"] - minp
                o["best"] = o["diff"] == 0
            winners = [o["name"] for o in offers if o["best"]]
            days.append({
                "date": d, "week": m["week"], "offers": offers,
                "min": minp, "total_min": watch.est_total(route, minp),
                "min_sources": winners,
                "summary": f"窗口最低 ¥{minp}（{d[5:]} {m['week']} · {'/'.join(winners)}），"
                           f"总价约 ¥{watch.est_total(route, minp)}",
            })

        for source, window in latest.items():
            for d, it in window.items():
                new_history.append({"ts": ts, "route": key, "source": source,
                                    "date": d, "price": it["price"]})

        if days:
            out["routes"].append({
                "key": key,
                "label": route["label"],
                "tag": route.get("tag", ""),
                "note": route.get("connect_note", ""),
                "connect_cost": route.get("connect_cost", 0),
                "surcharge": route.get("surcharge", 190),
                "single_flight": bool(route.get("single_flight")),
                "days": days,
            })

    # ---- 落盘 ----
    out["alerts"] = (new_alerts[::-1] + alerts_log)[:30]
    save_json(DOCS / "data.json", out)

    kept_history = [h for h in history if h["ts"] >= history_cut] + new_history
    with open(DOCS / "history.jsonl", "w", encoding="utf-8") as f:
        for h in kept_history:
            f.write(json.dumps(h, ensure_ascii=False) + "\n")
    save_json(DOCS / "alerts.json", (new_alerts[::-1] + alerts_log)[:200])

    print(f"数据已生成：{DOCS / 'data.json'}")
    print(f"本次新增历史 {len(new_history)} 条，新增提醒 {len(new_alerts)} 条")

    # ---- 推送 ----
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if new_alerts and token:
        route_names = {r["key"]: r["label"] for r in out["routes"]}
        lines = [f"机票提醒 {datetime.now().strftime('%m-%d %H:%M')}"]
        for a in new_alerts[:6]:
            price_txt = f"¥{a['price']}，" if a["kind"] != "gone" else ""
            lines.append(f"[{watch.source_name(a['source'])}] "
                         f"{route_names.get(a['route'], a['route'])} {a['date']} {price_txt}{a['desc']}")
        try:
            print("PushPlus:", watch.push_pushplus(token, "机票提醒", "\n".join(lines)))
        except Exception as e:  # noqa: BLE001
            print("PushPlus 推送失败:", e)


if __name__ == "__main__":
    main()