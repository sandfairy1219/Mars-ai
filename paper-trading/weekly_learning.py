#!/usr/bin/env python3
"""
Weekly Self-Learning Module for swing-trader.py
=================================================
매주 1회 실행:
1. 시장 전체 훑기 (지수, 섹터, VIX, 변동성)
2. 지난주 거래 성과 분석 (승률, PF, 기대값, 스톱/목표 적중률)
3. 성과 + 시장 상태 기반 파라미터 자가 튜닝
4. swing_params.json 업데이트 + 학습 로그 저장
5. 디스코드 리포트 출력 (크론이 전달)

Usage: python3 weekly_learning.py
Output: stdout 리포트 (크론이 그대로 디스코드 전송)
"""
import json, os, sys, datetime, time, math, urllib.request
from collections import defaultdict

# ─── CONFIG ───
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PARAMS_PATH = os.path.join(SCRIPT_DIR, "swing_params.json")
PORTFOLIO_PATH = "/home/ubuntu/marsAI/paper-trading/swing-portfolio.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# ─── 파라미터 기본값 (학습 시작점) ───
DEFAULTS = {
    "score_min": 5,
    "price_min": 2.0,
    "max_hold_days": 14,
    "stop_mult": 1.0,
    "target_mult": 1.0,
    "base_position_mult": 1.0,
    "aggression_bias": 0.0,
    "vix_floor": 15.0,
    "vix_ceiling": 30.0,
    "aggr_5d_bull": 3.0,
    "aggr_5d_bear": -3.0,
}

# 튜닝 한계 (과적합 방지)
LIMITS = {
    "score_min": (3, 8),
    "max_hold_days": (5, 30),
    "stop_mult": (0.7, 1.4),
    "target_mult": (0.8, 1.6),
    "base_position_mult": (0.6, 1.5),
    "aggression_bias": (-0.25, 0.25),
    "vix_floor": (12, 20),
    "vix_ceiling": (22, 40),
}

# ─── 데이터 수집 ───
def fetch_chart(ticker, days=90):
    """Yahoo Finance에서 일봉 데이터 가져오기."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range={days}d"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            d = json.loads(res.read().decode("utf-8"))
        r = d["chart"]["result"][0]
        closes = r.get("indicators", {}).get("quote", [{}])[0].get("close", [])
        return [c for c in closes if c is not None]
    except Exception:
        return []

def compute_rsi(prices, period=14):
    if len(prices) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(prices)):
        diff = prices[i] - prices[i-1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    avg_g = sum(gains[-period:]) / period
    avg_l = sum(losses[-period:]) / period
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return 100 - 100 / (1 + rs)

def market_overview():
    """주요 지수/섹터/원자재 상태 수집."""
    ctx = {}
    tickers = [
        ("SPY", "S&P 500"), ("QQQ", "Nasdaq 100"), ("^VIX", "VIX"),
        ("DIA", "Dow Jones"), ("IWM", "Russell 2000"),
        ("XLK", "기술"), ("XLF", "금융"), ("XLE", "에너지"),
        ("XLP", "필수소비재"), ("XLU", "유틸리티"), ("XLV", "헬스케어"),
        ("XLY", "경기소비재"), ("XLI", "산업재"), ("XLB", "소재"),
        ("TLT", "장기채"), ("GLD", "금"), ("HYG", "하이일드"),
    ]
    for t, name in tickers:
        prices = fetch_chart(t, 90)
        if len(prices) >= 21:
            c5 = (prices[-1] - prices[-6]) / prices[-6] * 100
            c20 = (prices[-1] - prices[-21]) / prices[-21] * 100
            hi = max(prices)
            dd = (prices[-1] - hi) / hi * 100
            ctx[name] = {
                "price": round(prices[-1], 2), "5d": round(c5, 2),
                "20d": round(c20, 2), "dd_from_high": round(dd, 2),
                "rsi": round(compute_rsi(prices), 1) if compute_rsi(prices) else None,
            }
        else:
            ctx[name] = {"price": None, "5d": None, "20d": None, "dd_from_high": None, "rsi": None}
        time.sleep(0.15)
    return ctx

# ─── 성과 분석 ───
def analyze_performance(portfolio):
    """청산된 거래 분석 → 메트릭."""
    history = portfolio.get("history", [])
    if not history:
        return None
    
    pnls = [h.get("pnl", 0) for h in history]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    total_win = sum(wins)
    total_loss = abs(sum(losses))
    
    # 최근 4주 거래만? 전체로 계산 (데이터 부족 시 전체)
    win_rate = len(wins) / len(pnls) if pnls else 0
    avg_win = total_win / len(wins) if wins else 0
    avg_loss = total_loss / len(losses) if losses else 0
    profit_factor = total_win / total_loss if total_loss > 0 else (9.99 if total_win > 0 else 0)
    expectancy = win_rate * avg_win - (1 - win_rate) * avg_loss
    
    # 보유일수
    holds = [h.get("days_held", 0) for h in history if h.get("days_held") is not None]
    avg_hold = sum(holds) / len(holds) if holds else 0
    
    # 스톱 vs 목표
    stop_hits = [h for h in history if "스톱" in h.get("exit_reason", "")]
    target_hits = [h for h in history if "목표" in h.get("exit_reason", "")]
    stop_rate = len(stop_hits) / len(history)
    target_rate = len(target_hits) / len(history)
    
    return {
        "period": "all",
        "trades": len(history),
        "win_rate": round(win_rate * 100, 1),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "profit_factor": round(profit_factor, 2),
        "expectancy": round(expectancy, 2),
        "avg_hold_days": round(avg_hold, 1),
        "stop_hit_rate": round(stop_rate * 100, 1),
        "target_hit_rate": round(target_rate * 100, 1),
    }

# ─── 파라미터 튜닝 (핵심 학습 로직) ───
def tune_params(prev_params, metrics, market):
    """성과 + 시장 상태 기반으로 파라미터 조정. 한계 내에서만 이동."""
    p = dict(prev_params)
    changes = []
    
    if metrics and metrics["trades"] >= 3:  # 데이터 충분할 때만 학습
        wr = metrics["win_rate"] / 100
        pf = metrics["profit_factor"]
        exp = metrics["expectancy"]
        
        # 1) 진입 기준: 승률 기반
        if wr < 0.35:
            p["score_min"] = min(p["score_min"] + 1, LIMITS["score_min"][1])
            changes.append(f"승률 {metrics['win_rate']}% < 35% → 진입 기준 +1 (score_min={p['score_min']})")
        elif wr > 0.65:
            p["score_min"] = max(p["score_min"] - 1, LIMITS["score_min"][0])
            changes.append(f"승률 {metrics['win_rate']}% > 65% → 진입 기준 -1 (score_min={p['score_min']})")
        
        # 2) 리스크 보상: PF 기반
        if pf < 1.1:
            p["stop_mult"] = max(p["stop_mult"] * 0.92, LIMITS["stop_mult"][0])
            p["target_mult"] = max(p["target_mult"] * 0.95, LIMITS["target_mult"][0])
            changes.append(f"PF {pf} < 1.1 → 스톱 타이트 (stop_mult={p['stop_mult']:.2f})")
        elif pf > 2.2:
            p["stop_mult"] = min(p["stop_mult"] * 1.05, LIMITS["stop_mult"][1])
            p["target_mult"] = min(p["target_mult"] * 1.05, LIMITS["target_mult"][1])
            changes.append(f"PF {pf} > 2.2 → 스톱/목표 확대 (stop={p['stop_mult']:.2f}, tgt={p['target_mult']:.2f})")
        
        # 3) 기대값 음수면 공격도 낮춤
        if exp < 0:
            p["aggression_bias"] = max(p["aggression_bias"] - 0.05, LIMITS["aggression_bias"][0])
            changes.append(f"기대값 {exp} < 0 → 공격도 바이어스 -0.05 ({p['aggression_bias']:+.2f})")
        
        # 4) 보유기간
        if metrics["avg_hold_days"] > p["max_hold_days"] * 0.8:
            p["max_hold_days"] = min(int(p["max_hold_days"] + 2), LIMITS["max_hold_days"][1])
            changes.append(f"평균보유 {metrics['avg_hold_days']}일 → max_hold_days {p['max_hold_days']}")
        
        # 5) 스톱 너무 자주 맞으면 넓히기
        if metrics["stop_hit_rate"] > 70:
            p["stop_mult"] = min(p["stop_mult"] * 1.08, LIMITS["stop_mult"][1])
            changes.append(f"스톱 적중 {metrics['stop_hit_rate']}% > 70% → 스톱 확대 ({p['stop_mult']:.2f})")
    
    # 시장 상태 반영 (매주 갱신)
    vix = market.get("VIX", {}).get("price")
    spy20 = market.get("S&P 500", {}).get("20d")
    qqq20 = market.get("Nasdaq 100", {}).get("20d")
    
    if vix is not None:
        # VIX가 구조적으로 낮으면 floor 조정
        if vix < 15 and market.get("VIX", {}).get("20d", 0) and market["VIX"]["20d"] < 0:
            p["vix_floor"] = max(p["vix_floor"] - 0.5, LIMITS["vix_floor"][0])
            changes.append(f"VIX {vix} 하락추세 → vix_floor {p['vix_floor']}")
    
    # 20일 추세 기반 바이어스 (과거 4주 시장 방향 학습)
    if spy20 is not None and qqq20 is not None:
        trend = (spy20 + qqq20) / 2
        prev_bias = p["aggression_bias"]
        if trend > 3:
            p["aggression_bias"] = min(prev_bias + 0.03, LIMITS["aggression_bias"][1])
            changes.append(f"상승추세 (20d 평균 {trend:+.1f}%) → 공격 바이어스 {p['aggression_bias']:+.2f}")
        elif trend < -3:
            p["aggression_bias"] = max(prev_bias - 0.03, LIMITS["aggression_bias"][0])
            changes.append(f"하락추세 (20d 평균 {trend:+.1f}%) → 방어 바이어스 {p['aggression_bias']:+.2f}")
    
    return p, changes

# ─── 리포트 ───
def format_report(metrics, market, params, changes):
    L = []
    L.append("🧠 **주간 자가학습 리포트**")
    L.append(f"📅 {datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC")
    L.append("")
    
    # 시장 스냅샷
    L.append("📊 **시장 전체 훑기**")
    for name in ["S&P 500", "Nasdaq 100", "Dow Jones", "Russell 2000", "VIX"]:
        m = market.get(name, {})
        if m.get("price") is not None:
            L.append(f"• {name}: ${m['price']:,} (5d: {m['5d']:+.1f}% | 20d: {m['20d']:+.1f}% | RSI {m['rsi']})")
    L.append("")
    
    # 섹터 로테이션
    L.append("🏭 **섹터 모멘텀 (20일)**")
    sector_names = ["기술", "금융", "에너지", "필수소비재", "유틸리티", "헬스케어", "경기소비재", "산업재", "소재"]
    sector_data = [(name, market.get(name, {}).get("20d")) for name in sector_names]
    sector_data = [(n, v) for n, v in sector_data if v is not None]
    sector_data.sort(key=lambda x: x[1], reverse=True)
    for name, v in sector_data:
        bar = "▰" * min(int(abs(v) / 2), 10) if v else ""
        L.append(f"• {name}: {v:+.1f}% {'🟢' if v > 0 else '🔴'}")
    L.append("")
    
    # 성과 분석
    L.append("📈 **지난주 거래 성과**")
    if metrics:
        L.append(f"• 거래 수: {metrics['trades']}건 | 승률: {metrics['win_rate']}%")
        L.append(f"• 평균 수익: ${metrics['avg_win']:+,.0f} | 평균 손실: ${metrics['avg_loss']:-,.0f}")
        L.append(f"• Profit Factor: {metrics['profit_factor']} | 기대값: ${metrics['expectancy']:+,.0f}")
        L.append(f"• 평균 보유: {metrics['avg_hold_days']}일 | 스톱적중: {metrics['stop_hit_rate']}% | 목표적중: {metrics['target_hit_rate']}%")
    else:
        L.append("• 아직 청산 거래 없음 (학습 대기)")
    L.append("")
    
    # 학습 결과
    L.append("🧬 **파라미터 튜닝 결과**")
    if changes:
        for c in changes:
            L.append(f"• {c}")
    else:
        L.append("• 변경 없음 (데이터 부족 또는 최적 상태)")
    L.append("")
    L.append("⚙️ **현재 파라미터**")
    L.append(f"• 진입 기준(score): ≥ {params['score_min']} | 최대보유(백스톱): {params['max_hold_days']}일 "
             f"— 청산은 트레일이 결정(가격 기반), 시간은 최후 안전장치")
    L.append(f"• 스톱 배수: {params['stop_mult']:.2f} | 목표 배수: {params['target_mult']:.2f}")
    L.append(f"• 포지션 크기 배수: {params['base_position_mult']:.2f} | 공격 바이어스: {params['aggression_bias']:+.2f}")
    L.append(f"• VIX 플로어: {params['vix_floor']} | VIX 실링: {params['vix_ceiling']}")
    return "\n".join(L)

# ─── 메인 ───
def main():
    # 기존 파라미터 로드
    params = dict(DEFAULTS)
    if os.path.exists(PARAMS_PATH):
        try:
            with open(PARAMS_PATH) as f:
                saved = json.load(f)
            params.update({k: v for k, v in saved.get("params", {}).items() if k in DEFAULTS})
        except Exception:
            pass
    
    # 시장 수집
    market = market_overview()
    
    # 성과 분석
    metrics = None
    try:
        with open(PORTFOLIO_PATH) as f:
            portfolio = json.load(f)
        metrics = analyze_performance(portfolio)
    except Exception:
        pass
    
    # 튜닝
    new_params, changes = tune_params(params, metrics, market)
    new_params = {k: round(v, 2) if isinstance(v, float) else v for k, v in new_params.items()}
    
    # 저장
    saved_log = []
    if os.path.exists(PARAMS_PATH):
        try:
            with open(PARAMS_PATH) as f:
                saved_log = json.load(f).get("log", [])
        except Exception:
            pass
    
    log_entry = {
        "date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "changes": changes,
        "metrics": metrics,
        "market_snapshot": {k: market.get(k, {}).get("price") for k in ["S&P 500", "Nasdaq 100", "VIX"]},
    }
    saved_log.append(log_entry)
    saved_log = saved_log[-12:]  # 12주치만
    
    out = {
        "version": 1,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "params": new_params,
        "metrics": metrics or {},
        "market": market,
        "log": saved_log,
    }
    with open(PARAMS_PATH, "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    
    print(format_report(metrics, market, new_params, changes))

if __name__ == "__main__":
    main()
