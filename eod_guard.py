#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EOD 收盘数据守卫（Guard）

用途：交易日 15:40 核验当日收盘数据是否真的落地。若 snapshot / 宏观历史 / 交易所份额
     任一未更新到当日，自动重跑 run_cron_update.sh，重跑后仍失败则告警留痕 + macOS 通知。

背景：2026-12-11/14/15 因 auto_eod_update.py 解析崩溃，收盘更新连续三天静默失败，
     页面四块数据停在 12-10，直到用户自己发现。本守卫用于杜绝此类静默断更。

用法：
  python3 eod_guard.py            # 正常核验，缺失则自动重跑一次
  python3 eod_guard.py --no-rerun # 只核验不重跑
  python3 eod_guard.py --force    # 跳过交易日判断，强制核验

退出码：0 = 数据齐全或已修复成功；1 = 数据仍缺失（需人工介入）
"""
import json
import os
import re
import subprocess
import sys
import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
LOG_DIR = os.path.join(BASE, "logs")
RUN_SCRIPT = os.path.join(BASE, "run_cron_update.sh")
PY = "/Users/leader/.openclaw/workspace-stock-agent/tdx_env/bin/python3"


def log(msg, fh=None):
    line = msg
    print(line)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def is_trading_day(d):
    """简化交易日判断：周一至周五视为交易日（法定节假日由数据缺失侧兜底，不做日历维护）。"""
    return d.weekday() < 5


def read_snapshot_trade_date():
    p = os.path.join(DATA, "snapshot.js")
    if not os.path.exists(p):
        return None
    txt = open(p, encoding="utf-8").read()
    m = re.search(r"window\.SNAPSHOT\s*=\s*(\{.*\})\s*;?\s*$", txt, re.S)
    if not m:
        return None
    try:
        snap = json.loads(m.group(1))
        return str(snap.get("trade_date") or "")
    except Exception:
        return None


def read_macro_latest():
    p = os.path.join(DATA, "macro_daily_history.json")
    if not os.path.exists(p):
        return None
    try:
        dates = json.load(open(p, encoding="utf-8")).get("dates", [])
        return dates[-1] if dates else None
    except Exception:
        return None


def read_shares_latest():
    p = os.path.join(DATA, "exchange_shares.json")
    if not os.path.exists(p):
        return None
    try:
        d = json.load(open(p, encoding="utf-8"))
        ks = sorted(k for k in d if k.isdigit())
        return ks[-1] if ks else None
    except Exception:
        return None


def read_widebase():
    """返回 (rows, 列 key 列表)；rows[0] 为最新交易日（文件内按倒序存放）"""
    p = os.path.join(DATA, "widebase_netflow.json")
    if not os.path.exists(p):
        return None
    try:
        d = json.load(open(p, encoding="utf-8"))
        rows = d.get("rows") or []
        keys = [c.get("key") for c in (d.get("columns") or []) if c.get("key")]
        return rows, keys
    except Exception:
        return None


ZERO_EPS = 1e-9


def read_share_coverage(days=3):
    """返回最近 days 个交易日的份额覆盖度 [(日期, 代码数, 在册总数)]。
    用于发现「份额源未日更」：12-17 上交所官方报表未发布时该日沪市整片为空，
    前端会显示为份额源未日更、净流入整行缺失。"""
    p = os.path.join(DATA, "snapshot.js")
    if not os.path.exists(p):
        return []
    txt = open(p, encoding="utf-8").read()
    m = re.search(r"window\.SNAPSHOT\s*=\s*(\{.*\})\s*;?\s*$", txt, re.S)
    if not m:
        return []
    try:
        snap = json.loads(m.group(1))
        hist = snap.get("shares_history") or {}
        total = len(snap.get("items") or []) or 26
        return [(d, len(hist.get(d) or {}), total) for d in sorted(hist.keys())[-days:]]
    except Exception:
        return []


def check(today_compact, today_dash, fh):
    """返回 (ok: bool, details: dict)"""
    snap_d = read_snapshot_trade_date()
    macro_d = read_macro_latest()
    shares_d = read_shares_latest()

    details = {
        "snapshot_trade_date": snap_d,
        "macro_latest": macro_d,
        "shares_latest": shares_d,
    }

    problems = []
    warnings = []
    if snap_d != today_compact:
        problems.append(f"snapshot.trade_date={snap_d}（应为 {today_compact}）")
    if macro_d != today_dash:
        problems.append(f"macro_daily_history 最新={macro_d}（应为 {today_dash}）")
    if shares_d != today_compact:
        problems.append(f"exchange_shares 最新={shares_d}（应为 {today_compact}）")

    # 净流入矩阵（前端「大类宽基 ETF 日度净流入」卡片的数据源）
    wb = read_widebase()
    wb_latest, wb_nulls, wb_zero_cols = None, [], []
    if wb is None:
        problems.append("widebase_netflow.json 缺失或不可解析")
    else:
        rows, wkeys = wb
        if not rows:
            problems.append("widebase_netflow.rows 为空")
        else:
            head = rows[0]
            wb_latest = str(head.get("date") or "")
            if wb_latest != today_compact:
                problems.append(f"widebase_netflow 最新={wb_latest}（应为 {today_compact}）")
            if head.get("stale"):
                problems.append("widebase_netflow 最新行 stale=true（份额源未日更）")
            wb_nulls = [k for k in wkeys if head.get(k) is None]
            if wb_nulls:
                warnings.append(f"净流入最新行空值列 {'/'.join(wb_nulls)}")
            recent = [r for r in rows[:3] if not r.get("stale")]
            if len(recent) == 3:
                for k in wkeys:
                    vals = [r.get(k) for r in recent]
                    if vals and all(isinstance(v, (int, float)) and abs(v) < ZERO_EPS for v in vals):
                        wb_zero_cols.append(k)
                if wb_zero_cols:
                    warnings.append(f"净流入列连续3日恒为0 {'/'.join(wb_zero_cols)}（疑似数据源未更新）")

    # 【2026-12-21 新增·份额覆盖度】最近 3 个交易日中若某日份额覆盖不足在册标的 80%，
    # 说明该日份额源未日更（12-17 上交所报表未按时发布即为此类），需提示待 T+1 回补。
    cov = read_share_coverage(3)
    short_days = [(d, n, t) for (d, n, t) in cov if t and n < t * 0.8]
    if short_days:
        warnings.append("份额覆盖不足：" + "、".join(f"{d} 仅 {n}/{t} 只" for d, n, t in short_days))

    details.update({
        "widebase_latest": wb_latest,
        "widebase_null_cols": wb_nulls,
        "widebase_zero_streak_cols": wb_zero_cols,
        "share_coverage": cov,
        "warnings": warnings,
    })

    log(f"  snapshot.trade_date = {snap_d}", fh)
    log(f"  macro_daily_history = {macro_d}", fh)
    log(f"  exchange_shares     = {shares_d}", fh)
    log(f"  widebase_netflow    = {wb_latest}", fh)

    if problems:
        log("  [MISSING] 缺失项：", fh)
        for p in problems:
            log(f"    - {p}", fh)
        return False, details
    for w in warnings:
        log(f"  [WARN] {w}", fh)
    if not warnings:
        log("  [OK] 四项数据均已更新至当日且无异常", fh)
    return True, details


def rerun(fh):
    log("  >>> 触发自动重跑 run_cron_update.sh ...", fh)
    if not os.path.exists(RUN_SCRIPT):
        log(f"  [ERROR] 找不到 {RUN_SCRIPT}", fh)
        return False
    try:
        r = subprocess.run(["/bin/bash", RUN_SCRIPT], capture_output=True,
                           text=True, timeout=1800)
        tail = (r.stdout or "")[-2500:] + (r.stderr or "")[-800:]
        log(f"  重跑退出码={r.returncode}", fh)
        log("  --- 重跑输出尾部 ---", fh)
        for ln in tail.splitlines()[-25:]:
            log("  | " + ln, fh)
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        log("  [ERROR] 重跑超时（>30min）", fh)
        return False
    except Exception as e:
        log(f"  [ERROR] 重跑异常: {e}", fh)
        return False


def notify(title, msg):
    try:
        script = f'display notification "{msg}" with title "{title}" sound name "Basso"'
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=15)
    except Exception:
        pass


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    now = datetime.datetime.now()
    today_dash = now.strftime("%Y-%m-%d")
    today_compact = now.strftime("%Y%m%d")

    force = "--force" in sys.argv
    no_rerun = "--no-rerun" in sys.argv

    log_path = os.path.join(LOG_DIR, f"eod_guard_{today_compact}.log")
    with open(log_path, "a", encoding="utf-8") as fh:
        log(f"=== [{now.strftime('%Y-%m-%d %H:%M:%S')}] EOD 守卫启动 ===", fh)

        if not force and not is_trading_day(now):
            log("  非交易日（周末），跳过核验", fh)
            return 0

        # 法定节假日守卫：原先只挡周末，元旦等休市日会误判「应为当日」并触发重跑，
        # 放大非交易日污染（2027-01-01 事故）。
        if not force:
            try:
                import trade_calendar
                _is_td, _why = trade_calendar.is_trade_day(today_compact)
            except Exception as _e:
                _is_td, _why = True, f'交易日历模块不可用({type(_e).__name__})，保守按交易日处理'
            if not _is_td:
                log(f"  非交易日（{_why}），跳过核验", fh)
                return 0

        log(f"  目标日期: {today_dash} ({today_compact})", fh)
        ok, details = check(today_compact, today_dash, fh)

        if ok:
            warns = details.get("warnings") or []
            if warns:
                log("=== 守卫通过（含告警） ===", fh)
                notify("ETF看板数据告警", "；".join(warns)[:180])
            else:
                log("=== 守卫通过 ===", fh)
            return 0

        if no_rerun:
            log("  [SKIP] --no-rerun 已指定，不自动重跑", fh)
            notify("ETF看板数据缺失", f"{today_dash} 收盘数据未落地，请人工检查")
            return 1

        rerun(fh)
        # 重跑后复查
        log("  --- 重跑后复查 ---", fh)
        ok2, _ = check(today_compact, today_dash, fh)
        if ok2:
            log("=== 重跑成功，守卫通过 ===", fh)
            notify("ETF看板已自动修复", f"{today_dash} 收盘数据已补齐")
            return 0

        log("=== 重跑后仍缺失，需人工介入 ===", fh)
        notify("ETF看板数据仍缺失", f"{today_dash} 自动重跑失败，请人工检查 logs/")
        return 1


if __name__ == "__main__":
    sys.exit(main())
