#!/usr/bin/env python3
import sys, json, urllib.request, math, os, datetime, time
from concurrent.futures import ThreadPoolExecutor, as_completed

# ─── 판단용 컨텍스트 모드 ───
# --context-only: 매매·전체 스캔·저장 없이 "지금 상태" 리포트만 출력한다.
# swing_ai.js가 (1) 이 리포트로 AI 판단 → (2) 파라미터 반영 → (3) 실제 매매 실행 순서를 만들기 위한 것.
# 기존 순서(매매 실행 → AI 판단)는 AI 결정이 항상 다음 틱에야 적용됐다.
CONTEXT_ONLY = ("--context-only" in sys.argv) or ("--no-trade" in sys.argv)

# ─── 펀더멘털/퀄리티 레이어 (fundamentals.py — quality-stock-screen + financial-data-rigor) ───
# 실패해도 봇은 기술 점수만으로 돌아간다.
try:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from fundamentals import quality_report, summary_line as quality_summary  # noqa: E402
except Exception:
    quality_report = None
    quality_summary = None

# ─── CONFIG ───
SEED = 100_000.0
PORTFOLIO_PATH = "/home/ubuntu/marsAI/paper-trading/swing-portfolio.json"
MAX_POSITIONS = 10          # 유동적: 신호 강하면 최대 10개 까지 허용
# MAX_HOLD_DAYS는 weekly_learning이 튜닝한 params에서 로드 (기본 14)
DEFAULT_MAX_HOLD_DAYS = 14
# STOP_LOSS / TARGET_GAIN / BASE_POSITION 은 시장 상황에 따라 동적 계산
DEFAULT_BASE_POSITION = 10_000.0

# ─── 자가학습 파라미터 (weekly_learning.py가 매주 튜닝) ───
PARAMS_PATH = os.path.expanduser("~/.hermes/scripts/swing_params.json")
_LEARNED_PARAMS = None
_WEEKLY_BASELINE = {}      # weekly_learning 원본값 (AI 오버라이드 병합 전 = 브레이크 기준값)
_AI_OVERRIDE_KEYS = set()  # 당일 swing_ai.js가 실제로 덮어쓴 파라미터 키

def load_learned_params():
    """weekly_learning.py가 저장한 튜닝 파라미터 로드. 실패 시 기본값."""
    global _LEARNED_PARAMS, _WEEKLY_BASELINE, _AI_OVERRIDE_KEYS
    if _LEARNED_PARAMS is not None:
        return _LEARNED_PARAMS
    defaults = {
        "score_min": 5, "price_min": 2.0, "max_hold_days": DEFAULT_MAX_HOLD_DAYS,
        # 트레일링 스톱 (2026-11-30 sp 지시: 시간초과 → 가격 기반 청산)
        # 활성 기준: 고점 수익률 ≥ trail_activate_pct, 청산: 고점 대비 trail_gap_pct 되돌림
        "trail_activate_pct": 6.0, "trail_gap_pct": 8.0, "time_exit_backstop_days": 120,
        "stop_mult": 1.0, "target_mult": 1.0, "base_position_mult": 1.0,
        "aggression_bias": 0.0, "vix_floor": 15.0, "vix_ceiling": 30.0,
        "aggr_5d_bull": 3.0, "aggr_5d_bear": -3.0,
        # ─── 배분 파라미터 (2026-10-01: 하드코딩 → AI가 정하는 값으로 이관) ───
        "sector_limit": 3,        # 한 섹터 최대 보유 수 (1~10). AI가 국면에 따라 조정
        "max_positions": MAX_POSITIONS,   # 총 보유 상한 (3~15)
        "min_cash_pct": None,     # 현금 하한. None이면 공격도(aggression) 규칙 사용
        "cap_min_mid": 0,         # 중형주 최소 보유 수 (0=강제 혼합 없음)
        "cap_min_small": 0,       # 소형주 최소 보유 수 (0=강제 혼합 없음)
        # ─── 이하 3개도 2026-10-01 AI로 이관 (기존 하드코딩) ───
        "max_new_per_tick": None,   # 틱당 신규 진입 수. None이면 공격도 규칙(max(4, 4+agg*6))
        "min_position_size": 3000,  # 이보다 작은 포지션은 건너뜀 ($)
        # ── 실전 리얼리즘 (2026-10-13): 실제 돈 매매 기준 — 전부 AI 조정 가능 ──
        "slippage_bps": 5.0,          # 편도 슬리피지 '기준값'(bp). 구간표를 비례 스케일한다
        # 유동성 구간별 슬리피지 [(20일 달러거래대금 $M 상한, bp)] — 얇을수록 불리
        "slippage_tiers": [[50.0, 15.0], [200.0, 10.0], [1000.0, 6.0], [float("inf"), 3.0]],
        "risk_per_trade_pct": 1.0,    # 한 종목 손절 시 감수할 자산 대비 손실(%)
        "max_position_pct": 15.0,     # 단일 포지션 최대 비중(자산 대비 %)
        "min_dollar_vol_m": 20.0,
        # ── 눌림 대기(지정가) — 과열 확장주를 고점에 추격하지 않고 MA20까지 기다린다 ──
        "dip_wait": True,             # false면 대기 없이 즉시 매수
        "dip_ext_pct": 4.0,           # MA20 대비 이만큼 벌어져 있으면 '확장'
        "dip_hot_rsi": 70.0,          # 이 이상이면 '과열' (확장+과열 둘 다일 때만 대기)
        "dip_limit_pad_pct": 1.0,     # 지정가 = MA20 × (1 + pad%)
        "dip_ttl_days": 3,            # 대기 유효기간(일)
        "dip_max_pending": 8,         # 동시 대기 주문 수     # 최소 20일 평균 달러 거래대금($M) — 유동성 가드(0=off)
        "min_candidate_score": 4,   # 후보 스크린: 이 점수 미만은 워치리스트에 안 올림 (0~8)
        "industry_limit": 2,        # 같은 업종(반도체·소프트웨어 등) 최대 보유 수 (1~6)
        "quality_min": 0,           # 퀄리티 스크린 통과 최소 점수 (0~7, 0=게이트 없음)
        "char_bonus": 1.0,          # 종목 특성 가산 (독립형·역상관형 = 섹터와 따로 노는 종목, 0~2)
        "peer_bonus": 2,            # 동종업계(피어) 상대강도 가산 상한 (0~2)
        "flow_size_mult": 0.6,      # 흐름 트랙(펀더멘털 미달 모멘텀) 포지션 크기 배수
        # ── 주봉 레이어 + 코어 트랙 (2026-11-12, sp: "중기 흐름은 주봉으로 본다 · 지수 동반 하락은 기다린다") ──
        # 일봉 점수표는 '추세 위 눌림'만 보상해서 주봉 하단 눌림(QQQ형 셋업)은 3~4점에 머문다.
        # 코어 트랙은 점수표 밖에서 그 셋업을 직접 매수한다 — 장기보유·무손절(재난 스톱만).
        "weekly_layer": True,          # 지수 주봉 BB·12주선을 국면 판정에 사용
        "wbb_dip_bonus": 0.10,         # 지수 주봉 BB 하단 근접 = 역추세 매수 기회 → 공격도 가산 (0~0.3)
        "wbb_hot_penalty": 0.05,       # 지수 주봉 BB 상단 근접 = 과열 → 공격도 감산 (0~0.3)
        "core_track": True,            # 코어 트랙 사용
        "core_wbb_max_pct": 25.0,      # 주봉 BB 위치(%) 이하면 코어 후보 (0=하단, 100=상단)
        "core_ma60_min_pct": -9.0,     # 일봉 60일선 대비 이 % 이상이어야 코어 후보
                                       # (실측: QQQ 주봉 BB하단 터치 10회의 60일선 이격 중앙값 -7.6%,
                                       #  범위 -5.0~-16.1% → -9면 통상 셋업 8/10 포착, 추세 붕괴는 배제)
        "core_rel_min_pct": -10.0,     # 지수 대비 20일 초과수익 하한(%p) — 개별악재 필터
        "core_quality_min": 5,         # 코어 최소 퀄리티 (ETF·측정불가 면제)
        "core_size_mult": 0.7,         # 코어 포지션 크기 배수
        "core_max_positions": 3,       # 코어 트랙 최대 보유 수
        "core_catastrophe_stop_pct": 15.0,  # 코어 재난 스톱(가격 손절 아님 — 논문 무효화 보조선)
        "core_target_mult": 2.0,       # 코어 목표 배수 (기본 목표 × 2 = 큰 승자를 일찍 자르지 않는다)
        # ── 실적 이벤트 절반 규칙 ──
        "event_half_days": 5,          # 실적 D-N 이내면
        "event_half_mult": 0.5,        # 신규 진입 사이즈 × 이 배수 (갭 리스크 절반)
    }
    try:
        if os.path.exists(PARAMS_PATH):
            with open(PARAMS_PATH) as f:
                saved = json.load(f)
            for k in defaults:
                if k in saved.get("params", {}):
                    defaults[k] = saved["params"][k]
    except Exception:
        pass
    # AI 병합 전 값 = 주간학습 원본. swing_ai.js의 래칫 브레이크가 이 값을 기준으로 삼는다.
    _WEEKLY_BASELINE = dict(defaults)
    # ─── AI 결정 오버라이드 병합 (당일 유효) ───
    # swing_ai.js가 AI 판단을 반영해 저장한 파일. 날짜가 오늘이면 학습 파라미터를 덮어씀.
    try:
        _ai_path = os.path.expanduser("~/.hermes/scripts/swing_ai_overrides.json")
        if os.path.exists(_ai_path):
            with open(_ai_path) as f:
                ov = json.load(f)
            if ov.get("date") == datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"):
                ovp = ov.get("params", {})
                for k in defaults:
                    if k in ovp and ovp[k] is not None:
                        defaults[k] = ovp[k]
                        _AI_OVERRIDE_KEYS.add(k)
    except Exception:
        pass
    _LEARNED_PARAMS = defaults
    return defaults

def params():
    return load_learned_params()

# ─── AI 배분 지시 (섹터 틸트·종목 지정/제외) — swing_ai.js가 당일 유효로 저장 ───
# ─── 종목 특성(개성) 프로파일러 (sp: "애플처럼 섹터 빠질 때 혼자 오르는 특성") ───
try:
    import ticker_character as _char_mod
except Exception:
    _char_mod = None

_SOFT_ERRORS = []


def _soft(tag, e=None):
    """조용히 삼키지 말고 리포트에 남긴다 (신규 레이어 실패 가시화)."""
    msg = f"{tag}: {type(e).__name__ if e else 'fail'}"
    if msg not in _SOFT_ERRORS:
        _SOFT_ERRORS.append(msg)


_PROXY_CHART_CACHE = {}
_SPY_CHART = {"ts": 0, "px": None}


def _corr(a, b):
    n = min(len(a), len(b))
    if n < 20:
        return None
    a, b = a[-n:], b[-n:]
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((x - mb) ** 2 for x in b)
    if va <= 0 or vb <= 0:
        return None
    return sum((a[i] - ma) * (b[i] - mb) for i in range(n)) / math.sqrt(va * vb)


def _spy_prices():
    if time.time() - _SPY_CHART["ts"] > 1800 or not _SPY_CHART["px"]:
        _SPY_CHART["px"] = fetch_chart("SPY")
        _SPY_CHART["ts"] = time.time()
    return _SPY_CHART["px"]


def _proxy_prices(name):
    if name not in _PROXY_CHART_CACHE:
        _PROXY_CHART_CACHE[name] = fetch_chart(name)
    return _PROXY_CHART_CACHE[name]


# ─── 피어 비교 (sp 지시: "과거 주가 무빙을 비슷한 섹터 내에서 비교") ───
#   섹터 ETF 프록시 1개와 비교하는 대신, 스캔된 실제 동종업계 종목들과 교차 비교한다.
_PEER_PRICES = {}      # ticker -> 일봉 (스캔 중 수집, 점수 게이트 통과 여부와 무관)
_PEER_TAX = {}         # ticker -> (sector, industry)


def _ret(prices, n=20):
    if not prices or len(prices) < n + 1:
        return None
    return (prices[-1] - prices[-1 - n]) / prices[-1 - n] * 100.0


def _peer_group(ticker, min_n=4):
    """같은 업종 → 같은 섹터 순으로 피어 집합 구성 (자기 자신 제외)."""
    tax = _PEER_TAX.get(ticker)
    if not tax:
        return []
    sec, ind = tax
    for key, idx in ((ind, 1), (sec, 0)):
        if not key or key in ("Unknown",) or (key or "").startswith("ETF"):
            continue
        grp = [t for t, v in _PEER_TAX.items()
               if t != ticker and v[idx] == key and t in _PEER_PRICES]
        if len(grp) >= min_n:
            return grp
    return []


def peer_stats(ticker):
    """동종업계 대비 상대 위치. {n, rank_pct, excess_20d, corr, decouple_pct, basis}"""
    grp = _peer_group(ticker)
    px = _PEER_PRICES.get(ticker)
    if not grp or not px:
        return None
    grp = grp[:40]
    mine = _ret(px, 20)
    rets = [(t, _ret(_PEER_PRICES[t], 20)) for t in grp]
    rets = [(t, r) for t, r in rets if r is not None]
    if mine is None or len(rets) < 4:
        return None
    vals = sorted(r for _, r in rets)
    better = sum(1 for v in vals if v < mine)
    rank_pct = round(better / len(vals) * 100.0, 1)
    med = vals[len(vals) // 2]
    excess = round(mine - med, 2)

    # 동조도: 피어 일간수익률과의 상관 + 피어(중앙값) 하락일에 혼자 오른 비율
    def _rp(p):
        return [(p[i] - p[i - 1]) / p[i - 1] * 100.0 for i in range(1, len(p))][-120:]
    myr = _rp(px)
    peer_mats = [_rp(_PEER_PRICES[t]) for t in grp]
    n = min([len(myr)] + [len(m) for m in peer_mats])
    corr = None
    decouple = None
    if n >= 40:
        myr, peer_mats = myr[-n:], [m[-n:] for m in peer_mats]
        # 피어 중앙값 시계열
        pmed = [sorted(m[i] for m in peer_mats)[len(peer_mats) // 2] for i in range(n)]
        corr = _corr(myr, pmed)
        down = [i for i in range(n) if pmed[i] < 0]
        if down:
            decouple = round(sum(1 for i in down if myr[i] > 0) / len(down) * 100.0, 1)
    return {"n": len(grp), "rank_pct": rank_pct, "excess_20d": excess,
            "corr": None if corr is None else round(corr, 2),
            "decouple_pct": decouple,
            "basis": (_PEER_TAX.get(ticker) or ("", ""))[1] or (_PEER_TAX.get(ticker) or ("", ""))[0]}


def peer_describe(p):
    if not p:
        return None
    s = f"업종내 {p['rank_pct']:.0f}%ile(n={p['n']}) {p['excess_20d']:+.1f}%p"
    if p.get("decouple_pct") is not None:
        s += f"·피어하락일 독립 {p['decouple_pct']}%"
    return s


def character_of(ticker, sector=None, industry=None, prices=None):
    """종목 특성(섹터 상관·하락일 독립률 등). 하루 1회 계산 후 캐시."""
    if _char_mod is None:
        return None
    try:
        tax = {"sector": sector, "industry": industry}
        if sector is None:
            tax = resolve_taxonomy(ticker)
        px = prices or fetch_chart(ticker)
        return _char_mod.cached(ticker, tax.get("sector"), tax.get("industry"),
                                lambda proxy: _char_mod.compute(ticker, px, _proxy_prices(proxy),
                                                                proxy, _spy_prices()))
    except Exception as _e:
        _soft("종목특성 계산", _e)
        return None


ALPHA_PATH = os.path.expanduser("~/.hermes/scripts/alpha_watchlist.json")
ETF_PATH = os.path.expanduser("~/.hermes/scripts/etf_universe.json")
_ETF_CACHE = {"data": None, "ts": 0}

def load_etf_universe():
    """etf_universe.json → {ticker: {name, sector, industry}}. 5분 캐시. 레버리지는 호출부에서 제외."""
    now = time.time()
    if _ETF_CACHE["data"] is not None and now - _ETF_CACHE["ts"] < 300:
        return _ETF_CACHE["data"]
    try:
        with open(ETF_PATH) as f:
            d = json.load(f)
        etfs = {k.upper(): v for k, v in (d.get("etfs") or {}).items()
                if v.get("sector") not in LEVERAGED_ETF_SECTORS}
    except Exception:
        etfs = {}
    _ETF_CACHE["data"], _ETF_CACHE["ts"] = etfs, now
    return etfs

def is_etf(ticker):
    return ticker.upper() in load_etf_universe()

def load_alpha_track():
    """alpha_pipeline.py가 저장한 2·3차 병목 후보(알파 트랙). 실패 시 빈 값."""
    try:
        with open(ALPHA_PATH) as f:
            d = json.load(f)
        tk = [t for t in (d.get("tickers") or []) if t]
        ftk = [t for t in (d.get("flow_tickers") or []) if t]
        themes = list((d.get("themes") or {}).keys())
        fa = {k: v.get("flow_alive") for k, v in (d.get("themes") or {}).items()}
        return {"tickers": tk, "flow_tickers": ftk, "generated": d.get("generated"),
                "themes": themes, "flow_alive": fa}
    except Exception:
        return {"tickers": [], "generated": None, "themes": []}


def load_ai_alloc():
    """swing_ai_overrides.json의 alloc(섹터 틸트·focus/avoid) 을 로드. 날짜가 오늘일 때만."""
    try:
        _p = os.path.expanduser("~/.hermes/scripts/swing_ai_overrides.json")
        with open(_p) as f:
            ov = json.load(f)
        if ov.get("date") != datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"):
            return {}
        alloc = ov.get("alloc") or {}
        return alloc if isinstance(alloc, dict) else {}
    except Exception:
        return {}

def record_equity(portfolio, today, ctx):
    """자산곡선 1일 1점 기록 → 5/20일 초과수익 계산 근거 (장기 성과 추적)."""
    try:
        invested = sum(p["shares"] * p.get("current_price", p["entry_price"]) for p in portfolio["positions"])
        total = round(portfolio["cash"] + invested, 2)
        spy = (ctx.get("S&P 500") or {}).get("price")
        qqq = (ctx.get("Nasdaq 100") or {}).get("price")
        curve = portfolio.setdefault("equity_curve", [])
        row = {"date": today, "total": total,
               "spy": None if spy is None else round(float(spy), 2),
               "qqq": None if qqq is None else round(float(qqq), 2)}
        if curve and curve[-1].get("date") == today:
            curve[-1] = row
        else:
            curve.append(row)
        del curve[:-260]
    except Exception as _e:
        _soft("자산곡선 기록", _e)


def apply_long_term(portfolio, alloc):
    """AI가 지정한 장기보유 종목(alloc.long_term_tickers)을 반영.
    키가 없으면 기존 지정을 유지(실수로 해제되지 않게), 있으면 그 목록으로 교체."""
    try:
        if "long_term_tickers" not in (alloc or {}):
            return [p["ticker"] for p in portfolio["positions"] if p.get("long_term")]
        wish = {str(t).upper() for t in (alloc.get("long_term_tickers") or [])}
        # 코어 트랙 포지션은 AI 목록과 무관하게 장기보유 유지 (코어 규칙이 소유)
        want = wish | {p["ticker"].upper() for p in portfolio["positions"] if p.get("lane") == "core"}
        today = datetime.datetime.utcnow().strftime("%Y-%m-%d")
        for p in portfolio["positions"]:
            if p["ticker"].upper() in want and not p.get("long_term"):
                p["long_term"] = True
                p["long_term_since"] = today
            elif p["ticker"].upper() not in want and p.get("long_term"):
                p.pop("long_term", None)
                p.pop("long_term_since", None)
        return sorted(want)
    except Exception as _e:
        _soft("장기보유 지정", _e)
        return []


def ai_pos_tuning(ticker):
    """AI의 종목별 조정: alloc.stop_adjust(스톱 거리 배수) · alloc.hold_days(보유일 상한).
    하드코딩 규칙 없음 — 종목 특성·피어 데이터를 본 AI가 직접 정한다."""
    a = load_ai_alloc()
    sa, hd = 1.0, None
    try:
        m = a.get("stop_adjust") or {}
        if isinstance(m, dict) and ticker in m:
            sa = max(0.3, min(2.0, float(m[ticker])))
    except (TypeError, ValueError):
        sa = 1.0
    try:
        m = a.get("hold_days") or {}
        if isinstance(m, dict) and ticker in m:
            hd = max(1, min(120, int(m[ticker])))
    except (TypeError, ValueError):
        hd = None
    return sa, hd


def effective_stop(pos, stop_adj=1.0):
    """스톱 거리를 배수만큼 조정한 실효 스톱 (롱 기준). adj<1 = 타이트."""
    try:
        e, s = float(pos["entry_price"]), float(pos["stop_price"])
        adj = float(stop_adj)
    except (KeyError, TypeError, ValueError):
        try:
            return float(pos.get("stop_price"))
        except (TypeError, ValueError):
            return None
    if adj <= 0:
        adj = 1.0
    return round(e - (e - s) * adj, 2)


# ─── 성과 지표 (AI 판단 근거 주입 — LLM이 실적을 못 보는 문제 수정) ───
def _stats(rows):
    wins = [h["pnl"] for h in rows if h["pnl"] > 0]
    losses = [h["pnl"] for h in rows if h["pnl"] <= 0]
    gp, gl = sum(wins), abs(sum(losses))
    return {
        "n": len(rows),
        "win_rate": round(len(wins) / len(rows) * 100, 1),
        "profit_factor": (round(gp / gl, 2) if gl > 0 else (float("inf") if gp > 0 else 0.0)),
        "expectancy": round((gp - gl) / len(rows), 2),
        "total_pnl": round(gp - gl, 2),
        "avg_win": round(gp / len(wins), 2) if wins else 0.0,
        "avg_loss": round(gl / len(losses), 2) if losses else 0.0,
    }

def performance_metrics(history):
    """실현 거래 내역 기반 성과 지표. AI 결정 레이어에 주입된다."""
    hs = [h for h in (history or []) if isinstance(h.get("pnl"), (int, float))]
    if not hs:
        return None
    out = _stats(hs)
    out["recent"] = _stats(hs[-20:]) if len(hs) >= 10 else None
    holds = [h.get("days_held") for h in hs if isinstance(h.get("days_held"), (int, float))]
    out["avg_hold_days"] = round(sum(holds) / len(holds), 1) if holds else None
    reasons = {"시간초과": 0, "트레일": 0, "목표": 0, "스톱": 0, "기타": 0}
    for h in hs:
        r = h.get("exit_reason", "") or ""
        if "트레일" in r:
            reasons["트레일"] += 1
        elif "시간" in r:
            reasons["시간초과"] += 1
        elif "목표" in r:
            reasons["목표"] += 1
        elif "스톱" in r:
            reasons["스톱"] += 1
        else:
            reasons["기타"] += 1
    out["exit_reasons"] = reasons
    return out

def weekly_metrics():
    """weekly_learning.py가 저장한 성과 지표(비교 기준)."""
    try:
        with open(PARAMS_PATH) as f:
            saved = json.load(f)
        m = dict(saved.get("metrics") or {})
        m["date"] = (saved.get("updated_at") or "")[:10]
        return m if m.get("trades") else None
    except Exception:
        return None

def _fmt_pf(v):
    return "\u221e" if v == float("inf") else f"{v:.2f}"

# ─── 섹터/업종 해석 (스크리너 유입 티커 + 업종 세분화) ───
# 2026-10-01: 섹터만으로는 분산이 안 됐다. 기술주 안에서도 반도체·소프트웨어 편차가 커서
# 업종(industry) 단위가 필요해졌다. 업종 라벨은 Finviz 업종 분류와 같은 계열
# (Semiconductors / Software - Infrastructure / Banks - Diversified / Oil & Gas E&P ...).
# Finviz S&P500 맵에서 직접 긁는 건 추출기 제약으로 신뢰도가 낮아, Yahoo search API의
# industry 필드를 쓴다(교차 확인: Grocery Stores·Computer Hardware·Semiconductors 등 라벨 일치).
TAXONOMY_CACHE_PATH = os.path.expanduser("~/.hermes/scripts/.taxonomy_cache.json")
_LEGACY_SECTOR_CACHE = os.path.expanduser("~/.hermes/scripts/.sector_cache.json")
_TAXONOMY_CACHE = None
_TAXONOMY_LOCK = __import__("threading").Lock()
YF_SECTOR_MAP = {
    "Technology": "Technology",
    "Communication Services": "Communication Services",
    "Consumer Cyclical": "Consumer Discretionary",
    "Consumer Defensive": "Consumer Staples",
    "Financial Services": "Financials",
    "Healthcare": "Health Care",
    "Industrials": "Industrials",
    "Energy": "Energy",
    "Utilities": "Utilities",
    "Basic Materials": "Materials",
    "Real Estate": "Real Estate",
}

def _norm_industry(label):
    """Finviz 표기 스타일로 정규화 (Yahoo의 em-dash → ' - ')."""
    if not label:
        return None
    return label.replace("\u2014", " - ").replace("  ", " ").strip()

def _load_taxonomy_cache():
    global _TAXONOMY_CACHE
    if _TAXONOMY_CACHE is not None:
        return _TAXONOMY_CACHE
    _TAXONOMY_CACHE = {}
    try:
        with open(TAXONOMY_CACHE_PATH) as f:
            _TAXONOMY_CACHE.update(json.load(f) or {})
    except Exception:
        pass
    if not _TAXONOMY_CACHE:
        # 구 섹터 캐시는 시드로만 사용 (업종 정보는 없으므로 다음에 재조회)
        try:
            with open(_LEGACY_SECTOR_CACHE) as f:
                for k, v in (json.load(f) or {}).items():
                    if isinstance(v, str):
                        _TAXONOMY_CACHE[k] = {"sector": v, "industry": None}
        except Exception:
            pass
    return _TAXONOMY_CACHE

def _save_taxonomy_cache():
    try:
        with _TAXONOMY_LOCK:
            tmp = TAXONOMY_CACHE_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(_TAXONOMY_CACHE, f, ensure_ascii=False, indent=0)
            os.replace(tmp, TAXONOMY_CACHE_PATH)
    except Exception:
        pass

def resolve_taxonomy(ticker):
    """ticker → {"sector":..., "industry":...}. UNIVERSE 섹터 우선, 업종은 조회·캐시."""
    ticker = ticker.upper()
    _etf = load_etf_universe().get(ticker)
    if _etf:      # ETF는 카테고리 메타를 그대로 쓴다 (업종/섹터 조회 무의미)
        return {"sector": _etf.get("sector") or "ETF",
                "industry": _etf.get("industry") or "ETF",
                "instrument": "ETF"}
    cache = _load_taxonomy_cache()
    entry = cache.get(ticker)
    base_sector = UNIVERSE.get(ticker)
    if isinstance(entry, dict) and entry.get("industry") and (base_sector or entry.get("sector")):
        return {"sector": base_sector or entry.get("sector") or "Unknown",
                "industry": entry.get("industry")}
    sector = base_sector or (entry.get("sector") if isinstance(entry, dict) else None) or "Unknown"
    industry = entry.get("industry") if isinstance(entry, dict) else None
    try:
        url = (f"https://query1.finance.yahoo.com/v1/finance/search"
               f"?q={urllib.request.quote(ticker)}&quotesCount=1&newsCount=0")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for q in (data.get("quotes") or []):
            if str(q.get("symbol", "")).upper() != ticker:
                continue
            if not base_sector and q.get("sector"):
                sector = YF_SECTOR_MAP.get(q["sector"], q["sector"])
            industry = _norm_industry(q.get("industry")) or industry
            break
    except Exception:
        pass
    cache[ticker] = {"sector": sector, "industry": industry}
    _save_taxonomy_cache()
    return {"sector": sector or "Unknown", "industry": industry}

def resolve_sector(ticker):
    """호환용 — 섹터만 반환."""
    return resolve_taxonomy(ticker)["sector"]

# ─── 거래대금 필터 ───
TOP_VOLUME_N = 250                # 거래대금 상위 250개 종목만 스캔 (API 최대치)
LEVERAGED_ETF_SECTORS = {"Leveraged ETF", "Leveraged"}

# 레버리지 ETF 패턴 (종목명 기반 필터용)
LEVERAGED_NAME_PATTERNS = [
    '2X', '3X', '4X', '-2X', '-3X',
    'Ultra', 'UltraPro', 'UltraShort',
    'Daily Bull', 'Daily Bear', 'Daily Inverse',
]
LEVERAGED_TICKER_SET = {
    'TQQQ','SQQQ','UPRO','SPXU','TMF','TMV','SOXL','SOXS','LABU','LABD',
    'FNGU','FNGD','NAIL','TPOR','DFEN','NUGT','DUST','JNUG','JDST',
    'YINN','YANG','CWEB','CHAU','BOIL','KOLD','UCO','SCO',
    'DRN','DRV','TNA','TZA','SDOW','UDOW','SAA','FAS','FAZ',
    'AGQ','ZSL','BIB','BIS','CURE','DPK','EDC','EDZ',
    'GLL','DIG','DUG','RXL','RXD','ERX','ERY','UYG','SKF','USD','SSG',
    'SPXS','MIDU','URE','SRS','EET','EEV','EFO','EFU','EZJ','EUO',
    'UCC','SCC','UGE','UTSL','ROM','REW','UXI','SIJ','UYM','SMN',
    'NVDL','NVDX','TSLL','TSLZ','AMZU','AMZD','METU','GGLL','AAPU','BITX',
    'CONL','MSFL','GDXU','KMLM','TECL','SPXL',
}

# Discord webhook: env var first, then .env fallback
# NOTE: swing-trader는 기본적으로 cron deliver(채널)로 stdout을 전송.
# WEBHOOK_URL은 send_discord() 호출 시에만 사용되며, 가드는 함수 내부에서 발동.
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK") or os.environ.get("DISCORD_WEBHOOK_URL") or ""
if not WEBHOOK_URL:
    for env_path in [".env", "/home/ubuntu/etf-alarm/.env", "/home/ubuntu/marsAI/etf-alarm/.env"]:
        try:
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("DISCORD_WEBHOOK_URL=") or line.startswith("DISCORD_WEBHOOK="):
                        val = line.split("=", 1)[1].strip().strip("\"'")
                        if val:
                            WEBHOOK_URL = val
                            break
        except Exception:
            pass
        if WEBHOOK_URL:
            break

# ─── UNIVERSE: Top ~200 US large-caps with sectors ───
UNIVERSE = {
    # S&P 500 Large-Cap
    "AAPL":"Technology","MSFT":"Technology","NVDA":"Technology","GOOGL":"Technology",
    "META":"Technology","AVGO":"Technology","AMD":"Technology","ORCL":"Technology",
    "ADBE":"Technology","CRM":"Technology","ACN":"Technology","CSCO":"Technology",
    "INTU":"Technology","TXN":"Technology","QCOM":"Technology","AMAT":"Technology",
    "MU":"Technology","NOW":"Technology","PANW":"Technology","ADP":"Technology",
    "IBM":"Technology","LRCX":"Technology","KLAC":"Technology","ANSS":"Technology",
    "CDNS":"Technology","SNPS":"Technology","FTNT":"Technology","ROP":"Technology",
    "MSI":"Technology","GLW":"Technology","NTAP":"Technology","PAYX":"Technology",
    "TEL":"Technology","HPQ":"Technology","HPE":"Technology",
    "FN":"Technology","ACLS":"Technology","FORM":"Technology",
    "NFLX":"Communication Services","DIS":"Communication Services","CMCSA":"Communication Services",
    "VZ":"Communication Services","T":"Communication Services","TMUS":"Communication Services",
    "EA":"Communication Services","TTWO":"Communication Services","CHTR":"Communication Services",
    "FOXA":"Communication Services","LYV":"Communication Services","MTCH":"Communication Services",
    "OMC":"Communication Services","IPG":"Communication Services","NWSA":"Communication Services",
    "AMZN":"Consumer Discretionary","HD":"Consumer Discretionary","MCD":"Consumer Discretionary",
    "NKE":"Consumer Discretionary","LOW":"Consumer Discretionary","SBUX":"Consumer Discretionary",
    "TGT":"Consumer Discretionary","BKNG":"Consumer Discretionary","TJX":"Consumer Discretionary",
    "GM":"Consumer Discretionary","F":"Consumer Discretionary","MAR":"Consumer Discretionary",
    "YUM":"Consumer Discretionary","DPZ":"Consumer Discretionary","DHI":"Consumer Discretionary",
    "LEN":"Consumer Discretionary","NVR":"Consumer Discretionary","PHM":"Consumer Discretionary",
    "AZO":"Consumer Discretionary","ORLY":"Consumer Discretionary","AAP":"Consumer Discretionary",
    "GPC":"Consumer Discretionary","BBY":"Consumer Discretionary","DG":"Consumer Discretionary",
    "DLTR":"Consumer Discretionary","ROST":"Consumer Discretionary","ULTA":"Consumer Discretionary",
    "PG":"Consumer Staples","KO":"Consumer Staples","PEP":"Consumer Staples",
    "WMT":"Consumer Staples","COST":"Consumer Staples","MDLZ":"Consumer Staples",
    "KHC":"Consumer Staples","GIS":"Consumer Staples","SYY":"Consumer Staples",
    "ADM":"Consumer Staples","STZ":"Consumer Staples","EL":"Consumer Staples",
    "CL":"Consumer Staples","KMB":"Consumer Staples","CHD":"Consumer Staples",
    "HSY":"Consumer Staples","CPB":"Consumer Staples","CAG":"Consumer Staples",
    "MKC":"Consumer Staples","K":"Consumer Staples","KR":"Consumer Staples",
    "XOM":"Energy","CVX":"Energy","COP":"Energy","EOG":"Energy",
    "SLB":"Energy","OXY":"Energy","MPC":"Energy","VLO":"Energy",
    "PSX":"Energy","WMB":"Energy","DVN":"Energy","MRO":"Energy",
    "JPM":"Financials","BAC":"Financials","WFC":"Financials","GS":"Financials",
    "MS":"Financials","SCHW":"Financials","BLK":"Financials","SPGI":"Financials",
    "AXP":"Financials","CB":"Financials","PNC":"Financials","USB":"Financials",
    "TFC":"Financials","COF":"Financials","AFL":"Financials","MET":"Financials",
    "PRU":"Financials","AIG":"Financials","ALL":"Financials","TRV":"Financials",
    "MMC":"Financials","AON":"Financials","BRO":"Financials","RJF":"Financials",
    "KEY":"Financials","RF":"Financials","C":"Financials","CFG":"Financials",
    "FITB":"Financials","HBAN":"Financials","ZION":"Financials",
    "JNJ":"Health Care","UNH":"Health Care","LLY":"Health Care","PFE":"Health Care",
    "ABT":"Health Care","ABBV":"Health Care","TMO":"Health Care","DHR":"Health Care",
    "MRK":"Health Care","AMGN":"Health Care","GILD":"Health Care","VRTX":"Health Care",
    "REGN":"Health Care","BIIB":"Health Care","ISRG":"Health Care","ZTS":"Health Care",
    "SYK":"Health Care","BDX":"Health Care","EW":"Health Care","MDT":"Health Care",
    "BSX":"Health Care","DXCM":"Health Care","IDXX":"Health Care","WAT":"Health Care",
    "IQV":"Health Care","LH":"Health Care","CRL":"Health Care","VTRS":"Health Care",
    "HUM":"Health Care","ELV":"Health Care","CI":"Health Care","CNC":"Health Care",
    "MOH":"Health Care","COR":"Health Care",
    "HON":"Industrials","UPS":"Industrials","BA":"Industrials","RTX":"Industrials",
    "LMT":"Industrials","NOC":"Industrials","GE":"Industrials","CAT":"Industrials",
    "DE":"Industrials","MMM":"Industrials","ITW":"Industrials","GD":"Industrials",
    "CSX":"Industrials","UNP":"Industrials","NSC":"Industrials","WM":"Industrials",
    "RSG":"Industrials","CARR":"Industrials","OTIS":"Industrials","TT":"Industrials",
    "IR":"Industrials","PH":"Industrials","FTV":"Industrials","DOV":"Industrials",
    "IEX":"Industrials","NDSN":"Industrials","SWK":"Industrials","TXT":"Industrials",
    "POWL":"Industrials","AEIS":"Industrials","MOD":"Industrials",
    "LIN":"Materials","SHW":"Materials","FCX":"Materials","NEM":"Materials",
    "DOW":"Materials","DD":"Materials","ECL":"Materials","IFF":"Materials",
    "NUE":"Materials","VMC":"Materials","AMT":"Real Estate","PLD":"Real Estate",
    "CCI":"Real Estate","EQIX":"Real Estate","PSA":"Real Estate","O":"Real Estate",
    "WELL":"Real Estate","SBAC":"Real Estate","EXR":"Real Estate","VTR":"Real Estate",
    "NEE":"Utilities","DUK":"Utilities","SO":"Utilities","D":"Utilities",
    "AEP":"Utilities","EXC":"Utilities","SRE":"Utilities","XEL":"Utilities",
    "ED":"Utilities","WEC":"Utilities","CNP":"Utilities","FE":"Utilities",
    "PEG":"Utilities","ES":"Utilities","AWK":"Utilities","EIX":"Utilities",
    # S&P 400 Mid-Cap
    "SMCI":"Technology","ENPH":"Technology","RBLX":"Communication Services","U":"Technology",
    "HOOD":"Financials","SOFI":"Financials","AFRM":"Financials","RKT":"Financials",
    "ONON":"Consumer Discretionary","CAVA":"Consumer Discretionary","APP":"Technology",
    "VSTS":"Industrials","COHR":"Technology","LITE":"Technology","RUN":"Utilities",
    "ARRY":"Technology","SHLS":"Technology","SEDG":"Technology","NXT":"Utilities",
    "AESI":"Utilities","VST":"Utilities","CWEN":"Utilities","AY":"Utilities",
    "BEP":"Utilities","NEP":"Utilities","HASI":"Real Estate","BKR":"Energy",
    "BXP":"Real Estate","CBOE":"Financials","ATO":"Utilities","AOS":"Industrials",
    "ALLE":"Industrials","AME":"Industrials","AIT":"Industrials","AIZ":"Financials",
    "BEN":"Financials","BRO":"Financials","CPT":"Real Estate","ESS":"Real Estate",
    "EXR":"Real Estate","FDS":"Financials","FFIV":"Technology","FRT":"Real Estate",
    "HST":"Real Estate","JLL":"Real Estate","KIM":"Real Estate","LAMR":"Real Estate",
    "LNC":"Financials","MAA":"Real Estate","NFG":"Utilities","PKG":"Materials",
    "RL":"Consumer Discretionary","TRMB":"Industrials","TYL":"Technology","UDR":"Real Estate",
    "WPC":"Real Estate","ZWS":"Industrials","OGS":"Utilities","NYCB":"Financials",
    "SIGI":"Financials","RHI":"Industrials","MAN":"Industrials","TNET":"Industrials",
    "BRKR":"Health Care","DYN":"Health Care","TKO":"Communication Services","CE":"Materials",
    "ASH":"Materials","BC":"Consumer Discretionary","JBL":"Technology","SAIC":"Technology",
    "TTEK":"Industrials","ENS":"Industrials","ATKR":"Industrials","MTRN":"Materials",
    # Russell 2000 Small-Cap
    "TGLS":"Materials","ASTS":"Technology","NOVA":"Utilities","SPWR":"Technology",
    "NARI":"Health Care","CERT":"Technology","S":"Technology","DDOG":"Technology",
    "OKTA":"Technology","SNOW":"Technology","MDB":"Technology","NET":"Technology",
    "FSLY":"Technology","TWLO":"Technology","ZI":"Technology","DOCU":"Technology",
    "PLTR":"Technology","DASH":"Consumer Discretionary","ABNB":"Consumer Discretionary",
    "ALKT":"Health Care","ARQT":"Health Care","AXSM":"Health Care","BTAI":"Health Care",
    "CRNX":"Health Care","DVAX":"Health Care","EYPT":"Health Care","FATE":"Health Care",
    "GLUE":"Health Care","HALO":"Health Care","IMGN":"Health Care","KROS":"Health Care",
    "LYRA":"Health Care","MIRM":"Health Care","NBIX":"Health Care","OMCL":"Health Care",
    "PTCT":"Health Care","RCKT":"Health Care","SANA":"Health Care","TNGX":"Health Care",
    "URGN":"Health Care","VCEL":"Health Care","XENE":"Health Care","YMAB":"Health Care",
    "ZNTL":"Health Care","ACAD":"Health Care","AGIO":"Health Care","AMPH":"Health Care",
    "ANIP":"Health Care","ARWR":"Health Care","BPMC":"Health Care","CERE":"Health Care",
    "CYTK":"Health Care","DAWN":"Health Care","ENTA":"Health Care","GTX":"Health Care",
    "IOVA":"Health Care","KDNY":"Health Care","LPTX":"Health Care","MGNX":"Health Care",
    "NUVL":"Health Care","OPCH":"Health Care","PRTA":"Health Care","RAPT":"Health Care",
    "RNA":"Health Care","SGMO":"Health Care","TALS":"Health Care","THRD":"Health Care",
    "VKTX":"Health Care","XERS":"Health Care","ZEAL":"Health Care",
    "AEO":"Consumer Discretionary","ANF":"Consumer Discretionary","BURL":"Consumer Discretionary",
    "CHS":"Consumer Discretionary","CROX":"Consumer Discretionary","FL":"Consumer Discretionary",
    "GME":"Consumer Discretionary","GCO":"Consumer Discretionary","GES":"Consumer Discretionary",
    "JWN":"Consumer Discretionary","LE":"Consumer Discretionary","M":"Consumer Discretionary",
    "MOV":"Consumer Discretionary","PIPR":"Consumer Discretionary","PLCE":"Consumer Discretionary",
    "RL":"Consumer Discretionary","SCVL":"Consumer Discretionary","SFIX":"Consumer Discretionary",
    "SHOO":"Consumer Discretionary","SKX":"Consumer Discretionary","TSCO":"Consumer Discretionary",
    "UA":"Consumer Discretionary","WSM":"Consumer Discretionary","ZUMZ":"Consumer Discretionary",
    "AA":"Materials","ATW":"Energy","BOOM":"Energy","BRS":"Energy","CKH":"Energy",
    "CRK":"Energy","DLPX":"Energy","DTM":"Energy","ESTE":"Energy","GPOR":"Energy",
    "HP":"Energy","ICD":"Energy","MTDR":"Energy","NEX":"Energy","NR":"Energy",
    "PARR":"Energy","PTEN":"Energy","RRC":"Energy","SD":"Energy","SM":"Energy",
    "STR":"Energy","TALO":"Energy","TTI":"Energy","WHD":"Energy","XPRO":"Energy",
    # Leveraged/Sector ETFs (non-index-tracking)
    "TQQQ":"Leveraged ETF","SOXL":"Leveraged ETF","UPRO":"Leveraged ETF",
    "FNGU":"Leveraged ETF","TECL":"Leveraged ETF","SPXL":"Leveraged ETF",
    "NVDL":"Leveraged ETF","AMZU":"Leveraged ETF","METU":"Leveraged ETF",
    "GGLL":"Leveraged ETF","BITX":"Leveraged ETF","YINN":"Leveraged ETF",
    "NVDX":"Leveraged ETF","AAPU":"Leveraged ETF","TSLL":"Leveraged ETF",
    "LABU":"Leveraged ETF","DFEN":"Leveraged ETF","CURE":"Leveraged ETF",
    "SMH":"Sector ETF","XLF":"Sector ETF","XLE":"Sector ETF",
    "XBI":"Sector ETF","XHB":"Sector ETF","XRT":"Sector ETF",
    "IBB":"Sector ETF","KRE":"Sector ETF","XME":"Sector ETF",
    "XOP":"Sector ETF","GDX":"Sector ETF","GDXJ":"Sector ETF",
    "URA":"Sector ETF","ICLN":"Sector ETF","TAN":"Sector ETF",
    "ARKK":"Thematic ETF","ARKG":"Thematic ETF","ARKW":"Thematic ETF",
    "QTEX":"Thematic ETF","QTUM":"Thematic ETF","AIQ":"Thematic ETF"
}

CAP_TIER = {
    # Large-Cap (>=$73B, 100조원+)
    "AAPL":"large",
    "MSFT":"large",
    "NVDA":"large",
    "GOOGL":"large",
    "META":"large",
    "AVGO":"large",
    "AMD":"large",
    "ORCL":"large",
    "ADBE":"large",
    "CRM":"large",
    "ACN":"large",
    "CSCO":"large",
    "INTU":"large",
    "TXN":"large",
    "QCOM":"large",
    "AMAT":"large",
    "MU":"large",
    "NOW":"large",
    "PANW":"large",
    "ADP":"large",
    "IBM":"large",
    "LRCX":"large",
    "KLAC":"large",
    "CDNS":"large",
    "SNPS":"large",
    "FTNT":"large",
    "GLW":"large",
    "NFLX":"large",
    "DIS":"large",
    "CMCSA":"large",
    "VZ":"large",
    "T":"large",
    "TMUS":"large",
    "AMZN":"large",
    "HD":"large",
    "MCD":"large",
    "LOW":"large",
    "SBUX":"large",
    "BKNG":"large",
    "TJX":"large",
    "GM":"large",
    "MAR":"large",
    "ORLY":"large",
    "ROST":"large",
    "PG":"large",
    "KO":"large",
    "PEP":"large",
    "WMT":"large",
    "COST":"large",
    "MDLZ":"large",
    "XOM":"large",
    "CVX":"large",
    "COP":"large",
    "EOG":"large",
    "SLB":"large",
    "MPC":"large",
    "VLO":"large",
    "PSX":"large",
    "WMB":"large",
    "JPM":"large",
    "BAC":"large",
    "WFC":"large",
    "GS":"large",
    "MS":"large",
    "SCHW":"large",
    "BLK":"large",
    "SPGI":"large",
    "AXP":"large",
    "CB":"large",
    "PNC":"large",
    "USB":"large",
    "COF":"large",
    "C":"large",
    "JNJ":"large",
    "UNH":"large",
    "LLY":"large",
    "PFE":"large",
    "ABT":"large",
    "ABBV":"large",
    "TMO":"large",
    "DHR":"large",
    "MRK":"large",
    "AMGN":"large",
    "GILD":"large",
    "VRTX":"large",
    "ISRG":"large",
    "SYK":"large",
    "MDT":"large",
    "ELV":"large",
    "CI":"large",
    "HON":"large",
    "UPS":"large",
    "BA":"large",
    "RTX":"large",
    "LMT":"large",
    "NOC":"large",
    "GE":"large",
    "CAT":"large",
    "DE":"large",
    "MMM":"large",
    "GD":"large",
    "CSX":"large",
    "UNP":"large",
    "WM":"large",
    "TT":"large",
    "PH":"large",
    "LIN":"large",
    "SHW":"large",
    "FCX":"large",
    "NEM":"large",
    "AMT":"large",
    "PLD":"large",
    "EQIX":"large",
    "WELL":"large",
    "NEE":"large",
    "DUK":"large",
    "SO":"large",
    "HOOD":"large",
    "APP":"large",
    "COHR":"large",
    "DDOG":"large",
    "SNOW":"large",
    "NET":"large",
    "PLTR":"large",
    "ABNB":"large",
    # Mid-Cap ($7.3B~$73B, 10조~100조원)
    "ROP":"mid",
    "MSI":"mid",
    "NTAP":"mid",
    "PAYX":"mid",
    "TEL":"mid",
    "HPQ":"mid",
    "HPE":"mid",
    "FN":"mid",
    "ACLS":"mid",
    "FORM":"mid",
    "EA":"mid",
    "TTWO":"mid",
    "CHTR":"mid",
    "FOXA":"mid",
    "LYV":"mid",
    "MTCH":"mid",
    "OMC":"mid",
    "NWSA":"mid",
    "NKE":"mid",
    "TGT":"mid",
    "F":"mid",
    "YUM":"mid",
    "DPZ":"mid",
    "DHI":"mid",
    "LEN":"mid",
    "NVR":"mid",
    "PHM":"mid",
    "AZO":"mid",
    "GPC":"mid",
    "BBY":"mid",
    "DG":"mid",
    "DLTR":"mid",
    "ULTA":"mid",
    "KHC":"mid",
    "GIS":"mid",
    "SYY":"mid",
    "ADM":"mid",
    "STZ":"mid",
    "EL":"mid",
    "CL":"mid",
    "KMB":"mid",
    "CHD":"mid",
    "HSY":"mid",
    "MKC":"mid",
    "KR":"mid",
    "OXY":"mid",
    "DVN":"mid",
    "TFC":"mid",
    "AFL":"mid",
    "MET":"mid",
    "PRU":"mid",
    "AIG":"mid",
    "ALL":"mid",
    "TRV":"mid",
    "AON":"mid",
    "BRO":"mid",
    "RJF":"mid",
    "KEY":"mid",
    "RF":"mid",
    "CFG":"mid",
    "FITB":"mid",
    "HBAN":"mid",
    "ZION":"mid",
    "REGN":"mid",
    "BIIB":"mid",
    "ZTS":"mid",
    "BDX":"mid",
    "EW":"mid",
    "BSX":"mid",
    "DXCM":"mid",
    "IDXX":"mid",
    "WAT":"mid",
    "IQV":"mid",
    "LH":"mid",
    "CRL":"mid",
    "VTRS":"mid",
    "HUM":"mid",
    "CNC":"mid",
    "MOH":"mid",
    "COR":"mid",
    "ITW":"mid",
    "NSC":"mid",
    "RSG":"mid",
    "CARR":"mid",
    "OTIS":"mid",
    "IR":"mid",
    "FTV":"mid",
    "DOV":"mid",
    "IEX":"mid",
    "NDSN":"mid",
    "SWK":"mid",
    "TXT":"mid",
    "DOW":"mid",
    "DD":"mid",
    "ECL":"mid",
    "IFF":"mid",
    "NUE":"mid",
    "VMC":"mid",
    "CCI":"mid",
    "PSA":"mid",
    "O":"mid",
    "SBAC":"mid",
    "EXR":"mid",
    "VTR":"mid",
    "D":"mid",
    "AEP":"mid",
    "EXC":"mid",
    "SRE":"mid",
    "XEL":"mid",
    "ED":"mid",
    "WEC":"mid",
    "CNP":"mid",
    "FE":"mid",
    "PEG":"mid",
    "ES":"mid",
    "AWK":"mid",
    "EIX":"mid",
    "SMCI":"mid",
    "ENPH":"mid",
    "RBLX":"mid",
    "U":"mid",
    "SOFI":"mid",
    "AFRM":"mid",
    "RKT":"mid",
    "ONON":"mid",
    "CAVA":"mid",
    "LITE":"mid",
    "NXT":"mid",
    "VST":"mid",
    "CWEN":"mid",
    "BEP":"mid",
    "BKR":"mid",
    "BXP":"mid",
    "CBOE":"mid",
    "ATO":"mid",
    "AOS":"mid",
    "ALLE":"mid",
    "AME":"mid",
    "AIT":"mid",
    "AIZ":"mid",
    "BEN":"mid",
    "CPT":"mid",
    "ESS":"mid",
    "FDS":"mid",
    "FFIV":"mid",
    "FRT":"mid",
    "HST":"mid",
    "JLL":"mid",
    "KIM":"mid",
    "LAMR":"mid",
    "MAA":"mid",
    "NFG":"mid",
    "PKG":"mid",
    "RL":"mid",
    "TRMB":"mid",
    "TYL":"mid",
    "UDR":"mid",
    "WPC":"mid",
    "ZWS":"mid",
    "BRKR":"mid",
    "TKO":"mid",
    "JBL":"mid",
    "ENS":"mid",
    "ASTS":"mid",
    "OKTA":"mid",
    "MDB":"mid",
    "TWLO":"mid",
    "DOCU":"mid",
    "DASH":"mid",
    "AXSM":"mid",
    "HALO":"mid",
    "NBIX":"mid",
    "ARWR":"mid",
    "CYTK":"mid",
    "BURL":"mid",
    "GME":"mid",
    "TSCO":"mid",
    "WSM":"mid",
    "AA":"mid",
    "DTM":"mid",
    "RRC":"mid",
    "SM":"mid",
    # Small-Cap (<$7.3B, <10조원)
    "AAP":"small",
    "CPB":"small",
    "CAG":"small",
    "VSTS":"small",
    "RUN":"small",
    "ARRY":"small",
    "SHLS":"small",
    "SEDG":"small",
    "AESI":"small",
    "HASI":"small",
    "LNC":"small",
    "OGS":"small",
    "SIGI":"small",
    "RHI":"small",
    "MAN":"small",
    "TNET":"small",
    "DYN":"small",
    "CE":"small",
    "ASH":"small",
    "BC":"small",
    "SAIC":"small",
    "TTEK":"small",
    "ATKR":"small",
    "MTRN":"small",
    "TGLS":"small",
    "SPWR":"small",
    "CERT":"small",
    "S":"small",
    "FSLY":"small",
    "ALKT":"small",
    "ARQT":"small",
    "BTAI":"small",
    "CRNX":"small",
    "EYPT":"small",
    "FATE":"small",
    "GLUE":"small",
    "KROS":"small",
    "LYRA":"small",
    "MIRM":"small",
    "OMCL":"small",
    "PTCT":"small",
    "RCKT":"small",
    "SANA":"small",
    "TNGX":"small",
    "URGN":"small",
    "VCEL":"small",
    "XENE":"small",
    "ZNTL":"small",
    "ACAD":"small",
    "AGIO":"small",
    "AMPH":"small",
    "ANIP":"small",
    "DAWN":"small",
    "ENTA":"small",
    "GTX":"small",
    "IOVA":"small",
    "MGNX":"small",
    "NUVL":"small",
    "OPCH":"small",
    "PRTA":"small",
    "RNA":"small",
    "SGMO":"small",
    "VKTX":"small",
    "XERS":"small",
    "AEO":"small",
    "ANF":"small",
    "CROX":"small",
    "GCO":"small",
    "LE":"small",
    "M":"small",
    "MOV":"small",
    "PIPR":"small",
    "PLCE":"small",
    "SCVL":"small",
    "SFIX":"small",
    "SHOO":"small",
    "UA":"small",
    "ZUMZ":"small",
    "BOOM":"small",
    "CRK":"small",
    "DLPX":"small",
    "GPOR":"small",
    "HP":"small",
    "MTDR":"small",
    "PARR":"small",
    "PTEN":"small",
    "SD":"small",
    "TALO":"small",
    "TTI":"small",
    "WHD":"small",
    "XPRO":"small",
    # Unknown (default large)
    "ANSS":"large",
    "IPG":"large",
    "K":"large",
    "MRO":"large",
    "MMC":"large",
    "AY":"large",
    "NEP":"large",
    "NYCB":"large",
    "NOVA":"large",
    "NARI":"large",
    "ZI":"large",
    "DVAX":"large",
    "IMGN":"large",
    "YMAB":"large",
    "BPMC":"large",
    "CERE":"large",
    "KDNY":"large",
    "LPTX":"large",
    "RAPT":"large",
    "TALS":"large",
    "THRD":"large",
    "ZEAL":"large",
    "CHS":"large",
    "FL":"large",
    "GES":"large",
    "JWN":"large",
    "SKX":"large",
    "ATW":"large",
    "BRS":"large",
    "CKH":"large",
    "ESTE":"large",
    "ICD":"large",
    "NEX":"large",
    "NR":"large",
    "STR":"large",
    # Leveraged/Sector ETFs
    "TQQQ":"large","SOXL":"large","UPRO":"large",
    "FNGU":"large","TECL":"large","SPXL":"large",
    "NVDL":"large","AMZU":"large","METU":"large",
    "GGLL":"large","BITX":"large","YINN":"large",
    "NVDX":"large","AAPU":"large","TSLL":"large",
    "LABU":"large","DFEN":"large","CURE":"large",
    "SMH":"large","XLF":"large","XLE":"large",
    "XBI":"large","XHB":"large","XRT":"large",
    "IBB":"large","KRE":"large","XME":"large",
    "XOP":"large","GDX":"large","GDXJ":"large",
    "URA":"large","ICLN":"large","TAN":"large",
    "ARKK":"large","ARKG":"large","ARKW":"large",
    "QTEX":"large","QTUM":"large","AIQ":"large",
}

TICKERS = list(UNIVERSE.keys())

# ─── 거래대금 기반 동적 유니버스 ───

def fetch_screener_top(n: int = 300) -> list[dict]:
    """Yahoo Finance screener API로 거래대금 상위 N개 종목 조회."""
    url = (
        f'https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved'
        f'?formatted=false&lang=en-US&region=US&scrIds=most_actives&count={n}'
    )
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36'})
    try:
        resp = urllib.request.urlopen(req, timeout=15)
        data = json.loads(resp.read())
        quotes = data.get('finance', {}).get('result', [{}])[0].get('quotes', [])
    except Exception:
        return []

    results = []
    for q in quotes:
        sym = q.get('symbol', '').strip()
        if not sym:
            continue
        name = q.get('shortName') or q.get('longName') or sym
        price = q.get('regularMarketPrice') or q.get('regularMarketPreviousClose') or 0
        avg_vol = q.get('averageDailyVolume3Month') or 0
        dollar_vol = float(price) * float(avg_vol) / 1_000_000 if price > 0 and avg_vol > 0 else 0
        sector = q.get('sector') or None

        results.append({
            'symbol': sym,
            'name': str(name),
            'price': float(price),
            'dollar_vol_m': round(dollar_vol, 1),
            'sector': sector,
        })

    results.sort(key=lambda x: x['dollar_vol_m'], reverse=True)
    return results

def is_screener_leveraged(symbol: str, name: str) -> bool:
    """레버리지 ETF 여부 확인 (심볼 + 이름 기반)."""
    sym_upper = symbol.upper().strip()
    if sym_upper in LEVERAGED_TICKER_SET:
        return True
    name_upper = name.upper()
    for pat in LEVERAGED_NAME_PATTERNS:
        if pat.upper() in name_upper:
            return True
    return False

def get_filtered_universe(top_n: int = 300) -> list[str]:
    """
    거래대금 상위 top_n 종목 중 레버리지ETF 제외한 리스트 반환.
    1) 야후 스크리너 → 상위 top_n
    2) UNIVERSE 섹터가 'Leveraged ETF'면 제외
    3) 이름/심볼 기반 레버리지 패턴 매칭 제외
    4) UNIVERSE에 없는 종목도 포함 (섹터는 'Dynamic')
    """
    screener_data = fetch_screener_top(top_n)
    if not screener_data:
        # Fallback: 기존 UNIVERSE (레버리지 제외)
        return [t for t in TICKERS if UNIVERSE.get(t) not in LEVERAGED_ETF_SECTORS]

    filtered = []
    for item in screener_data:
        sym = item['symbol']

        # 1) UNIVERSE에서 레버리지ETF로 분류된 경우 제외
        if UNIVERSE.get(sym) in LEVERAGED_ETF_SECTORS:
            continue

        # 2) 이름/심볼 기반 레버리지 패턴 체크
        if is_screener_leveraged(sym, item['name']):
            continue

        # 3) UNIVERSE에 없는 종목 → 동적으로 추가
        if sym not in UNIVERSE:
            # Sector ETF, Thematic ETF는 이름으로 허용
            name_upper = item['name'].upper()
            if any(x in name_upper for x in ['ETF', 'ETN', 'EXCHANGE TRADED']):
                # 일반 ETF (레버리지 아닌) 허용
                pass

        filtered.append(sym)

    return filtered

# ─── 뉴스/시황 센티먼트 ───

SAVETICKER_API = "https://saveticker.com/api/news/list?page=1&page_size=50&sort=created_at_desc"
SAVETICKER_STATE = os.path.expanduser("~/.hermes/scripts/.saveticker_sentiment_cache.json")

# etf-alarm state.json (채널 #1504492705340981309로 올라가는 속보 데이터)
ETF_ALARM_STATE = "/home/ubuntu/etf-alarm/state.json"

def _read_etf_alarm_headlines() -> list[str]:
    """etf-alarm state.json에서 SaveTicker 속보 헤드라인 읽기."""
    try:
        if not os.path.exists(ETF_ALARM_STATE):
            return []
        with open(ETF_ALARM_STATE) as f:
            data = json.load(f)
        headlines = data.get("SaveTicker", []) or []
        return headlines
    except Exception:
        return []

def _fetch_saveticker_news() -> list[dict]:
    """SaveTicker API에서 최신 뉴스 목록 조회."""
    req = urllib.request.Request(
        SAVETICKER_API,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json, text/plain, */*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            data = json.loads(res.read().decode("utf-8"))
        return data.get("news_list", [])
    except Exception:
        return []

def _score_text_sentiment(text: str) -> float:
    """간단한 한국어 키워드 기반 센티먼트 점수 (-1.0 ~ +1.0)."""
    bullish = ['상승','급등','강세','반등','돌파','신고가','매수','낙관','상방','트리플','사자',
               '훈풍','호재','기대','상한가','랠리','급반등','저점매수','성장','확대','협력','계약']
    bearish = ['하락','급락','약세','폭락','추락','신저가','매도','공포','하방','패닉',
               '악재','우려','하한가','조정','경고','침체','불확실','쇼크','제재','위협','긴축','감산']
    text_lower = text.lower()
    bull_count = sum(1 for w in bullish if w in text_lower)
    bear_count = sum(1 for w in bearish if w in text_lower)
    total = bull_count + bear_count
    if total == 0:
        return 0.0
    return (bull_count - bear_count) / max(total, 1)

def _earnings_calendar_context() -> str:
    """실적 일정 정답지: yfinance calendar로 포트+관심 종목의 다음 실적일을 조회.
    LLM이 뉴스 헤드라인만 보고 '어닝콜 임박'을 추측하는 것을 차단한다."""
    import datetime as _dt
    lines = []
    try:
        import yfinance as yf
        all_t = []
        try:
            with open('/home/ubuntu/marsAI/paper-trading/swing-portfolio.json') as f:
                _p = json.load(f)
            all_t = [p['ticker'] for p in _p.get('positions', [])] + \
                    [w['ticker'] for w in _p.get('watchlist', [])[:8]]
        except Exception:
            pass
        for t in all_t[:18]:
            try:
                ed = yf.Ticker(t).calendar
                if isinstance(ed, dict):
                    el = ed.get('Earnings Date')
                    d = el[0] if isinstance(el, (list, tuple)) and el else el
                    if isinstance(d, _dt.date):
                        days = (d - _dt.date.today()).days
                        if 0 <= days <= 30:
                            lines.append(f"{t}: {d.isoformat()} (D-{days}) ⚠️실적 임박")
                        elif days < 0:
                            lines.append(f"{t}: 직전 실적 {d.isoformat()} (완료)")
            except Exception:
                continue
    except ImportError:
        pass
    if not lines:
        return "• 포트폴리오 종목 중 30일 내 실적 발표 예정: 없음 (실적 리스크 이벤트 없음)"
    return "\n".join(f"• {x}" for x in lines)


def fetch_news_sentiment() -> dict:
    """
    etf-alarm state.json (1순위) + SaveTicker API (2순위) 기반 시장 심리 점수.
    1) state.json의 SaveTicker 헤드라인 50개 분석
    2) 센티먼트 점수 산출
    3) 캐시 fallback
    Returns: {sentiment_score: -1.0~1.0, headline: str, summary: str, source: str}
    """
    cache = {"last_score": 0.0, "last_headline": "", "last_summary": "", "last_source": ""}
    if os.path.exists(SAVETICKER_STATE):
        try:
            with open(SAVETICKER_STATE) as f:
                cache = json.load(f)
        except Exception:
            pass

    # 1순위: etf-alarm state.json (로컬, 항상 사용 가능)
    headlines = _read_etf_alarm_headlines()
    if headlines:
        combined = " ".join(headlines)
        score = _score_text_sentiment(combined)
        # 최신 5개 가중
        recent_text = " ".join(headlines[:5])
        recent_score = _score_text_sentiment(recent_text)
        final_score = score * 0.3 + recent_score * 0.7

        result = {
            "sentiment_score": round(final_score, 3),
            "headline": headlines[0][:120] if headlines else "",
            "summary": " | ".join(headlines[:3])[:200],
            "source": "etf-alarm state.json (#1504492705340981309)",
        }

        try:
            os.makedirs(os.path.dirname(SAVETICKER_STATE), exist_ok=True)
            with open(SAVETICKER_STATE, "w") as f:
                json.dump(result, f, ensure_ascii=False)
        except Exception:
            pass
        return result

    # 2순위: SaveTicker API (온라인)
    news_list = _fetch_saveticker_news()
    if not news_list:
        return cache  # 캐시 반환

    # 최신 10개 뉴스 제목/내용 수집
    texts = []
    top_headline = ""
    top_url = ""
    for item in news_list[:10]:
        title = item.get("title", "")
        content = item.get("content", "") or ""
        texts.append(f"{title} {content}")
        if not top_headline:
            top_headline = title
            top_url = f"https://saveticker.com/news/{item.get('id', '')}"

    combined = " ".join(texts)
    score = _score_text_sentiment(combined)
    # 3-뉴스 평균보다 최신 1개 가중
    latest_text = f"{news_list[0].get('title','')} {news_list[0].get('content','')}" if news_list else ""
    latest_score = _score_text_sentiment(latest_text)
    final_score = score * 0.4 + latest_score * 0.6

    result = {
        "sentiment_score": round(final_score, 3),
        "headline": top_headline[:120],
        "summary": top_headline[:200],
        "source": top_url,
    }

    try:
        os.makedirs(os.path.dirname(SAVETICKER_STATE), exist_ok=True)
        with open(SAVETICKER_STATE, "w") as f:
            json.dump(result, f, ensure_ascii=False)
    except Exception:
        pass

    return result

# ─── Helpers ───
def fetch_chart(ticker):
    """일봉 데이터 (RSI/MA/ATR 계산용). 프리마켓 가격은 반영 안 됨."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=3mo&includePrePost=true"
    req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        result = data["chart"]["result"][0]
        close = [c for c in result["indicators"]["quote"][0]["close"] if c is not None]
        return close
    except Exception:
        return None

_DVOL_CACHE = {}

def _slip(price, is_buy, bps):
    """실전 체결가 보정 — 슬리피지. 매수는 불리하게(+), 매도는 불리하게(-)."""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return price
    try:
        b = max(0.0, min(200.0, float(bps or 0)))
    except (TypeError, ValueError):
        b = 0.0
    if b <= 0:
        return round(p, 2)
    return round(p * (1 + (b / 10000.0) * (1 if is_buy else -1)), 2)


DEFAULT_SLIP_TIERS = ((50.0, 15.0), (200.0, 10.0), (1000.0, 6.0), (float("inf"), 3.0))
_BASE_SLIP_REF = 5.0          # slippage_bps 기본값 = 이 값 기준으로 구간 스케일


def slip_bps_for(ticker):
    """유동성 구간별 편도 슬리피지(bp) — 얇은 종목일수록 넓은 스프레드를 가정.

    slippage_bps(기준값)/5.0 을 구간표 전체 배수로 곱한다(AI가 한 노브로 조절 가능).
    거래대금을 못 받으면 기준값을 그대로 쓴다.
    """
    try:
        _P = params()
        base = float(_P.get("slippage_bps", _BASE_SLIP_REF))
    except Exception:
        _P, base = {}, _BASE_SLIP_REF
    try:
        tiers = sorted([(float(t[0]), float(t[1])) for t in (_P.get("slippage_tiers") or DEFAULT_SLIP_TIERS)],
                       key=lambda x: x[0])
        if not tiers:
            tiers = list(DEFAULT_SLIP_TIERS)
    except Exception:
        tiers = list(DEFAULT_SLIP_TIERS)
    dv = fetch_dollar_vol_m(ticker)
    if dv is None:
        return max(0.0, base)
    scale = (base / _BASE_SLIP_REF) if base > 0 else 0.0
    for lim, bp in tiers:
        if dv <= lim:
            return max(0.0, round(bp * scale, 2))
    return max(0.0, base)


def fetch_dollar_vol_m(ticker):
    """20일 평균 달러 거래대금($M) — 실전 유동성 가드(실제 돈은 못 빠져나오는 종목 배제)."""
    if ticker in _DVOL_CACHE:
        return _DVOL_CACHE[ticker]
    val = None
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=3mo"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read())
        q = data["chart"]["result"][0]["indicators"]["quote"][0]
        cl = [x for x in q.get("close") or [] if x is not None]
        vo = [x for x in q.get("volume") or [] if x]
        n = min(20, len(cl), len(vo))
        if n > 0:
            val = round(sum(cl[-n:][i] * vo[-n:][i] for i in range(n)) / n / 1_000_000, 1)
    except Exception:
        val = None
    _DVOL_CACHE[ticker] = val
    return val


def fetch_live_price(ticker):
    """
    현재 라이브 가격 (프리마켓/정규장/애프터마켓 반영).
    5분봉 마지막 값을 사용 — 오전 크론이 프리마켓 가격으로 진입/스톱/목표 판단 가능.
    """
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=5m&range=1d&includePrePost=true"
    req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        result = data["chart"]["result"][0]
        close = [c for c in result["indicators"]["quote"][0]["close"] if c is not None]
        if not close:
            return None
        return close[-1]
    except Exception:
        return None

def _is_premarket_or_afterhours():
    """미국 동부 기준 장중(09:30~16:00)이 아니면 True (프리마켓/애프터마켓/주말)."""
    try:
        now = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=4)  # EDT
        if now.weekday() >= 5:
            return True
        t = now.hour * 60 + now.minute
        return t < 9 * 60 + 30 or t >= 16 * 60
    except Exception:
        return False

def calc_rsi(prices, period=14):
    if len(prices) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(prices)):
        diff = prices[i] - prices[i-1]
        gains.append(max(diff, 0))
        losses.append(abs(min(diff, 0)))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))

def calc_ma(prices, period):
    if len(prices) < period:
        return None
    return sum(prices[-period:]) / period

def calc_atr(prices, period=14):
    if len(prices) < period + 1:
        return None
    trs = []
    for i in range(1, len(prices)):
        trs.append(abs(prices[i] - prices[i-1]))
    return sum(trs[-period:]) / period


# ─── 주봉 레이어 (2026-11-12, sp: "난 중기적인 흐름 볼 때 주봉을 주로 본다") ───
def _weekly_closes(prices):
    """일봉 종가 → 주봉 종가 (최신 주가 마지막 5거래일 묶음이 되도록 뒤에서부터 묶음)."""
    if not prices:
        return []
    out, i = [], len(prices)
    while i - 5 >= 0:
        out.append(prices[i - 1])
        i -= 5
    return list(reversed(out))


def weekly_bb(prices, n=20, k=2.0):
    """주봉 볼린저 밴드 + 밴드 내 위치(pos: 0=하단, 100=상단) + 12주선."""
    wk = _weekly_closes(prices)
    if len(wk) < n:
        return None
    w = wk[-n:]
    mid = sum(w) / n
    sd = (sum((x - mid) ** 2 for x in w) / n) ** 0.5
    lo, hi = mid - k * sd, mid + k * sd
    last = wk[-1]
    pos = ((last - lo) / (hi - lo) * 100) if hi > lo else 50.0
    ma12 = (sum(wk[-12:]) / 12) if len(wk) >= 12 else None
    return {"last": round(last, 2), "mid": round(mid, 2), "lower": round(lo, 2),
            "upper": round(hi, 2), "pos": round(pos, 1),
            "ma12w": round(ma12, 2) if ma12 else None,
            "ext12w": round((last / ma12 - 1) * 100, 1) if ma12 else None}


# ─── 실적 임박 판정 (이벤트 절반 규칙) ───
_EARN_DAYS_CACHE = {}


_WEEKLY_CACHE_PATH = os.path.expanduser("~/.hermes/scripts/.weekly_cache.json")
_WEEKLY_CACHE = None
_WEEKLY_LOCK = None
try:
    import threading as _th
    _WEEKLY_LOCK = _th.Lock()
except Exception:
    _WEEKLY_LOCK = None


def fetch_long_closes(ticker):
    """2년 일봉 종가 (주봉 BB 20주·60/200일선 계산용).

    스캔 본체는 range=3mo(약 63봉)만 받으므로 주봉 20주와 200일선이 계산되지 않는다.
    코어 판정에만 2년 데이터를 쓰고, 종목별 하루 1회 디스크 캐시한다(.weekly_cache.json).
    """
    key = str(ticker).upper()
    today = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    global _WEEKLY_CACHE
    if _WEEKLY_CACHE is None:
        try:
            with open(_WEEKLY_CACHE_PATH) as f:
                _WEEKLY_CACHE = json.load(f)
        except Exception:
            _WEEKLY_CACHE = {}
    hit = _WEEKLY_CACHE.get(key)
    if hit and hit.get("date") == today and hit.get("prices"):
        return hit["prices"]
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
           f"?interval=1d&range=2y")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        result = data["chart"]["result"][0]
        closes = [c for c in result["indicators"]["quote"][0]["close"] if c is not None]
    except Exception as e:
        _soft("2년 데이터", e)
        return None
    if len(closes) < 120:
        return None
    _WEEKLY_CACHE[key] = {"date": today, "prices": closes}
    try:
        if _WEEKLY_LOCK:
            with _WEEKLY_LOCK:
                with open(_WEEKLY_CACHE_PATH, "w") as f:
                    json.dump(_WEEKLY_CACHE, f)
        else:
            with open(_WEEKLY_CACHE_PATH, "w") as f:
                json.dump(_WEEKLY_CACHE, f)
    except Exception as e:
        _soft("주봉 캐시 저장", e)
    return closes



# ── 지수 기준가(벤치마크) 날짜 정합 (2026-11-30) ─────────────────────────────
# 사고: 첫 실행이 UTC 새벽(美 장 개장 전)이면 '가격'은 직전 거래일 종가인데 '날짜'는 오늘(UTC)로
# 기록돼 기준가가 하루 밀렸다. 실측: SPY 기준가 741.75(=06-12 종가)에 날짜 06-15 → SPY -3.51%가
# -1.41%로 표시되어 초과수익이 1.8%p 과소 보고됐다. 날짜가 붙은 종가로 기록하고 자기치유한다.
_INDEX_HIST = {}
_INDEX_HIST_PATH = os.path.expanduser("~/.hermes/scripts/.index_hist_cache.json")


def _index_hist(ticker):
    """지수 일봉 (날짜 문자열 + 종가), range=2y. 하루 1회 디스크 캐시(.index_hist_cache.json)."""
    key = str(ticker).upper()
    if key in _INDEX_HIST:
        return _INDEX_HIST[key]
    day_s = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    try:
        with open(_INDEX_HIST_PATH) as f:
            disk = json.load(f)
    except Exception:
        disk = {}
    ent = disk.get(key)
    if ent and ent.get("fetched") == day_s and ent.get("d"):
        _INDEX_HIST[key] = ent
        return ent
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{key}?interval=1d&range=2y"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        res = data["chart"]["result"][0]
        ts = res.get("timestamp") or []
        closes = (res["indicators"]["quote"][0].get("close") or [])
        d, c = [], []
        for i, t in enumerate(ts):
            v = closes[i] if i < len(closes) else None
            if v is None:
                continue
            d.append(datetime.datetime.utcfromtimestamp(t).strftime("%Y-%m-%d"))
            c.append(round(float(v), 2))
        if not d:
            raise ValueError("지수 일봉 비어있음")
    except Exception as e:
        _soft("지수 일봉", e)
        if ent:
            _INDEX_HIST[key] = ent
            return ent
        return None
    ent = {"fetched": day_s, "d": d, "c": c}
    _INDEX_HIST[key] = ent
    disk[key] = ent
    try:
        tmp = _INDEX_HIST_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(disk, f)
        os.replace(tmp, _INDEX_HIST_PATH)
    except Exception as e:
        _soft("지수 캐시 저장", e)
    return ent


def index_close_on(ticker, day=None):
    """day(YYYY-MM-DD) 이하 마지막 거래일의 (날짜, 종가). day 없으면 오늘까지."""
    import bisect
    h = _index_hist(ticker)
    if not h or not h.get("d"):
        return None, None
    day = day or datetime.datetime.utcnow().strftime("%Y-%m-%d")
    i = bisect.bisect_right(h["d"], day) - 1
    if i < 0:
        return None, None
    return h["d"][i], h["c"][i]


def earnings_in_days(ticker):
    """다음 실적일까지 남은 일수 (없으면 None). yfinance calendar 12시간 캐시."""
    key = str(ticker).upper()
    hit = _EARN_DAYS_CACHE.get(key)
    if hit and time.time() - hit[0] < 43200:
        return hit[1]
    days = None
    try:
        import yfinance as yf
        import datetime as _dt
        cal = yf.Ticker(key).calendar
        if isinstance(cal, dict):
            el = cal.get("Earnings Date")
            v = el[0] if isinstance(el, (list, tuple)) and el else el
            if isinstance(v, _dt.date):
                days = (v - _dt.date.today()).days
    except Exception:
        days = None
    _EARN_DAYS_CACHE[key] = (time.time(), days)
    return days


def core_signal(ticker, prices, tax=None, P=None, quality=None, rel20=None, check_quality=True):
    """코어 트랙 후보 판정 — 주봉 눌림 역추세 매수 (sp 철학의 코드화).

    조건(전부 충족):
      ① 주봉 BB 위치 ≤ core_wbb_max_pct (하단 근접 = 눌림)
      ② 일봉 60일선 대비 ≥ core_ma60_min_pct (추세 훼손 아님)
      ③ 200일선 위 (ETF는 면제) — '검증된 대형주, 장기 추세 유지'
      ④ 지수 대비 20일 초과수익 ≥ core_rel_min_pct — '개별악재' 필터
         (지수도 같이 빠진 건 기다린다 / 혼자 빠진 건 사지 않는다)
      ⑤ 퀄리티 ≥ core_quality_min (ETF·측정불가는 면제 — 데이터 부재로 배제하지 않음)
    """
    P = P or params()
    if not prices or len(prices) < 50:
        return None
    # 주봉 20주 BB + 200일선은 3개월 데이터로 계산 불가 → 코어 판정용 2년 데이터 사용
    lp = prices
    if len(lp) < 250:
        lp = fetch_long_closes(ticker) or prices
    if not lp or len(lp) < 120:
        return None
    w = weekly_bb(lp)
    if not w:
        return None
    px = lp[-1]
    ma60 = calc_ma(lp, 60)
    ma200 = calc_ma(lp, 200)
    if ma60 is None:
        return None
    ext60 = (px / ma60 - 1) * 100
    if rel20 is None and len(prices) >= 21:
        rel20 = (prices[-1] / prices[-21] - 1) * 100 - (_BENCH_20D or 0.0)
    is_etf = (tax or {}).get("instrument") == "ETF"
    reasons, ok = [], True

    def _fail(msg):
        nonlocal ok
        ok = False
        reasons.append(msg)

    def _num(k, default):
        try:
            return float(P.get(k, default))
        except (TypeError, ValueError):
            return default

    _wmax = _num("core_wbb_max_pct", 25.0)
    if w["pos"] > _wmax:
        _fail(f"주봉 BB {w['pos']:.0f}% > {_wmax:g}%")
    _m60 = _num("core_ma60_min_pct", -5.0)
    if ext60 < _m60:
        _fail(f"60일선 {ext60:+.1f}% < {_m60:g}%")
    if not is_etf and not (ma200 and px > ma200):
        _fail("200일선 아래(장기 추세 훼손)")
    _relmin = _num("core_rel_min_pct", -10.0)
    if rel20 is not None and rel20 < _relmin:
        _fail(f"지수대비 {rel20:+.1f}%p(개별악재)")
    if check_quality and not is_etf:
        try:
            _qmin = int(P.get("core_quality_min", 5) or 0)
        except (TypeError, ValueError):
            _qmin = 5
        qs = (quality or {}).get("score")
        qm = (quality or {}).get("measured") or 0
        if _qmin > 0 and qm > 0 and (qs or 0) < _qmin:
            _fail(f"퀄리티 {qs}/{qm} < {_qmin}")
    return {"ok": ok, "w_bb_pos": w["pos"], "w_bb_lower": w["lower"], "w_bb_upper": w["upper"],
            "w_ma12w": w["ma12w"], "ext_ma60": round(ext60, 1),
            "rel_20d": None if rel20 is None else round(rel20, 1),
            "reasons": ([] if ok else reasons)}


# 상대강도 기준값(S&P 500 20일 수익률). main()이 market_context 직후 세팅한다.
_BENCH_20D = 0.0

def score_long(prices, rsi, ma20, ma50, atr, bench_20d=None):
    """LONG 셋업 점수 (8점 만점).

    평균회귀(과매도 반등)·눌림 매수(추세 유지 + MA20 근접)·추세/모멘텀을 함께 평가하고,
    과열(RSI 75+/85+)은 감점한다 — 고점 추격은 실측 승률 8~14%였다.
    2026-10-01 이전에는 평균회귀 항만 있어서, 나스닥이 주도한 랠리에서 주도주를
    구조적으로 살 수 없었다(실측: RSI 66~82 주도주 3~5점 vs 낙폭 방어주 7점 →
    포트폴리오가 소비재·금융·유틸로만 채워지고 기술주 0). 총점은 8점 유지 —
    score_min·`lscore < 4` 컷·주간학습 LIMITS(3~8) 스케일을 건드리지 않기 위함.
    """
    if not prices or rsi is None or ma20 is None or ma50 is None:
        return 0
    if bench_20d is None:
        bench_20d = _BENCH_20D
    score = 0
    # 1) RSI 양방향 (최대 2): 과매도 반등 + 건강한 상승 구간(45~70). 과열(>70)은 제외
    if rsi < 30: score += 2
    elif rsi < 40: score += 1
    elif 45 <= rsi <= 70: score += 1
    # 2) 추세 (최대 2)
    if ma20 > ma50: score += 2
    elif prices[-1] > ma50: score += 1
    # 3) MA20 근접 (최대 2) — 과확장 회피 + 눌림 매수 보상
    dist_ma20 = abs(prices[-1] - ma20) / prices[-1] * 100
    if dist_ma20 < 3: score += 1
    # 3-b) 눌림 트랙 (2026-10-27): 추세 유지 + 중립 눌림(RSI 40~55) + MA20 근접 = 매수 기회
    if dist_ma20 < 3 and prices[-1] > ma50 and 40 <= rsi <= 55: score += 1
    # 4) 3개월 고점 근접 (최대 1) — 추세 지속 보상
    if prices:
        window = prices[-63:] if len(prices) >= 63 else prices
        hi = max(window)
        if hi > 0 and (hi - prices[-1]) / hi <= 0.05:
            score += 1
    # 5) 상대강도 (최대 1) — S&P 500 20일 대비 +5%p 이상이면 가산
    if len(prices) >= 21 and bench_20d is not None:
        own20 = (prices[-1] - prices[-21]) / prices[-21] * 100
        if own20 - bench_20d >= 5.0:
            score += 1
    # 6) 변동성 필터 (최대 1)
    if atr and atr / prices[-1] * 100 < 3: score += 1
    # 7) 과열 감점 (2026-10-27 실측: RSI>=70 진입 승률 8~14%, 건당 -$553~-$629)
    #    기존엔 과열을 0점 처리만 해서 추세 항(고점근접·상대강도·MA정배열)이 이를 덮었다.
    if rsi >= 85: score -= 2
    elif rsi >= 75: score -= 1
    return max(0, min(8, score))

def score_short(prices, rsi, ma20, ma50, atr):
    if not prices or rsi is None or ma20 is None or ma50 is None:
        return 0
    score = 0
    if rsi > 70: score += 3
    elif rsi > 65: score += 2
    elif rsi > 60: score += 1
    if ma20 < ma50: score += 2
    elif prices[-1] < ma50: score += 1
    dist_ma20 = abs(prices[-1] - ma20) / prices[-1] * 100
    if dist_ma20 < 3: score += 2
    elif dist_ma20 < 6: score += 1
    if atr and atr / prices[-1] * 100 < 3: score += 1
    return score

def get_scan_type():
    now = datetime.datetime.utcnow()
    t = (now.hour, now.minute)
    mapping = {
        (9, 0): "pre_market_1",
        (13, 30): "pre_market_2",
        (15, 30): "regular_1",
        (17, 30): "regular_2",
        (20, 0): "regular_3",
        (21, 30): "after_hours",
    }
    return mapping.get(t, "after_hours")

def load_portfolio():
    default = {"cash": SEED, "positions": [], "watchlist": [], "history": [], "total_invested": 0.0}
    if os.path.exists(PORTFOLIO_PATH):
        with open(PORTFOLIO_PATH) as f:
            return json.load(f)
    return default

def save_portfolio(p):
    os.makedirs(os.path.dirname(PORTFOLIO_PATH), exist_ok=True)
    with open(PORTFOLIO_PATH, "w") as f:
        json.dump(p, f, indent=2, ensure_ascii=False)

def market_aggression(ctx, news_sentiment=None):
    """시장 상황 + 뉴스 센티먼트 + 학습된 바이어스에 따라 0.0(최대 방어) ~ 1.0(최대 공격) 반환"""
    P = params()
    spy = ctx.get("S&P 500", {})
    vix = ctx.get("VIX", {})
    qqq = ctx.get("Nasdaq 100", {})
    score = 0.5

    # 학습된 공격도 바이어스 반영
    score += P.get("aggression_bias", 0.0)
    
    if spy.get("5d") is not None:
        c5 = spy["5d"]
        bull_th = P.get("aggr_5d_bull", 3.0)
        bear_th = P.get("aggr_5d_bear", -3.0)
        if c5 > bull_th: score += 0.3
        elif c5 > bull_th * 0.4: score += 0.15
        elif c5 < bear_th: score -= 0.3
        elif c5 < bear_th * 0.4: score -= 0.15
    
    if qqq.get("5d") is not None:
        n5 = qqq["5d"]
        if n5 > 4: score += 0.1
        elif n5 < -5: score -= 0.1
    
    vix_floor = P.get("vix_floor", 15.0)
    vix_ceiling = P.get("vix_ceiling", 30.0)
    if vix.get("price") is not None:
        vp = vix["price"]
        if vp < vix_floor: score += 0.2
        elif vp < vix_floor + 3: score += 0.1
        elif vp > vix_ceiling: score -= 0.3
        elif vp > vix_ceiling - 5: score -= 0.2
    
    # ── 시장 폭(breadth) — 지수(시총가중)만 오르고 평균 종목은 빠지는 '좁은 장세' 감지 ──
    # 동일가중(RSP) vs 시총가중(SPY) 20일 스프레드 + 소형주(IWM) 추세/50일선
    rsp = ctx.get("S&P 500 (동일가중)", {})
    russ = ctx.get("Russell 2000", {})
    breadth = 0.0
    if rsp.get("20d") is not None and spy.get("20d") is not None:
        spread = rsp["20d"] - spy["20d"]           # 음수 = 소수 대형주가 지수를 견인 (폭 좁음)
        if spread < -2.0: breadth -= 0.15
        elif spread < -0.5: breadth -= 0.08
        elif spread > 2.0: breadth += 0.10
    if russ.get("20d") is not None:
        if russ["20d"] < -3.0: breadth -= 0.10
        elif russ["20d"] > 3.0: breadth += 0.05
    if russ.get("price") and russ.get("ma50") and russ["price"] < russ["ma50"]:
        breadth -= 0.05
    score += breadth

    # ── 주봉 국면 (2026-11-12, sp: "중기 흐름은 주봉") ──
    # 지수 주봉 BB 하단 근접 = 역추세 매수 기회(공격도 소폭 가산),
    # 상단 근접 = 과열(감산). 일봉 5d/20d만 보면 이 국면이 안 잡힌다.
    if P.get("weekly_layer", True):
        _qw = qqq.get("w_bb_pos")
        if _qw is not None:
            try:
                _wd = max(0.0, min(0.3, float(P.get("wbb_dip_bonus", 0.10))))
                _wh = max(0.0, min(0.3, float(P.get("wbb_hot_penalty", 0.05))))
            except (TypeError, ValueError):
                _wd, _wh = 0.10, 0.05
            if _qw <= 20:
                score += _wd
            elif _qw >= 95:
                score -= _wh

    # 뉴스 센티먼트 반영
    if news_sentiment is not None:
        sent = news_sentiment.get("sentiment_score", 0.0)
        # -1.0~1.0 → -0.15~+0.15 aggression adjustment
        score += sent * 0.15
        score = max(0.0, min(1.0, score))
    
    return max(0.0, min(1.0, score))

def market_context():
    ctx = {}
    for t, name in [("SPY","S&P 500"), ("QQQ","Nasdaq 100"), ("%5EVIX","VIX"), ("DIA","Dow Jones"),
                    ("IWM","Russell 2000"), ("RSP","S&P 500 (동일가중)")]:
        prices = fetch_chart(t)
        if prices and len(prices) >= 6:
            c5 = (prices[-1] - prices[-6]) / prices[-6] * 100
            c20 = (prices[-1] - prices[-21]) / prices[-21] * 100 if len(prices) >= 21 else 0.0
            # 표시/판단 가격은 프리마켓이면 라이브 반영 (5d/20d는 일봉 기준 유지)
            if _is_premarket_or_afterhours():
                live = fetch_live_price(t)
                price = live if live is not None else prices[-1]
            else:
                price = prices[-1]
            _ma50 = calc_ma(prices, 50) if len(prices) >= 50 else None
            _ma20 = calc_ma(prices, 20) if len(prices) >= 20 else None
            _ma200 = calc_ma(prices, 200) if len(prices) >= 200 else None
            _hi20 = max(prices[-20:]) if len(prices) >= 20 else None
            _c1 = ((prices[-1] - prices[-2]) / prices[-2] * 100) if len(prices) >= 2 else 0.0
            ctx[name] = {"price": round(price, 2), "1d": round(_c1, 2), "5d": round(c5, 2),
                         "20d": round(c20, 2),
                         "ma20": round(_ma20, 2) if _ma20 else None,
                         "ma50": round(_ma50, 2) if _ma50 else None,
                         "ma200": round(_ma200, 2) if _ma200 else None,
                         "hi20_gap": round((price / _hi20 - 1) * 100, 2) if _hi20 else None,
                         "above_ma50": (price > _ma50) if _ma50 else None,
                         "above_ma200": (price > _ma200) if _ma200 else None}
            # ── 주봉 국면 (2026-11-12) — 지수도 주봉으로 중기 흐름을 본다 ──
            try:
                _lp = prices if len(prices) >= 250 else (fetch_long_closes(t) or prices)
                _w = weekly_bb(_lp) if _lp else None
                if _w:
                    ctx[name].update({"w_bb_pos": _w["pos"], "w_bb_lower": _w["lower"],
                                      "w_bb_upper": _w["upper"], "w_ma12w": _w["ma12w"],
                                      "w_ext12w": _w["ext12w"]})
            except Exception as _e:
                _soft("주봉 국면", _e)

        else:
            ctx[name] = {"price": None, "5d": None, "20d": None, "ma50": None}
        time.sleep(0.2)
    return ctx

def _scan_one(ticker):
    '''Scan a single ticker, returns dict or None.'''
    P = params()
    prices = fetch_chart(ticker)
    if not prices or len(prices) < 50:
        return None
    _PEER_PRICES[ticker] = prices          # 피어 비교용 수집(점수 게이트와 무관)
    rsi = calc_rsi(prices)
    ma20 = calc_ma(prices, 20)
    ma50 = calc_ma(prices, 50)
    atr = calc_atr(prices)
    if rsi is None or ma20 is None or ma50 is None:
        return None
    lscore = score_long(prices, rsi, ma20, ma50, atr)
    raw_lscore = lscore                      # 순수 기술점수 — 사이징 기준 (보너스 제외)
    _tax0 = resolve_taxonomy(ticker)
    _PEER_TAX[ticker] = (_tax0.get("sector"), _tax0.get("industry"))
    _ch = character_of(ticker, _tax0.get("sector"), _tax0.get("industry"), prices=prices)
    # 특성 가산: 섹터와 따로 노는 종목(독립형·역상관형)은 분산 가치가 있다 (AI 노브 char_bonus)
    try:
        _cb = max(0.0, min(2.0, float(P.get("char_bonus", 1.0))))
    except (TypeError, ValueError):
        _cb = 1.0
    if _ch and _ch.get("label") in ("독립형", "역상관형") and _cb > 0:
        lscore += int(round(_cb))
    _tax = _tax0
    _rel20 = None
    if len(prices) >= 21:
        _rel20 = round((prices[-1] - prices[-21]) / prices[-21] * 100 - (_BENCH_20D or 0.0), 2)
    # ── 코어 트랙 1차 판정 (2026-11-12) — 네트워크 없음(주봉 BB·60/200일선·상대강도만) ──
    _core_pre = None
    try:
        # 값싼 사전 필터: 최근 20일 눌림이 없으면 주봉 하단도 없다 (2년 fetch 생략)
        _pull = ((prices[-1] / prices[-21] - 1) * 100) if len(prices) >= 21 else 0.0
        if P.get("core_track", True) and _pull <= -1.5:
            _core_pre = core_signal(ticker, prices, _tax0, P, rel20=_rel20, check_quality=False)
    except Exception as _e:
        _soft("코어 판정", _e)
    # 후보 스크린: 점수 미달이어도 코어 판정을 통과하면 살린다 (주봉 눌림은 일봉 점수표 밖)
    if lscore < P.get("min_candidate_score", 4) and not (_core_pre or {}).get("ok"):
        return None
    # 프리마켓/애프터마켓이면 라이브 가격으로 진입가 결정 (지표는 일봉 유지)
    if _is_premarket_or_afterhours():
        live = fetch_live_price(ticker)
        ref_price = live if live is not None else prices[-1]
    else:
        ref_price = prices[-1]
    price = round(ref_price, 2)
    if price < P.get("price_min", 2.0):
        return None
    # 퀄리티 스크린 (캐시 히트가 대부분 — 첫 실행만 네트워크)
    _q = None
    if quality_report is not None and _tax.get("instrument") != "ETF":
        try:
            _q = quality_report(ticker, sector=_tax["sector"])
        except Exception:
            _q = None
    # 코어 판정 최종 (퀄리티 포함) — 퀄리티 미달로 뒤집히면 점수 미달 후보는 탈락
    _core = _core_pre
    if (_core_pre or {}).get("ok"):
        try:
            _core = core_signal(ticker, prices, _tax, P, quality=_q, rel20=_rel20)
        except Exception as _e:
            _soft("코어 판정(품질)", _e)
    if not (_core or {}).get("ok") and lscore < P.get("min_candidate_score", 4):
        return None
    return {
        "ticker": ticker, "sector": _tax["sector"], "industry": _tax["industry"],
        "price": price, "rsi": round(rsi, 1),
        "ma20": round(ma20, 2), "ma50": round(ma50, 2),
        "side": "LONG", "score": lscore,
        "base_score": raw_lscore,          # 순수 기술점수 (0~8) — 만점 기준
        "bonus": ({"특성": int(round(_cb))} if (_ch and _ch.get("label") in ("독립형", "역상관형") and _cb > 0) else {}),
        "dist_ma20": round(abs(prices[-1]-ma20)/prices[-1]*100, 2),
        "atr_pct": round(atr/prices[-1]*100, 2) if atr else 0,
        "rel_20d": _rel20,
        "instrument": _tax.get("instrument") or "STOCK",
        "quality": None if not _q else {"score": _q.get("score"), "measured": _q.get("measured")},
        "raw_score": raw_lscore,
        "character": _ch,
        "core": _core,
    }

def _bump(c, key, val):
    """후보 점수 가산 + 내역 기록 (표시용). score = base_score + Σbonus 불변식 유지."""
    try:
        b = c.setdefault("bonus", {})
        b[key] = round(float(b.get(key, 0)) + float(val), 2)
        c["score"] = round(float(c.get("score", 0)) + float(val), 2)
    except Exception:
        c["score"] = c.get("score", 0) + val


def scan_tickers(tickers, is_full=False):
    _PEER_PRICES.clear()
    '''Parallel scan using ThreadPoolExecutor.'''
    results = []
    workers = 12 if is_full else 6
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(_scan_one, t): t for t in tickers}
        for future in as_completed(futures):
            try:
                res = future.result(timeout=15)
                if res:
                    results.append(res)
            except Exception as _e:
                _soft("스캔 실패:" + str(futures.get(future, "?")), _e)
    try:
        if _char_mod is not None:
            _char_mod.flush()          # 틱당 1회 저장 (종목마다 저장하던 레이스 제거)
    except Exception:
        pass
    return results


def thesis_drift(pos):
    """thesis-drift 경량판: 진입 시점 사실값 vs 현재 사실값.

    반환 status ∈ {Unchanged, Weakened, Improved, 기준선 없음, 데이터 없음}
    가격 변동만으로는 Weakened가 되지 않는다(스킬 원칙).
    """
    th = pos.get("thesis") or {}
    if not th:
        return {"status": "기준선 없음", "reasons": ["thesis 미기록(구버전 진입) — 소급 생성하지 않음"]}
    prices = fetch_chart(pos["ticker"])
    if not prices or len(prices) < 50:
        return {"status": "데이터 없음", "reasons": []}
    rsi = calc_rsi(prices)
    ma20 = calc_ma(prices, 20)
    ma50 = calc_ma(prices, 50)
    atr = calc_atr(prices)
    if rsi is None or ma20 is None or ma50 is None:
        return {"status": "데이터 없음", "reasons": []}
    now_score = score_long(prices, rsi, ma20, ma50, atr)
    now_rel = None
    if len(prices) >= 21:
        now_rel = round((prices[-1] - prices[-21]) / prices[-21] * 100 - (_BENCH_20D or 0.0), 2)
    now_q = None
    if quality_report is not None:
        try:
            now_q = quality_report(pos["ticker"], sector=pos.get("sector")).get("score")
        except Exception:
            now_q = None

    e_score, e_rel, e_q = th.get("entry_score"), th.get("entry_rel_20d"), th.get("entry_quality")
    weak, strong = [], []
    if e_score is not None and now_score <= e_score - 2:
        weak.append(f"기술점수 {e_score}→{now_score}")
    elif e_score is not None and now_score >= e_score + 2:
        strong.append(f"기술점수 {e_score}→{now_score}")
    if e_rel is not None and now_rel is not None:
        if e_rel > 0 and now_rel < 0:
            weak.append(f"상대강도 {e_rel:+.1f}%p→{now_rel:+.1f}%p (추세 반전)")
        elif e_rel < 0 and now_rel > 0:
            strong.append(f"상대강도 {e_rel:+.1f}%p→{now_rel:+.1f}%p")
    if e_q is not None and now_q is not None and now_q != e_q:
        (weak if now_q < e_q else strong).append(f"퀄리티 {e_q}→{now_q}/7")
    cur = pos.get("current_price") or prices[-1]
    if pos.get("stop_price"):
        _eff = effective_stop(pos, ai_pos_tuning(pos["ticker"])[0])
        dist_stop = (cur - _eff) / cur * 100 if cur else 0
        if dist_stop < 2.0:
            weak.append(f"스톱까지 {dist_stop:.1f}%")

    if weak:
        return {"status": "Weakened", "reasons": weak}
    if strong:
        return {"status": "Improved", "reasons": strong}
    return {"status": "Unchanged", "reasons": []}


def ai_apply_exits(portfolio, today, max_exits=3):
    """AI 배분 지시(alloc.exit_tickers)에 따른 청산. 하루 최대 max_exits건, long_term 제외.

    2026-10-01 도입 — 배분 권한을 LLM에 넘기면서, '섹터 전환'을 실제로 집행할 수단이 필요해졌다.
    봇의 기계적 청산(스톱·목표·시간)과 별개로 AI가 지정한 종목만 닫는다. 근거는 판단문에 남는다.
    """
    alloc = load_ai_alloc()
    want = {str(t).upper() for t in (alloc.get("exit_tickers") or [])}
    if not want:
        return []
    # ── 신중 게이트 (2026-10-13) ─────────────────────────────────────────
    # 실측: AI 섹터전환 청산 18건 -$1,374(건당 -$76) vs 목표 도달 8건 +$9,503(건당 +$1,188)
    # → 목표 근처에서 잘라먹는 구조. 전부 AI가 조정 가능한 노브, 기본값만 신중하게 뒀다.
    def _num(key, default, lo, hi):
        try:
            return max(lo, min(hi, float(alloc.get(key, default))))
        except (TypeError, ValueError):
            return default
    _min_hold = int(_num("exit_min_hold_days", 5, 0, 30))          # 기본 1 → 5일
    _min_pnl = _num("rotate_min_pnl", 0.0, -10.0, 10.0)           # 본전 이상일 때만 교체 청산
    _near_tgt = _num("rotate_near_target_pct", 5.0, 0.0, 20.0)    # 목표 임박이면 보류
    _need_full = bool(alloc.get("rotate_require_full", True))     # 여유 슬롯 있으면 보류
    try:
        _maxpos = int(params().get("max_positions", MAX_POSITIONS))
    except (TypeError, ValueError):
        _maxpos = MAX_POSITIONS
    # 슬롯 판정은 '실제 보유 수' 기준 — long_term(및 코어)도 슬롯을 차지한다.
    # (2026-11-16 수정: long_term을 빼고 세던 버그로 10/10 만석인데도 '여유 4개'로 오판 →
    #  AI 청산 지시가 1개월간 100% 보류됐다. 코어 트랙 진입 자리가 안 생기던 원인.)
    _book = len(portfolio["positions"])
    _full = _book >= _maxpos
    closed, keep, held_back = [], [], []
    for pos in portfolio["positions"]:
        if len(closed) >= max_exits or pos.get("long_term") or pos["ticker"].upper() not in want:
            keep.append(pos)
            continue
        prices = fetch_chart(pos["ticker"])
        if not prices:
            keep.append(pos)
            continue
        if _is_premarket_or_afterhours():
            live = fetch_live_price(pos["ticker"])
            cur = live if live is not None else prices[-1]
        else:
            cur = prices[-1]
        days_held = (datetime.datetime.strptime(today, "%Y-%m-%d") - datetime.datetime.strptime(pos["date"], "%Y-%m-%d")).days
        _pnl_pct = (cur / pos["entry_price"] - 1) * 100 if pos.get("entry_price") else 0.0
        _tgt = pos.get("target_price")
        _defer = None
        if days_held < _min_hold:
            _defer = f"보유 {days_held}일 < 최소 {_min_hold}일"
        elif _pnl_pct < _min_pnl:
            _defer = f"손실 {_pnl_pct:+.1f}% (교체 청산은 {_min_pnl:+g}% 이상일 때만)"
        elif _tgt and _near_tgt > 0 and cur >= float(_tgt) * (1 - _near_tgt / 100.0):
            _defer = f"목표 임박 (현재가 ${cur:.2f} · 목표 ${float(_tgt):.2f} · {_near_tgt:g}% 이내)"
        elif _need_full and not _full:
            _defer = f"여유 슬롯 {_maxpos - _book}개 — 매도 없이 신규 진입 가능(교체 불필요)"
        if _defer:
            pos["_exit_hold"] = f"AI 청산 보류 — {_defer}"
            held_back.append(f"{pos['ticker']}({_defer.split(' ')[0]})")
            keep.append(pos)
            continue
        _fill = _slip(cur, False, slip_bps_for(pos["ticker"]))   # 유동성 구간별 매도 슬리피지
        pnl = (_fill - pos["entry_price"]) * pos["shares"]
        closed.append({**pos, "exit_price": _fill, "exit_date": today,
                       "pnl": round(pnl, 2), "days_held": days_held,
                       "exit_reason": "AI 배분 청산 (섹터 전환 지시)"})
        portfolio["cash"] += pos["shares"] * _fill
    portfolio["positions"] = keep
    portfolio["history"].extend(closed)
    if held_back:
        print(f"[AI 청산 보류 {len(held_back)}건] " + " · ".join(held_back)
              + f"  (게이트: 최소보유 {_min_hold}일 · 본전 {_min_pnl:+g}% · 목표임박 {_near_tgt:g}% · 슬롯조건 {'on' if _need_full else 'off'})")
    return closed


def update_positions(portfolio, today):
    """Check stops and targets. Return list of closed positions."""
    closed = []
    remaining = []
    for pos in portfolio["positions"]:
        prices = fetch_chart(pos["ticker"])
        if not prices:
            remaining.append(pos)
            continue
        # 프리마켓/애프터마켓이면 라이브 가격으로 스톱/목표 체크
        if _is_premarket_or_afterhours():
            live = fetch_live_price(pos["ticker"])
            current = live if live is not None else prices[-1]
        else:
            current = prices[-1]
        days_held = (datetime.datetime.strptime(today, "%Y-%m-%d") - datetime.datetime.strptime(pos["date"], "%Y-%m-%d")).days
        exit_reason = None
        _sa, _hd = ai_pos_tuning(pos["ticker"])          # AI 종목별 조정
        _stop = effective_stop(pos, _sa)
        _P = params()
        # ── 트레일링 스톱 (가격 기반 청산 — 시간초과 대체) ──
        try:
            _act = float(_P.get("trail_activate_pct", 6.0))
            _gap = float(_P.get("trail_gap_pct", 8.0))
        except (TypeError, ValueError):
            _act, _gap = 6.0, 8.0
        _pk = max(float(pos.get("peak_price") or pos["entry_price"]), float(current))
        pos["peak_price"] = round(_pk, 2)
        _peak_ret = (_pk / pos["entry_price"] - 1) * 100
        _trail_px = round(_pk * (1 - _gap / 100.0), 2) if (_gap > 0 and _peak_ret >= _act) else None
        _bs = _P.get("time_exit_backstop_days", 120)
        _hold = _hd if _hd is not None else _bs
        if current <= _stop:
            _adj_note = "" if abs(_sa - 1.0) < 1e-9 else f" · AI스톱×{_sa:g}"
            exit_reason = f"스톱 이탈 (${current:.2f} ≤ ${_stop:.2f}{_adj_note})"
        elif current >= pos["target_price"]:
            exit_reason = f"목표 도달 (${current:.2f} ≥ ${pos['target_price']:.2f})"
        elif _trail_px is not None and current <= _trail_px:
            exit_reason = (f"트레일 이탈 (${current:.2f} ≤ ${_trail_px:.2f}"
                           f" · 고점 ${_pk:.2f} {_peak_ret:+.1f}%에서 -{_gap:g}%)")
        elif days_held >= _hold and not pos.get("long_term"):
            _h_note = "" if _hd is None else " · AI지정"
            exit_reason = f"시간 백스톱 ({days_held}일 보유 ≥ {_hold}일{_h_note})"
        
        if exit_reason:
            _fill = _slip(current, False, slip_bps_for(pos["ticker"]))   # 유동성 구간별 매도 슬리피지
            pnl = (_fill - pos["entry_price"]) * pos["shares"]
            closed.append({**pos, "exit_price": _fill, "exit_date": today, "pnl": round(pnl, 2), "exit_reason": exit_reason})
            portfolio["cash"] += pos["shares"] * _fill
        else:
            pos["current_price"] = round(current, 2)
            pos["days_held"] = days_held
            pos["unrealized"] = round((current - pos["entry_price"]) * pos["shares"], 2)
            remaining.append(pos)
    portfolio["positions"] = remaining
    portfolio["history"].extend(closed)
    return closed

def process_dip_orders(portfolio, watchlist, today):
    """대기 중인 눌림 지정가 주문 점검 — 지정가 이하로 오면 체결, 만료/논지훼손은 취소.

    체결 후보 dict에 `_fill_limit`을 세팅해 반환한다(enter_positions가 지정가로 체결 처리).
    """
    P = params()
    if not bool(P.get("dip_wait", True)):
        portfolio["pending"] = []
        return []
    try:
        ttl = max(0, int(P.get("dip_ttl_days", 3)))
    except (TypeError, ValueError):
        ttl = 3
    try:
        gate = float(P.get("score_min", 5))
    except (TypeError, ValueError):
        gate = 5.0
    held = {p["ticker"] for p in portfolio.get("positions") or []}
    by_t = {w["ticker"]: w for w in (watchlist or [])}
    keep, fill, dropped = [], [], []
    for o in (portfolio.get("pending") or []):
        tk = o.get("ticker")
        if tk in held:
            dropped.append((tk, "이미 보유")); continue
        w = by_t.get(tk)
        if not w or float(w.get("score", 0) or 0) < gate:
            dropped.append((tk, "점수 미달/후보 소멸")); continue
        try:
            age = (datetime.datetime.strptime(today, "%Y-%m-%d")
                   - datetime.datetime.strptime(o.get("created") or today, "%Y-%m-%d")).days
        except Exception:
            age = 0
        if age > ttl:
            dropped.append((tk, f"만료 {age}일")); continue
        px = w.get("price")
        if px is not None and float(px) <= float(o.get("limit") or 0):
            w["_fill_limit"] = float(o["limit"])      # 지정가 체결
            fill.append(w)
        else:
            keep.append(o)
    portfolio["pending"] = keep[:int(P.get("dip_max_pending", 8))]
    if dropped:
        print("[눌림 취소] " + " · ".join(f"{t}({r})" for t, r in dropped))
    for w in fill:
        print(f"[눌림 체결] {w['ticker']} 현재 ${w.get('price')} ≤ 지정가 ${w.get('_fill_limit')}")
    return fill


def enter_positions(portfolio, candidates, today, aggression=0.5, max_new_override=None):
    """시장 상황(aggression) + 학습 파라미터에 따라 현금 뱃스, 진입 개수, 포지션 크기를 유동적으로 조절."""
    P = params()
    entered = []
    sector_counts = {}
    industry_counts = {}
    cap_counts = {"large": 0, "mid": 0, "small": 0}
    for p in portfolio["positions"]:
        sector_counts[p["sector"]] = sector_counts.get(p["sector"], 0) + 1
        _ind = p.get("industry") or "Unknown"
        industry_counts[_ind] = industry_counts.get(_ind, 0) + 1
        tier = CAP_TIER.get(p["ticker"], "large")
        cap_counts[tier] = cap_counts.get(tier, 0) + 1
    
    # ─── 유동적 매다러 계산 ───
    # ─── 배분 규칙 (2026-10-01: 하드코딩 제한 제거 → AI 파라미터가 결정) ───
    # 과거엔 sector_limit 2~3 / min_mid·min_small 1(강제 캡티어 혼합)이 상수였다. 이제 LLM이
    # 국면(브레드스·주도 섹터)을 보고 직접 정한다. 미지정 시 아래 보수적 기본값.
    _mcp = P.get("min_cash_pct")
    if _mcp is None:
        min_cash = SEED * (0.15 + (1.0 - aggression) * 0.35)   # 공격도 기반 (15%~50%)
    else:
        try:
            min_cash = SEED * max(0.0, min(0.9, float(_mcp)))
        except (TypeError, ValueError):
            min_cash = SEED * (0.15 + (1.0 - aggression) * 0.35)
    # 틱당 신규 진입 수 — AI 지정값 우선, 없으면 공격도 규칙
    _mn = P.get("max_new_per_tick")
    if _mn is None:
        max_new = max(4, int(4 + aggression * 6))             # 공격도 기반 4~10개
    else:
        try:
            max_new = max(1, int(_mn))
        except (TypeError, ValueError):
            max_new = max(4, int(4 + aggression * 6))
    # 최소 포지션 크기 (AI 지정) — 이보다 작으면 건너뜀
    try:
        min_size = float(P.get("min_position_size", 3000))
    except (TypeError, ValueError):
        min_size = 3000.0
    try:
        sector_limit = max(1, int(P.get("sector_limit", 3)))
    except (TypeError, ValueError):
        sector_limit = 3
    try:
        max_positions = max(1, int(P.get("max_positions", MAX_POSITIONS)))
    except (TypeError, ValueError):
        max_positions = MAX_POSITIONS
    try:
        industry_limit = max(1, int(P.get("industry_limit", 2)))
    except (TypeError, ValueError):
        industry_limit = 2
    try:
        quality_min = max(0, min(7, int(P.get("quality_min", 0) or 0)))
    except (TypeError, ValueError):
        quality_min = 0
    # 흐름 트랙(펀더멘털 미달 모멘텀) 포지션 크기 배수 — AI 조정 가능
    try:
        flow_size_mult = max(0.1, min(1.5, float(P.get("flow_size_mult", 0.6))))
    except (TypeError, ValueError):
        flow_size_mult = 0.6
    try:
        min_mid = max(0, int(P.get("cap_min_mid", 0)))
        min_small = max(0, int(P.get("cap_min_small", 0)))
    except (TypeError, ValueError):
        min_mid = min_small = 0
    # ── 실전 기준 (2026-10-13 sp: "실제 돈으로 매매하는 것처럼 신중하게") ──
    def _pnum(key, default, lo, hi):
        try:
            return max(lo, min(hi, float(P.get(key, default))))
        except (TypeError, ValueError):
            return default
    _slip_bps = _pnum("slippage_bps", 5.0, 0.0, 200.0)
    _risk_pct = _pnum("risk_per_trade_pct", 1.0, 0.1, 5.0)
    _maxpos_pct = _pnum("max_position_pct", 15.0, 1.0, 50.0)
    _min_dv = _pnum("min_dollar_vol_m", 20.0, 0.0, 5000.0)
    if max_new_override is not None:          # 눌림 체결분과 신규분의 틱 예산 분배
        try:
            max_new = max(1, int(max_new_override))
        except (TypeError, ValueError):
            pass
    # 눌림 대기(지정가) 설정
    _dip_wait = bool(P.get("dip_wait", True))
    _dip_ext = _pnum("dip_ext_pct", 4.0, 0.0, 50.0)
    _dip_hot = _pnum("dip_hot_rsi", 70.0, 50.0, 100.0)
    _dip_pad = _pnum("dip_limit_pad_pct", 1.0, 0.0, 10.0)
    try:
        _dip_maxp = max(1, int(P.get("dip_max_pending", 8)))
    except (TypeError, ValueError):
        _dip_maxp = 8
    _equity = portfolio["cash"] + sum(p["shares"] * p.get("current_price", p["entry_price"])
                                      for p in portfolio["positions"])
    
    # Split candidates by tier and sort each by score desc
    by_tier = {"large": [], "mid": [], "small": []}
    for c in candidates:
        tier = CAP_TIER.get(c["ticker"], "large")
        by_tier[tier].append(c)
    for tier in by_tier:
        by_tier[tier].sort(key=lambda x: x["score"], reverse=True)
    
    # ─── 선택: 점수 우선 + 캡티어 최소 보장 (2026-10-01 수정) ───
    # 기존엔 '언더대표 tier'를 먼저 고르고 그 안에서 최고점을 뽑아서, 대형주가 점수 1위여도
    # mid/small이 채워질 때까지 계속 밀렸다(대형 기술주 진입 불가). 이제 점수가 지배하고,
    # 캡티어는 '최소 mid 1 · small 1' 보장용 +0.5 부스트로만 개입한다.
    TIER_ORDER = ["large", "mid", "small"]

    def pick_next():
        """점수 내림차순으로 첫 '채택 가능한' 후보를 반환 (최소 캡티어는 부스트로 보장)."""
        merged = []
        for tier in TIER_ORDER:
            boost = 0.0
            current = cap_counts.get(tier, 0)
            if tier == "mid" and current < min_mid:
                boost = 0.5
            elif tier == "small" and current < min_small:
                boost = 0.5
            for c in by_tier[tier]:
                merged.append((c["score"] + boost, tier, c))
        merged.sort(key=lambda x: -x[0])
        for _, tier, c in merged:
            if c["ticker"] in skipped:        # 이미 진입 불가로 판정된 후보
                continue
            sec = c["sector"]
            if sector_counts.get(sec, 0) >= sector_limit:
                continue
            _ind = c.get("industry") or "Unknown"
            if _ind != "Unknown" and industry_counts.get(_ind, 0) >= industry_limit:
                continue
            # 퀄리티 게이트 (0=off). 측정 불가(measured 0)면 통과시킨다 — 데이터 부재로 배제하지 않음
            if quality_min > 0:
                _q = c.get("quality") or {}
                if (_q.get("measured") or 0) > 0 and (_q.get("score") or 0) < quality_min:
                    continue
            if any(p["ticker"] == c["ticker"] for p in portfolio["positions"]):
                continue
            if any(e["ticker"] == c["ticker"] for e in entered):
                continue
            return c
        return None
    
    # 진입 불가로 판정된 후보는 다시 뽑지 않는다.
    # 2026-10-05 사고: 현금이 현금하한(min_cash) 미만이면 size가 음수 → `continue`가
    # 같은 후보를 무한 재선택 → 94% CPU 스핀 → swing_ai.js 600s 타임아웃 → 리포트 통째 유실.
    skipped = set()
    _guard = 0
    while len(entered) < max_new and len(portfolio["positions"]) + len(entered) < max_positions:
        _guard += 1
        if _guard > 500:                     # 하드 가드 (정상 종료는 슬롯/후보 소진)
            break
        c = pick_next()
        if not c:
            break

        # 유동성 가드 — 실제 돈은 거래대금이 얇은 종목에서 못 빠져나온다
        if _min_dv > 0:
            _dv = fetch_dollar_vol_m(c["ticker"])
            if _dv is not None and _dv < _min_dv:
                skipped.add(c["ticker"])
                continue
        
        # ── 눌림 대기(지정가) — 과열 확장주는 고점 추격 대신 MA20까지 기다린다 ──
        # 코어 후보는 이미 주봉 눌림이라 대기 대상이 아니다 (즉시 매수)
        if _dip_wait and not (c.get("core") or {}).get("ok"):
            try:
                _ma20 = float(c.get("ma20") or 0)
                _px = float(c.get("price") or 0)
                _rsi_c = c.get("rsi")
                if _ma20 > 0 and _px > 0 and _rsi_c is not None:
                    _ext = (_px / _ma20 - 1) * 100
                    if _ext > _dip_ext and float(_rsi_c) >= _dip_hot:
                        _lim = round(_ma20 * (1 + _dip_pad / 100.0), 2)
                        _pad_list = portfolio.setdefault("pending", [])
                        if len(_pad_list) < _dip_maxp and not any(
                                o.get("ticker") == c["ticker"] for o in _pad_list):
                            _pad_list.append({"ticker": c["ticker"], "limit": _lim,
                                              "created": today, "score": c.get("score"),
                                              "sector": c.get("sector"), "industry": c.get("industry"),
                                              "why": f"MA20 +{_ext:.1f}%·RSI {float(_rsi_c):.0f} → MA20 ${_lim} 대기"})
                            print(f"[눌림 대기] {c['ticker']} ${_px:,.2f} (MA20 +{_ext:.1f}%·RSI {float(_rsi_c):.0f}) → 지정가 ${_lim}")
                        skipped.add(c["ticker"])
                        continue
            except Exception as _e:
                _soft("눌림 대기 판정", _e)

        sec = c["sector"]
        tier = CAP_TIER.get(c["ticker"], "large")

        # 코어 트랙 보유 상한 — 코어는 스윙 슬롯과 별도 정책(장기보유)으로 관리한다
        if bool((c.get("core") or {}).get("ok")):
            try:
                _core_cap = max(0, int(P.get("core_max_positions", 3) or 3))
            except (TypeError, ValueError):
                _core_cap = 3
            _core_now = sum(1 for p in portfolio["positions"] if p.get("lane") == "core")
            if _core_now >= _core_cap:
                skipped.add(c["ticker"])
                continue
        
        # ─── Position size (학습 배수 반영) ───
        base = DEFAULT_BASE_POSITION * (0.3 + aggression * 0.8) * P.get("base_position_mult", 1.0)  # $3K ~ $11K × 배수
        # Score bonus
        _qs = c.get("raw_score", c["score"])     # 배분 틸트 제외한 원점수로 사이즈 보너스 계산
        if _qs >= 8: base += 6_000
        elif _qs >= 7: base += 3_000
        elif _qs <= 4: base *= 0.6
        
        # Cap tier sizing
        tier_mult = {"large": 1.0, "mid": 0.75, "small": 0.55}[tier]
        size = base * tier_mult
        if c.get("flow_track"):
            size *= flow_size_mult      # 흐름 트랙은 기본 0.6배 (펀더멘털 미달)
        # ── 코어 트랙 (2026-11-12) — 장기보유·무손절 철학: 사이즈는 줄이고 시간을 준다 ──
        _is_core = bool((c.get("core") or {}).get("ok"))
        if _is_core:
            try:
                _cm = max(0.1, min(1.5, float(P.get("core_size_mult", 0.7))))
            except (TypeError, ValueError):
                _cm = 0.7
            size *= _cm

        
        # Dynamic stop / target (사이즈 캡에 필요하므로 먼저 계산)
        base_stop = {"large": 0.05, "mid": 0.07, "small": 0.10}[tier]
        base_tgt = {"large": 0.10, "mid": 0.12, "small": 0.15}[tier]
        stop_pct = base_stop * (0.8 + aggression * 0.5) * P.get("stop_mult", 1.0)   # 0.8x ~ 1.3x × 학습배수
        tgt_pct = base_tgt * (0.8 + aggression * 0.6) * P.get("target_mult", 1.0)    # 0.8x ~ 1.4x × 학습배수
        if _is_core:
            # 코어는 스윙 스톱이 아니라 '재난 스톱' + 큰 목표 (sp: "어지간하면 손절 안 하고 기다린다")
            stop_pct = _pnum("core_catastrophe_stop_pct", 15.0, 5.0, 40.0) / 100.0
            tgt_pct = base_tgt * (0.8 + aggression * 0.6) * P.get("target_mult", 1.0) \
                * _pnum("core_target_mult", 2.0, 0.5, 5.0)


        # 리스크 기반 사이징 (실전 원칙): 손절 시 잃는 금액 ≤ 자산의 risk_per_trade_pct
        _sp_frac = max(0.005, float(stop_pct))
        _risk_cap = _equity * (_risk_pct / 100.0) / _sp_frac      # 손절폭이 넓을수록 사이즈 축소
        _wt_cap = _equity * (_maxpos_pct / 100.0)                 # 단일 종목 최대 비중
        _capped = min(size, _risk_cap, _wt_cap)
        if _capped < size - 0.5:
            _why = "리스크" if _risk_cap <= _wt_cap else "비중"
            print(f"[실전 사이징] {c['ticker']} ${size:,.0f} → ${_capped:,.0f} ({_why} 캡)")
        size = _capped

        # Enforce dynamic minimum cash
        if portfolio["cash"] - size < min_cash:
            size = portfolio["cash"] - min_cash

        # ── 실적 이벤트 절반 규칙 (2026-11-12, sp: "갭 리스크는 절반만") ──
        try:
            _ehd = int(P.get("event_half_days", 5) or 0)
            if _ehd > 0 and size > 0:
                _ev = earnings_in_days(c["ticker"])
                if _ev is not None and 0 <= _ev <= _ehd:
                    _em = _pnum("event_half_mult", 0.5, 0.1, 1.0)
                    size *= _em
                    print(f"[실적 절반] {c['ticker']} D-{_ev} → 사이즈 ×{_em:g}")
        except Exception as _e:
            _soft("실적 절반", _e)

        if size < min_size:
            skipped.add(c["ticker"])          # 사이즈 미달 → 재선택 금지
            continue

        # 눌림 지정가 체결분은 지정가로 체결(갭 하락 시 더 유리할 수 있으나 보수적으로 지정가 사용)
        _base_px = float(c.get("_fill_limit") or c["price"])
        entry = _slip(_base_px, True, slip_bps_for(c["ticker"]))   # 유동성 구간별 슬리피지
        shares = math.floor(size / entry)
        if shares < 1:
            skipped.add(c["ticker"])          # 1주도 못 사면 재선택 금지
            continue
        
        stop = round(entry * (1 - stop_pct), 2)
        target = round(entry * (1 + tgt_pct), 2)
        
        _q = c.get("quality") or {}
        _rel = c.get("rel_20d")
        pos = {
            "ticker": c["ticker"], "sector": sec, "industry": c.get("industry"), "side": c["side"],
            "cap_tier": tier, "entry_price": entry, "shares": shares, "date": today,
            "stop_price": stop, "target_price": target,
            "current_price": entry, "days_held": 0, "unrealized": 0.0,
            "quality": None if not _q else _q.get("score"),
            # thesis-tracker: 왜 샀고 어떤 조건이면 파는지 — 청산·주간 리뷰가 이 기록을 검증한다
            "thesis": {
                "date": today,
                "why": (f"기술 {c.get('raw_score', c['score'])}/8"
                        + (f"+{c['score'] - c.get('raw_score', c['score']):g}" if c['score'] != c.get('raw_score', c['score']) else "")
                        + f" · RSI {c['rsi']} · MA20>MA50 "
                        f"· 상대강도 {_rel if _rel is not None else '?'}%p "
                        f"· {sec}/{c.get('industry') or '?'} · 퀄리티 {_q.get('score','?')}/{_q.get('measured','?')}"),
                "quality": _q.get("score"),
                # thesis-drift 기준선: 진입 시점 '사실값'. 가격이 아니라 이 값들이 변해야 논문 변화다.
                # 드리프트 비교는 틸트 제외한 원점수로 (틸트는 매일 바뀌는 배분값이라 기준선이 못 됨)
                "entry_score": c.get("raw_score", c["score"]),
                "entry_rel_20d": _rel,
                "entry_quality": _q.get("score"),
                "entry_tilted": bool(c.get("score", 0) != c.get("raw_score", c.get("score"))),
                "invalidation": f"스톱 ${stop} 이탈 / 목표 ${target} 도달 / 업종 틸트 소멸",
            },
        }
        if _is_core:
            _cs = c.get("core") or {}
            pos["lane"] = "core"
            pos["long_term"] = True
            pos["long_term_since"] = today
            pos["core"] = {"w_bb_pos": _cs.get("w_bb_pos"), "w_bb_lower": _cs.get("w_bb_lower"),
                           "ext_ma60": _cs.get("ext_ma60"), "rel_20d": _cs.get("rel_20d"),
                           "entry_atr_pct": c.get("atr_pct")}
            pos["thesis"]["lane"] = "core"
            pos["thesis"]["why"] = (f"코어(주봉 눌림) · 주봉BB {_cs.get('w_bb_pos')}% "
                                    f"· 60일선 {_cs.get('ext_ma60')}% "
                                    f"· 지수대비 {_cs.get('rel_20d')}%p "
                                    f"· {sec} · 퀄리티 {(c.get('quality') or {}).get('score', '?')}")
            pos["thesis"]["invalidation"] = (f"재난 스톱 ${stop}(-{stop_pct*100:.0f}%) · 200일선 이탈 "
                                             f"· 논문 훼손(퀄리티·상대강도 붕괴)")
        portfolio["positions"].append(pos)
        portfolio["cash"] -= shares * entry

        sector_counts[sec] = sector_counts.get(sec, 0) + 1
        _ia = c.get("industry") or "Unknown"
        industry_counts[_ia] = industry_counts.get(_ia, 0) + 1
        cap_counts[tier] = cap_counts.get(tier, 0) + 1
        entered.append(pos)
    return entered

def _refresh_position_price(p, today):
    """포지션 현재가/미실현/보유일수 갱신 (메모리 상에서만 — 저장은 호출측 판단)."""
    prices = fetch_chart(p["ticker"])
    if prices:
        # 프리마켓/애프터마켓이면 라이브 가격 반영
        if _is_premarket_or_afterhours():
            live = fetch_live_price(p["ticker"])
            cur = live if live is not None else prices[-1]
        else:
            cur = prices[-1]
        p["current_price"] = round(cur, 2)
        p["unrealized"] = round((cur - p["entry_price"]) * p["shares"], 2)
        p["days_held"] = (datetime.datetime.strptime(today, "%Y-%m-%d") - datetime.datetime.strptime(p["date"], "%Y-%m-%d")).days
    return p

def portfolio_summary(portfolio):
    invested = sum(p["shares"] * p.get("current_price", p["entry_price"]) for p in portfolio["positions"])
    total_unrealized = sum(p.get("unrealized", 0) for p in portfolio["positions"])
    realized = sum(h.get("pnl", 0) for h in portfolio["history"])
    total_value = portfolio["cash"] + invested
    total_return = total_value - SEED
    spy_return_pct = 0.0
    spy_baseline = portfolio.get("spy_baseline_price")
    if spy_baseline:
        spy_current = portfolio.get("spy_current_price", spy_baseline)
        spy_return_pct = round((spy_current - spy_baseline) / spy_baseline * 100, 2)
    nasdaq_return_pct = 0.0
    nasdaq_baseline = portfolio.get("nasdaq_baseline_price")
    if nasdaq_baseline:
        nasdaq_current = portfolio.get("nasdaq_current_price", nasdaq_baseline)
        nasdaq_return_pct = round((nasdaq_current - nasdaq_baseline) / nasdaq_baseline * 100, 2)
    dia_return_pct = 0.0
    dia_baseline = portfolio.get("dia_baseline_price")
    if dia_baseline:
        dia_current = portfolio.get("dia_current_price", dia_baseline)
        dia_return_pct = round((dia_current - dia_baseline) / dia_baseline * 100, 2)
    iwm_return_pct = 0.0
    iwm_baseline = portfolio.get("iwm_baseline_price")
    if iwm_baseline:
        iwm_current = portfolio.get("iwm_current_price", iwm_baseline)
        iwm_return_pct = round((iwm_current - iwm_baseline) / iwm_baseline * 100, 2)
    return {
        "cash": round(portfolio["cash"], 2),
        "invested": round(invested, 2),
        "total_value": round(total_value, 2),
        "unrealized": round(total_unrealized, 2),
        "realized": round(realized, 2),
        "total_return": round(total_return, 2),
        "return_pct": round(total_return / SEED * 100, 2),
        "spy_return_pct": spy_return_pct,
        "nasdaq_return_pct": nasdaq_return_pct,
        "spy_baseline": spy_baseline,
        "spy_current": portfolio.get("spy_current_price"),
        "nasdaq_baseline": nasdaq_baseline,
        "nasdaq_current": portfolio.get("nasdaq_current_price"),
        "dia_return_pct": dia_return_pct,
        "dia_baseline": dia_baseline,
        "dia_current": portfolio.get("dia_current_price"),
        "iwm_return_pct": iwm_return_pct,
        "iwm_baseline": iwm_baseline,
        "iwm_current": portfolio.get("iwm_current_price"),
        "open_count": len(portfolio["positions"])
    }

def build_message(scan_type, ctx, summary, positions, watchlist, closed, entered, today, aggression=0.5, history=None, news_sentiment=None, earnings_ctx=None, portfolio=None):
    labels = {
        "pre_market_1": "✅ 오버나이트 스캔 1",
        "pre_market_2": "🌅 프리장 스캔 2 (오픈 준비)",
        "regular_1": "🌞 정규장 스캔 1 (오전)",
        "regular_2": "⚡ 정규장 스캔 2 (중간)",
        "regular_3": "🌙 정규장 스캔 3 (장마감)",
        "after_hours": "🌌 데이장 마감 요약"
    }
    label = labels.get(scan_type, "🟢 롱온리 스윙 트레이더")
    
    # Aggression emoji
    if aggression >= 0.75:
        ag_emoji, ag_text = "🚀", f"공격도 {aggression:.0%} (강세 추세 추경)"
    elif aggression <= 0.3:
        ag_emoji, ag_text = "🛡️", f"공격도 {aggression:.0%} (방어 우선)"
    else:
        ag_emoji, ag_text = "⚖️", f"공격도 {aggression:.0%} (중립)"
    
    lines = [f"**{label}**", f"📅 {today} UTC | {ag_emoji} {ag_text}", ""]
    
    # Market context
    lines.append("📊 **시장 환경**")
    lines.append("📅 **실적 일정 (정답지 — 뉴스 추측 금지, 이 표가 기준)**")
    if earnings_ctx:
        lines.append(earnings_ctx)
    else:
        lines.append("• 실적 일정 조회 실패 — 실적 임박 여부 판단 불가. 실적 관련 파라미터 변경 금지")
    # ── 지수 우선 (2026-10-27 sp: "지수 위주로 확인해야지 최근 장은") ──
    def _idx_tag(d):
        """지수 위치 판정 — MA50·MA200·20일 고점으로 상승/조정/약세."""
        if d.get("above_ma200") is False:
            return "🔴 약세"
        if d.get("above_ma50") is False:
            return "🟡 조정(MA50 아래)"
        if d.get("hi20_gap") is not None and d["hi20_gap"] > -2:
            return "🟢 상승(고점권)"
        return "🟢 상승"
    _core = ["S&P 500", "Nasdaq 100", "Dow Jones", "Russell 2000", "S&P 500 (동일가중)"]
    _rows = []
    for name in _core + ["VIX"]:
        d = ctx.get(name) or {}
        if not d.get("price"):
            continue
        _ma = d.get("ma50")
        _pos = ("MA50 위" if d.get("above_ma50") else "MA50 아래") if _ma else "MA50 -"
        if _ma and d.get("price"):
            _pos += f"({(d['price'] / _ma - 1) * 100:+.1f}%)"
        _gap = d.get("hi20_gap")
        _tag = _idx_tag(d) if name != "VIX" else ("🟡 경계" if (d.get("20d") or 0) > 5 else "🟢 안정")
        _rows.append(f"• {name} **${d['price']}** · 1d {d.get('1d', 0):+.1f}% · 5d {d.get('5d', 0):+.1f}% · "
                     f"20d {d.get('20d', 0):+.1f}% · {_pos}"
                     + (f" · 20일고점 {_gap:+.1f}%" if _gap is not None else "")
                     + f" → {_tag}")
    if _rows:
        lines.append("")
        lines.append("**📈 지수 (지수 우선 판단)**")
        lines.extend(_rows)
        # 주봉 국면 — 중기 흐름은 주봉으로 본다 (2026-11-12)
        try:
            _wk_rows = []
            for _nm in ("Nasdaq 100", "S&P 500"):
                _d = ctx.get(_nm) or {}
                if _d.get("w_bb_pos") is None:
                    continue
                _p = _d["w_bb_pos"]
                _wt = ("🟢 하단 근접(역추세 매수 기회)" if _p <= 20 else
                       "🟡 밴드 중단" if _p < 80 else "🔴 상단 근접(과열)")
                _wk_rows.append(f"• {_nm} 주봉: BB **{_p:.0f}%** (하단 ${_d.get('w_bb_lower')}) "
                                f"· 12주선 {_d.get('w_ext12w')}% → {_wt}")
            if _wk_rows:
                lines.extend(_wk_rows)
        except Exception as _e:
            _soft("주봉 리포트", _e)
        # 폭 판정 — 동일가중 vs 시총가중
        _sp, _rsp, _iwm = ctx.get("S&P 500") or {}, ctx.get("S&P 500 (동일가중)") or {}, ctx.get("Russell 2000") or {}
        if _sp.get("20d") is not None and _rsp.get("20d") is not None:
            _spr = _rsp["20d"] - _sp["20d"]
            _bt = ("🟢 폭 확대(동일가중 우위)" if _spr > 1.0 else
                   "🔴 좁은 장(대형주 쏠림)" if _spr < -1.0 else "🟡 중립")
            _extra = ""
            if _iwm.get("above_ma50") is False:
                _extra = " · 소형주 약함"
            lines.append(f"• 폭: RSP−SPY 20일 **{_spr:+.2f}%p** → {_bt}{_extra}")
    else:
        lines.append("• 지수 데이터 불가")
    # 뉴스 센티먼트
    if news_sentiment:
        sent_score = news_sentiment.get("sentiment_score", 0.0)
        if sent_score > 0.3:
            sent_emoji = "🟢"
            sent_label = "낙관"
        elif sent_score > 0.0:
            sent_emoji = "🟡"
            sent_label = "약세"
        elif sent_score > -0.3:
            sent_emoji = "🟠"
            sent_label = "약세"
        else:
            sent_emoji = "🔴"
            sent_label = "공포"
        headline = news_sentiment.get("headline", "")
        # LLM이 헤드라인을 이벤트 예측으로 오독하는 것 방지:
        # 헤드라인에 발표 '후기' 키워드가 있으면 [지난 이벤트] 라벨을 명시한다.
        _post_kw = ("어닝콜", "실적 발표", "실적발표", "어닝 서프라이즈", "발표 후")
        if any(k in headline for k in _post_kw):
            headline = f"[지난 이벤트 — 임박 아님] {headline}"
        lines.append(f"• 뉴스심리: {sent_emoji} {sent_label} ({sent_score:+.2f}) | {headline[:80]}")
    lines.append("")
    
    # Portfolio summary
    # 🎯 목표 블록 — "일간 롱숏·틸트 변경은 목표가 아니다, 지수 장기 초과수익이 목표다"
    try:
        _pf = json.load(open(PORTFOLIO_PATH))
        curve = _pf.get("equity_curve") or []
        _tot = summary.get("total_value")
        _ret = summary.get("return_pct")
        _spy_ret = summary.get("spy_return_pct")
        lines.append("🎯 **목표: S&P 500 장기 초과수익** — 일간 롱숏 맞추기·틸트 변경은 목표가 아니다")
        if _ret is not None and _spy_ret is not None:
            _ex = _ret - _spy_ret
            lines.append(f"  · 누적({_pf.get('spy_baseline_date','?')} 기준): 포트 {_ret:+.2f}% vs SPY {_spy_ret:+.2f}% "
                         f"→ **초과 {_ex:+.2f}%p** {'🟢' if _ex >= 0 else '🔵'}")
        if len(curve) >= 6:
            def _exc(n):
                a, b = curve[-n], curve[-1]
                if not a.get("total") or not a.get("spy") or not b.get("spy"):
                    return None
                pr = (b["total"] / a["total"] - 1) * 100
                sr = (b["spy"] / a["spy"] - 1) * 100
                return pr - sr
            _e5 = _exc(5)
            _e20 = _exc(20) if len(curve) >= 21 else None
            _parts = []
            if _e5 is not None:
                _parts.append(f"5일 초과 {_e5:+.2f}%p")
            if len(curve) >= 21 and _e20 is not None:
                _parts.append(f"20일 초과 {_e20:+.2f}%p")
            if _parts:
                lines.append("  · " + " · ".join(_parts) + f" (자산곡선 {len(curve)}일 축적)")
        else:
            lines.append(f"  · 5/20일 초과수익: 자산곡선 축적 중 ({len(curve)}일)")
        if history:
            _w = [h for h in history if (h.get("pnl") or 0) > 0]
            _l = [h for h in history if (h.get("pnl") or 0) <= 0]
            _gp = sum(h.get("pnl") or 0 for h in _w)
            _gl = abs(sum(h.get("pnl") or 0 for h in _l))
            _pf_ = (round(_gp / _gl, 2) if _gl else 999)
            lines.append(f"  · 승률 {len(_w)/max(1,len(history))*100:.1f}% · PF {_pf_} · "
                         f"기대값 ${sum(h.get('pnl') or 0 for h in history)/max(1,len(history)):+.2f}/건 "
                         f"({len(history)}건)")
    except Exception as _e:
        _soft("목표 블록", _e)
    lines.append("💼 **포트폴리오**")
    cash_ratio = summary['cash'] / SEED * 100
    invested_ratio = summary['invested'] / SEED * 100
    lines.append(f"• 총 자산: ${summary['total_value']:,} (수익률 {summary['return_pct']}%)")
    # S&P 500 benchmark comparison
    spy_ret = summary.get('spy_return_pct', 0)
    vs_spy = summary['return_pct'] - spy_ret
    vs_emoji = "🟢" if vs_spy > 0 else ("🟡" if vs_spy > -2 else "🔴")
    lines.append(f"• vs S&P 500: {vs_emoji} {vs_spy:+.1f}%p (포트 {summary['return_pct']}% vs SPY {spy_ret}%)")
    nasdaq_ret = summary.get('nasdaq_return_pct', 0)
    vs_nasdaq = summary['return_pct'] - nasdaq_ret
    vsn_emoji = "🟢" if vs_nasdaq > 0 else ("🟡" if vs_nasdaq > -2 else "🔴")
    lines.append(f"• vs Nasdaq 100: {vsn_emoji} {vs_nasdaq:+.1f}%p (포트 {summary['return_pct']}% vs QQQ {nasdaq_ret}%)")
    # Dow Jones benchmark
    dia_ret = summary.get('dia_return_pct', 0)
    vs_dia = summary['return_pct'] - dia_ret
    vsd_emoji = "🟢" if vs_dia > 0 else ("🟡" if vs_dia > -2 else "🔴")
    lines.append(f"• vs Dow Jones: {vsd_emoji} {vs_dia:+.1f}%p (포트 {summary['return_pct']}% vs DIA {dia_ret}%)")
    # Russell 2000 benchmark
    iwm_ret = summary.get('iwm_return_pct', 0)
    vs_iwm = summary['return_pct'] - iwm_ret
    vsi_emoji = "🟢" if vs_iwm > 0 else ("🟡" if vs_iwm > -2 else "🔴")
    lines.append(f"• vs Russell 2000: {vsi_emoji} {vs_iwm:+.1f}%p (포트 {summary['return_pct']}% vs IWM {iwm_ret}%)")
    lines.append(f"• 현금: ${summary['cash']:,} ({cash_ratio:.1f}%) | 투자금: ${summary['invested']:,} ({invested_ratio:.1f}%)")
    lines.append(f"• 미실현: ${summary['unrealized']:,} | 실현수익: ${summary['realized']:,}")
    P = params()
    lines.append(f"• 보유 종목: {summary['open_count']}/{int(P.get('max_positions', MAX_POSITIONS))}")
    _src = "AI 당일" if _AI_OVERRIDE_KEYS else "주간학습"
    lines.append(f"• 🧠 **학습 파라미터** (출처 {_src}): score≥{P['score_min']} | 트레일 +{P.get('trail_activate_pct', 6):g}%/-{P.get('trail_gap_pct', 8):g}% · 백스톱 {P.get('time_exit_backstop_days', 120)}일 | stop×{P['stop_mult']:.2f} | tgt×{P['target_mult']:.2f} | bias {P['aggression_bias']:+.2f} | 최소가 ${P['price_min']:.2f}")
    _alloc = load_ai_alloc()
    if _alloc:
        _bits = []
        if _alloc.get("sector_tilt"):
            _bits.append("섹터틸트 " + ", ".join(f"{k}{v:+g}" for k, v in _alloc["sector_tilt"].items()))
        if _alloc.get("industry_tilt"):
            _bits.append("업종틸트 " + ", ".join(f"{k}{v:+g}" for k, v in _alloc["industry_tilt"].items()))
        if _alloc.get("focus_tickers"):
            _bits.append("지정 " + ",".join(_alloc["focus_tickers"][:5]))
        if _alloc.get("avoid_tickers"):
            _bits.append("제외 " + ",".join(_alloc["avoid_tickers"][:5]))
        if _bits:
            lines.append("• 🎛️ **AI 배분 지시**: " + " | ".join(_bits))
    try:
        _tiers_r = sorted([(float(t[0]), float(t[1])) for t in (P.get("slippage_tiers")
                                                                or DEFAULT_SLIP_TIERS)], key=lambda x: x[0])
        _tl = []
        for _i, (_lim, _bp) in enumerate(_tiers_r[:4]):
            if _lim == float("inf"):
                _prev = _tiers_r[_i - 1][0] if _i > 0 else 1000.0
                _tl.append(f">${_prev:g}M {_bp:g}bp")
            else:
                _tl.append(f"≤${_lim:g}M {_bp:g}bp")
        lines.append(f"• 🧱 **실전 기준(비용·리스크)**: 슬리피지 {' / '.join(_tl)} (기준 {float(P.get('slippage_bps',5)):g}bp) · "
                     f"종목당 리스크 {float(P.get('risk_per_trade_pct',1)):g}%(손절 시) · "
                     f"최대 비중 {float(P.get('max_position_pct',15)):g}% · "
                     f"최소 거래대금 ${float(P.get('min_dollar_vol_m',20)):g}M/일")
    except Exception as _e:
        _soft("실전 기준 라인", _e)
    _mn_disp = P.get('max_new_per_tick')
    lines.append(f"• 🧮 **배분 한도(AI 조정가)**: 섹터≤{P.get('sector_limit', 3)} · 종목≤{int(P.get('max_positions', MAX_POSITIONS))} · 신규≤{('공격도 자동' if _mn_disp is None else int(_mn_disp))} · 현금하한 {('%.0f%%' % (float(P['min_cash_pct'])*100)) if P.get('min_cash_pct') is not None else '공격도 자동'} · 중형최소 {P.get('cap_min_mid',0)} · 소형최소 {P.get('cap_min_small',0)}")
    try:
        _a2 = load_ai_alloc()
        _mh = _a2.get("exit_min_hold_days", 5)
        _mp = _a2.get("rotate_min_pnl", 0.0)
        _nt = _a2.get("rotate_near_target_pct", 5.0)
        _rf = _a2.get("rotate_require_full", True)
        lines.append(f"• 🛑 **회전 청산 신중 게이트(AI 조정가)**: 최소보유 {_mh}일 · 본전 {float(_mp):+g}% 이상만 · "
                     f"목표 {float(_nt):g}% 이내면 보류 · 여유슬롯이면 보류({'on' if _rf else 'off'})")
    except Exception:
        pass
    try:
        _rsp = ctx.get("S&P 500 (동일가중)", {}); _rus = ctx.get("Russell 2000", {})
        if _rsp.get("20d") is not None and ctx.get("S&P 500", {}).get("20d") is not None:
            _sp = _rsp["20d"] - ctx["S&P 500"]["20d"]
            _verdict = ("🔴 폭 좁음(소수 대형주 견인)" if _sp < -2 else
                        "🟡 다소 좁음" if _sp < -0.5 else
                        "🟢 폭 넓음" if _sp > 2 else "⚪ 중립")
            _iwm = (f" · 소형주 20일 {_rus['20d']:+.2f}%" if _rus.get("20d") is not None else "")
            _below = (" · 소형주 50일선 아래" if (_rus.get("price") and _rus.get("ma50")
                                               and _rus["price"] < _rus["ma50"]) else "")
            lines.append(f"• 🌡️ **시장 폭(breadth)**: 동일가중 {_rsp['20d']:+.2f}% vs 시총가중 "
                         f"{ctx['S&P 500']['20d']:+.2f}% (스프레드 {_sp:+.2f}%p) → {_verdict}{_iwm}{_below}")
    except Exception as _e:
        _soft("시장 폭 라인", _e)
    _pend = (portfolio or {}).get("pending") or []
    if _pend:
        lines.append("• 📌 **눌림 대기(지정가)**: " + " · ".join(
            f"{o['ticker']} ≤ ${float(o.get('limit', 0)):,.2f}" for o in _pend[:8]))
    lines.append(f"• 🎚️ **후보 스크린(AI 조정가)**: 후보점수≥{P.get('min_candidate_score',4)} · 최소포지션 ${float(P.get('min_position_size',3000)):,.0f} · 업종≤{P.get('industry_limit',2)} · 퀄리티≥{P.get('quality_min',0) or '게이트 없음'}")
    # 🧱 코어 트랙 (주봉 눌림 역추세 매수, 2026-11-12 sp 철학) — 점수표 밖 별도 트랙
    try:
        if P.get("core_track", True):
            _cw = watchlist or []
            _core_c = [w for w in _cw if (w.get("core") or {}).get("ok")]
            _core_held = [p for p in (positions or []) if p.get("lane") == "core"]
            _cwp = P.get("core_wbb_max_pct", 25)
            _cm6 = P.get("core_ma60_min_pct", -5)
            _crl = P.get("core_rel_min_pct", -10)
            _cap = P.get("core_max_positions", 3)
            _txt = (f"• 🧱 **코어 트랙**: 조건 주봉BB≤{_cwp}% · 60일선≥{_cm6}% · 200일선 위 "
                    f"· 지수대비≥{_crl}%p · 퀄리티≥{P.get('core_quality_min',5)} | "
                    f"보유 {len(_core_held)}/{_cap}")
            if _core_c:
                _txt += " | 후보 " + ", ".join(
                    f"{w['ticker']}(BB{(w.get('core') or {}).get('w_bb_pos')}%"
                    f"·60일{(w.get('core') or {}).get('ext_ma60')}%)" for w in _core_c[:6])
            else:
                _txt += " | 후보 없음"
            lines.append(_txt)
            if _core_held:
                lines.append("   · 코어 보유: " + " · ".join(
                    f"{p['ticker']} {p['entry_price']}→{p.get('current_price')} "
                    f"(재난스톱 ${p.get('stop_price')})" for p in _core_held))
    except Exception as _e:
        _soft("코어 트랙 라인", _e)
    lines.append(f"• 📅 **실적 절반 규칙**: 실적 D-{P.get('event_half_days',5)} 이내 신규 진입은 사이즈 ×{P.get('event_half_mult',0.5):g}")

    _qm2 = [p for p in (positions or []) if p.get("quality") is not None]
    if _qm2:
        _avgq = sum(p["quality"] for p in _qm2) / len(_qm2)
        lines.append(f"• 🏅 **보유 퀄리티 평균**: {_avgq:.1f}/7 (품질 데이터 {len(_qm2)}/{len(positions or [])}종목)")
    # 알파 트랙 (공급망 병목 2·3차 — alpha_pipeline.py)
    try:
        _al = json.load(open(ALPHA_PATH))
    except Exception:
        _al = {}
    # 🔄 회전 기록 — AI가 자기 틸트 변경·청산 지시 성적을 보고 스스로 줄일 수 있게 한다
    try:
        _sh = json.load(open(os.path.expanduser("~/.hermes/scripts/swing_ai_overrides.json"))).get("history") or []
        def _sg(a):
            if not isinstance(a, dict):
                return None
            return (tuple(sorted((a.get("sector_tilt") or {}).items())),
                    tuple(sorted((a.get("industry_tilt") or {}).items())),
                    tuple(sorted(a.get("exit_tickers") or [])))
        _sigs = [(h.get("ts"), _sg(h.get("alloc"))) for h in _sh if _sg(h.get("alloc"))]
        if len(_sigs) >= 3:
            _chg = sum(1 for i in range(1, len(_sigs)) if _sigs[i][1] != _sigs[i-1][1])
            _rate = _chg / max(1, len(_sigs) - 1) * 100
            lines.append(f"🔄 **회전 기록 (AI 자기 성적 — 판단 재료)**")
            lines.append(f"  · 최근 {len(_sigs)}틱 중 배분(틸트·청산지시) 변경 **{_chg}회 ({_rate:.0f}%)**")
            _last = [s for _, s in _sigs[-3:]]
            for _i, _s in enumerate(_last):
                _st = ", ".join(f"{k}{v:+g}" for k, v in _s[0]) or "-"
                _ex = ",".join(_s[2]) or "없음"
                lines.append(f"    - {_i+1}틱 전: 섹터[{_st}] 청산지시[{_ex}]")
        # 청산 사유별 실제 성적 (AI 청산 vs 기계적 청산)
        _by = {}
        for _h in (history or []):
            _r = _h.get("exit_reason") or ""
            _k = ("AI배분청산" if ("섹터 전환" in _r or "AI 배분" in _r) else
                  "트레일" if "트레일" in _r else "시간백스톱" if "시간" in _r else
                  "스톱" if "스톱" in _r else
                  "목표" if "목표" in _r else "로테이션" if "로테이션" in _r else "기타")
            _n, _p = _by.get(_k, (0, 0.0))
            _by[_k] = (_n + 1, _p + (_h.get("pnl") or 0))
        if _by:
            _seg = " · ".join(f"{k} {n}건 ${p/n:+.0f}/건" for k, (n, p) in
                              sorted(_by.items(), key=lambda x: -x[1][0]))
            lines.append(f"  · 청산 성적: {_seg}")
            _ai_n, _ai_p = _by.get("AI배분청산", (0, 0.0))
            _tg_n, _tg_p = _by.get("목표", (0, 0.0))
            if _ai_n >= 3:
                _ratio = _ai_n / max(1, _tg_n)
                lines.append(f"    ↳ ⚠️ AI 섹터전환 청산 **{_ai_n}건 ${_ai_p/_ai_n:+.0f}/건**(합 ${_ai_p:+,.0f}) vs "
                             f"목표 도달 {_tg_n}건 ${_tg_p/max(1,_tg_n):+.0f}/건(합 ${_tg_p:+,.0f}) → "
                             f"섹터전환이 목표 도달의 **{_ratio:.1f}배**")
                if _ai_p < 0 <= _tg_p:
                    _cmp = (f"AI 청산은 손실(${_ai_p/_ai_n:+.0f}/건)인데 목표 도달은 이익(${_tg_p/max(1,_tg_n):+.0f}/건) — "
                            f"**회전으로 팔면 오히려 손해**")
                elif _ai_p:
                    _cmp = f"목표 도달이 AI 청산보다 건당 {(_tg_p/max(1,_tg_n))/(_ai_p/_ai_n):.1f}배 크다"
                else:
                    _cmp = "AI 청산은 손익 0"
                lines.append(f"      → {_cmp}. **목표 근처에서 회전으로 잘라내면 수익 기회를 버리는 것** — "
                             f"교체가 확실하고 이익 중일 때만 회전하라.")
    except Exception as _e:
        _soft("회전 기록", _e)
    if _SOFT_ERRORS:
        lines.append(f"• ⚠️ **내부 경고**({len(_SOFT_ERRORS)}): " + ", ".join(_SOFT_ERRORS[:6]))
    if _al.get("tickers"):
        _tk = ", ".join(_al["tickers"][:12])
        lines.append(f"• 🧬 **알파 트랙**(품질 통과·2·3차 병목, {_al.get('generated','?')} 기준 {len(_al['tickers'])}종목): {_tk}")
    # 종목 특성 요약 (섹터와 같이 흐르는가) — AI가 분산 판단에 쓴다
    try:
        _chars = {}
        for _p in positions:
            _c = character_of(_p["ticker"], _p.get("sector"), _p.get("industry"))
            if _c:
                _chars[_p["ticker"]] = _c
        if _chars:
            _lbl = {}
            for _t, _c in _chars.items():
                _lbl.setdefault(_c["label"], []).append(_t)
            _avgc = sum(_c["corr_sector"] for _c in _chars.values()) / len(_chars)
            _order = ["역상관형", "탈동조형", "독립형", "방어형", "보통", "동조형"]
            _parts = [f"{_k} {len(_lbl[_k])}({','.join(_lbl[_k])})" for _k in _order if _k in _lbl]
            lines.append(f"• 🧩 **종목 특성**(섹터 대비): " + " · ".join(_parts)
                         + f" | 평균 섹터상관 {_avgc:.2f}")
            _same = _lbl.get("동조형", [])
            if len(_same) >= 4:
                lines.append(f"  ↳ ⚠️ 동조형 {len(_same)}종목({','.join(_same)})은 함께 빠질 수 있음 — "
                             f"분산 여력 점검 필요 (독립형·방어형으로 보완)")
    except Exception:
        pass
    # 업종 내 상대 위치 요약 (피어 비교) — 동종업계에서 앞서는 종목 / 뒤처지는 종목
    try:
        _peers_rows = []
        for _p in positions:
            _tk = _p["ticker"]
            if _tk not in _PEER_PRICES:
                _pp = fetch_chart(_tk)
                if _pp and len(_pp) >= 50:
                    _PEER_PRICES[_tk] = _pp
                    _PEER_TAX[_tk] = (_p.get("sector"), _p.get("industry"))
            _ps = peer_stats(_tk)
            if _ps:
                _peers_rows.append((_tk, _ps))
        # 종목별 특성·피어 상세 (AI가 청산/스톱 조정을 직접 판단하는 재료)
        try:
            lines.append("🎯 **종목별 특성·피어 (AI 판단 재료 — 하드코딩 규칙 없음)**")
            for _p in positions:
                _t = _p["ticker"]
                _c2 = character_of(_t, _p.get("sector"), _p.get("industry"))
                _p2 = peer_stats(_t)
                _bits = []
                if _c2:
                    _bits.append(f"{_c2['label']}(상관 {_c2['corr_sector']}"
                                 + (f"·하방참여 {_c2['down_capture']}" if _c2.get("down_capture") is not None else "") + ")")
                if _p2:
                    _bits.append(f"업종 {_p2['rank_pct']:.0f}%ile {_p2['excess_20d']:+.1f}%p")
                    if _p2.get("decouple_pct") is not None:
                        _bits.append(f"피어하락일 독립 {_p2['decouple_pct']}%")
                _sa2, _hd2 = ai_pos_tuning(_t)
                if abs(_sa2 - 1.0) > 1e-9:
                    _bits.append(f"AI스톱×{_sa2:g}")
                if _hd2 is not None:
                    _bits.append(f"AI보유 {_hd2}일")
                if _bits:
                    lines.append(f"  · {_t}: " + " · ".join(_bits))
        except Exception:
            pass
        if _peers_rows:
            _fwd = [f"{t} {p['rank_pct']:.0f}%ile/{p['excess_20d']:+.1f}%p" for t, p in _peers_rows if p["rank_pct"] >= 60]
            _back = [f"{t} {p['rank_pct']:.0f}%ile/{p['excess_20d']:+.1f}%p" for t, p in _peers_rows if p["rank_pct"] < 40]
            _seg = f"• 📐 **업종 내 상대강도**(피어 {len(_peers_rows)}종목 기준): "
            if _fwd:
                _seg += "앞섬 — " + ", ".join(_fwd[:5])
            if _back:
                _seg += (" | " if _fwd else "") + "뒤처짐 — " + ", ".join(_back[:5])
            if _fwd or _back:
                lines.append(_seg)
    except Exception:
        pass
    try:
        _etfs = load_etf_universe()
    except Exception:
        _etfs = {}
    if _etfs:
        _by_cat = {}
        for _t, _m in _etfs.items():
            _by_cat.setdefault(_m.get("sector") or "ETF", []).append(_t)
        _cat_s = " · ".join(f"{k} {len(v)}" for k, v in list(_by_cat.items())[:8])
        lines.append(f"• 📦 **ETF 트랙**(상시 스캔 {len(_etfs)}종목): {_cat_s}")
    _fa = {k: v.get("flow_alive") for k, v in (_al.get("themes") or {}).items()}
    _fa = {k: v for k, v in _fa.items() if v is not None}
    if _fa:
        _fa_s = " · ".join(f"{k} {'🔥' if v else '–'}" for k, v in _fa.items())
        lines.append(f"• 🌡️ **테마 흐름(프록시 20일)**: {_fa_s}")
    if _al.get("flow_tickers"):
        _ft = ", ".join(_al["flow_tickers"][:12])
        lines.append(f"• 🔥 **흐름 트랙**(품질 미달·섹터 흐름 동조, {len(_al['flow_tickers'])}종목 · 사이즈 ×{P.get('flow_size_mult',0.6):.2f}): {_ft}")
    # thesis-drift 요약 (ai-berkshire 이식): 사실 변화만 인정, 가격 변화는 논문 변화 아님
    if positions:
        _dr = {p["ticker"]: thesis_drift(p) for p in positions}
        _w = {k: v for k, v in _dr.items() if v["status"] == "Weakened"}
        _nb = sum(1 for v in _dr.values() if v["status"] == "기준선 없음")
        _hd = sum(1 for v in _dr.values() if v["status"] in ("Unchanged", "Improved"))
        lines.append(f"• 🧭 **논문 상태(thesis-drift)**: 훼손 {len(_w)} · 유지 {_hd} · 기준선없음 {_nb}")
        for k, v in _w.items():
            lines.append(f"   ↳ {k} 훼손: {'; '.join(v['reasons'][:3])}")
    if _AI_OVERRIDE_KEYS and _WEEKLY_BASELINE:
        _dev = []
        for _k in sorted(_AI_OVERRIDE_KEYS):
            if _k in _WEEKLY_BASELINE:
                _dev.append(f"{_k} {_WEEKLY_BASELINE[_k]}→{P[_k]}")
        if _dev:
            lines.append(f"• ↔️ **AI 오버라이드** (주간학습 기준값 대비): {', '.join(_dev)}")
    if aggression >= 0.75:
        lines.append("• 💡 **현금 전략**: 강세장 — 현금 비중 최소화, 적극 배분 중")
    elif aggression <= 0.3:
        lines.append("• 💡 **현금 전략**: 약세장 — 방어적 현금 비중 유지, 신규 진입 축소")
    else:
        lines.append("• 💡 **현금 전략**: 중립 구간 — 점수 높은 셋업 선별 진입")

    # ── 성과 지표 (실현 기준) — AI 판단 근거. 표본 편향(최근 10건만 보는 문제) 교정용 ──
    _pm = performance_metrics(history)
    if _pm:
        lines.append("")
        lines.append("📈 **성과 지표 (실현 기준 — AI 판단 정답지)**")
        lines.append(f"• 전체 {_pm['n']}건: 승률 {_pm['win_rate']}% | PF {_fmt_pf(_pm['profit_factor'])} | 기대값 ${_pm['expectancy']:+,.2f}/건 | 누적 ${_pm['total_pnl']:+,.2f}")
        if _pm.get("recent"):
            _r = _pm["recent"]
            lines.append(f"• 최근 {_r['n']}건: 승률 {_r['win_rate']}% | PF {_fmt_pf(_r['profit_factor'])} | 기대값 ${_r['expectancy']:+,.2f}/건")
        _ex = _pm["exit_reasons"]
        _hold = f"{_pm['avg_hold_days']}일" if _pm.get("avg_hold_days") is not None else "?"
        lines.append(f"• 청산사유: 시간초과 {_ex['시간초과']} · 목표 {_ex['목표']} · 스톱 {_ex['스톱']} · 기타 {_ex['기타']} | 평균보유 {_hold}")
        _wm = weekly_metrics()
        if _wm:
            lines.append(f"• ⚖️ 주간학습 저장값({_wm.get('date','?')}): 승률 {_wm.get('win_rate')}% | PF {_wm.get('profit_factor')} | 기대값 ${_wm.get('expectancy')}/건 | 평균보유 {_wm.get('avg_hold_days')}일 | max_hold {_WEEKLY_BASELINE.get('max_hold_days','?')}일")
    lines.append("")
    
    # Closed positions
    if closed:
        lines.append("🛑 **오늘 청산**")
        for c in closed:
            emoji = "🔴" if c["pnl"] < 0 else "🟢"
            lines.append(f"{emoji} [{c['side']}] {c['ticker']}: ${c['pnl']:+,} — {c['exit_reason']}")
        lines.append("")
    
    # New entries
    if entered:
        lines.append("🎯 **신규 진입**")
        for e in entered:
            emoji = "🟢"  # LONG only
            lines.append(f"{emoji} [{e['side']}] {e['ticker']} ${e['entry_price']} ×{e['shares']} (스톱: ${e['stop_price']}, 목표: ${e['target_price']})")
        lines.append("")
    
    # Open positions
    if positions:
        lines.append("📊 **보유 중 포지션**")
        for p in positions:
            emoji = "🟢"  # LONG only
            unreal = p.get("unrealized", 0)
            pct = unreal / (p["entry_price"] * p["shares"]) * 100 if p["entry_price"] * p["shares"] > 0 else 0
            current_price = p.get('current_price', p['entry_price'])
            notional = current_price * p['shares']
            weight = notional / summary['total_value'] * 100 if summary['total_value'] > 0 else 0
            _ind_disp = f"/{p['industry']}" if p.get("industry") else ""
            _q_disp = f" | 품질 {p['quality']}/7" if p.get("quality") is not None else ""
            lines.append(f"{emoji} {p['ticker']} {p['side']} [{p['sector']}{_ind_disp}] | 매수가: ${p['entry_price']} 현재: ${current_price} | P&L: ${unreal:+,} ({pct:+.1f}%) | 비중 {weight:.1f}% | {p.get('days_held', 0)}일{_q_disp}")
        lines.append("")
    
    # Watchlist
    if watchlist:
        lines.append("👁️ **워치리스트 (스윙 셋업 후보)**")
        for w in watchlist[:10]:
            emoji = "🟢"  # LONG only
            _raw = w.get("raw_score", w["score"])
            _tilted = w["score"] - _raw
            _tag = f" · 배분 {_tilted:+g}" if _tilted else ""
            _ind_w = f" | {w.get('industry')}" if w.get("industry") else ""
            _q = w.get("quality") or {}
            if _q.get("measured"):
                _ind_w += f" | 품질 {_q.get('score')}/{_q.get('measured')}"
            if w.get("alpha"):
                _ind_w += " | 🧬알파"
            if w.get("flow_track"):
                _ind_w += " | 🔥흐름"
            if w.get("instrument") == "ETF":
                _ind_w += " | 📦ETF"
            _cw = w.get("character")
            if _cw:
                _ind_w += f" | {_cw['label']}({_cw['corr_sector']})"
            _pw = w.get("peer")
            if _pw:
                _ind_w += f" | {peer_describe(_pw)}"
            _bd = w.get("bonus") or {}
            _bs = w.get("base_score", _raw)
            _extra = (w["score"] - _bs)
            _btxt = (f" +{_extra:g}" + ("(" + "·".join(f"{k}{v:+g}" for k, v in _bd.items()) + ")" if _bd else "")) if _extra else ""
            lines.append(f"{emoji} {w['ticker']} [{w['side']}] 기술 {_bs:g}/8{_btxt}{_tag}{_ind_w} | RSI {w['rsi']} | ${w['price']}")
        lines.append("")
    
    # Strategy note: S&P 500 벤치마크 & VIX
    vs_spy = summary.get('return_pct', 0) - summary.get('spy_return_pct', 0)
    if vs_spy > 0:
        lines.append(f"🏆 **S&P 500 대비**: {vs_spy:+.1f}%p 초과 수익 중 🔥")
    else:
        lines.append(f"📉 **S&P 500 대비**: {vs_spy:+.1f}%p — 지수 따라잡기 목표")
    vs_dia = summary.get('return_pct', 0) - summary.get('dia_return_pct', 0)
    vs_iwm = summary.get('return_pct', 0) - summary.get('iwm_return_pct', 0)
    lines.append(f"📊 **Dow Jones 대비**: {vs_dia:+.1f}%p | **Russell 2000 대비**: {vs_iwm:+.1f}%p")
    lines.append("🌐 **실시간 대시보드**: https://sandfairy1219.github.io/Mars-ai/")
    vix = ctx.get("VIX", {}).get("price")
    if vix and vix > 25:
        lines.append(f"⚠️ **VIX 고점** ({vix}) — 방어적 자세, 현금 비중 유지")
    elif vix and vix < 15:
        lines.append(f"🚀 **VIX 저점** ({vix}) — 적극적 매수 기회")
    else:
        lines.append("🔄 **VIX 중립** — 고점수 롱 셋업 선별 진입")
    
    # Trade history log (last 10)
    if history:
        lines.append("")
        lines.append("📜 **거래 내역 (최근 10건)**")
        for h in history[-10:]:
            emoji = "🔴" if h["pnl"] < 0 else "🟢"
            entry_notional = h["entry_price"] * h["shares"]
            ret_pct = h["pnl"] / entry_notional * 100 if entry_notional else 0
            lines.append(f"{emoji} {h['date']} [{h['side']}] {h['ticker']} | 진입 ${h['entry_price']} → 청산 ${h['exit_price']} | P&L ${h['pnl']:+,.2f} ({ret_pct:+.2f}%) | {h['exit_reason']}")
    
    return "\n".join(lines)

def send_discord(message):
    if not WEBHOOK_URL:
        return
    # ── 하드 가드(함수 내부): 다른 봇 전용 채널(시세봇/종목추천/실적)로 전송 금지 ──
    _FORBIDDEN_IDS = {"1518387756315705514", "1517552970387034112", "1532528318396629143"}
    _wid = WEBHOOK_URL.split("webhooks/")[1].split("/")[0] if "/webhooks/" in WEBHOOK_URL else ""
    if _wid in _FORBIDDEN_IDS:
        print(f"[swing-trader] 웹훅 가드 발동: 타 봇 채널({_wid}) 전송 차단", file=sys.stderr)
        return
    try:
        payload = {"content": message}
        req = urllib.request.Request(
            WEBHOOK_URL,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            pass
    except Exception:
        pass

def main():
    try:
        scan_type = get_scan_type()
        today = datetime.datetime.utcnow().strftime("%Y-%m-%d")
        portfolio = load_portfolio()
        # 스크리너로 편입된 종목의 섹터가 Unknown이면 재해석 (섹터 한도 왜곡 방지)
        for _p in portfolio["positions"]:
            if _p.get("sector") in (None, "Unknown") or not _p.get("industry"):
                _tx = resolve_taxonomy(_p["ticker"])
                if _tx["sector"] != "Unknown":
                    _p["sector"] = _tx["sector"]
                if _tx.get("industry") and not _p.get("industry"):
                    _p["industry"] = _tx["industry"]
            if _p.get("quality") is None and quality_report is not None:
                try:
                    _p["quality"] = quality_report(_p["ticker"], sector=_p.get("sector")).get("score")
                except Exception:
                    pass
        
        # Market context (lightweight)
        ctx = market_context()
        # 상대강도 기준값 — score_long 5번 항이 사용 (S&P 500 20일 수익률)
        global _BENCH_20D
        _BENCH_20D = ctx.get("S&P 500", {}).get("20d") or 0.0

        # 뉴스 센티먼트 조회 (시황 기준)
        news_sentiment = fetch_news_sentiment()
        aggression = market_aggression(ctx, news_sentiment)
        # 실적 일정 정답지 (LLM 오독 방지 — 리포트에 직접 주입)
        _earn_ctx = _earnings_calendar_context()
        
        # ── 벤치마크 기준가: 날짜가 붙은 종가로 기록 + 자기치유 (2026-11-30) ──
        # 모든 지수를 '포트 시작일(spy_baseline_date)' 종가 기준으로 정렬한다.
        # 과거 사고: UTC 새벽 실행 시 가격=직전 거래일 종가인데 날짜=오늘로 기록 → 기준가 하루 밀림.
        _anchor = portfolio.get("spy_baseline_date")
        if not _anchor:
            _d0, _c0 = index_close_on("SPY")
            _anchor = _d0 or today
        for _k, _name, _tk in (("spy", "S&P 500", "SPY"), ("nasdaq", "Nasdaq 100", "QQQ"),
                               ("dia", "Dow Jones", "DIA"), ("iwm", "Russell 2000", "IWM")):
            _px = ctx.get(_name, {}).get("price")
            if _px:
                portfolio[f"{_k}_current_price"] = _px
            _bd, _bc = index_close_on(_tk, _anchor)
            if _bc:
                _old = portfolio.get(f"{_k}_baseline_price")
                if _old and abs(float(_old) - float(_bc)) > 0.005:
                    # 기준가가 어긋나 있던 경우 기록을 남긴다(리포트 ·_note 감사용)
                    portfolio.setdefault("_baseline_fix", {})[_k] = {
                        "date": portfolio.get(f"{_k}_baseline_date"), "old": _old, "new": _bc,
                        "fixed_at": today}
                portfolio[f"{_k}_baseline_price"] = round(float(_bc), 2)
                portfolio[f"{_k}_baseline_date"] = _bd
            elif _px and not portfolio.get(f"{_k}_baseline_price"):
                portfolio[f"{_k}_baseline_price"] = _px
                portfolio[f"{_k}_baseline_date"] = today
        
        # ── 판단용 컨텍스트 모드: 매매·전체 스캔·저장 없이 리포트만 출력하고 종료 ──
        if CONTEXT_ONLY:
            for p in portfolio["positions"]:
                _refresh_position_price(p, today)
            summary = portfolio_summary(portfolio)
            msg = build_message(scan_type, ctx, summary, portfolio["positions"],
                                portfolio.get("watchlist", []), [], [], today, aggression,
                                portfolio.get("history", []), news_sentiment, earnings_ctx=_earn_ctx, portfolio=portfolio)
            print(msg)
            return

        # ── 알파 트랙: 거래대금 상위 250 밖이어도 항상 스캔 (공급망 병목 후보) ──
        _alpha = load_alpha_track()
        _alpha_tk = set(_alpha.get("tickers") or [])
        # ── 흐름 트랙: 펀더멘털 미달이지만 섹터 흐름에 올라탄 종목 (sp: 섹터 흐름 따라가는 건 남긴다) ──
        _flow_tk = set(_alpha.get("flow_tickers") or [])
        # ── ETF 트랙: 상시 스캔 (동적 유니버스에 ETF가 안 들어오므로 별도 목록으로 강제 포함) ──
        _etf_map = load_etf_universe()
        _etf_tk = set(_etf_map.keys())

        # Determine which tickers to scan
        if scan_type in ("pre_market_1", "after_hours"):
            # Full universe scan: 거래대금 상위 300 + 레버리지 제외
            dynamic_universe = get_filtered_universe(TOP_VOLUME_N)
            scan_targets = dynamic_universe if dynamic_universe else TICKERS
            scan_targets = list(dict.fromkeys(list(scan_targets) + sorted(_alpha_tk)
                                              + sorted(_flow_tk) + sorted(_etf_tk)))
            is_full = True
        else:
            # Positions + watchlist only
            scan_targets = list(set([p["ticker"] for p in portfolio["positions"]] + [w["ticker"] for w in portfolio.get("watchlist", [])]))
            is_full = False
            if len(scan_targets) < 30:
                # Fallback: add some from dynamic universe if watchlist is small
                dynamic_universe = get_filtered_universe(TOP_VOLUME_N) or TICKERS
                scan_targets = list(dict.fromkeys(scan_targets + dynamic_universe[:30]))
            scan_targets = list(dict.fromkeys(scan_targets + sorted(_alpha_tk)
                                             + sorted(_flow_tk) + sorted(_etf_tk)))
        
        # Update existing positions (check stops/targets/time)
        # AI 장기보유 지정 (시간초과·AI청산 면제) — update_positions 전에 반영해야 유효하다
        _lt = apply_long_term(portfolio, load_ai_alloc())
        closed = update_positions(portfolio, today)
        # AI 배분 지시에 따른 청산 (최대 3건/틱) — 슬롯·현금을 만들어 섹터 전환을 집행
        closed.extend(ai_apply_exits(portfolio, today))
        
        # Scan for setups
        results = scan_tickers(scan_targets, is_full)

        # 알파 트랙 가산 (+1) — 배분 틸트와 별개. 사이즈 보너스는 원점수 기준 유지
        # ── 피어 상대강도 가산 (동종업계 대비): 업종 80%ile 이상 + 중앙값 대비 +5%p 이상 ──
        try:
            _pb = max(0, min(2, int(round(float(params().get("peer_bonus", 2))))))
        except (TypeError, ValueError):
            _pb = 2
        if _pb > 0:
            for _r in results:
                _ps = peer_stats(_r["ticker"])
                if _ps:
                    _r["peer"] = _ps
                    _pts = (1 if _ps["rank_pct"] >= 80 else 0) + (1 if _ps["excess_20d"] >= 5.0 else 0)
                    if _pts:
                        _bump(_r, "피어", min(_pb, _pts))
        for _r in results:
            if _r["ticker"] in _etf_tk:
                _r["instrument"] = "ETF"
        if _alpha_tk or _flow_tk:
            for _r in results:
                if _r["ticker"] in _alpha_tk:
                    _r["alpha"] = True
                    _r.setdefault("raw_score", _r["score"])
                    _bump(_r, "알파", 1)
                elif _r["ticker"] in _flow_tk:
                    _r["flow_track"] = True
                    _r.setdefault("raw_score", _r["score"])
                    _bump(_r, "흐름", 1)
        
        # For full scans, rebuild watchlist
        if is_full:
            # Filter out existing positions
            existing_tickers = {p["ticker"] for p in portfolio["positions"]}
            watchlist = [r for r in results if r["ticker"] not in existing_tickers]
            
            # 지수 약세 시 방어 선욱 주 보너스
            DEFENSIVE = {"Utilities", "Consumer Staples", "Health Care"}
            OFFENSIVE = {"Technology", "Communication Services"}
            if aggression < 0.5:
                for w in watchlist:
                    if w["sector"] in DEFENSIVE:
                        _bump(w, "방어섹터", 2)   # 방어 섹터 롱 보너스
            
            # ── AI 배분 지시 적용 (섹터 틸트 · 종목 지정/제외) ──
            _alloc = load_ai_alloc()
            if _alloc:
                _tilt = {k: float(v) for k, v in (_alloc.get("sector_tilt") or {}).items()}
                _focus = {str(t).upper() for t in (_alloc.get("focus_tickers") or [])}
                _avoid = {str(t).upper() for t in (_alloc.get("avoid_tickers") or [])}
                if _avoid:
                    watchlist = [w for w in watchlist if w["ticker"].upper() not in _avoid]
                _itilt = {k: float(v) for k, v in (_alloc.get("industry_tilt") or {}).items()}
                for w in watchlist:
                    w.setdefault("raw_score", w["score"])   # 배분 개입 전 원점수 (사이즈 보너스는 원점수 기준)
                    if _tilt and w.get("sector") in _tilt:
                        _bump(w, "섹터틸트", _tilt[w["sector"]])
                    if _itilt and w.get("industry") in _itilt:
                        _bump(w, "업종틸트", _itilt[w["industry"]])   # 업종 틸트(섹터보다 세분)
                    if _focus and w["ticker"].upper() in _focus:
                        _bump(w, "지정", 2)      # 지정 종목 가산
            watchlist.sort(key=lambda x: x["score"], reverse=True)
            portfolio["watchlist"] = watchlist[:20]
        else:
            watchlist = portfolio.get("watchlist", [])
        
        # For after_hours and regular_1, try to enter new positions from watchlist
        entered = []
        if scan_type in ("after_hours", "regular_1"):
            candidates = [w for w in watchlist if w.get("score", 0) >= params().get("score_min", 5)
                          or (w.get("core") or {}).get("ok")]
            # 눌림 대기 주문 체결 → 남은 틱 예산으로 신규 진입
            _dip_fills = process_dip_orders(portfolio, watchlist, today)
            _b = params().get("max_new_per_tick")
            try:
                _budget = max(1, int(_b)) if _b is not None else max(4, int(4 + aggression * 6))
            except (TypeError, ValueError):
                _budget = max(4, int(4 + aggression * 6))
            if _dip_fills:
                entered += enter_positions(portfolio, _dip_fills[:max(1, _budget)], today, aggression,
                                           max_new_override=_budget)
            _left = max(0, _budget - len(entered))
            _fill_set = {w["ticker"] for w in _dip_fills}
            _rest = [w for w in candidates if w["ticker"] not in _fill_set]
            if _left > 0 and _rest:
                entered += enter_positions(portfolio, _rest, today, aggression, max_new_override=_left)
        
        # Recompute summary with updated prices for remaining positions
        for p in portfolio["positions"]:
            _refresh_position_price(p, today)
        
        summary = portfolio_summary(portfolio)
        if not CONTEXT_ONLY:
            # 시장 인식(공격도·폭) 저장 — 대시보드가 "AI가 왜 강세/약세로 보는지" 보여줄 수 있게
            try:
                _rsp = ctx.get("S&P 500 (동일가중)", {}) or {}
                _spy = ctx.get("S&P 500", {}) or {}
                _rus = ctx.get("Russell 2000", {}) or {}
                _spread = (round(float(_rsp.get("20d")) - float(_spy.get("20d")), 2)
                           if _rsp.get("20d") is not None and _spy.get("20d") is not None else None)
                portfolio["market_info"] = {
                    "date": today,
                    "aggression": round(float(aggression), 3),
                    "spread": _spread,
                    "rsp20": _rsp.get("20d"), "spy20": _spy.get("20d"),
                    "iwm20": _rus.get("20d"),
                    "iwm_below_ma50": bool(_rus.get("price") and _rus.get("ma50")
                                           and _rus["price"] < _rus["ma50"]),
                    "vix": (ctx.get("VIX") or {}).get("price"),
                    "sentiment": (news_sentiment or {}).get("sentiment_score"),
                    "aggression_bias": params().get("aggression_bias"),
                }
            except Exception as _e:
                _soft("시장 정보 저장", _e)
            record_equity(portfolio, today, ctx)
            save_portfolio(portfolio)
        
        # Build and send message
        msg = build_message(scan_type, ctx, summary, portfolio["positions"], portfolio.get("watchlist", []), closed, entered, today, aggression, portfolio.get("history", []), news_sentiment, earnings_ctx=_earn_ctx, portfolio=portfolio)
        print(msg)
        
    except Exception as e:
        print(f"⚠️ 스윙 트레이더 오류: {e}")

if __name__ == "__main__":
    main()
