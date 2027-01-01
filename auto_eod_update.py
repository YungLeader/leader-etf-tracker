#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
国家队旺旺队 ETF 看板收盘全自动更新引擎 (Auto EOD Pipeline 终极硬化版)
1. 抓取今日 24 只核心 ETF 真实收盘行情（现价、涨跌幅、成交额、内外盘、换手率等）
2. 抓取今日沪深 300 收盘点位，追加至 macro_daily_history.json 宏观大底曲线
3. 滑动更新 30 日历史成交底座，重新计算过去 20 日平均成交额（avg20_yi）
4. 抓取今日上证指数与 24 只 ETF 原生 1 分钟分时成交，分别物理计算 scope_20 与 scope_24 独立数据集
5. 自动重新编译重绘 index.html 中的宏观大底 SVG 路径、最新 X 轴日期刻度、Badge 比重以及内嵌分时底座
6. 同步写盘到仓库，并通过系统代理自动 git commit 和 git push 到 GitHub Pages（使用免密 Token URL）！
"""

import os
import sys
import json
import datetime
import urllib.request
import subprocess
import re
import time

# ---- 代理策略：存活探测 + 直连兜底 ----
# 历史坑：本地代理(127.0.0.1:2080)未启动时环境变量仍指向死代理，
# 导致 urllib 请求全部 Connection refused，采集静默 100% 失败。
PROXY_URL = 'http://127.0.0.1:2080'


def _proxy_alive(url=PROXY_URL, timeout=0.5):
    try:
        import socket
        host, _, port = url.split('//')[-1].partition(':')
        with socket.create_connection((host, int(port or 80)), timeout=timeout):
            return True
    except Exception:
        return False


PROXY_OK = _proxy_alive()


def apply_proxy(env):
    """代理存活则注入，否则彻底清除代理变量，保证直连。"""
    if PROXY_OK:
        env['https_proxy'] = PROXY_URL
        env['http_proxy'] = PROXY_URL
    else:
        for k in ('https_proxy', 'http_proxy', 'HTTPS_PROXY', 'HTTP_PROXY',
                  'all_proxy', 'ALL_PROXY'):
            env.pop(k, None)
    return env


# 进程级生效：urllib 默认读取 os.environ
apply_proxy(os.environ)

REPO_DIR = '/Users/leader/.openclaw/workspace-stock-agent/tools/leader-etf-tracker-repo'
SRC_DIR = '/Users/leader/.openclaw/workspace-stock-agent/tools/etf-tracker'
SKILL_DIR = '/Users/leader/.openclaw/workspace-stock-agent/skills/national-team-etf-tracker'
DATA_DIR = os.path.join(REPO_DIR, 'data')
SNAPSHOT_PATH = os.path.join(DATA_DIR, 'snapshot.js')
MACRO_PATH = os.path.join(DATA_DIR, 'macro_daily_history.json')
INTRADAY_JSON = os.path.join(DATA_DIR, 'intraday_min.json')
INTRADAY_JS = os.path.join(DATA_DIR, 'intraday_min.js')
HTML_PATH = os.path.join(REPO_DIR, 'index.html')

# ================= 新增数据层产物（宽基净流入矩阵 + 盘中分时历史归档） =================
WIDEBASE_JSON = os.path.join(DATA_DIR, 'widebase_netflow.json')
WIDEBASE_JS = os.path.join(DATA_DIR, 'widebase_netflow.js')
INTRADAY_HIST_JSON = os.path.join(DATA_DIR, 'intraday_history.json')
INTRADAY_HIST_JS = os.path.join(DATA_DIR, 'intraday_history.js')
INTRADAY_HIST_KEEP_DAYS = 20

# ================= 指数托底强度卡片（P0：指数总市值实时取数，替代硬编码基准） =================
# 五大指数腾讯行情代码（顺序即前端次级排序依据，实际按占比降序渲染）
INDEX_QUOTE_CODES = {
    '沪深300': 'sh000300',
    '上证50': 'sh000016',
    '中证500': 'sh000905',
    '中证1000': 'sh000852',
    '创业板指': 'sz399006',
}
ALL_A_QUOTE_CODE = 'sh000985'          # 中证全指，作全A市值代理口径

# 26只ETF占比分母口径元信息（写入 macro_daily_history.json，供前端标注与审计）
# 2025-12-31 起分母改用沪深交易所官方日频 A 股流通市值合计；此前为腾讯中证全指(000985)实时流通市值代理口径。
DENOM_BASIS_META = {
    'basis': 'sse_szse_official_float_mktcap',
    'label': '沪深交易所官方A股流通市值合计（沪市A股+科创板+深市股票，单位亿元）',
    'since': '2025-12-31',
    'legacy_before': '腾讯行情中证全指(000985)实时流通市值（代理口径）',
    'gap_between_bases': '两口径系统性差异约 1.5%（官方口径更大，占比略低）',
    'sources': {
        'sse': 'query.sse.com.cn COMMON_SSE_SJ_GPSJ_CJGK_MRGK_C, PRODUCT_CODE=01,03, NEGO_VALUE',
        'szse': 'www.szse.cn 1803_sczm tab1, 证券类别=股票, ltsz',
    },
}
INDEX_HOLDINGS_JSON = os.path.join(DATA_DIR, 'index_holdings.json')
INDEX_2M_LOOKBACK_DAYS = 60            # 近两月变动的回溯自然日数

# 大类宽基列定义（顺序即前端展示顺序）
WIDEBASE_COLUMNS = [
    ('hs300', '沪深300'),
    ('csi1000', '中证1000'),
    ('csi500', '中证500'),
    ('star50', '科创50'),
    ('csia500', '中证A500'),
    ('chinext', '创业板指'),
    ('sse50', '上证50'),
    ('other', '其他宽基'),
]

# 跟踪指数 -> 宽基大类
INDEX_TO_COLUMN = {
    '沪深300': 'hs300',
    '中证1000': 'csi1000',
    '中证500': 'csi500',
    '科创50': 'star50',
    '中证A500': 'csia500',
    '创业板指': 'chinext',
    '上证50': 'sse50',
    '上证180': 'other',
    '上证180金融': 'other',
    '中证800': 'other',
    '深证100': 'other',
}


# ---------- 原子写盘工具：统一序列化格式（UTF-8 / indent=2 / 末尾换行 / 临时文件+rename） ----------
def atomic_write_text(path, text):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_json(path, obj):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + '\n')


def atomic_write_js(path, var_name, obj):
    atomic_write_text(path, f"window.{var_name} = {json.dumps(obj, ensure_ascii=False, indent=2)};\n")


def fetch_daily_closes(tcode, datalen=400):
    """拉取单只 ETF 日线收盘价，返回 {'YYYYMMDD': close}"""
    url = ('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData'
           f'?symbol={tcode}&scale=240&ma=no&datalen={datalen}')
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    out = {}
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as resp:
            raw = json.loads(resp.read().decode('gbk'))
        for x in raw:
            d = str(x.get('day', ''))[:10].replace('-', '')
            try:
                out[d] = float(x.get('close', 0))
            except Exception:
                continue
    except Exception as e:
        print(f"  [WARN] {tcode} 日线拉取失败: {e}")
    return out


def _shape_buckets():
    """日内成交额分布的时间桶：09:35-11:30 与 13:05-15:00，5 分钟一格，共 48 点"""
    out = []
    for start, end in ((575, 690), (785, 900)):
        t = start
        while t <= end:
            out.append(f"{t // 60:02d}:{t % 60:02d}")
            t += 5
    return out


def fetch_tx_minute_cum(tcode):
    """腾讯分时接口：返回 [(hhmm, 累计成交额), ...]，最后一行为收盘集合竞价后的全天累计额"""
    url = f'https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={tcode}'
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=8) as resp:
        j = json.loads(resp.read().decode('utf-8', 'ignore'))
    node = (j.get('data') or {}).get(tcode) or {}
    rows = (node.get('data') or {}).get('data') or []
    out = []
    for r in rows:
        p = str(r).split()
        if len(p) < 4:
            continue
        try:
            out.append((p[0], float(p[3])))
        except Exception:
            continue
    return out


def refresh_item_shapes(items):
    """重算每只 ETF 的当日累计成交额占比序列 items[].shape（48 点）

    原 shape 为早期静态样本、长期未随交易日更新，且新纳入观察池的标的直接没有该字段，
    前端「日内成交额分布」列会显示陈旧图形或「无日内分布」。此处改为每日收盘后按
    腾讯分时接口的累计成交额重算，保证该列与当日真实分时一致。
    """
    buckets = _shape_buckets()
    ok, fail = 0, []
    for it in items:
        code, tc = it.get('code'), it.get('tcode')
        if not code or not tc:
            continue
        try:
            rows = fetch_tx_minute_cum(tc)
            if len(rows) < 10:
                fail.append(code)
                continue
            total = rows[-1][1]
            if total <= 0:
                fail.append(code)
                continue
            seq, j, last = [], 0, 0.0
            for b in buckets:
                key = b.replace(':', '')
                while j < len(rows) and rows[j][0] <= key:
                    last = rows[j][1]
                    j += 1
                if b == '15:00':
                    last = total   # 收盘集合竞价并入 15:00
                ratio = min(1.0, max(0.0, last / total))
                seq.append([b, round(ratio, 5)])
            it['shape'] = seq
            ok += 1
        except Exception:
            fail.append(code)
        time.sleep(0.02)
    print(f"✅ 日内成交额分布(shape) 刷新: 成功 {ok} 只" + (f"，失败 {len(fail)} 只 {fail}" if fail else ""))
    return ok, fail


def build_widebase_netflow(items, shares_history, today_str):
    """生成 交易日 × 大类宽基 的净流入矩阵（净流入 = 份额变化(亿份) × 当日收盘价(元)，单位亿元）"""
    code_col = {}
    for it in items:
        code_col[it['code']] = INDEX_TO_COLUMN.get(it.get('index', ''), 'other')

    price_hist = {}
    for it in items:
        price_hist[it['code']] = fetch_daily_closes(it['tcode'])
        time.sleep(0.01)

    dates = sorted(shares_history.keys())
    rows = []
    prev_date, prev_row = None, None
    for d in dates:
        cur = shares_history.get(d) or {}
        if prev_row is None:
            prev_date, prev_row = d, cur
            continue
        acc = {k: 0.0 for k, _ in WIDEBASE_COLUMNS}
        col_compared = {k: 0 for k, _ in WIDEBASE_COLUMNS}
        compared = 0
        changed = 0
        missing_price = 0
        for code, s in cur.items():
            if code not in prev_row or code not in code_col:
                continue
            compared += 1
            col = code_col[code]
            col_compared[col] += 1
            ds = s - prev_row[code]
            # 双阈值：
            #  - >=0.01 亿份（100 万份）才计入「份额已日更」样本，仅用于 stale 判定，语义保持不变；
            #  - >=0.0001 亿份（1 万份）即计入净流入金额，避免单只标的小额真实变动
            #    （如上证50 仅 510050 一只，差值 0.009 亿份 ≈ ±0.03 亿元）被直接抹成 0.00。
            if abs(ds) >= 0.01:
                changed += 1
            if abs(ds) < 1e-4:
                continue
            px = price_hist.get(code, {}).get(d) or price_hist.get(code, {}).get(prev_date)
            if not px:
                missing_price += 1
                continue
            acc[col] += ds * px
        prev_date, prev_row = d, cur
        if compared == 0:
            continue
        stale = (changed / float(compared)) < 0.30
        row = {'date': d}
        if stale:
            # 份额源未日更：整行置空，避免产生假的净流入跳变
            row['stale'] = True
            for k, _ in WIDEBASE_COLUMNS:
                row[k] = None
            row['total'] = None
        else:
            row['stale'] = False
            for k, _ in WIDEBASE_COLUMNS:
                # 该大类当日无任何可比标的（如观察池标的尚未纳入历史序列）时置 null，不用 0 冒充
                row[k] = round(acc[k], 2) if col_compared[k] else None
            row['total'] = round(sum(v for v in (row[k] for k, _ in WIDEBASE_COLUMNS) if v is not None), 2)
        if missing_price:
            row['missing_price_count'] = missing_price
        rows.append(row)

    first_date = {}
    for row in rows:
        if row.get('stale'):
            continue
        for k, _ in WIDEBASE_COLUMNS:
            if k not in first_date and row.get(k) is not None:
                first_date[k] = row['date']

    payload = {
        'generated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'trade_date': today_str,
        'unit': '亿元',
        'columns': [{'key': k, 'label': v} for k, v in WIDEBASE_COLUMNS],
        'rows': list(reversed(rows)),   # 最新交易日在最前，与看板表格一致
        'count': len(rows),
        'column_start': first_date,     # 各宽基列首个有效数据日（null 表示该列历史不可得）
        'notes': ('净流入 = 当日份额 − 上一交易日份额（亿份）× 当日收盘价（元）；份额源为 snapshot.shares_history，'
                  '收盘价源为新浪日线；某日 ≥70% 标的份额变动不足 0.01 亿份时判定份额源未日更，该行数值置空并标 stale=true；'
                  '某列当日无任何可比标的时该单元格为 null（前端显示「—」）；'
                  '“其他宽基”含上证180、上证180金融、中证800、深证100；中证A500 由观察池 512050/159338/159339 聚合，'
                  '其份额序列已尽量回溯补齐，仍无前值可比的交易日为 null（前端显示「—」），属数据可得性限制而非 0 流入。'),
    }
    atomic_write_json(WIDEBASE_JSON, payload)
    atomic_write_js(WIDEBASE_JS, 'WIDEBASE_NETFLOW', payload)
    print(f"✅ 宽基净流入矩阵已生成: {payload['count']} 个交易日 × {len(WIDEBASE_COLUMNS)} 个宽基大类")
    return payload


def archive_intraday_min(intraday_data, keep_days=INTRADAY_HIST_KEEP_DAYS):
    """把当日分时快照写入滚动归档，保留最近 keep_days 个交易日"""
    hist = {}
    if os.path.exists(INTRADAY_HIST_JSON):
        try:
            with open(INTRADAY_HIST_JSON, 'r', encoding='utf-8') as f:
                hist = json.load(f) or {}
        except Exception as e:
            print(f"[WARN] 分时归档读取失败，将重建: {e}")
            hist = {}
    days = hist.get('days') or {}
    days[intraday_data['date']] = intraday_data
    ordered = sorted(days.keys())[-keep_days:]
    payload = {
        'generated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'keep_days': keep_days,
        'dates': ordered,
        'days': {d: days[d] for d in ordered},
        'notes': '按交易日归档的盘中分时快照，滚动保留最近 keep_days 个交易日，供前端日期回溯与多日对比。',
    }
    atomic_write_json(INTRADAY_HIST_JSON, payload)
    atomic_write_js(INTRADAY_HIST_JS, 'INTRADAY_HISTORY', payload)
    print(f"✅ 分时历史归档更新: 保留 {len(ordered)} 个交易日 ({ordered[0] if ordered else '-'} ~ {ordered[-1] if ordered else '-'})")
    return payload


def fetch_quotes(tcodes):
    url = f"https://qt.gtimg.cn/q={','.join(tcodes)}"
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            content = resp.read().decode('gbk')
            quotes = {}
            for line in content.strip().split(';'):
                if line.strip():
                    parts = line.split('=')
                    tc = parts[0].replace('v_', '').strip()
                    val = parts[1].strip('\"')
                    d = val.split('~')
                    if len(d) > 38:
                        def parse_num(idx):
                            try: return float(d[idx])
                            except: return 0.0
                        quotes[tc] = {
                            'tcode': tc,
                            'name': d[1],
                            'code': d[2],
                            'price': parse_num(3),
                            'prev_close': parse_num(4),
                            'volume_lots': parse_num(6),
                            'outer_lots': parse_num(7),
                            'inner_lots': parse_num(8),
                            'pct': parse_num(32),
                            'amount_wan': parse_num(37),
                            'amount_yi': parse_num(37) / 10000.0,
                            'turnover': parse_num(38),
                            'mktcap_yi': parse_num(45),
                            'shares': parse_num(72) if len(d) > 72 else 0.0,
                            'ts': d[30] if len(d) > 30 else '',
                            'date': d[30][:8] if len(d) > 30 else ''
                        }
            return quotes
    except Exception as e:
        print(f"[ERROR] 抓取实时行情异常: {e}")
        return {}

def fetch_hs300_close():
    url = "https://qt.gtimg.cn/q=sh000300"
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            content = resp.read().decode('gbk')
            val = content.split('=')[1].strip('\"')
            d = val.split('~')
            return float(d[3])
    except Exception as e:
        print(f"[ERROR] 抓取沪深300收盘价异常: {e}")
        return None



def fetch_avg_price():
    """抓取A股平均股价（来自乐咕乐股），用于26只ETF图表左轴
    API: /stockdata/marketData/getHistoryData?marketId=10000, token=MD5(YYYY-MM-DD)
    """
    import hashlib, datetime as _dt
    today_str = _dt.date.today().strftime('%Y-%m-%d')
    token = hashlib.md5(today_str.encode()).hexdigest()
    url = f'https://legulegu.com/stockdata/marketData/getHistoryData?marketId=10000&dataLength=5&token={token}'
    headers_lg = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
        'Referer': 'https://legulegu.com/stockdata/market-analysis-average-price',
        'Accept': 'application/json',
    }
    req = urllib.request.Request(url, headers=headers_lg)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            d = json.loads(resp.read().decode('utf-8'))
            items_list = d.get('aSharesDataList', [])
            if items_list:
                return float(items_list[0]['close'])  # 最新一日收盘值
            return None
    except Exception as e:
        print(f'[ERROR] 抓取A股平均股价异常: {e}')
        return None


def fetch_index_mktcaps(codes=None):
    """实时抓取指数收盘点位与总市值/流通市值（亿元）。

    返回 {code: {'close':float,'total_mktcap':float,'float_mktcap':float}}
    取数失败仅在结果中缺项并告警，绝不返回伪造值。
    """
    if codes is None:
        codes = [ALL_A_QUOTE_CODE] + list(INDEX_QUOTE_CODES.values())
    out = {}
    for code in codes:
        try:
            req = urllib.request.Request(
                f'http://qt.gtimg.cn/q={code}',
                headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'http://finance.qq.com/'})
            with urllib.request.urlopen(req, timeout=8) as resp:
                parts = resp.read().decode('gbk', 'ignore').split('~')
            if len(parts) < 46:
                print(f'[WARN] 指数行情字段不完整 {code} (len={len(parts)})')
                continue
            total_mk = float(parts[45] or 0)
            float_mk = float(parts[44] or 0)
            if total_mk <= 0 or float_mk <= 0:
                print(f'[WARN] 指数市值非正数 {code}: total={total_mk} float={float_mk}')
                continue
            out[code] = {
                'close': float(parts[3] or 0),
                'total_mktcap': total_mk,
                'float_mktcap': float_mk,
            }
        except Exception as e:
            print(f'[WARN] 指数市值抓取异常 {code}: {type(e).__name__}: {e}')
    return out


def fetch_official_all_a_float_mktcap(date_dash):
    """抓取沪深交易所官方日频 A 股流通市值合计（亿元）。

    沪市：主板A(01) + 科创板(03) 的 NEGO_VALUE（流通市值）之和
    深市：市场总貌「证券类别=股票」行 ltsz（流通市值）
    返回 (total, detail)。任一市场取数失败返回 (None, detail)，由调用方沿用上一有效值；
    严禁回退腾讯 000985 代理值，避免新旧口径混用导致曲线断裂且不可审计。
    """
    import subprocess
    detail = {'date': date_dash, 'sse': None, 'szse': None}
    ua = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
          '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

    # 沪市
    try:
        url = ('https://query.sse.com.cn/commonQuery.do?sqlId=COMMON_SSE_SJ_GPSJ_CJGK_MRGK_C'
               f'&PRODUCT_CODE=01,03&type=inParams&SEARCH_DATE={date_dash}')
        req = urllib.request.Request(url, headers={
            'User-Agent': ua, 'Referer': 'https://www.sse.com.cn/market/stockdata/overview/day/'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            j = json.loads(resp.read().decode('utf-8', 'ignore'))
        got = {}
        for r in j.get('result', []):
            c, v = r.get('PRODUCT_CODE'), r.get('NEGO_VALUE')
            if c in ('01', '03') and v not in (None, '', '-'):
                got[c] = float(v)
        if len(got) == 2:
            detail['sse'] = round(got['01'] + got['03'], 2)
        else:
            print(f'[WARN] 上交所流通市值字段不完整 {date_dash}: {got}')
    except Exception as e:
        print(f'[WARN] 上交所流通市值抓取异常 {date_dash}: {type(e).__name__}: {e}')

    # 深市（用 curl 规避 urllib TLS 被拒）
    url_sz = ('https://www.szse.cn/api/report/ShowReport/data?SHOWTYPE=JSON&CATALOGID=1803_sczm'
              f'&TABKEY=tab1&txtQueryDate={date_dash}')
    body = None
    try:
        body = subprocess.run(['curl', '-s', '--compressed', '--noproxy', '*', '-m', '25',
                               '-H', f'User-Agent: {ua}',
                               '-H', 'Referer: https://www.szse.cn/market/overview/index.html',
                               '-H', 'Accept: application/json, text/javascript, */*; q=0.01',
                               '-H', 'X-Requested-With: XMLHttpRequest', url_sz],
                              capture_output=True, text=True, timeout=35).stdout
    except Exception as e:
        print(f'[WARN] 深交所流通市值 curl 异常 {date_dash}: {type(e).__name__}: {e}')
    try:
        if body and body.strip().startswith('['):
            for row in json.loads(body)[0]['data']:
                if row.get('lbmc') == '股票':
                    v = (row.get('ltsz') or '').replace(',', '')
                    if v and v != '-':
                        detail['szse'] = round(float(v), 2)
                    break
        if detail['szse'] is None:
            print(f'[WARN] 深交所流通市值缺失 {date_dash}')
    except Exception as e:
        print(f'[WARN] 深交所流通市值解析异常 {date_dash}: {type(e).__name__}: {e}')

    if detail['sse'] and detail['szse']:
        return round(detail['sse'] + detail['szse'], 2), detail
    return None, detail


def calc_all26_ratio(items, all_a_float_mktcap):
    """26只ETF合计市值 与 头部4只沪深300ETF 占全A流通市值比重(%)。

    分母 all_a_float_mktcap 自 2025-12-31 起改用沪深交易所官方日频 A 股流通市值合计
    （fetch_official_all_a_float_mktcap）；更早历史为腾讯中证全指(000985)实时流通市值代理口径，
    两口径系统性差异约 1.5%，切换点由 macro_daily_history.json 的 denominator 元信息标注。
    不再以固定 0.783% 反推（该常数已漂移，实测真实值约 0.646%，会使26只占比系统性虚高约21%）。
    取数缺失时返回 (None, None)，由调用方沿用上一有效值，严禁回退硬编码常数。
    """
    if not all_a_float_mktcap or all_a_float_mktcap <= 0:
        return None, None
    top4_codes = {'510300', '510310', '510330', '159919'}
    top4_mktcap = sum(it.get('mktcap_yi', 0) for it in items if it['code'] in top4_codes)
    total_26_mktcap = sum(it.get('mktcap_yi', 0) for it in items)
    if top4_mktcap <= 0 or total_26_mktcap <= 0:
        return None, None
    ratio_26 = round(total_26_mktcap / all_a_float_mktcap * 100, 3)
    ratio_top4 = round(top4_mktcap / all_a_float_mktcap * 100, 3)
    return ratio_26, ratio_top4


def build_index_holdings(items, shares_history, index_mk, ratio_26, ratio_top4, today_str):
    """生成五大指数托底持仓强度卡片数据 data/index_holdings.json。

    口径：占比 = 该指数下本表跟踪ETF总市值 / 该指数总市值（腾讯实时，总市值口径）。
    近两月变动：净值与指数点位近似同比例变动，且分子分母同步缩放，
    故占比 ∝ 份额，两月前占比 = 当前占比 × (两月前份额 / 当前份额)。
    """
    hist_dates = sorted(shares_history.keys())
    base_date = None
    try:
        cutoff = (datetime.datetime.strptime(today_str, '%Y%m%d')
                  - datetime.timedelta(days=INDEX_2M_LOOKBACK_DAYS)).strftime('%Y%m%d')
    except Exception:
        cutoff = today_str
    for d in hist_dates:
        if d <= cutoff:
            base_date = d
    if base_date is None and hist_dates:
        base_date = hist_dates[0]

    rows = []
    for name, code in INDEX_QUOTE_CODES.items():
        q = index_mk.get(code)
        if not q or q.get('total_mktcap', 0) <= 0:
            continue
        members = [it for it in items if it.get('index') == name]
        if not members:
            continue
        etf_mk = sum(m.get('mktcap_yi', 0) or 0 for m in members)
        if etf_mk <= 0:
            continue
        ratio = etf_mk / q['total_mktcap'] * 100

        ratio_2m, chg_bp = None, None
        if base_date:
            sh_then = shares_history.get(base_date) or {}
            cur_sh = sum(m.get('shares_yi', 0) or 0 for m in members)
            then_sh = sum((sh_then.get(m['code']) or 0) for m in members)
            if cur_sh > 0 and then_sh > 0:
                ratio_2m = ratio * then_sh / cur_sh
                chg_bp = (ratio - ratio_2m) * 100

        rows.append({
            'name': name,
            'code': code,
            'etf_count': len(members),
            'etf_mktcap': round(etf_mk, 1),
            'index_mktcap': round(q['total_mktcap'], 1),
            'close': q['close'],
            'ratio': round(ratio, 3),
            'ratio_2m': round(ratio_2m, 3) if ratio_2m is not None else None,
            'chg_bp': round(chg_bp, 1) if chg_bp is not None else None,
        })

    rows.sort(key=lambda r: -r['ratio'])
    payload = {
        'asof': today_str,
        'basis': 'total_mktcap',
        'source': 'qt.gtimg.cn',
        'base_date': base_date,
        'all_a': {
            'code': ALL_A_QUOTE_CODE,
            'name': '中证全指',
            'float_mktcap': round(index_mk.get(ALL_A_QUOTE_CODE, {}).get('float_mktcap', 0), 1),
        },
        'ratio_26': ratio_26,
        'ratio_top4': ratio_top4,
        'items': rows,
    }
    atomic_write_json(INDEX_HOLDINGS_JSON, payload)
    if rows:
        print('✅ 指数托底卡片: ' + ' / '.join(f"{r['name']} {r['ratio']:.3f}%" for r in rows))
    else:
        print('[WARN] 指数托底卡片无有效行（指数市值或ETF市值缺失）')
    return payload

def compute_and_save_intraday_min(items, today_dash):
    core_items = [it for it in items if it.get('group') == 'core']
    url_idx = 'https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol=sh000001&scale=1&ma=no&datalen=250'
    req = urllib.request.Request(url_idx, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req) as resp:
        sh_raw = json.loads(resp.read().decode('gbk'))

    sh_today = [x for x in sh_raw if x['day'].startswith(today_dash)]
    if not sh_today:
        sh_today = sh_raw[-240:]
    # 保留完整交易时段，含收盘集合竞价三分钟（14:57-15:00，新浪只在 15:00 返回竞价成交量）
    sh_today = [x for x in sh_today if x['day'][11:16] <= '15:00']
    sh_times_raw = [x['day'][11:16] for x in sh_today]
    # 新浪1分K时间戳为K线结束时间，减1分钟转为开始时间展示
    # 14:58/14:59/15:00 属收盘集合竞价，统一聚合到 '15:00' 一个时点
    def _shift_m1(t):
        try:
            from datetime import datetime as _dt, timedelta as _td
            return (_dt.strptime(t, '%H:%M') - _td(minutes=1)).strftime('%H:%M')
        except Exception:
            return t

    CLOSE_SLOT = '15:00'

    def _norm_slot(t):
        if t <= '14:57':
            return _shift_m1(t)
        return CLOSE_SLOT

    sh_times = [_norm_slot(t) for t in sh_times_raw]
    # 去重：shift后如有重复时间槽，保留最后一条（时间更晚的那根K线）
    seen, dedup_idx = set(), []
    for i in range(len(sh_times) - 1, -1, -1):
        if sh_times[i] not in seen:
            seen.add(sh_times[i])
            dedup_idx.append(i)
    dedup_idx = sorted(dedup_idx)
    sh_today = [sh_today[i] for i in dedup_idx]
    sh_times = [sh_times[i] for i in dedup_idx]
    sh_pts = [float(x['close']) for x in sh_today]
    n_pts = len(sh_times)

    def fetch_etf_min(tc):
        url = f'https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol={tc}&scale=1&ma=no&datalen=250'
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                raw = json.loads(resp.read().decode('gbk'))
                # 时间槽与指数对齐，收盘竞价 14:58/15:00 累加到 15:00，防止成交额被丢弃
                m_map = {}
                for x in raw:
                    if not x['day'].startswith(today_dash):
                        continue
                    slot = _norm_slot(x['day'][11:16])
                    m_map[slot] = m_map.get(slot, 0.0) + float(x['amount']) / 1e8
                return [m_map.get(t, 0.0) for t in sh_times]
        except Exception:
            return [0.0] * n_pts

    etf_min_series = {}
    for it in items:
        tc = it['tcode']
        etf_min_series[tc] = fetch_etf_min(tc)
        time.sleep(0.01)

    def compute_scope(target_items):
        tcodes = [it['tcode'] for it in target_items]
        min_amt = [0.0] * n_pts
        for tc in tcodes:
            s = etf_min_series.get(tc, [0.0]*n_pts)
            for i in range(n_pts):
                min_amt[i] += s[i]
        min_amt = [round(x, 2) for x in min_amt]
        cum_amt = [0.0] * n_pts
        cur = 0.0
        for i in range(n_pts):
            cur += min_amt[i]
            cum_amt[i] = round(cur, 2)
        tot_today = cum_amt[-1]
        tot_avg20 = round(sum(it.get('avg20_yi', 0) for it in target_items), 2)
        base_cum = [round(tot_avg20 * ((i + 1) / float(n_pts)), 2) for i in range(n_pts)]
        peak_val = max(min_amt) if min_amt else 0.0
        peak_i = min_amt.index(peak_val) if min_amt else 0
        peak_t = sh_times[peak_i] if sh_times else '09:30'
        return {
            "count": len(target_items),
            "total_today_amount": tot_today,
            "total_avg20_amount": tot_avg20,
            "ratio": round(tot_today / tot_avg20, 2) if tot_avg20 > 0 else 1.0,
            "peak_time": peak_t,
            "peak_amount": peak_val,
            "min_amount": min_amt,
            "cum_amount": cum_amt,
            "base_cum_amount": base_cum
        }

    # 同时拉取创业板指 (sz399006) 分时数据
    url_cy = 'https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol=sz399006&scale=1&ma=no&datalen=250'
    req_cy = urllib.request.Request(url_cy, headers={'User-Agent': 'Mozilla/5.0'})
    try:
        with urllib.request.urlopen(req_cy, timeout=4) as resp:
            cy_raw = json.loads(resp.read().decode('gbk'))
            cy_today = [x for x in cy_raw if x['day'].startswith(today_dash) and x['day'][11:16] <= '15:00']
            cy_map = {_norm_slot(x['day'][11:16]): float(x['close']) for x in cy_today}
            cy_pts = [cy_map.get(t, float(cy_today[-1]['close']) if cy_today else 2426.08) for t in sh_times]
            prev_close_cy = float(cy_today[0]['open']) if cy_today else 2509.43
    except Exception as e:
        print(f"[WARN] 创业板指分时拉取降级: {e}")
        cy_pts = [2426.08] * n_pts
        prev_close_cy = 2509.43

    scope_20 = compute_scope(core_items)
    scope_26 = compute_scope(items)

    # 裁剪尾部指数有、ETF成交额为0的空柱（收盘集合竞价 15:00 时点永不裁剪，防丢最后一分钟）
    # 从尾部反向扫，连续裁掉 scope_26.min_amount == 0 的条目
    tail_cut = 0
    cut_limit = len(scope_26['min_amount'])
    if sh_times and sh_times[-1] == CLOSE_SLOT:
        cut_limit -= 1
    while (tail_cut < cut_limit
           and scope_26['min_amount'][-(tail_cut+1)] == 0.0):
        tail_cut += 1
    if tail_cut > 0:
        keep = len(sh_times) - tail_cut
        sh_times   = sh_times[:keep]
        sh_pts     = sh_pts[:keep]
        cy_pts     = cy_pts[:keep]
        for sc in (scope_20, scope_26):
            sc['min_amount']      = sc['min_amount'][:keep]
            sc['cum_amount']      = sc['cum_amount'][:keep]
            sc['base_cum_amount'] = sc['base_cum_amount'][:keep]
        print(f'  裁剪尾部空柱 {tail_cut} 条，保留 {keep} 条')

    intraday_data = {
        "date": today_dash,
        "prev_close": round(sh_pts[0], 2) if sh_pts else 3663.72,
        "times": sh_times,
        "sh_points": sh_pts,
        "cy_points": cy_pts,
        "prev_close_cy": prev_close_cy,
        "scope_20": scope_20,
        "scope_26": scope_26
    }

    atomic_write_json(INTRADAY_JSON, intraday_data)
    atomic_write_js(INTRADAY_JS, 'INTRADAY_MIN', intraday_data)

    # 归档当日分时（滚动保留最近 20 个交易日）
    archive_intraday_min(intraday_data)

    return intraday_data

def rebuild_index_html(macro_data, intraday_data, today_dash):
    dates = macro_data['dates']
    pts = macro_data['hs300_points']
    ratios = macro_data['ratios']
    n = len(dates)

    w, h = 1196, 400
    padL, padR, padT, padB = 60, 70, 30, 40
    chartW = w - padL - padR
    chartH = h - padT - padB
    minPt, maxPt = 3000.0, 6000.0
    minRt, maxRt = 0.0, 3.0

    def getX(idx): return padL + (idx / float(n <= 1 and 1 or n - 1)) * chartW
    def getYPt(v): return padT + (1.0 - (v - minPt) / (maxPt - minPt)) * chartH
    def getYRt(v): return padT + (1.0 - (v - minRt) / (maxRt - minRt)) * chartH

    pathPt = f"M {getX(0):.1f} {getYPt(pts[0]):.1f}"
    pathRt = f"M {getX(0):.1f} {getYRt(ratios[0]):.1f}"
    for idx in range(1, n):
        pathPt += f" L {getX(idx):.1f} {getYPt(pts[idx]):.1f}"
        pathRt += f" L {getX(idx):.1f} {getYRt(ratios[idx]):.1f}"

    svgInner = []
    for step in range(7):
        v = step * 0.5
        y = getYRt(v)
        ptVal = int(minPt + (v / 3.0) * (maxPt - minPt))
        svgInner.append(f'<line x1="{padL}" y1="{y:.1f}" x2="{w - padR}" y2="{y:.1f}" stroke="#f0f0f0" stroke-width="1"/>')
        svgInner.append(f'<text x="{padL - 12}" y="{y + 4:.1f}" fill="#005eb8" font-size="12" text-anchor="end" font-family="monospace">{ptVal:,}</text>')
        svgInner.append(f'<text x="{w - padR + 12}" y="{y + 4:.1f}" fill="#ff4713" font-size="12" text-anchor="start" font-family="monospace">{v:.2f}%</text>')

    for idx, d in enumerate(dates):
        if d[5:] == '01-02' or (d[5:] in ['01-03','01-04','01-05','01-06'] and dates[idx-1][:4] != d[:4]):
            x = getX(idx)
            svgInner.append(f'<line x1="{x:.1f}" y1="{h - padB}" x2="{x:.1f}" y2="{h - padB + 6}" stroke="#ccc"/>')
            svgInner.append(f'<text x="{x:.1f}" y="{h - padB + 20}" fill="#888" font-size="12" text-anchor="middle">{d[:4]}-01</text>')

    x_last = getX(n - 1)
    svgInner.append(f'<line x1="{x_last:.1f}" y1="{h - padB}" x2="{x_last:.1f}" y2="{h - padB + 6}" stroke="#ccc"/>')
    svgInner.append(f'<text x="{x_last:.1f}" y="{h - padB + 20}" fill="#888" font-size="12" text-anchor="middle">{dates[-1]}</text>')

    svgInner.append(f'<path d="{pathPt}" fill="none" stroke="#005eb8" stroke-width="2.0" stroke-linejoin="round"/>')
    svgInner.append(f'<path d="{pathRt}" fill="none" stroke="#ff4713" stroke-width="2.6" stroke-linejoin="round"/>')

    # 峰值标记：动态取全序列最大值，避免硬编码历史峰值（此前写死 2.51/1147 兜底）
    _valid = [v for v in ratios if isinstance(v, (int, float))]
    peakVal = max(_valid) if _valid else 0.0
    peakIdx = ratios.index(peakVal) if _valid else 0
    peakX = getX(peakIdx)
    peakY = getYRt(peakVal)
    svgInner.append(f'<circle cx="{peakX:.1f}" cy="{peakY:.1f}" r="5" fill="#ff4713"/>')
    svgInner.append(f'<rect x="{peakX - 25:.1f}" y="{peakY - 26:.1f}" width="50" height="20" rx="4" fill="#ff4713"/>')
    svgInner.append(f'<text x="{peakX:.1f}" y="{peakY - 12:.1f}" fill="#fff" font-size="11" font-weight="bold" text-anchor="middle">{peakVal:.2f}%</text>')

    lastX = getX(n - 1)
    lastY = getYRt(ratios[-1])
    svgInner.append(f'<circle cx="{lastX:.1f}" cy="{lastY:.1f}" r="5" fill="#ff4713"/>')
    svgInner.append(f'<rect x="{lastX - 45:.1f}" y="{lastY - 26:.1f}" width="50" height="20" rx="4" fill="#ff4713"/>')
    svgInner.append(f'<text x="{lastX - 20:.1f}" y="{lastY - 12:.1f}" fill="#fff" font-size="11" font-weight="bold" text-anchor="middle">{ratios[-1]}%</text>')
    
    # 注入十字瞄准线与高亮节点 (初始隐藏，由 JS 交互动态驱动)
    svgInner.append('<g id="macroCrosshair" style="display:none;">')
    svgInner.append(f'<line id="macroCrossLine" y1="{padT}" y2="{h - padB}" stroke="#666" stroke-width="1.2" stroke-dasharray="3,3"/>')
    svgInner.append('<circle id="macroHoverPt" r="5" fill="#005eb8" stroke="#fff" stroke-width="2"/>')
    svgInner.append('<circle id="macroHoverRt" r="5" fill="#ff4713" stroke="#fff" stroke-width="2"/>')
    svgInner.append('</g>')

    new_svg = f'<svg id="macroSvg" viewBox="0 0 {w} {h}" style="width:100%;height:{h}px;display:block;">' + ''.join(svgInner) + '</svg>'

    with open(HTML_PATH, 'r', encoding='utf-8') as f:
        html = f.read()

    html = re.sub(r'<svg id="macroSvg"[^>]*>.*?</svg>', new_svg, html, flags=re.DOTALL)
    badge_html = f'<div id="macro-badge" style="background:#fff0ec;color:#ff4713;padding:6px 16px;border-radius:20px;font-weight:800;font-size:14px;border:1px solid #ffd8cf;">\n        当前比重: {ratios[-1]}% (估值大底回升区)\n      </div>'
    html = re.sub(r'<div id="macro-badge"[^>]*>.*?</div>', badge_html, html, flags=re.DOTALL)

    # 同步更新 window.MACRO_DAILY 内嵌 JSON，确保初始加载与 JSON 文件一致
    macro_json_str = json.dumps({
        'dates': dates, 'hs300_points': pts, 'ratios': ratios, 'count': n,
        'avg_price_points': macro_data.get('avg_price_points', []),
        'ratios_all26': macro_data.get('ratios_all26', [])
    }, ensure_ascii=False)
    html = re.sub(r'window\.MACRO_DAILY\s*=\s*\{.*?\};', f'window.MACRO_DAILY = {macro_json_str};', html, flags=re.DOTALL)

    intraday_json_str = json.dumps(intraday_data, ensure_ascii=False)
    if intraday_data:  # 只有有实际数据时才替换，防止空对象覆盖分时数据
        html = re.sub(r'window\.INTRADAY_MIN\s*=\s*\{.*?\};\nwindow\.__curScope', f'window.INTRADAY_MIN = {intraday_json_str};\nwindow.__curScope', html, flags=re.DOTALL)
    html = re.sub(r'<div style="font-size:12px;color:#888;" id="intradayUpdateTime">.*?</div>', f'<div style="font-size:12px;color:#888;" id="intradayUpdateTime">{today_dash} 15:00 收盘锁定</div>', html)

    # ---- 建第二图表 macro26Svg (A股平均股价 + 26只ETF占比) ----
    avg_price_pts = macro_data.get('avg_price_points', [])
    ratios_all26 = macro_data.get('ratios_all26', [])
    n26 = n  # 与 dates 长度相同
    if avg_price_pts and ratios_all26 and len(avg_price_pts) == n26 and len(ratios_all26) == n26:
        # 左轴: A股平均股价 10~35元, 右轴: 26只ETF占比 0~7%
        minAvg, maxAvg = 10.0, 35.0
        minR26, maxR26 = 0.0, 7.0
        padL26, padR26, padT26, padB26 = 70, 80, 30, 40
        cW26 = w - padL26 - padR26
        cH26 = h - padT26 - padB26

        def gX26(idx): return padL26 + (idx / float(n26 <= 1 and 1 or n26 - 1)) * cW26
        def gYAvg(v): return padT26 + (1.0 - (v - minAvg) / (maxAvg - minAvg)) * cH26
        def gYR26(v): return padT26 + (1.0 - (v - minR26) / (maxR26 - minR26)) * cH26

        path26Avg = f"M {gX26(0):.1f} {gYAvg(avg_price_pts[0]):.1f}"
        path26Rt = f"M {gX26(0):.1f} {gYR26(ratios_all26[0]):.1f}"
        for _j in range(1, n26):
            path26Avg += f" L {gX26(_j):.1f} {gYAvg(avg_price_pts[_j]):.1f}"
            path26Rt += f" L {gX26(_j):.1f} {gYR26(ratios_all26[_j]):.1f}"

        si26 = []
        # 8条网格线（平均股价左轴）
        for _step in range(8):
            _avgV = minAvg + _step * (maxAvg - minAvg) / 7.0
            _r26V = minR26 + _step * (maxR26 - minR26) / 7.0
            _y26 = gYAvg(_avgV)
            si26.append(f'<line x1="{padL26}" y1="{_y26:.1f}" x2="{w - padR26}" y2="{_y26:.1f}" stroke="#f0f0f0" stroke-width="1"/>')
            si26.append(f'<text x="{padL26 - 12}" y="{_y26 + 4:.1f}" fill="#005eb8" font-size="12" text-anchor="end" font-family="monospace">{_avgV:.0f}元</text>')
            si26.append(f'<text x="{w - padR26 + 12}" y="{_y26 + 4:.1f}" fill="#28a745" font-size="12" text-anchor="start" font-family="monospace">{_r26V:.1f}%</text>')

        for _idx, _d in enumerate(dates):
            if _d[5:] == '01-02' or (_d[5:] in ['01-03','01-04','01-05','01-06'] and dates[_idx-1][:4] != _d[:4]):
                _xd = gX26(_idx)
                si26.append(f'<line x1="{_xd:.1f}" y1="{h - padB26}" x2="{_xd:.1f}" y2="{h - padB26 + 6}" stroke="#ccc"/>')
                si26.append(f'<text x="{_xd:.1f}" y="{h - padB26 + 20}" fill="#888" font-size="12" text-anchor="middle">{_d[:4]}-01</text>')

        _xL26 = gX26(n26 - 1)
        si26.append(f'<line x1="{_xL26:.1f}" y1="{h - padB26}" x2="{_xL26:.1f}" y2="{h - padB26 + 6}" stroke="#ccc"/>')
        si26.append(f'<text x="{_xL26:.1f}" y="{h - padB26 + 20}" fill="#888" font-size="12" text-anchor="middle">{dates[-1]}</text>')

        si26.append(f'<path d="{path26Avg}" fill="none" stroke="#005eb8" stroke-width="2.0" stroke-linejoin="round"/>')
        si26.append(f'<path d="{path26Rt}" fill="none" stroke="#28a745" stroke-width="2.6" stroke-linejoin="round"/>')

        # 最新圆点标注
        _lx26 = gX26(n26 - 1)
        _lyAvg = gYAvg(avg_price_pts[-1])
        _lyRt = gYR26(ratios_all26[-1])
        si26.append(f'<circle cx="{_lx26:.1f}" cy="{_lyAvg:.1f}" r="5" fill="#005eb8"/>')
        si26.append(f'<text x="{_lx26 - 42:.1f}" y="{_lyAvg - 10:.1f}" fill="#005eb8" font-size="12" font-weight="bold">{avg_price_pts[-1]:.2f}元</text>')
        si26.append(f'<circle cx="{_lx26:.1f}" cy="{_lyRt:.1f}" r="5" fill="#28a745"/>')
        si26.append(f'<text x="{_lx26 - 42:.1f}" y="{_lyRt - 10:.1f}" fill="#28a745" font-size="12" font-weight="bold">{ratios_all26[-1]:.3f}%</text>')

        # 十字矄准线元素（全局隐藏，JS交互时显示）
        si26.append(f'<g id="macro26Crosshair" style="display:none;">')
        si26.append(f'<line id="macro26CrossLine" y1="{padT26}" y2="{h - padB26}" stroke="#666" stroke-width="1.2" stroke-dasharray="3,3"/>')
        si26.append('<circle id="macro26HoverPt" r="5" fill="#005eb8" stroke="#fff" stroke-width="2"/>')
        si26.append('<circle id="macro26HoverRt" r="5" fill="#28a745" stroke="#fff" stroke-width="2"/>')
        si26.append('</g>')

        new_svg26 = f'<svg id="macro26Svg" viewBox="0 0 {w} {h}" style="width:100%;height:{h}px;display:block;">' + ''.join(si26) + '</svg>'
        html = re.sub(r'<svg id="macro26Svg"[^>]*>.*?</svg>', new_svg26, html, flags=re.DOTALL)

        badge26_html = f'<div id="macro26-badge" style="background:#f0fff4;color:#28a745;padding:6px 16px;border-radius:20px;font-weight:800;font-size:14px;border:1px solid #c3e6cb;">\n        当前比重: {ratios_all26[-1]:.3f}% (26只ETF总市值 ÷ 沪深交易所官方A股流通市值)\n      </div>'
        html = re.sub(r'<div id="macro26-badge"[^>]*>.*?</div>', badge26_html, html, flags=re.DOTALL)

        # 更新左轴说明文字
        html = html.replace(
            '左轴：中证全指(000985) 收盘点位 · 右轴(绿线)：26只ETF总市値占全A流通市値',
            'A股平均股价(来源:乐咕乐股) · 右轴(绿线)：26只ETF总市値占全A流通市値'
        )
    # ---- 第二图表结束 ----

    atomic_write_text(HTML_PATH, html)
    return html

def main():
    now = datetime.datetime.now()
    now_str = now.strftime('%Y-%m-%d %H:%M:%S')
    today_str = now.strftime('%Y%m%d')
    today_dash = now.strftime('%Y-%m-%d')
    
    print(f"[{now_str}] 🚀 开始执行国家队 ETF 自动化更新管线 (终极硬化版)...")

    # 非交易日守卫：元旦等法定节假日 cron 仍会触发（crontab 只排除了周末），
    # 原逻辑会在休市日追加一行与上一交易日完全相同的假份额、并把 trade_date
    # 改成休市日、macro 追加平推点，违反「禁止平推假值」红线（2027-01-01 事故）。
    try:
        import trade_calendar
        _is_td, _why = trade_calendar.is_trade_day(today_str)
    except Exception as _e:
        _is_td, _why = True, f'交易日历模块不可用({type(_e).__name__})，保守按交易日处理'
    if not _is_td:
        print(f"[SKIP] {today_dash} {_why}，非交易日不更新看板数据，退出。")
        return
    
    if not os.path.exists(SNAPSHOT_PATH):
        print(f"[ERROR] 未找到快照文件: {SNAPSHOT_PATH}")
        sys.exit(1)
        
    with open(SNAPSHOT_PATH, 'r', encoding='utf-8') as f:
        content = f.read()

    # 兼容 `window.SNAPSHOT = {...}` 与 `window.SNAPSHOT={...}` 两种写盘格式
    # （2026-12-11 起序列化去掉了等号后的空格，旧的 split 解析会 IndexError，导致 EOD 每日 15:35 崩溃）
    m = re.search(r'window\.SNAPSHOT\s*=\s*(\{.*\})\s*;?\s*$', content, re.S)
    if not m:
        print("[ERROR] snapshot.js 解析失败：未匹配到 window.SNAPSHOT，请检查写盘格式是否再次变更")
        sys.exit(1)
    snapshot = json.loads(m.group(1))
    items = snapshot.get('items', [])
    tcodes = [it['tcode'] for it in items if 'tcode' in it]
    
    quotes = fetch_quotes(tcodes)
    if not quotes:
        print("[ERROR] 行情拉取为空，熔断退出。")
        sys.exit(1)
        
    total_today_amount = 0.0
    total_avg20_amount = 0.0
    
    for it in items:
        tc = it.get('tcode')
        q = quotes.get(tc)
        if q:
            it['price'] = q['price']
            it['pct'] = q['pct']
            it['prev_close'] = q['prev_close']
            it['amount_yi'] = round(q['amount_yi'], 4)
            it['amount_wan'] = q['amount_wan']
            it['outer_lots'] = q['outer_lots']
            it['inner_lots'] = q['inner_lots']
            it['turnover'] = q['turnover']
            it['mktcap_yi'] = round(q['mktcap_yi'], 2)
            # 腾讯第72字段返回总份数（单位：份），转换为亿份
            # 【2026-12-16 修正】取消"变化<0.1% 即判定停更 → 换手率推算"的 Fallback：
            #   该判定把正常的小额份额变动误判为停更，用推算值覆盖接口返回的真实份额，
            #   违反数据真实性红线。现改为：字段有效(>0) 即直接采用接口真实份额；
            #   字段缺失时沿用上一真实值并告警留痕，绝不推算。
            if q.get('shares', 0) > 0:
                it['shares_yi'] = round(q['shares'] / 1e8, 4)
            else:
                print(f"  [WARN] {it.get('code')} 腾讯份额字段缺失，沿用上一真实值 {it.get('shares_yi')}亿（不推算）")
            it['ts'] = q['ts']
            it['date'] = today_str
            
            total_today_amount += q['amount_yi']
            
            hist = it.get('hist', [])
            if hist and hist[-1].get('date') == today_dash:
                hist[-1]['amount_yi'] = round(q['amount_yi'], 4)
                hist[-1]['volume_lots'] = q['volume_lots']
            else:
                hist.append({
                    'date': today_dash,
                    'amount_yi': round(q['amount_yi'], 4),
                    'volume_lots': q['volume_lots']
                })
                if len(hist) > 30:
                    hist.pop(0)
            it['hist'] = hist
            
            last_20 = [h['amount_yi'] for h in hist[-20:]]
            if last_20:
                new_avg20 = sum(last_20) / float(len(last_20))
                it['avg20_yi'] = round(new_avg20, 2)
                total_avg20_amount += new_avg20

    
    # 自动将今日全部标的的最新份额记录追加到 shares_history（core 20 只 + 观察池，供宽基矩阵按大类聚合）
    sh_hist = snapshot.get('shares_history', {})

    # 【2026-12-21 新增·T+1 份额回补】上交所官方报表对当日份额存在发布延迟：
    # 12-17 当日 15:35 抓取时报表尚未发布，导致该日沪市份额为空、整日净流出行被置空。
    # 现改为每次更新前先用官方报表核对最近 3 个交易日，缺则补、错则纠；
    # shares_override 中的人工核定值优先级最高，不会被覆盖。
    try:
        if REPO_DIR not in sys.path:
            sys.path.insert(0, REPO_DIR)
        from exchange_shares import reconcile_recent as _reconcile
        _recon = _reconcile(snapshot, days=3)
        sh_hist = snapshot.get('shares_history', {})
        if _recon['filled'] or _recon['fixed']:
            print(f"[份额] T+1 回补 补齐 {list(_recon['filled'])} 纠正 {list(_recon['fixed'])}")
        if _recon['no_official']:
            print(f"[WARN] 官方报表仍未发布（{','.join(_recon['no_official'])}），待下次回补")
        if _recon['fetch_error']:
            print(f"[WARN] 官方报表抓取失败：{_recon['fetch_error']}")
    except Exception as _e:
        print(f"[WARN] T+1 份额回补失败: {_e}")

    # 【2026-12-16 修正·份额口径归一】行情接口（腾讯第72字段 / 东财 f84）在收盘后返回的
    # 仍是「上一交易日」份额——已用上交所官方报表交叉验证：12-16 接口值 250.0627/599.3239
    # 与 12-15 官方值完全一致（17 只全中）。因此直接把接口值打上今日标签等于制造假数据。
    # 现改为：① 沪市取上交所官方当日报表真值写入今日；② 深市无当日官方源，接口值按
    # T-1 口径归入上一交易日，今日留空；③ 两者都拿不到即留空，绝不沿用/推算。
    _api_raw = {it['code']: it.get('shares_yi', 0.0) for it in items if it.get('shares_yi', 0) > 0}
    try:
        sys.path.insert(0, REPO_DIR)
        from exchange_shares import fetch_sse_day as _fetch_sse_day
        _sse_today = _fetch_sse_day(today_dash) or {}
    except Exception as _e:
        _sse_today = {}
        print(f"[WARN] 上交所官方当日份额获取失败: {_e}")
    # 【2026-12-21 新增·接口回显校验】上交所当日报表未发布时接口会直接回显上一交易日
    # 数据（不是返回空），若原样按当日落盘就把旧值打上今日标签——12-18 份额整体错位
    # 一天正是此因。与上一交易日存档吻合率 >= 90% 即判定未日切，今日留空待 T+1 回补。
    if _sse_today:
        _ref_days = sorted([d for d in sh_hist.keys() if d < today_str])
        if _ref_days:
            _ref_sh = sh_hist.get(_ref_days[-1]) or {}
            _cm = [c for c in _sse_today if _ref_sh.get(c)]
            _sm = [c for c in _cm if abs(float(_sse_today[c]) - float(_ref_sh[c])) < 1e-6]
            if _cm and len(_sm) / len(_cm) >= 0.9:
                print(f"[WARN] 上交所接口未切换到 {today_dash}（{len(_sm)}/{len(_cm)} 只与 {_ref_days[-1]} 完全一致，属回显上一交易日），今日沪市份额留空，待 T+1 回补")
                _sse_today = {}
    if _sse_today:
        _fixed = 0
        for it in items:
            _c = it['code']
            if _sse_today.get(_c):
                it['shares_yi'] = round(float(_sse_today[_c]), 4)
                _fixed += 1
        print(f"[份额] 沪市按上交所官方当日真值校正 {_fixed} 只（{today_dash}）")
    else:
        print(f"[WARN] 上交所 {today_dash} 官方份额暂未发布，沪市今日份额留空")

    _prev_dates_all = sorted([d for d in sh_hist.keys() if d < today_str])
    # 【2026-12-24 修正·深市 T-1 归位 bug】旧逻辑遇到上一交易日已有深市值即 continue，
    # 使当日抓到的「T-1 真值」被整批丢弃，深市份额长期停在更早一天的值上
    # （12-21 创业板指 0.00、12-23 部分列 0.00 即此因）。现改为：先用沪市官方报表判定
    # 接口口径——接口沪市值与官方当日真值吻合即接口已切当日，深市值可当日落地；否则按
    # T-1 口径写入上一交易日，且旧值与新值不一致时以新值（真值）为准。
    _api_is_today = False
    if _sse_today and _api_raw:
        _cmp_codes = [c for c in _sse_today if not c.startswith('159') and _api_raw.get(c)]
        if _cmp_codes:
            _hit = sum(1 for c in _cmp_codes if abs(float(_sse_today[c]) - float(_api_raw[c])) < 1e-4)
            _api_is_today = (_hit / len(_cmp_codes)) >= 0.5
            print(f"[份额] 接口口径判定：沪市 {_hit}/{len(_cmp_codes)} 与官方当日一致 → 接口为{'当日' if _api_is_today else 'T-1'}口径")
    _prev_key = _prev_dates_all[-1] if _prev_dates_all else None
    if _api_is_today:
        for it in items:
            if it['code'].startswith('159') and _api_raw.get(it['code']):
                it['shares_yi'] = round(float(_api_raw[it['code']]), 4)
                it['shares_src'] = 'api_today'
        print("[份额] 接口已切当日口径，深市按接口当日真值落地")
    elif _prev_key:
        _prev_row = dict(sh_hist.get(_prev_key) or {})
        _n_new = _n_fix = 0
        for it in items:
            _c = it['code']
            if not _c.startswith('159'):
                continue
            _v = round(float(_api_raw.get(_c) or 0), 4)
            if _v <= 0:
                continue
            _old = _prev_row.get(_c)
            if _old is None:
                _prev_row[_c] = _v
                _n_new += 1
            elif abs(float(_old) - _v) > 1e-4:
                _prev_row[_c] = _v
                _n_fix += 1
        if _n_new or _n_fix:
            sh_hist[_prev_key] = _prev_row
            print(f"[份额] 深市按接口 T-1 口径归入 {_prev_key}：补 {_n_new} 只、纠正 {_n_fix} 只（非今日）")

    # 【2026-12-16 新增·份额核定值通道】交易所官方报表（沪市）或人工核实的问财数据
    # （深市）以 shares_override[日期][代码] 形式落库后，此处优先采用，保证当日份额
    # 有真实来源时不被行情接口的 T-1 值覆盖，也不会因"深市无官方源"而被迫留空。
    _ov = (snapshot.get('shares_override') or {}).get(today_str) or {}
    if _ov:
        _n_ov = 0
        for it in items:
            if _ov.get(it['code']):
                it['shares_yi'] = round(float(_ov[it['code']]), 4)
                it['shares_src'] = 'override'
                _n_ov += 1
        print(f"[份额] 采用已核定当日真值 {_n_ov} 只（{today_str}）")

    core_day_shares = {}
    watch_day_shares = {}
    for it in items:
        c = it['code']
        s_yi = it.get('shares_yi', 0.0)
        if c.startswith('159') and it.get('shares_src') not in ('override', 'api_today'):
            continue  # 深市当日无官方/核定真值，留空，等 T+1 接口值归位或人工核定
        if s_yi > 0:
            if it.get('group') == 'core':
                core_day_shares[c] = round(s_yi, 4)
            else:
                watch_day_shares[c] = round(s_yi, 4)
    # 【2026-12-16 修正·数据真实性红线】取消"份额沿用上一日值写入今日"的兜底：
    #   旧逻辑把上一交易日份额直接写进 today_str，等于给旧数据打上今日标签，
    #   既造成虚假"份额零变动"（进而使宽基净流入矩阵判定 stale 整行置空），
    #   也违反"不得用旧值/估算值冒充当日真实值"的硬要求。
    #   现改为：当日无真实抓取份额即留空，仅在日志如实披露缺口标的，供人工用
    #   交易所官方报表（沪市 COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L）或
    #   腾讯行情第 72 字段补真实值。
    prev_dates = sorted([d for d in sh_hist.keys() if d < today_str])
    if prev_dates:
        prev_shares = sh_hist.get(prev_dates[-1]) or {}
        missing = []
        for it in items:
            c = it['code']
            if c in core_day_shares or c in watch_day_shares:
                continue
            if prev_shares.get(c):
                missing.append(c)
        if missing:
            print(f"[WARN] 份额缺口: {len(missing)} 只标的当日无真实抓取份额，已留空不沿用旧值 -> {', '.join(missing)}")
    if core_day_shares:
        sh_hist[today_str] = core_day_shares
    if watch_day_shares:
        merged = dict(sh_hist.get(today_str) or {})
        merged.update(watch_day_shares)
        sh_hist[today_str] = merged
    if core_day_shares:
        snapshot['shares_history'] = sh_hist
        print(f"✅ shares_history 自动追加今日 ({today_str}) 最新份额 (核心 {len(core_day_shares)} 只 + 观察 {len(watch_day_shares)} 只)！")

    # 重算每只标的的当日日内成交额分布（items[].shape），修复陈旧样本与观察池标的缺失
    refresh_item_shapes(items)

    snapshot['trade_date'] = today_str
    snapshot['generated_at'] = now_str

    atomic_write_js(SNAPSHOT_PATH, 'SNAPSHOT', snapshot)

    # 生成大类宽基逐日净流入矩阵（独立数据文件，供前端矩阵表使用）
    try:
        build_widebase_netflow(items, sh_hist, today_str)
    except Exception as e:
        print(f"[ERROR] 宽基净流入矩阵生成失败: {e}")

    # 2. 更新宏观大底（含中证全指 + 26只ETF占比）
    with open(MACRO_PATH, 'r', encoding='utf-8') as f:
        macro = json.load(f)

    hs300_close = fetch_hs300_close()
    avg_price = fetch_avg_price()

    # 指数市值实时取数（五大指数卡片仍用腾讯实时；26只ETF占比分母改走交易所官方口径）
    index_mk = fetch_index_mktcaps()
    official_denom, denom_detail = fetch_official_all_a_float_mktcap(today_dash)
    all_a_float = official_denom or 0.0
    ratio_26, ratio_top4 = calc_all26_ratio(items, all_a_float)
    if ratio_26 is None:
        # 取数失败：沿用上一有效真实值，严禁回退硬编码常数
        _prev26 = [v for v in macro.get('ratios_all26', []) if v]
        _prev4 = [v for v in macro.get('ratios', []) if v]
        ratio_26 = _prev26[-1] if _prev26 else 0.0
        ratio_top4 = _prev4[-1] if _prev4 else 0.0
        print(f'[WARN] 官方A股流通市值取数失败 {denom_detail}，26只占比与头部4只占比沿用上一有效值')

    if hs300_close:
        dates = macro['dates']
        pts = macro['hs300_points']
        ratios = macro['ratios']
        approx_ratio = round(ratio_top4, 3)

        # 确保扩展字段存在（avg_price_points 替换原 zs985_points）
        avg_price_pts = macro.setdefault('avg_price_points', [0.0] * len(dates))
        ratios_all26 = macro.setdefault('ratios_all26', [0.0] * len(dates))

        if today_dash not in dates:
            dates.append(today_dash)
            pts.append(hs300_close)
            ratios.append(approx_ratio)
            avg_price_pts.append(round(avg_price, 2) if avg_price else (avg_price_pts[-1] if avg_price_pts else 0.0))
            ratios_all26.append(ratio_26)
        else:
            idx = dates.index(today_dash)
            pts[idx] = hs300_close
            ratios[idx] = approx_ratio
            if idx < len(avg_price_pts):
                avg_price_pts[idx] = round(avg_price, 2) if avg_price else avg_price_pts[idx]
                ratios_all26[idx] = ratio_26
            else:
                # 长度对齐（防止旧数据字段短）
                while len(avg_price_pts) < len(dates):
                    avg_price_pts.append(avg_price_pts[-1] if avg_price_pts else 0.0)
                    ratios_all26.append(ratio_26)
                avg_price_pts[idx] = round(avg_price, 2) if avg_price else avg_price_pts[idx]
                ratios_all26[idx] = ratio_26

        macro['avg_price_points'] = avg_price_pts
        macro['ratios_all26'] = ratios_all26
        macro['count'] = len(dates)
        macro['denominator'] = dict(DENOM_BASIS_META)
        macro['denominator']['last_value_yi'] = round(all_a_float, 2) if all_a_float else None
        macro['denominator']['last_detail'] = denom_detail
        atomic_write_json(MACRO_PATH, macro)
        print(f"✅ 宏观大底更新: 沪深300={hs300_close} A股平均股价={avg_price} 26只ETF占比={ratio_26}%")

    # 2.5 生成五大指数托底强度卡片数据（独立于沪深300收盘取数是否成功）
    try:
        build_index_holdings(
            items,
            snapshot.get('shares_history') or {},
            index_mk,
            ratio_26,
            ratio_top4,
            today_str,
        )
    except Exception as e:
        print(f"[ERROR] 指数托底卡片生成失败: {type(e).__name__}: {e}")

    # 3. 物理抓取并生成分时双口径数据
    print("⏳ 正在采集与核算今日上证指数与 24 只 ETF 分时数据...")
    intraday_data = compute_and_save_intraday_min(items, today_dash)
    
    # 4. 重新渲染 index.html
    rebuild_index_html(macro, intraday_data, today_dash)
    print("✅ index.html 全局重新编译完成！")

    # 4.5 重算汇金份额监控指标（当日倍量 / 满水位差 / 累计买入倍量），写回 snapshot.huijin_scale
    try:
        print("⏳ 正在按交易所真实份额重算汇金倍量指标...")
        _es = subprocess.run([sys.executable, os.path.join(REPO_DIR, 'exchange_shares.py')],
                             cwd=REPO_DIR, capture_output=True, text=True, timeout=900)
        for _ln in ( _es.stdout or '').strip().splitlines()[-4:]:
            print("  " + _ln)
        if _es.returncode != 0:
            print(f"[WARN] exchange_shares.py 退出码 {_es.returncode}: {(_es.stderr or '')[-400:]}")
    except Exception as e:
        print(f"[ERROR] 汇金倍量指标重算失败（不影响其它数据）: {type(e).__name__}: {e}")

    # 5. Git 提交与推送
    try:
        env = apply_proxy(os.environ.copy())
        env['PATH'] = f"/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '')}"
        
        subprocess.run(['git', 'add', 'data/', 'index.html'], cwd=REPO_DIR, check=True)
        # 只检查真正纳入版本管理的产物是否有变更，避免 logs/ 等未跟踪目录导致误判
        status_res = subprocess.run(['git', 'status', '--porcelain', '--', 'data', 'index.html'],
                                    cwd=REPO_DIR, capture_output=True, text=True)
        staged_res = subprocess.run(['git', 'diff', '--cached', '--name-only'],
                                    cwd=REPO_DIR, capture_output=True, text=True)
        has_changes = bool(status_res.stdout.strip()) or bool(staged_res.stdout.strip())
        if has_changes:
            msg = f"auto: daily EOD update {today_dash} with dual-scope intraday minute and macro data"
            subprocess.run(['git', 'commit', '-m', msg], cwd=REPO_DIR, check=True)
            # 推送策略：HTTP/1.1 直连优先 → 代理 → 再直连重试。
            # 2027-01-01 定位：HTTP/2 到 github.com 会被中断（Empty reply），
            # 且代理 2080 重启后未自启，原逻辑只在代理存活时才带 -c http.proxy，
            # 结果 push 连续两天 exit 128、线上数据卡在 12-31。
            base_cmd = ['git', '-c', 'http.version=HTTP/1.1', '-c', 'http.postBuffer=524288000']
            attempts = [base_cmd + ['push', 'origin', 'main']]
            if PROXY_OK:
                attempts.append(base_cmd + ['-c', f'http.proxy={PROXY_URL}',
                                            '-c', f'https.proxy={PROXY_URL}',
                                            'push', 'origin', 'main'])
            attempts.append(base_cmd + ['push', 'origin', 'main'])
            pushed = False
            for _i, _cmd in enumerate(attempts, 1):
                _r = subprocess.run(_cmd, cwd=REPO_DIR, env=env, capture_output=True, text=True)
                if _r.returncode == 0:
                    pushed = True
                    break
                print(f"  [WARN] 推送第 {_i} 次失败: {(_r.stderr or '').strip()[-200:]}")
                time.sleep(3)
            if pushed:
                print("🚀 GitHub Pages 远程代码库推送成功！")
            else:
                print("[ERROR] 推送全部尝试失败，本地已落盘，待下次运行或人工补推")
        else:
            print("ℹ️ data/ 与 index.html 无实际变更，跳过提交。")
    except Exception as e:
        print(f"[ERROR] Git 提交/推送失败: {e}")

if __name__ == '__main__':
    main()
