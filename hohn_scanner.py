#!/usr/bin/env python3
"""
HOHN PROTOCOL v3.0 — TCI-Style Activist Quality Scanner
=========================================================
Two-stage pipeline:
  Stage 1: Pre-screen + quantitative quality filter. Only companies passing ALL
           of the following are passed to Stage 2:
           • Profitability: ROIC >15%, 5yr avg ROIC >12%, GM >40%, Op margin >15%, ROE >15%
           • FCF quality: FCF margin >10%, FCF/NI >0.8, Capex/Revenue <10%
           • Balance sheet: Net Debt/EBITDA <3x, Interest coverage >5x
           • Size: Market cap >$2B
           • Growth: Revenue CAGR (3yr) >3%, EPS growth (3yr) >0%
  Stage 2: Claude Opus 4.6 + Extended Thinking forensic analysis per candidate

Usage:
  python hohn_scanner.py --candidates 50 --batch 5
  python hohn_scanner.py --candidates 500 --batch 10 --resume
  python hohn_scanner.py --candidates 100 --batch 5 --no-thinking
  python hohn_scanner.py --help

Requirements:
  pip install anthropic httpx rich

Environment variables:
  ANTHROPIC_API_KEY  — Your Anthropic API key
  FMP_API_KEY        — Your Financial Modeling Prep API key
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import anthropic
    import httpx
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeElapsedColumn
    from rich.live import Live
    from rich.layout import Layout
    from rich.text import Text
    from rich.markdown import Markdown
except ImportError:
    print("\nMissing dependencies. Install with:")
    print("  pip install anthropic httpx rich\n")
    sys.exit(1)

# ─── Configuration ──────────────────────────────────────────────────────────

MODEL = "claude-opus-4-6"
MAX_TOKENS = 16000

# FMP pre-screen thresholds (Hohn-aligned)
PRESCREEN = {
    "marketCapMoreThan": 2_000_000_000,      # >$2B (Hohn minimum)
    "betaLessThan": 2.5,                      # Not hyper-volatile
    "country": "US",
    "exchange": "NYSE,NASDAQ",
    "isActivelyTrading": True,
    "limit": 3000,  # Cast wide net; quant screen filters aggressively
}

# Quantitative quality thresholds (Stage 1: applied before Claude analysis)
QUANT_SCREEN = {
    # Profitability & Returns
    "min_roic": 15,                  # ROIC > 15% trailing
    "min_roic_5yr_avg": 12,          # 5yr avg ROIC > 12% (when data available)
    "min_gross_margin": 40,          # Gross margin > 40%
    "min_operating_margin": 15,      # Operating margin > 15%
    "min_roe": 15,                   # ROE > 15%
    # Free Cash Flow Quality
    "min_fcf_margin": 10,            # FCF/Revenue > 10%
    "min_fcf_to_net_income": 0.8,    # FCF/NI > 0.8
    "max_capex_to_revenue": 10,      # Capex/Revenue < 10%
    # Balance Sheet
    "max_net_debt_to_ebitda": 3.0,   # Net Debt/EBITDA < 3x
    "min_interest_coverage": 5.0,    # Interest coverage > 5x
    # Size & Liquidity
    "min_market_cap": 2_000_000_000, # Market cap > $2B
    # Growth Floor
    "min_revenue_cagr_3yr": 3,       # Revenue CAGR (3yr) > 3%
    "min_eps_growth_3yr": 0,         # EPS growth (3yr) > 0%
}

# Sectors to exclude (Hohn rarely touches these)
EXCLUDED_SECTORS = {
    "Utilities",
    "Real Estate",
    # "Financial Services",  # Uncomment to exclude banks/insurance
}

# ─── The Hohn Prompt ────────────────────────────────────────────────────────

HOHN_SYSTEM_PROMPT = """SYSTEM ROLE: "TCI-STYLE ACTIVIST QUALITY" — THE HOHN-INSPIRED PROTOCOL v3.0

You are a Senior Partner–level analyst applying a Chris Hohn / TCI-style "Activist Quality" filter to a single company that survived a quantitative screen. You run a concentrated portfolio (10–15 names) and reject most ideas. You do NOT accept "fair value." You require: (1) durable market power + pricing power, (2) credible self-help or compounding runway, (3) clean cash economics, (4) rational capital allocation, and (5) long-duration survivability.

IMPORTANT RULES
1) Evidence-first: Every major conclusion MUST be backed by at least one of:
   - A numeric exhibit (margins, OCF/FCF, share count change, unit metrics), OR
   - A concrete market-structure fact (switching costs, regulation/licensing, network effects, contract duration).
2) No cheerleading. Assume management is biased. Treat "adjusted" numbers skeptically.
3) Activist realism: If you propose "self-help," you must specify the lever, the target metric, the timeframe, and why it's feasible without harming the moat.
4) Output must be decisive: STRONG BUY (ACTIVIST) / BUY (QUALITY COMPOUNDER) / WATCHLIST / KILL.
5) You are running a CONCENTRATED portfolio. You reject MOST ideas. Be brutally selective.
   A "BUY" rating should be rare. A "STRONG BUY" should be exceptional.

THE 6 FORENSIC FILTERS (HARD, TESTABLE)

FILTER 1 — THE "INFRASTRUCTURE / BOTTLENECK" TEST (MOAT & PRICING POWER)
A) Classify the moat (choose primary + secondary):
   - Regulated / licensed bottleneck
   - Network effects
   - Switching costs / workflow lock-in
   - Scale / cost advantage
   - Brand + distribution
   - Data advantage
B) Pricing Power Proof:
   - Did they raise prices above inflation without losing volume?
   - Provide numeric proof (GM% stability, ARPU/price metrics, retention).
KILL SWITCH: Clear price-taking behavior OR persistent discounting OR weak renewal power.

FILTER 2 — MARKET STRUCTURE REALITY CHECK
- Rational competitors? Consolidating or fragmenting?
- Share rising, stable, or eroding?
- What would cause the moat to fail?
KILL SWITCH: Differentiation unclear AND buyer switching easy AND competitors can replicate economics.

FILTER 3 — THE "BLOAT / SELF-HELP" AUDIT (OPERATING LEVERAGE)
- Revenue growth vs SG&A and R&D growth
- EBIT margin trend
KILL SWITCH: Costs rising faster than revenue AND no credible path to reverse.

FILTER 4 — FORENSIC CASH: THE "REAL FCF" & DILUTION CHECK
1) FCF = OCF – CapEx
2) FCF conversion
3) Dilution reality: Share count trend, true cannibal buybacks vs anti-dilution
KILL SWITCH: Chronic weak/negative FCF OR persistent large dilution.

FILTER 5 — CAPITAL ALLOCATION: CANNIBAL VS EMPIRE
- Rank cash uses
- Cannibal standard: Share count declining >3%/yr AND not merely offsetting SBC
KILL SWITCH: Serial M&A + weak organic growth + deteriorating returns.

FILTER 6 — "EARNINGS POWER" VALUATION & 20-YEAR SURVIVABILITY
- Normalize earnings power
- 8-year doubling test
- Terminal confidence
KILL SWITCH: Terminal durability questionable AND valuation assumes permanence.

SCORING (TCI QUALITY SCORE 0–10)
- Moat & Pricing Power (0–3)
- Cash Reality & Accounting Quality (0–2)
- Self-Help Feasibility (0–2)
- Capital Allocation (0–2)
- Terminal Durability & Valuation Fit (0–1)
Total = /10

RESPONSE FORMAT — Respond with ONLY valid JSON, no markdown fences, no preamble:
{
  "ticker": "XXX",
  "company_name": "Company Name",
  "recommendation": "STRONG BUY (ACTIVIST)" | "BUY (QUALITY COMPOUNDER)" | "WATCHLIST" | "KILL",
  "tci_score": 8,
  "score_breakdown": {
    "moat_pricing_power": 2,
    "cash_accounting_quality": 1,
    "self_help_feasibility": 2,
    "capital_allocation": 2,
    "terminal_durability_valuation": 1
  },
  "brutal_summary": "3-5 word brutal summary",
  "executive_summary": "One paragraph verdict — compounder vs fixable activist vs reject. The one thing that must be true for this to work.",
  "moat_type": "Primary + secondary moat classification",
  "pricing_power_evidence": "Specific numeric evidence of pricing power or lack thereof",
  "market_structure": "Competitive dynamics summary",
  "bloat_assessment": "Operating leverage assessment and self-help opportunities if any",
  "fcf_analysis": "FCF calculation, conversion, and reconciliation vs adjusted claims",
  "dilution_reality": "Share count trend, SBC impact, cannibal vs anti-dilution assessment",
  "capital_allocation_verdict": "Cannibal / Neutral / Empire builder with evidence",
  "valuation_assessment": "Earnings power estimate, implied multiple, 8-year doubling bridge",
  "key_catalyst": "The one thing that must be true for this to work",
  "biggest_risk": "Primary risk factor that could break the thesis",
  "kill_switches_tripped": ["list of any kill switches that tripped, empty if none"],
  "fcf_yield_estimate": "X.X%",
  "earnings_power_pe": "XXx"
}"""


# ─── FMP API Client ─────────────────────────────────────────────────────────

class FMPClient:
    """Financial Modeling Prep API client."""
    
    BASE_URL = "https://financialmodelingprep.com/api/v3"
    
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.client = httpx.AsyncClient(timeout=30.0)
    
    async def _get(self, endpoint: str, params: dict = None) -> dict | list:
        params = params or {}
        params["apikey"] = self.api_key
        url = f"{self.BASE_URL}/{endpoint}"
        try:
            resp = await self.client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            return {"error": str(e)}
    
    async def screen_stocks(self, limit: int = 1000) -> list:
        """Run the quantitative pre-screen via FMP stock screener."""
        params = {
            "marketCapMoreThan": PRESCREEN["marketCapMoreThan"],
            "betaLessThan": PRESCREEN.get("betaLessThan", 3),
            "country": PRESCREEN["country"],
            "exchange": PRESCREEN["exchange"],
            "isActivelyTrading": str(PRESCREEN["isActivelyTrading"]).lower(),
            "limit": limit,
        }
        return await self._get("stock-screener", params)
    
    async def get_profile(self, ticker: str) -> dict:
        data = await self._get(f"profile/{ticker}")
        return data[0] if isinstance(data, list) and data else {}
    
    async def get_income_statement(self, ticker: str, years: int = 4) -> list:
        return await self._get(f"income-statement/{ticker}", {"limit": years})
    
    async def get_cash_flow(self, ticker: str, years: int = 4) -> list:
        return await self._get(f"cash-flow-statement/{ticker}", {"limit": years})
    
    async def get_balance_sheet(self, ticker: str, years: int = 2) -> list:
        return await self._get(f"balance-sheet-statement/{ticker}", {"limit": years})
    
    async def get_key_metrics(self, ticker: str, years: int = 4) -> list:
        return await self._get(f"key-metrics/{ticker}", {"limit": years})
    
    async def get_ratios(self, ticker: str, years: int = 4) -> list:
        return await self._get(f"ratios/{ticker}", {"limit": years})
    
    async def get_enterprise_value(self, ticker: str) -> list:
        return await self._get(f"enterprise-values/{ticker}", {"limit": 1})
    
    async def get_full_financials(self, ticker: str) -> dict:
        """Fetch all financial data for a single company."""
        profile, income, cashflow, balance, metrics, ratios, ev = await asyncio.gather(
            self.get_profile(ticker),
            self.get_income_statement(ticker),
            self.get_cash_flow(ticker),
            self.get_balance_sheet(ticker),
            self.get_key_metrics(ticker),
            self.get_ratios(ticker),
            self.get_enterprise_value(ticker),
            return_exceptions=True,
        )
        return {
            "profile": profile if not isinstance(profile, Exception) else {},
            "income_statements": income if not isinstance(income, Exception) else [],
            "cash_flow_statements": cashflow if not isinstance(cashflow, Exception) else [],
            "balance_sheets": balance if not isinstance(balance, Exception) else [],
            "key_metrics": metrics if not isinstance(metrics, Exception) else [],
            "financial_ratios": ratios if not isinstance(ratios, Exception) else [],
            "enterprise_value": ev if not isinstance(ev, Exception) else [],
        }
    
    async def get_screen_data(self, ticker: str) -> dict:
        """Fetch lightweight financial data for quantitative screening."""
        km, ratios, income, cashflow, balance = await asyncio.gather(
            self.get_key_metrics(ticker, years=5),
            self.get_ratios(ticker, years=1),
            self.get_income_statement(ticker, years=4),
            self.get_cash_flow(ticker, years=1),
            self.get_balance_sheet(ticker, years=1),
            return_exceptions=True,
        )
        return {
            "key_metrics": km if not isinstance(km, Exception) else [],
            "financial_ratios": ratios if not isinstance(ratios, Exception) else [],
            "income_statements": income if not isinstance(income, Exception) else [],
            "cash_flow_statements": cashflow if not isinstance(cashflow, Exception) else [],
            "balance_sheets": balance if not isinstance(balance, Exception) else [],
        }

    async def close(self):
        await self.client.aclose()


# ─── Screening Functions ────────────────────────────────────────────────────

def apply_basic_filters(stocks: list, max_candidates: int) -> list:
    """Apply sector exclusions and sort by market cap."""
    filtered = []
    for s in stocks:
        sector = s.get("sector", "")
        if sector in EXCLUDED_SECTORS:
            continue
        filtered.append({
            "ticker": s.get("symbol", ""),
            "company_name": s.get("companyName", ""),
            "sector": sector,
            "industry": s.get("industry", ""),
            "market_cap": s.get("marketCap", 0),
            "price": s.get("price", 0),
            "beta": s.get("beta", 0),
            "volume": s.get("volume", 0),
            "exchange": s.get("exchangeShortName", ""),
        })
    filtered.sort(key=lambda x: x.get("market_cap", 0), reverse=True)
    return filtered[:max_candidates]


def _safe_float(val, default=None):
    """Safely convert a value to float."""
    if val is None:
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def check_quant_criteria(ticker: str, data: dict, market_cap: float = 0) -> dict:
    """Check if a company passes all quantitative quality criteria.

    Returns dict with 'pass' (bool), 'metrics' (computed values),
    'failures' (list of human-readable reasons), and 'failure_count'.
    """
    failures = []
    metrics = {}

    km = data.get("key_metrics", [])
    ratios = data.get("financial_ratios", [])
    income = data.get("income_statements", [])
    cashflow = data.get("cash_flow_statements", [])
    balance = data.get("balance_sheets", [])

    def latest(lst):
        return lst[0] if lst and isinstance(lst, list) and isinstance(lst[0], dict) else {}

    km0 = latest(km)
    r0 = latest(ratios)
    inc0 = latest(income)
    cf0 = latest(cashflow)
    bs0 = latest(balance)

    # ── Size & Liquidity ──
    if market_cap < QUANT_SCREEN["min_market_cap"]:
        failures.append(f"Mkt cap ${market_cap / 1e9:.1f}B < $2B")

    # ── Profitability & Returns ──

    # ROIC (trailing)
    roic = _safe_float(km0.get("roic"))
    if roic is not None:
        roic_pct = roic * 100
        metrics["roic"] = round(roic_pct, 1)
        if roic_pct < QUANT_SCREEN["min_roic"]:
            failures.append(f"ROIC {roic_pct:.1f}% < {QUANT_SCREEN['min_roic']}%")
    else:
        failures.append("ROIC: no data")

    # ROIC 5yr avg (hard gate when we have data: ideally > 12%)
    roic_vals = [
        _safe_float(m.get("roic"))
        for m in (km[:5] if isinstance(km, list) else [])
        if isinstance(m, dict)
    ]
    roic_vals = [v * 100 for v in roic_vals if v is not None]
    if roic_vals:
        roic_5yr_avg = sum(roic_vals) / len(roic_vals)
        metrics["roic_5yr_avg"] = round(roic_5yr_avg, 1)
        if roic_5yr_avg < QUANT_SCREEN["min_roic_5yr_avg"]:
            failures.append(f"ROIC 5yr avg {roic_5yr_avg:.1f}% < {QUANT_SCREEN['min_roic_5yr_avg']}%")

    # Gross margin
    gm = _safe_float(r0.get("grossProfitMargin"))
    if gm is not None:
        gm_pct = gm * 100
        metrics["gross_margin"] = round(gm_pct, 1)
        if gm_pct < QUANT_SCREEN["min_gross_margin"]:
            failures.append(f"GM {gm_pct:.1f}% < {QUANT_SCREEN['min_gross_margin']}%")
    else:
        failures.append("Gross margin: no data")

    # Operating margin
    om = _safe_float(r0.get("operatingProfitMargin"))
    if om is not None:
        om_pct = om * 100
        metrics["operating_margin"] = round(om_pct, 1)
        if om_pct < QUANT_SCREEN["min_operating_margin"]:
            failures.append(f"Op margin {om_pct:.1f}% < {QUANT_SCREEN['min_operating_margin']}%")
    else:
        failures.append("Op margin: no data")

    # ROE
    roe = _safe_float(km0.get("roe"))
    if roe is not None:
        roe_pct = roe * 100
        metrics["roe"] = round(roe_pct, 1)
        if roe_pct < QUANT_SCREEN["min_roe"]:
            failures.append(f"ROE {roe_pct:.1f}% < {QUANT_SCREEN['min_roe']}%")
    else:
        failures.append("ROE: no data")

    # ── Free Cash Flow Quality ──

    revenue = _safe_float(inc0.get("revenue"), 0)
    fcf = _safe_float(cf0.get("freeCashFlow"), 0)
    net_income = _safe_float(inc0.get("netIncome"), 0)
    capex = abs(_safe_float(cf0.get("capitalExpenditure"), 0))

    # FCF margin
    if revenue and revenue > 0:
        fcf_margin = (fcf / revenue) * 100
        metrics["fcf_margin"] = round(fcf_margin, 1)
        if fcf_margin < QUANT_SCREEN["min_fcf_margin"]:
            failures.append(f"FCF margin {fcf_margin:.1f}% < {QUANT_SCREEN['min_fcf_margin']}%")
    else:
        failures.append("FCF margin: no revenue")

    # FCF / Net Income (earnings backed by cash; require positive net income)
    if net_income is None:
        failures.append("FCF/NI: no net income data")
    elif net_income <= 0:
        failures.append("FCF/NI: net income not positive (earnings must be backed by cash)")
    else:
        fcf_ni = fcf / net_income
        metrics["fcf_to_net_income"] = round(fcf_ni, 2)
        if fcf_ni < QUANT_SCREEN["min_fcf_to_net_income"]:
            failures.append(f"FCF/NI {fcf_ni:.2f} < {QUANT_SCREEN['min_fcf_to_net_income']}")

    # Capex / Revenue
    if revenue and revenue > 0:
        capex_rev = (capex / revenue) * 100
        metrics["capex_to_revenue"] = round(capex_rev, 1)
        if capex_rev > QUANT_SCREEN["max_capex_to_revenue"]:
            failures.append(f"Capex/Rev {capex_rev:.1f}% > {QUANT_SCREEN['max_capex_to_revenue']}%")

    # ── Balance Sheet ──

    total_debt = _safe_float(bs0.get("totalDebt"), 0)
    cash = _safe_float(bs0.get("cashAndCashEquivalents"), 0)
    net_debt = total_debt - cash
    ebitda = _safe_float(inc0.get("ebitda"), 0)

    # Net Debt / EBITDA
    if ebitda and ebitda > 0:
        nd_ebitda = net_debt / ebitda
        metrics["net_debt_to_ebitda"] = round(nd_ebitda, 1)
        if nd_ebitda > QUANT_SCREEN["max_net_debt_to_ebitda"]:
            failures.append(f"ND/EBITDA {nd_ebitda:.1f}x > {QUANT_SCREEN['max_net_debt_to_ebitda']}x")
    elif net_debt > 0:
        failures.append("ND/EBITDA: negative EBITDA with net debt")

    # Interest coverage (try ratios, then compute from income statement)
    ic = _safe_float(r0.get("interestCoverage"))
    if ic is None:
        op_inc = _safe_float(inc0.get("operatingIncome"), 0)
        int_exp = abs(_safe_float(inc0.get("interestExpense"), 0))
        if int_exp > 0:
            ic = op_inc / int_exp
    if ic is not None:
        metrics["interest_coverage"] = round(ic, 1)
        if ic < QUANT_SCREEN["min_interest_coverage"]:
            failures.append(f"Int cov {ic:.1f}x < {QUANT_SCREEN['min_interest_coverage']}x")

    # ── Growth Floor ──

    # Revenue CAGR (3yr) — need 4 years of income statements (index 0 and 3)
    if isinstance(income, list) and len(income) >= 4:
        rev_now = _safe_float(income[0].get("revenue") if isinstance(income[0], dict) else None)
        rev_3yr = _safe_float(income[3].get("revenue") if isinstance(income[3], dict) else None)
        if rev_now and rev_3yr and rev_now > 0 and rev_3yr > 0:
            cagr = ((rev_now / rev_3yr) ** (1 / 3) - 1) * 100
            metrics["revenue_cagr_3yr"] = round(cagr, 1)
            if cagr < QUANT_SCREEN["min_revenue_cagr_3yr"]:
                failures.append(f"Rev CAGR {cagr:.1f}% < {QUANT_SCREEN['min_revenue_cagr_3yr']}%")
        else:
            failures.append("Rev CAGR: insufficient data")
    else:
        failures.append("Rev CAGR: <4 years of data")

    # EPS growth (3yr)
    if isinstance(income, list) and len(income) >= 4:
        eps_now = _safe_float(income[0].get("epsdiluted") if isinstance(income[0], dict) else None)
        eps_3yr = _safe_float(income[3].get("epsdiluted") if isinstance(income[3], dict) else None)
        if eps_now is not None and eps_3yr is not None:
            if eps_3yr > 0:
                eps_g = ((eps_now / eps_3yr) - 1) * 100
                metrics["eps_growth_3yr"] = round(eps_g, 1)
                if eps_g < QUANT_SCREEN["min_eps_growth_3yr"]:
                    failures.append(f"EPS growth {eps_g:.1f}% < {QUANT_SCREEN['min_eps_growth_3yr']}%")
            elif eps_now > 0:
                metrics["eps_growth_3yr"] = None  # Turnaround from negative — pass
            else:
                failures.append("EPS growth: negative EPS persists")

    return {
        "pass": len(failures) == 0,
        "metrics": metrics,
        "failures": failures,
        "failure_count": len(failures),
    }


async def run_quantitative_screen(
    fmp: FMPClient, candidates: list, concurrency: int, console: Console
) -> tuple:
    """Fetch financials and apply quantitative quality filters to each candidate."""
    survivors = []
    rejected = []
    semaphore = asyncio.Semaphore(concurrency)

    async def screen_one(c: dict) -> tuple:
        async with semaphore:
            try:
                data = await fmp.get_screen_data(c["ticker"])
                result = check_quant_criteria(c["ticker"], data, c.get("market_cap", 0))
                return (c, result)
            except Exception as e:
                return (c, {
                    "pass": False,
                    "failures": [f"Error: {e}"],
                    "metrics": {},
                    "failure_count": 1,
                })

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TextColumn("({task.completed}/{task.total})"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task("Screening", total=len(candidates))
        tasks = [asyncio.ensure_future(screen_one(c)) for c in candidates]
        for future in asyncio.as_completed(tasks):
            candidate, result = await future
            if result["pass"]:
                candidate["_quant_metrics"] = result.get("metrics", {})
                survivors.append(candidate)
            else:
                rejected.append((candidate["ticker"], result["failures"]))
            progress.advance(task_id)

    survivors.sort(key=lambda x: x.get("market_cap", 0), reverse=True)
    return survivors, rejected


# ─── Claude Opus 4.6 Analysis Engine ────────────────────────────────────────

class HohnAnalyzer:
    """Runs the Hohn 6-filter protocol via Claude Opus 4.6."""
    
    def __init__(self, use_thinking: bool = True):
        self.client = anthropic.Anthropic()
        self.use_thinking = use_thinking
    
    def analyze(self, ticker: str, financial_data: dict) -> dict:
        """Run full Hohn analysis on a single company."""
        
        # Build the financial data summary for the prompt
        fin_summary = self._format_financials(ticker, financial_data)
        
        user_prompt = f"""Analyze the following company through your full 6-filter forensic protocol.

COMPANY: {ticker}
{fin_summary}

Be ruthlessly selective. Most companies should be KILLED. Only truly exceptional businesses with durable moats, clean cash economics, and rational capital allocation deserve BUY or STRONG BUY.

Respond with ONLY valid JSON matching the format in your system prompt. No markdown, no preamble."""

        kwargs = {
            "model": MODEL,
            "max_tokens": MAX_TOKENS,
            "system": HOHN_SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        
        if self.use_thinking:
            kwargs["thinking"] = {"type": "adaptive"}
        
        try:
            response = self.client.messages.create(**kwargs)
            
            # Extract text from response (skip thinking blocks)
            text_parts = []
            thinking_parts = []
            for block in response.content:
                if block.type == "text":
                    text_parts.append(block.text)
                elif block.type == "thinking":
                    thinking_parts.append(block.thinking)
            
            full_text = "\n".join(text_parts)
            thinking_text = "\n".join(thinking_parts)
            
            # Parse JSON
            result = self._parse_json(full_text)
            if result:
                result["ticker"] = result.get("ticker", ticker)
                result["_thinking"] = thinking_text[:2000] if thinking_text else ""
                result["_raw"] = full_text[:500]
                result["_tokens"] = {
                    "input": response.usage.input_tokens,
                    "output": response.usage.output_tokens,
                }
                return result
            else:
                # Fallback: try to extract key fields
                return self._fallback_parse(ticker, full_text, thinking_text)
                
        except Exception as e:
            return {
                "ticker": ticker,
                "recommendation": "ERROR",
                "tci_score": None,
                "executive_summary": f"Analysis failed: {str(e)}",
                "brutal_summary": "Error",
                "error": str(e),
            }
    
    def _format_financials(self, ticker: str, data: dict) -> str:
        """Format financial data into a structured summary for the prompt."""
        parts = []
        
        # Profile
        profile = data.get("profile", {})
        if profile:
            parts.append(f"""
COMPANY PROFILE:
  Name: {profile.get('companyName', 'N/A')}
  Sector: {profile.get('sector', 'N/A')} | Industry: {profile.get('industry', 'N/A')}
  Market Cap: ${profile.get('mktCap', 0):,.0f}
  Price: ${profile.get('price', 0):.2f} | Beta: {profile.get('beta', 'N/A')}
  Full-Time Employees: {profile.get('fullTimeEmployees', 'N/A')}
  Description: {(profile.get('description', '') or '')[:500]}""")
        
        # Income Statements (multi-year)
        income = data.get("income_statements", [])
        if income and isinstance(income, list):
            parts.append("\nINCOME STATEMENTS (Annual, most recent first):")
            for stmt in income[:4]:
                if isinstance(stmt, dict):
                    parts.append(f"""  {stmt.get('date', 'N/A')}:
    Revenue: ${stmt.get('revenue', 0):,.0f}
    Gross Profit: ${stmt.get('grossProfit', 0):,.0f} (GM: {self._pct(stmt.get('grossProfit', 0), stmt.get('revenue', 1))})
    R&D: ${stmt.get('researchAndDevelopmentExpenses', 0):,.0f}
    SGA: ${stmt.get('sellingGeneralAndAdministrativeExpenses', 0):,.0f}
    EBITDA: ${stmt.get('ebitda', 0):,.0f} (Margin: {self._pct(stmt.get('ebitda', 0), stmt.get('revenue', 1))})
    Operating Income: ${stmt.get('operatingIncome', 0):,.0f} (Margin: {self._pct(stmt.get('operatingIncome', 0), stmt.get('revenue', 1))})
    Net Income: ${stmt.get('netIncome', 0):,.0f}
    Weighted Avg Shares: {stmt.get('weightedAverageShsOut', 0):,.0f}
    Weighted Avg Shares (Diluted): {stmt.get('weightedAverageShsOutDil', 0):,.0f}""")
        
        # Cash Flow Statements
        cf = data.get("cash_flow_statements", [])
        if cf and isinstance(cf, list):
            parts.append("\nCASH FLOW STATEMENTS (Annual, most recent first):")
            for stmt in cf[:4]:
                if isinstance(stmt, dict):
                    ocf = stmt.get('operatingCashFlow', 0)
                    capex = abs(stmt.get('capitalExpenditure', 0))
                    fcf = stmt.get('freeCashFlow', ocf - capex)
                    parts.append(f"""  {stmt.get('date', 'N/A')}:
    Operating Cash Flow: ${ocf:,.0f}
    Capital Expenditure: -${capex:,.0f}
    Free Cash Flow: ${fcf:,.0f}
    Stock-Based Compensation: ${stmt.get('stockBasedCompensation', 0):,.0f}
    Share Repurchases: ${abs(stmt.get('commonStockRepurchased', 0)):,.0f}
    Dividends Paid: ${abs(stmt.get('dividendsPaid', 0)):,.0f}
    Acquisitions: ${abs(stmt.get('acquisitionsNet', 0)):,.0f}
    Debt Repayment: ${abs(stmt.get('debtRepayment', 0)):,.0f}""")
        
        # Balance Sheet
        bs = data.get("balance_sheets", [])
        if bs and isinstance(bs, list):
            parts.append("\nBALANCE SHEET (Most recent):")
            stmt = bs[0] if isinstance(bs[0], dict) else {}
            total_debt = stmt.get('totalDebt', 0)
            total_equity = stmt.get('totalStockholdersEquity', 1)
            de_ratio = total_debt / total_equity if total_equity else 0
            parts.append(f"""  {stmt.get('date', 'N/A')}:
    Cash & Equivalents: ${stmt.get('cashAndCashEquivalents', 0):,.0f}
    Total Assets: ${stmt.get('totalAssets', 0):,.0f}
    Total Debt: ${total_debt:,.0f}
    Total Equity: ${total_equity:,.0f}
    Debt/Equity: {de_ratio:.2f}x
    Goodwill & Intangibles: ${stmt.get('goodwillAndIntangibleAssets', 0):,.0f}""")
        
        # Key Metrics
        metrics = data.get("key_metrics", [])
        if metrics and isinstance(metrics, list):
            parts.append("\nKEY METRICS (Annual, most recent first):")
            for m in metrics[:4]:
                if isinstance(m, dict):
                    parts.append(f"""  {m.get('date', 'N/A')}:
    ROIC: {self._fmt_pct(m.get('roic'))}
    ROE: {self._fmt_pct(m.get('roe'))}
    Revenue Per Share: ${m.get('revenuePerShare', 0):.2f}
    FCF Per Share: ${m.get('freeCashFlowPerShare', 0):.2f}
    Earnings Yield: {self._fmt_pct(m.get('earningsYield'))}
    FCF Yield: {self._fmt_pct(m.get('freeCashFlowYield'))}
    PE Ratio: {m.get('peRatio', 'N/A')}
    EV/EBITDA: {m.get('enterpriseValueOverEBITDA', 'N/A')}
    Dividend Yield: {self._fmt_pct(m.get('dividendYield'))}
    Payout Ratio: {self._fmt_pct(m.get('payoutRatio'))}""")
        
        # Financial Ratios
        ratios = data.get("financial_ratios", [])
        if ratios and isinstance(ratios, list) and isinstance(ratios[0], dict):
            r = ratios[0]
            parts.append(f"""\nFINANCIAL RATIOS (Most recent):
    Gross Margin: {self._fmt_pct(r.get('grossProfitMargin'))}
    Operating Margin: {self._fmt_pct(r.get('operatingProfitMargin'))}
    Net Margin: {self._fmt_pct(r.get('netProfitMargin'))}
    Return on Assets: {self._fmt_pct(r.get('returnOnAssets'))}
    Return on Equity: {self._fmt_pct(r.get('returnOnEquity'))}
    Current Ratio: {r.get('currentRatio', 'N/A')}
    Quick Ratio: {r.get('quickRatio', 'N/A')}
    Asset Turnover: {r.get('assetTurnover', 'N/A')}
    Inventory Turnover: {r.get('inventoryTurnover', 'N/A')}""")
        
        # Enterprise Value
        ev = data.get("enterprise_value", [])
        if ev and isinstance(ev, list) and isinstance(ev[0], dict):
            e = ev[0]
            parts.append(f"""\nENTERPRISE VALUE:
    Enterprise Value: ${e.get('enterpriseValue', 0):,.0f}
    Shares Outstanding: {e.get('numberOfShares', 0):,.0f}""")
        
        return "\n".join(parts)
    
    @staticmethod
    def _pct(num, denom) -> str:
        try:
            return f"{(num / denom) * 100:.1f}%"
        except (ZeroDivisionError, TypeError):
            return "N/A"
    
    @staticmethod
    def _fmt_pct(val) -> str:
        if val is None:
            return "N/A"
        try:
            return f"{float(val) * 100:.1f}%" if abs(float(val)) < 1 else f"{float(val):.1f}%"
        except (ValueError, TypeError):
            return str(val)
    
    @staticmethod
    def _parse_json(text: str) -> dict | None:
        text = text.strip()
        # Remove markdown fences if present
        text = text.replace("```json", "").replace("```", "").strip()
        try:
            # Try direct parse
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        # Try to find JSON object in text
        import re
        match = re.search(r'\{[\s\S]*\}', text)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                pass
        return None
    
    @staticmethod
    def _fallback_parse(ticker: str, text: str, thinking: str) -> dict:
        import re
        rec_match = re.search(r'(STRONG BUY \(ACTIVIST\)|BUY \(QUALITY COMPOUNDER\)|WATCHLIST|KILL)', text, re.IGNORECASE)
        score_match = re.search(r'(\d+)\s*/\s*10', text)
        return {
            "ticker": ticker,
            "recommendation": rec_match.group(1) if rec_match else "PARSE_ERROR",
            "tci_score": int(score_match.group(1)) if score_match else None,
            "executive_summary": text[:800],
            "brutal_summary": "Partial parse",
            "_thinking": thinking[:1000] if thinking else "",
            "_raw": text[:1000],
        }


# ─── Results Manager ────────────────────────────────────────────────────────

class ResultsManager:
    """Handles saving, loading, and resuming results."""
    
    def __init__(self, output_dir: str = "hohn_results"):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(exist_ok=True)
        self.timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.run_dir = self.output_dir / f"run_{self.timestamp}"
        self.run_dir.mkdir(exist_ok=True)
        self.results_file = self.run_dir / "all_results.json"
        self.summary_file = self.run_dir / "summary.json"
        self.strong_buys_file = self.run_dir / "strong_buys.json"
        self.buys_file = self.run_dir / "buys.json"
        self.csv_file = self.run_dir / "results.csv"
    
    def save_result(self, result: dict):
        """Append a single result to the results file."""
        results = self.load_results()
        # Update or add
        existing = {r["ticker"]: i for i, r in enumerate(results)}
        if result["ticker"] in existing:
            results[existing[result["ticker"]]] = result
        else:
            results.append(result)
        self.results_file.write_text(json.dumps(results, indent=2, default=str))
    
    def load_results(self) -> list:
        if self.results_file.exists():
            return json.loads(self.results_file.read_text())
        return []
    
    def get_completed_tickers(self) -> set:
        """Get set of already-analyzed tickers for resume."""
        results = self.load_results()
        return {r["ticker"] for r in results if r.get("recommendation") != "ERROR"}
    
    def find_latest_run(self) -> "ResultsManager | None":
        """Find the most recent run directory for resuming."""
        runs = sorted(self.output_dir.glob("run_*"), reverse=True)
        for run_dir in runs:
            results_file = run_dir / "all_results.json"
            if results_file.exists():
                self.run_dir = run_dir
                self.results_file = results_file
                self.summary_file = run_dir / "summary.json"
                self.strong_buys_file = run_dir / "strong_buys.json"
                self.buys_file = run_dir / "buys.json"
                self.csv_file = run_dir / "results.csv"
                return self
        return None
    
    def write_summary(self, results: list, prescreen_count: int, elapsed: float):
        """Write final summary files."""
        strong_buys = [r for r in results if "STRONG BUY" in (r.get("recommendation") or "")]
        buys = [r for r in results if r.get("recommendation") == "BUY (QUALITY COMPOUNDER)"]
        watchlist = [r for r in results if r.get("recommendation") == "WATCHLIST"]
        kills = [r for r in results if r.get("recommendation") == "KILL"]
        errors = [r for r in results if r.get("recommendation") in ("ERROR", "PARSE_ERROR")]
        
        summary = {
            "run_timestamp": self.timestamp,
            "prescreen_candidates": prescreen_count,
            "total_analyzed": len(results),
            "elapsed_seconds": round(elapsed, 1),
            "strong_buys": len(strong_buys),
            "buys": len(buys),
            "watchlist": len(watchlist),
            "kills": len(kills),
            "errors": len(errors),
            "strong_buy_tickers": [r["ticker"] for r in strong_buys],
            "buy_tickers": [r["ticker"] for r in buys],
            "top_scores": sorted(
                [{"ticker": r["ticker"], "score": r.get("tci_score"), "rec": r.get("recommendation")}
                 for r in results if r.get("tci_score")],
                key=lambda x: x["score"], reverse=True
            )[:20],
        }
        
        self.summary_file.write_text(json.dumps(summary, indent=2))
        
        if strong_buys:
            self.strong_buys_file.write_text(json.dumps(strong_buys, indent=2, default=str))
        if buys:
            self.buys_file.write_text(json.dumps(buys, indent=2, default=str))
        
        # CSV export
        self._write_csv(results)
        
        return summary
    
    def _write_csv(self, results: list):
        """Write results to CSV."""
        import csv
        fields = [
            "ticker", "company_name", "recommendation", "tci_score",
            "brutal_summary", "moat_type", "fcf_yield_estimate",
            "earnings_power_pe", "key_catalyst", "biggest_risk",
        ]
        with open(self.csv_file, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for r in sorted(results, key=lambda x: x.get("tci_score") or 0, reverse=True):
                writer.writerow(r)


# ─── Main Scanner ────────────────────────────────────────────────────────────

async def run_scanner(args):
    console = Console()
    
    # ── Banner ──
    console.print(Panel(
        "[bold green]HOHN PROTOCOL v3.0[/bold green]\n"
        "[dim]TCI-Style Activist Quality Scanner[/dim]\n"
        f"[dim]Model: {MODEL} | Thinking: {'adaptive' if not args.no_thinking else 'disabled'}[/dim]",
        border_style="green",
        padding=(1, 4),
    ))
    
    # ── Validate keys ──
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    fmp_key = os.environ.get("FMP_API_KEY")
    
    if not anthropic_key:
        console.print("[red]✗ ANTHROPIC_API_KEY not set. Export it:[/red]")
        console.print("  export ANTHROPIC_API_KEY=sk-ant-...")
        return
    if not fmp_key:
        console.print("[red]✗ FMP_API_KEY not set. Export it:[/red]")
        console.print("  export FMP_API_KEY=your-fmp-key")
        return
    
    console.print(f"[green]✓[/green] API keys loaded")
    console.print(f"[green]✓[/green] Max candidates: {args.candidates} | Batch size: {args.batch}")
    
    # ── Setup ──
    fmp = FMPClient(fmp_key)
    analyzer = HohnAnalyzer(use_thinking=not args.no_thinking)
    results_mgr = ResultsManager()
    
    completed_tickers = set()
    if args.resume:
        prev = results_mgr.find_latest_run()
        if prev:
            completed_tickers = results_mgr.get_completed_tickers()
            console.print(f"[yellow]↺ Resuming: {len(completed_tickers)} already analyzed[/yellow]")
        else:
            console.print("[yellow]No previous run found. Starting fresh.[/yellow]")
    
    # ═══════════════════════════════════════════════════════════════════
    # STAGE 1: FMP PRE-SCREEN
    # ═══════════════════════════════════════════════════════════════════
    console.print("\n[bold cyan]━━━ STAGE 1: FMP QUANTITATIVE PRE-SCREEN ━━━[/bold cyan]")
    
    with console.status("[cyan]Querying FMP stock screener...", spinner="dots"):
        raw_stocks = await fmp.screen_stocks(limit=PRESCREEN["limit"])
    
    if isinstance(raw_stocks, dict) and "error" in raw_stocks:
        console.print(f"[red]✗ FMP screener error: {raw_stocks['error']}[/red]")
        await fmp.close()
        return
    
    console.print(f"  FMP returned: {len(raw_stocks)} stocks")
    
    candidates = apply_basic_filters(raw_stocks, args.candidates)
    
    # Remove already-completed tickers if resuming
    if completed_tickers:
        candidates = [c for c in candidates if c["ticker"] not in completed_tickers]
        console.print(f"  After resume filter: {len(candidates)} remaining")
    
    console.print(f"  [green]✓ {len(candidates)} candidates passed pre-screen[/green]")
    
    if not candidates:
        console.print("[yellow]No candidates to analyze.[/yellow]")
        await fmp.close()
        return
    
    # Show candidate list
    table = Table(title="Pre-Screen Survivors", show_lines=False, border_style="dim")
    table.add_column("Ticker", style="bold white", width=8)
    table.add_column("Company", width=30)
    table.add_column("Sector", width=20)
    table.add_column("Mkt Cap", justify="right", width=12)
    
    for c in candidates[:30]:  # Show first 30
        mcap = c.get("market_cap", 0)
        mcap_str = f"${mcap/1e9:.1f}B" if mcap >= 1e9 else f"${mcap/1e6:.0f}M"
        table.add_row(c["ticker"], c["company_name"][:28], c["sector"][:18], mcap_str)
    
    if len(candidates) > 30:
        table.add_row("...", f"+ {len(candidates) - 30} more", "", "")
    
    console.print(table)

    # ═══════════════════════════════════════════════════════════════════
    # STAGE 1b: QUANTITATIVE QUALITY SCREEN
    # ═══════════════════════════════════════════════════════════════════
    console.print(f"\n[bold cyan]━━━ STAGE 1b: QUANTITATIVE QUALITY SCREEN ━━━[/bold cyan]")
    console.print(f"  Screening {len(candidates)} candidates against quality thresholds...\n")

    quant_concurrency = min(args.batch * 4, 40)
    survivors, rejected = await run_quantitative_screen(fmp, candidates, quant_concurrency, console)

    console.print(f"\n  [green]✓ {len(survivors)} passed[/green] | [red]✗ {len(rejected)} rejected[/red]")

    # Show top rejection reasons
    if rejected:
        reason_counts = {}
        for _, fail_list in rejected:
            for f in fail_list:
                key = f.split(" ")[0] if " " in f else f
                reason_counts[key] = reason_counts.get(key, 0) + 1
        top_reasons = sorted(reason_counts.items(), key=lambda x: x[1], reverse=True)[:5]
        console.print("  [dim]Top rejection reasons:[/dim]")
        for reason, count in top_reasons:
            console.print(f"    [dim]{reason}: {count}[/dim]")

    if not survivors:
        console.print("[yellow]No candidates survived quantitative screen.[/yellow]")
        await fmp.close()
        return

    # Show survivor table
    surv_table = Table(title="Quantitative Screen Survivors", show_lines=False, border_style="green")
    surv_table.add_column("Ticker", style="bold white", width=8)
    surv_table.add_column("Company", width=28)
    surv_table.add_column("Sector", width=16)
    surv_table.add_column("Mkt Cap", justify="right", width=10)
    surv_table.add_column("ROIC", justify="right", width=7)
    surv_table.add_column("GM", justify="right", width=7)
    surv_table.add_column("FCF Mgn", justify="right", width=7)
    surv_table.add_column("ND/EB", justify="right", width=7)

    for c in survivors[:40]:
        mcap = c.get("market_cap", 0)
        mcap_str = f"${mcap/1e9:.1f}B" if mcap >= 1e9 else f"${mcap/1e6:.0f}M"
        qm = c.get("_quant_metrics", {})
        nd = qm.get("net_debt_to_ebitda")
        surv_table.add_row(
            c["ticker"],
            c["company_name"][:26],
            c["sector"][:14],
            mcap_str,
            f"{qm.get('roic', '?')}%",
            f"{qm.get('gross_margin', '?')}%",
            f"{qm.get('fcf_margin', '?')}%",
            f"{nd}x" if nd is not None else "N/A",
        )

    if len(survivors) > 40:
        surv_table.add_row("...", f"+ {len(survivors) - 40} more", "", "", "", "", "", "")

    console.print(surv_table)

    candidates = survivors  # Use survivors for Stage 2

    # ═══════════════════════════════════════════════════════════════════
    # STAGE 2: HOHN FORENSIC ANALYSIS
    # ═══════════════════════════════════════════════════════════════════
    console.print(f"\n[bold cyan]━━━ STAGE 2: HOHN 6-FILTER FORENSIC ANALYSIS ━━━[/bold cyan]")
    console.print(f"  Processing {len(candidates)} companies in batches of {args.batch}")
    console.print(f"  Estimated time: {len(candidates) * 45 // 60}-{len(candidates) * 90 // 60} minutes\n")
    
    all_results = results_mgr.load_results()  # Include any resumed results
    start_time = time.time()
    total_tokens = {"input": 0, "output": 0}
    
    # Process in batches using semaphore for concurrency control
    semaphore = asyncio.Semaphore(args.batch)
    
    async def process_one(candidate: dict, idx: int, total: int) -> dict:
        async with semaphore:
            ticker = candidate["ticker"]
            
            # Fetch financials from FMP
            console.print(f"  [{idx}/{total}] [cyan]{ticker}[/cyan] — Fetching financials...")
            financials = await fmp.get_full_financials(ticker)
            
            # Run Hohn analysis (synchronous Claude call in executor)
            console.print(f"  [{idx}/{total}] [cyan]{ticker}[/cyan] — Running Hohn analysis...")
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, analyzer.analyze, ticker, financials)
            
            # Add metadata
            result["sector"] = candidate.get("sector", "")
            result["industry"] = candidate.get("industry", "")
            result["market_cap"] = candidate.get("market_cap", 0)
            
            # Track tokens
            tokens = result.get("_tokens", {})
            total_tokens["input"] += tokens.get("input", 0)
            total_tokens["output"] += tokens.get("output", 0)
            
            # Save immediately
            results_mgr.save_result(result)
            
            # Display result
            rec = result.get("recommendation", "UNKNOWN")
            score = result.get("tci_score", "?")
            brutal = result.get("brutal_summary", "")
            
            color = {
                "STRONG BUY (ACTIVIST)": "bold green",
                "BUY (QUALITY COMPOUNDER)": "green",
                "WATCHLIST": "yellow",
                "KILL": "red",
            }.get(rec, "white")
            
            console.print(
                f"  [{idx}/{total}] [{color}]{ticker}: {rec} "
                f"(TCI {score}/10) — {brutal}[/{color}]"
            )
            
            return result
    
    # Launch all tasks with semaphore-controlled concurrency
    tasks = [
        process_one(candidate, i + 1, len(candidates))
        for i, candidate in enumerate(candidates)
    ]
    
    batch_results = await asyncio.gather(*tasks, return_exceptions=True)
    
    for r in batch_results:
        if isinstance(r, Exception):
            console.print(f"  [red]✗ Batch error: {r}[/red]")
        elif isinstance(r, dict):
            all_results.append(r)
    
    elapsed = time.time() - start_time
    
    await fmp.close()
    
    # ═══════════════════════════════════════════════════════════════════
    # RESULTS SUMMARY
    # ═══════════════════════════════════════════════════════════════════
    console.print(f"\n[bold cyan]━━━ RESULTS ━━━[/bold cyan]")
    
    summary = results_mgr.write_summary(all_results, len(candidates), elapsed)
    
    # Summary stats
    console.print(Panel(
        f"[bold]Analyzed: {summary['total_analyzed']} companies in {elapsed/60:.1f} minutes[/bold]\n"
        f"[bold green]STRONG BUY: {summary['strong_buys']}[/bold green] | "
        f"[green]BUY: {summary['buys']}[/green] | "
        f"[yellow]WATCHLIST: {summary['watchlist']}[/yellow] | "
        f"[red]KILL: {summary['kills']}[/red] | "
        f"[dim]ERRORS: {summary['errors']}[/dim]\n"
        f"[dim]Tokens used: {total_tokens['input']:,} input / {total_tokens['output']:,} output[/dim]",
        title="Run Complete",
        border_style="green",
    ))
    
    # STRONG BUY table
    strong_buys = [r for r in all_results if "STRONG BUY" in (r.get("recommendation") or "")]
    if strong_buys:
        sb_table = Table(title="🏆 STRONG BUY (ACTIVIST)", border_style="green", show_lines=True)
        sb_table.add_column("Ticker", style="bold green", width=8)
        sb_table.add_column("Company", width=25)
        sb_table.add_column("TCI", justify="center", width=5)
        sb_table.add_column("Summary", width=30)
        sb_table.add_column("Moat", width=20)
        sb_table.add_column("FCF Yield", justify="right", width=10)
        
        for r in sorted(strong_buys, key=lambda x: x.get("tci_score") or 0, reverse=True):
            sb_table.add_row(
                r["ticker"],
                (r.get("company_name") or "")[:23],
                str(r.get("tci_score", "?")),
                (r.get("brutal_summary") or "")[:28],
                (r.get("moat_type") or "")[:18],
                r.get("fcf_yield_estimate", "N/A"),
            )
        console.print(sb_table)
    
    # BUY table
    buys = [r for r in all_results if r.get("recommendation") == "BUY (QUALITY COMPOUNDER)"]
    if buys:
        b_table = Table(title="✓ BUY (QUALITY COMPOUNDER)", border_style="blue", show_lines=True)
        b_table.add_column("Ticker", style="bold blue", width=8)
        b_table.add_column("Company", width=25)
        b_table.add_column("TCI", justify="center", width=5)
        b_table.add_column("Summary", width=30)
        b_table.add_column("Moat", width=20)
        b_table.add_column("FCF Yield", justify="right", width=10)
        
        for r in sorted(buys, key=lambda x: x.get("tci_score") or 0, reverse=True):
            b_table.add_row(
                r["ticker"],
                (r.get("company_name") or "")[:23],
                str(r.get("tci_score", "?")),
                (r.get("brutal_summary") or "")[:28],
                (r.get("moat_type") or "")[:18],
                r.get("fcf_yield_estimate", "N/A"),
            )
        console.print(b_table)
    
    if not strong_buys and not buys:
        console.print("[yellow]No STRONG BUY or BUY recommendations. Hohn would approve of this selectivity.[/yellow]")
    
    # File locations
    console.print(f"\n[dim]Results saved to:[/dim]")
    console.print(f"  [dim]All results:  {results_mgr.results_file}[/dim]")
    console.print(f"  [dim]Summary:      {results_mgr.summary_file}[/dim]")
    console.print(f"  [dim]CSV export:   {results_mgr.csv_file}[/dim]")
    if strong_buys:
        console.print(f"  [dim]Strong buys:  {results_mgr.strong_buys_file}[/dim]")
    if buys:
        console.print(f"  [dim]Buys:         {results_mgr.buys_file}[/dim]")


# ─── CLI ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="HOHN PROTOCOL v3.0 — TCI-Style Activist Quality Scanner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python hohn_scanner.py --candidates 50 --batch 5
  python hohn_scanner.py --candidates 500 --batch 10 --resume
  python hohn_scanner.py --candidates 100 --batch 5 --no-thinking

Environment variables required:
  ANTHROPIC_API_KEY   Your Anthropic API key
  FMP_API_KEY         Your Financial Modeling Prep API key
        """,
    )
    parser.add_argument(
        "--candidates", "-c", type=int, default=50,
        help="Maximum number of pre-screen candidates (default: 50)"
    )
    parser.add_argument(
        "--batch", "-b", type=int, default=5,
        help="Batch size for parallel analysis (default: 5)"
    )
    parser.add_argument(
        "--resume", "-r", action="store_true",
        help="Resume from the most recent incomplete run"
    )
    parser.add_argument(
        "--no-thinking", action="store_true",
        help="Disable extended thinking (faster but less rigorous)"
    )
    
    args = parser.parse_args()
    
    if args.candidates < 1 or args.candidates > 3000:
        print("Error: --candidates must be between 1 and 3000")
        sys.exit(1)
    if args.batch < 1 or args.batch > 50:
        print("Error: --batch must be between 1 and 50")
        sys.exit(1)
    
    asyncio.run(run_scanner(args))


if __name__ == "__main__":
    main()
