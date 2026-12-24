#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
交易所真实 ETF 份额采集 + 「汇金倍量」指标计算

数据源：
  - 上交所官方 ETF 规模报表 COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L（TOT_VOL，单位万份），
    支持按 STAT_DATE 回溯任意历史交易日 → 用于沪市历史份额回填
  - 东方财富 push2 f84 字段（ETF 真实份额，单位份），沪深通用，与交易所 T 日公布值一致
    → 用于每日增量采集（含深市）

口径（对齐视频「国家队/中央汇金 ETF 份额监控」）：
  base      = 2025-12-31 交易所公布份额（汇金 2025 年报公示持仓对应的份额基准）
  1 倍量    = base × 0.1%
  当日倍量  = (当日份额 − 上一交易日份额) ÷ base ÷ 0.1%
  满水位差  = 当日份额 ÷ base − 1
  累计买入  = 自 base 之后逐日「仅正向倍量」累加（不扣赎回）

产物：
  data/exchange_shares.json   {"20251231": {"510050": 566.6467, ...}, ...}   单位：亿份
  data/exchange_shares.js     window.EX_SHARES = ...
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
EX_JSON = os.path.join(DATA_DIR, 'exchange_shares.json')
EX_JS = os.path.join(DATA_DIR, 'exchange_shares.js')
SNAP_JS = os.path.join(DATA_DIR, 'snapshot.js')

BASE_DATE = '20251231'      # 汇金 2025 年报公示口径基准日
PCT_UNIT = 0.001            # 1 倍量 = 基准份额 × 0.1%
SUSPECT_RATIO = 0.05        # 单日份额变动超过基准 5%（=50 倍量）视为数据异常，不参与合计

UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(url, referer=None, timeout=20):
    req = urllib.request.Request(url)
    req.add_header('User-Agent', UA)
    if referer:
        req.add_header('Referer', referer)
    # 国内数据源（东财 push2 / 上交所）统一直连：走系统/本地代理会出现 502 或
    # Remote end closed，导致份额抓取整批失败（2026-12-24 定位）。
    with _LOCAL_OPENER.open(req, timeout=timeout) as r:
        return r.read().decode('utf-8', 'ignore')


def load_ex():
    if os.path.exists(EX_JSON):
        try:
            with open(EX_JSON, encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {}


NEEDED = set()   # 只保留看板在册标的，避免把全市场 900+ 只 ETF 落盘


def save_ex(ex):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(EX_JSON, 'w', encoding='utf-8') as f:
        json.dump(ex, f, ensure_ascii=False, separators=(',', ':'))


def to_hyphen(d):
    return '%s-%s-%s' % (d[:4], d[4:6], d[6:8])


def fetch_sse_day(date_hyphen):
    """上交所当日全部 ETF 份额（亿份）。返回 {code: 亿份}"""
    url = ('http://query.sse.com.cn/commonQuery.do?sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L'
           '&STAT_DATE=' + date_hyphen)
    txt = _get(url, referer='http://www.sse.com.cn/')
    obj = json.loads(txt)
    out = {}
    for row in obj.get('result') or []:
        code = row.get('SEC_CODE')
        vol = row.get('TOT_VOL')
        if not code or vol is None:
            continue
        try:
            # TOT_VOL 单位为万份 → 转亿份
            out[code] = round(float(vol) / 1e4, 4)
        except (TypeError, ValueError):
            continue
    return out


def fetch_em_today(codes):
    """东财 f84：ETF 真实份额（份）→ 亿份。沪深通用。"""
    out = {}
    for c in codes:
        secid = ('1.' if c[0] in '56' else '0.') + c
        url = 'https://push2.eastmoney.com/api/qt/stock/get?secid=%s&fields=f84,f57' % secid
        for attempt in range(2):
            try:
                obj = json.loads(_get(url, timeout=12))
                d = obj.get('data') or {}
                f84 = d.get('f84')
                if f84:
                    out[c] = round(float(f84) / 1e8, 4)
                break
            except Exception:
                if attempt == 0:
                    time.sleep(0.6)
        time.sleep(0.05)
    return out


def backfill_sse(dates, ex, only_missing=True):
    """回填沪市历史份额（上交所官方值优先覆盖）"""
    done = 0
    for d in dates:
        if only_missing and len(ex.get(d) or {}) >= max(10, len(NEEDED) * 0.5):
            # 该日已在册过半，跳过
            continue
        iso = to_hyphen(d)
        try:
            day = fetch_sse_day(iso)
        except Exception as e:
            print('  [SSE] %s 抓取失败: %s' % (iso, e))
            continue
        if not day:
            print('  [SSE] %s 无数据（非交易日？）' % iso)
            continue
        if NEEDED:
            day = {k: v for k, v in day.items() if k in NEEDED}
        ex.setdefault(d, {}).update(day)
        done += 1
        if done % 20 == 0:
            save_ex(ex)
            print('  [SSE] 已回填 %d 天，最新 %s（%d 只）' % (done, iso, len(day)))
        time.sleep(0.15)
    save_ex(ex)
    return done


def reconcile_recent(snap, days=5, verbose=True):
    """【T+1 份额回补】用上交所官方报表核对最近 days 个交易日的沪市份额：
    缺则补、错则纠；深市仅在 ex 已有经核实值时同步回 shares_history（绝不新造来源）。
    优先级：shares_override（人工核定）> 上交所官方 > 既有值。
    会就地修改 snap['shares_history'] 与 data/exchange_shares.json，返回报告。"""
    sh = snap.get('shares_history') or {}
    items = snap.get('items') or []
    codes = [it['code'] for it in items]
    sse_codes = [c for c in codes if not c.startswith('159')]
    ov = snap.get('shares_override') or {}
    ex = load_ex()
    report = {'days': [], 'filled': {}, 'fixed': {}, 'no_official': [], 'fetch_error': []}
    for d in sorted(sh.keys())[-days:]:
        iso = to_hyphen(d)
        try:
            off = fetch_sse_day(iso)
        except Exception as e:
            report['fetch_error'].append([d, str(e)[:120]])
            continue
        if not off:
            report['no_official'].append(d)
            continue
        cur = dict(sh.get(d) or {})
        day_ov = ov.get(d) or {}
        filled, fixed = {}, {}
        for c in sse_codes:
            v = off.get(c)
            if not v or day_ov.get(c):
                continue
            old = cur.get(c)
            nv = round(float(v), 4)
            if old is None:
                filled[c] = nv
                cur[c] = nv
            elif abs(float(old) - nv) > 1e-6:
                fixed[c] = [old, nv]
                cur[c] = nv
        exd = ex.get(d) or {}
        for c in codes:
            if c.startswith('159') and exd.get(c) and cur.get(c) is None:
                cur[c] = round(float(exd[c]), 4)
        if cur:
            sh[d] = cur
        ex.setdefault(d, {})
        ex[d].update(cur)
        report['days'].append(d)
        if filled:
            report['filled'][d] = filled
        if fixed:
            report['fixed'][d] = fixed
        if verbose and (filled or fixed):
            print('  [回补] %s 补齐 %d 只、纠正 %d 只' % (d, len(filled), len(fixed)))
    snap['shares_history'] = sh
    save_ex(ex)
    return report


def load_snapshot():
    with open(SNAP_JS, encoding='utf-8') as f:
        s = f.read()
    return json.loads(s[s.find('{'):].rstrip().rstrip(';'))


def build_scale(snap, ex, target_date=None):
    """计算汇金倍量指标"""
    items = snap.get('items') or []
    codes = [it['code'] for it in items]
    core = [it['code'] for it in items if it.get('group') == 'core']

    dates = sorted(d for d in ex.keys() if d >= BASE_DATE)
    if target_date and target_date in ex:
        dates = [d for d in dates if d <= target_date]
    if len(dates) < 2:
        return {'ok': False, 'msg': '真实份额序列不足 2 个交易日'}

    base = ex.get(BASE_DATE) or (ex.get(dates[0]) or {})
    cur_d, prev_d = dates[-1], dates[-2]
    cur, prev = ex[cur_d], ex[prev_d]

    per, cov = {}, 0
    sum_bei = 0.0
    sum_bei_core, cov_core = 0.0, 0
    for c in codes:
        b = base.get(c)
        c1, c0 = cur.get(c), prev.get(c)
        row = {'src': 'sse-em'}
        if c1:
            row['shares'] = round(c1, 4)
            row['src'] = 'sse' if c[0] in '56' else 'em'
        if b:
            row['base'] = round(b, 4)
        if b and c1 and c0:
            delta = c1 - c0
            suspicious = abs(delta) / b > SUSPECT_RATIO
            row.update({
                'base': round(b, 4),
                'shares': round(c1, 4),
                'delta': round(delta, 4),
                'chg_pct': round(delta / b * 100, 3),   # = 视频「对比汇金公示改变比例」
                'bei': round(delta / b / PCT_UNIT, 2),  # 倍量
                'gap': round((c1 / b - 1) * 100, 2),    # 满水位差 %
                'src': 'sse' if c[0] in '56' else 'em',
            })
            # 【2026-12-17 修正】suspect 仅作提示标记，不再剔除出合计。
            # 原逻辑把"单日份额变动超基准 5%"的标的排除在合计之外，导致真实大额申赎
            # （如 560010 单日 +15.24 亿份、159922 单日 +8.88 亿份）被当成数据异常，
            # 倍量覆盖长期停在 16/26。份额现已全部来自交易所官方报表或问财核实值，
            # 「变动大」是真实申赎而非数据错误，故一律计入，suspect 保留供前端标注。
            if suspicious:
                row['suspect'] = True
                row['suspect_note'] = '单日份额变动超基准 5%，属真实大额申赎，已计入合计'
            sum_bei += row['bei']
            cov += 1
            if c in core:
                sum_bei_core += row['bei']
                cov_core += 1
        per[c] = row

    # 单只累计：自基准日之后逐日仅累加正倍量（不扣赎回），同时给净倍量
    cum = {c: {'buy': 0.0, 'net': 0.0, 'days': 0} for c in codes}
    for i in range(1, len(dates)):
        dd0, dd1 = ex[dates[i - 1]], ex[dates[i]]
        for c in codes:
            b = base.get(c)
            a0, a1 = dd0.get(c), dd1.get(c)
            if not b or not a0 or not a1:
                continue
            delta = a1 - a0
            # 大额申赎同样计入累计（份额经官方/问财核实，变动大是真申购而非脏数据）
            v = delta / b / PCT_UNIT
            cum[c]['net'] += v
            if v > 0:
                cum[c]['buy'] += v
            cum[c]['days'] += 1
    for c in codes:
        if per.get(c):
            per[c]['cum_buy'] = round(cum[c]['buy'], 1)
            per[c]['cum_net'] = round(cum[c]['net'], 1)
            per[c]['cum_days'] = cum[c]['days']

    # 累计买入倍量：自基准日之后逐日仅累加正倍量
    cum_buy, cum_net, cum_days = 0.0, 0.0, 0
    for i in range(1, len(dates)):
        dd0, dd1 = ex[dates[i - 1]], ex[dates[i]]
        day_bei = 0.0
        for c in core:
            b = base.get(c)
            a0, a1 = dd0.get(c), dd1.get(c)
            if not b or not a0 or not a1:
                continue
            delta = a1 - a0
            day_bei += delta / b / PCT_UNIT
        cum_net += day_bei
        if day_bei > 0:
            cum_buy += day_bei
        cum_days += 1

    # 核心组合计满水位差：合计份额 ÷ 合计基准 − 1（分母只有基准与当日份额俱全的标的）
    gap_tot_base = gap_tot_cur = 0.0
    for c in core:
        b, c1 = base.get(c), cur.get(c)
        if not b or not c1:
            continue
        gap_tot_base += b
        gap_tot_cur += c1
    gap_core = round((gap_tot_cur / gap_tot_base - 1) * 100, 2) if gap_tot_base else None

    return {
        'ok': True,
        'base_date': BASE_DATE,
        'asof': cur_d,
        'prev': prev_d,
        'per': per,
        'total': {
            'bei': round(sum_bei, 2),
            'cover': cov,
            'cover_all': len(codes),
            'bei_core': round(sum_bei_core, 2),
            'cover_core': cov_core,
            'core_all': len(core),
            'gap_core': gap_core,
            'cum_buy': round(cum_buy, 1),
            'cum_net': round(cum_net, 1),
            'days': cum_days,
        },
        'unit': '倍量（1 倍量 = 2025 年末份额 × 0.1%）',
    }


def main():
    argv = sys.argv[1:]
    snap = load_snapshot()
    items = snap.get('items') or []
    codes = [it['code'] for it in items]
    NEEDED.update(codes)
    trade_date = snap.get('trade_date') or datetime.now().strftime('%Y%m%d')
    # 0) T+1 份额回补：每次运行先用上交所官方报表核对最近 3 个交易日（缺则补、错则纠）
    try:
        _rep = reconcile_recent(snap, days=3)
        if _rep['filled'] or _rep['fixed']:
            print('✅ T+1 回补：补齐 %s；纠正 %s'
                  % (','.join(_rep['filled']) or '—', ','.join(_rep['fixed']) or '—'))
        if _rep['no_official']:
            print('⚠️ 官方报表仍未发布，留待下次回补：%s' % ','.join(_rep['no_official']))
        if _rep['fetch_error']:
            print('⚠️ 官方报表抓取失败：%s' % _rep['fetch_error'])
    except Exception as _e:
        print('[WARN] T+1 回补失败: %s' % _e)

    ex = load_ex()
    # 清理历史遗留的全市场数据，只保留在册标的
    for d in list(ex.keys()):
        ex[d] = {k: v for k, v in ex[d].items() if k in NEEDED}

    # 1) 沪市历史回填（用 shares_history 的交易日序列，保证日期与看板一致）
    hist_dates = sorted((snap.get('shares_history') or {}).keys())
    if '--backfill' in argv:
        dates = [d for d in hist_dates if d >= BASE_DATE]
        if BASE_DATE not in ex:
            dates = [BASE_DATE] + dates
        print('回填上交所历史份额 %d 天…' % len(dates))
        n = backfill_sse(dates, ex)
        print('回填完成 %d 天' % n)

    # 2) 当日增量（东财 f84，沪深通用）
    clock = datetime.now()
    if clock.hour * 100 + clock.minute < 1505:
        # 收盘前抓到的份额仍是上一交易日口径，不冒充当日
        target = snap.get('trade_date')
        print('当前未收盘，份额归属沿用快照日 %s' % target)
    else:
        target = trade_date
    today = fetch_em_today(codes)
    if today:
        # 【2026-12-16 修正·口径判定】东财 f84 收盘后返回的往往是上一交易日份额
        # （已验证：12-16 接口值 250.0627/599.3239 == 12-15 上交所官方值，17 只全中）。
        # 若直接写入 target 会把旧值打上今日标签。故先与上一交易日登记值比对，
        # 吻合率 >= 80% 即判定为 T-1 口径，归入上一交易日；否则视为当日真值。
        # 【2026-12-21 修正】上一交易日必须取自 shares_history 的交易日序列。
        # 原先用 ex 的键找 prev：当 ex 缺某一日时（12-17 上交所官方未发布即缺）会退到
        # 更早的 12-16，于是 12-17 的真实份额被误判成"当日"写入 12-18，整体错位一天。
        _hist = snap.get('shares_history') or {}
        prev_keys = sorted([d for d in set(list(ex.keys()) + list(_hist.keys())) if d < target])
        prev_key = prev_keys[-1] if prev_keys else None
        prev_ref = (_hist.get(prev_key) or {}) or (ex.get(prev_key) or {})
        common = [k for k in today if k in prev_ref and prev_ref[k]]
        same = [k for k in common if abs(today[k] - prev_ref[k]) < 1e-6]
        is_t_minus_1 = bool(common) and len(same) / len(common) >= 0.8
        if is_t_minus_1:
            tgt = prev_key or target
            ex.setdefault(tgt, {})
            for k, v in today.items():
                if not ex[tgt].get(k):
                    ex[tgt][k] = v
            print('东财接口为 T-1 口径（%d/%d 只与 %s 吻合），已归入 %s，不写入 %s'
                  % (len(same), len(common), tgt, tgt, target))
        else:
            ex.setdefault(target, {}).update(today)
        # 沪市用上交所官方值校正当日
        try:
            sse = fetch_sse_day(to_hyphen(target))
            if sse:
                # 【2026-12-21 新增·接口回显校验】上交所当日报表未发布时，接口会直接回显
                # 上一交易日数据而不是返回空。若原样按当日落盘，就会把旧值打上今日标签
                # （2026-12-18 份额错位一天正是此因）。与上一交易日存档吻合率 >= 90%
                # 即判定为未日切，本次不写入当日，留给次日 OCR/T+1 回补。
                _ref = prev_ref or {}
                _cm = [k for k in sse if _ref.get(k)]
                _sm = [k for k in _cm if abs(float(sse[k]) - float(_ref[k])) < 1e-6]
                if _cm and len(_sm) / len(_cm) >= 0.9:
                    print('[WARN] 上交所接口未切换到 %s（%d/%d 只与 %s 完全一致，属回显上一交易日），本次不写入当日'
                          % (target, len(_sm), len(_cm), prev_key))
                    sse = {}
            if sse:
                ex.setdefault(target, {})
                ex[target].update({k: v for k, v in sse.items() if k in codes})
                print('上交所官方校正 %d 只' % len([k for k in sse if k in codes]))
        except Exception as e:
            print('上交所当日校正失败: %s' % e)
        save_ex(ex)
        print('✅ 真实份额已写入（当日 %s 共 %d 只，累计 %d 个交易日）'
              % (target, len(ex.get(target) or {}), len([d for d in ex if len(ex[d]) >= max(10, len(NEEDED) * 0.5)])))

    # 3) 计算指标
    scale = build_scale(snap, ex, target_date=target)
    if scale.get('ok'):
        t = scale['total']
        print('当日整体倍量 %s，覆盖 %d/%d 只；累计买入 %s 倍量（净 %s），区间 %s~%s'
              % (t['bei'], t['cover'], t['cover_all'], t['cum_buy'], t['cum_net'], BASE_DATE, scale['asof']))
        # 写回 snapshot.js
        snap['huijin_scale'] = scale
        with open(SNAP_JS, 'w', encoding='utf-8') as f:
            f.write('window.SNAPSHOT=' + json.dumps(snap, ensure_ascii=False, separators=(',', ':')) + ';\n')
        print('✅ snapshot.huijin_scale 已写入')
    else:
        print('⚠️ 指标未生成：%s' % scale.get('msg'))


if __name__ == '__main__':
    main()
