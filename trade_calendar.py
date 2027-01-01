"""A 股交易日判断（供 EOD 更新管线与守卫共用）

设计原则：宁可放行、不可误停。
- 周末：直接判定非交易日。
- 工作日：用上证指数(sh000001)日线做校验；取到日线且当日不在其中 → 非交易日（法定节假日）。
- 取数失败：保守按交易日处理，避免网络问题导致看板彻底停更。
"""
import datetime
import json
import urllib.request

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
       'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36')

# 已知 A 股休市日（不含周末），按需追加；指数日线校验可作为兜底
KNOWN_HOLIDAYS = {
    '20260101', '20260102', '20260103',
    '20270101', '20270102', '20270103',
}

_cache = {}


def _index_days(datalen=20):
    key = datalen
    if key in _cache:
        return _cache[key]
    url = ('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData'
           f'?symbol=sh000001&scale=240&ma=no&datalen={datalen}')
    out = set()
    try:
        req = urllib.request.Request(url, headers={'User-Agent': _UA})
        with _OPENER.open(req, timeout=12) as resp:
            raw = json.loads(resp.read().decode('gbk', 'ignore'))
        for x in raw:
            out.add(str(x.get('day', ''))[:10].replace('-', ''))
    except Exception:
        out = set()
    _cache[key] = out
    return out


def is_trade_day(datestr=None):
    """返回 (是否交易日, 判断依据说明)"""
    if datestr is None:
        datestr = datetime.date.today().strftime('%Y%m%d')
    dt = datetime.datetime.strptime(datestr, '%Y%m%d').date()
    if dt.weekday() >= 5:
        return False, '周末休市'
    if datestr in KNOWN_HOLIDAYS:
        return False, '法定节假日休市'
    days = _index_days()
    if days:
        if datestr in days:
            return True, '上证指数当日有行情'
        latest = max(days)
        if datestr < latest:
            return True, f'历史日期（指数最新 {latest}），按交易日处理'
        return False, f'上证指数当日无行情（最新 {latest}），判定非交易日'
    return True, '指数日线取数失败，保守按交易日处理'


if __name__ == '__main__':
    import sys
    d = sys.argv[1] if len(sys.argv) > 1 else None
    print(d or 'today', is_trade_day(d))