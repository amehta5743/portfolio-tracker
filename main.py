import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import anthropic
import yfinance as yf
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Railway mounts a persistent volume at /data; fall back to local dir otherwise
DB_PATH = os.environ.get("DB_PATH", str(Path(__file__).parent / "portfolio.db"))


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS holdings (
                symbol    TEXT PRIMARY KEY,
                name      TEXT NOT NULL DEFAULT '',
                quantity  REAL NOT NULL,
                buy_price REAL NOT NULL,
                buy_date  TEXT NOT NULL DEFAULT ''
            )
        """)


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def row_to_dict(row) -> dict:
    return dict(row)


@app.on_event("startup")
def startup():
    init_db()


class Holding(BaseModel):
    symbol: str
    name: str = ""
    quantity: float
    buy_price: float
    buy_date: str = ""


class HoldingUpdate(BaseModel):
    quantity: float
    buy_price: float
    buy_date: str = ""


@app.get("/api/portfolio")
def get_portfolio():
    with get_db() as conn:
        holdings = [row_to_dict(r) for r in conn.execute("SELECT * FROM holdings").fetchall()]

    enriched = []
    for h in holdings:
        try:
            ticker = yf.Ticker(h["symbol"])
            current_price = float(ticker.fast_info.last_price) or 0.0
            company_name = h["name"] or ticker.info.get("shortName", h["symbol"])
        except Exception:
            current_price = 0.0
            company_name = h["name"] or h["symbol"]

        invested = h["quantity"] * h["buy_price"]
        current_value = h["quantity"] * current_price
        gain_loss = current_value - invested
        gain_loss_pct = (gain_loss / invested * 100) if invested else 0.0

        enriched.append({
            **h,
            "name": company_name,
            "current_price": round(current_price, 2),
            "current_value": round(current_value, 2),
            "invested": round(invested, 2),
            "gain_loss": round(gain_loss, 2),
            "gain_loss_pct": round(gain_loss_pct, 2),
        })

    total_invested = sum(e["invested"] for e in enriched)
    total_value = sum(e["current_value"] for e in enriched)
    total_gain = total_value - total_invested
    total_gain_pct = (total_gain / total_invested * 100) if total_invested else 0.0

    return {
        "holdings": enriched,
        "summary": {
            "total_invested": round(total_invested, 2),
            "total_value": round(total_value, 2),
            "total_gain": round(total_gain, 2),
            "total_gain_pct": round(total_gain_pct, 2),
        }
    }


@app.post("/api/portfolio/holding")
def add_holding(holding: Holding):
    try:
        ticker = yf.Ticker(holding.symbol.upper())
        if not ticker.fast_info.last_price:
            raise HTTPException(status_code=400, detail=f"Could not find ticker: {holding.symbol}")
        company_name = holding.name or ticker.info.get("shortName", holding.symbol.upper())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid ticker symbol: {holding.symbol}")

    with get_db() as conn:
        existing = conn.execute("SELECT 1 FROM holdings WHERE symbol = ?", (holding.symbol.upper(),)).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail=f"{holding.symbol.upper()} already in portfolio. Use update instead.")
        conn.execute(
            "INSERT INTO holdings (symbol, name, quantity, buy_price, buy_date) VALUES (?, ?, ?, ?, ?)",
            (
                holding.symbol.upper(),
                company_name,
                holding.quantity,
                holding.buy_price,
                holding.buy_date or datetime.now().strftime("%Y-%m-%d"),
            )
        )
    return {"message": "Added successfully"}


@app.put("/api/portfolio/holding/{symbol}")
def update_holding(symbol: str, update: HoldingUpdate):
    with get_db() as conn:
        result = conn.execute(
            "UPDATE holdings SET quantity = ?, buy_price = ?, buy_date = CASE WHEN ? != '' THEN ? ELSE buy_date END WHERE symbol = ?",
            (update.quantity, update.buy_price, update.buy_date, update.buy_date, symbol.upper())
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Holding not found")
    return {"message": "Updated successfully"}


@app.delete("/api/portfolio/holding/{symbol}")
def delete_holding(symbol: str):
    with get_db() as conn:
        result = conn.execute("DELETE FROM holdings WHERE symbol = ?", (symbol.upper(),))
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Holding not found")
    return {"message": "Deleted successfully"}


@app.get("/api/analyze/{symbol}")
def analyze_stock(symbol: str):
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not set")

    with get_db() as conn:
        row = conn.execute("SELECT * FROM holdings WHERE symbol = ?", (symbol.upper(),)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Holding not found in portfolio")
    holding = row_to_dict(row)

    try:
        ticker = yf.Ticker(symbol.upper())
        info = ticker.info
        current_price = float(ticker.fast_info.last_price) or 0.0
        hist = ticker.history(period="6mo")

        hist_summary = ""
        if not hist.empty:
            hist_summary = f"""
- 6-month high: ${hist['High'].max():.2f}
- 6-month low: ${hist['Low'].min():.2f}
- Current vs 6mo high: {((current_price - hist['High'].max()) / hist['High'].max() * 100):.1f}%
- Current vs 6mo low: {((current_price - hist['Low'].min()) / hist['Low'].min() * 100):.1f}%
- Avg daily volume (6mo): {int(hist['Volume'].mean()):,}
"""
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch stock data: {e}")

    invested = holding["quantity"] * holding["buy_price"]
    current_value = holding["quantity"] * current_price
    gain_loss = current_value - invested
    gain_loss_pct = (gain_loss / invested * 100) if invested else 0

    stock_context = f"""
Stock: {symbol.upper()} - {info.get('shortName', symbol)}
Sector: {info.get('sector', 'N/A')} | Industry: {info.get('industry', 'N/A')}
Exchange: {info.get('exchange', 'N/A')} | Currency: {info.get('currency', 'USD')}

--- My Position ---
Shares held: {holding['quantity']}
Buy price: ${holding['buy_price']:.2f}
Buy date: {holding.get('buy_date', 'N/A')}
Current price: ${current_price:.2f}
Total invested: ${invested:.2f}
Current value: ${current_value:.2f}
Gain/Loss: ${gain_loss:.2f} ({gain_loss_pct:.1f}%)

--- Market Data ---
Market cap: {info.get('marketCap', 'N/A')}
P/E ratio (trailing): {info.get('trailingPE', 'N/A')}
P/E ratio (forward): {info.get('forwardPE', 'N/A')}
EPS (trailing): {info.get('trailingEps', 'N/A')}
Revenue growth (YoY): {info.get('revenueGrowth', 'N/A')}
Earnings growth (YoY): {info.get('earningsGrowth', 'N/A')}
Gross margin: {info.get('grossMargins', 'N/A')}
Profit margin: {info.get('profitMargins', 'N/A')}
Debt to equity: {info.get('debtToEquity', 'N/A')}
Return on equity: {info.get('returnOnEquity', 'N/A')}
52-week high: {info.get('fiftyTwoWeekHigh', 'N/A')}
52-week low: {info.get('fiftyTwoWeekLow', 'N/A')}
Analyst target price: {info.get('targetMeanPrice', 'N/A')}
Analyst recommendation: {info.get('recommendationKey', 'N/A')}
{hist_summary}
Business summary: {info.get('longBusinessSummary', 'N/A')[:500] if info.get('longBusinessSummary') else 'N/A'}
"""

    def stream():
        client = anthropic.Anthropic(api_key=api_key)
        with client.messages.stream(
            model="claude-opus-4-7",
            max_tokens=16000,
            thinking={"type": "enabled", "budget_tokens": 10000},
            messages=[{
                "role": "user",
                "content": f"""You are an expert stock market analyst. Analyze this portfolio holding deeply and give a clear BUY / HOLD / SELL recommendation with your reasoning.

{stock_context}

Please structure your response as:
1. **Verdict**: BUY / HOLD / SELL (bold, clear)
2. **Confidence**: High / Medium / Low
3. **Summary**: 2-3 sentence executive summary
4. **Bullish Factors**: Key reasons to be optimistic
5. **Bearish Risks**: Key risks and concerns
6. **Technical Picture**: Price momentum, trend, support/resistance
7. **Valuation**: Is the stock cheap, fair, or expensive?
8. **My Position**: Specific advice about this investor's position (they bought at ${holding['buy_price']:.2f}, currently {'+' if gain_loss >= 0 else ''}{gain_loss_pct:.1f}%)
9. **Action Plan**: Concrete next steps

Be direct, specific, and actionable."""
            }]
        ) as stream:
            for event in stream:
                if hasattr(event, 'type'):
                    if event.type == 'content_block_start':
                        if hasattr(event.content_block, 'type'):
                            if event.content_block.type == 'thinking':
                                yield f"data: {json.dumps({'type': 'thinking_start'})}\n\n"
                            elif event.content_block.type == 'text':
                                yield f"data: {json.dumps({'type': 'text_start'})}\n\n"
                    elif event.type == 'content_block_delta':
                        if hasattr(event.delta, 'type'):
                            if event.delta.type == 'thinking_delta':
                                yield f"data: {json.dumps({'type': 'thinking', 'text': event.delta.thinking})}\n\n"
                            elif event.delta.type == 'text_delta':
                                yield f"data: {json.dumps({'type': 'text', 'text': event.delta.text})}\n\n"
                    elif event.type == 'content_block_stop':
                        yield f"data: {json.dumps({'type': 'block_stop'})}\n\n"
                    elif event.type == 'message_stop':
                        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
