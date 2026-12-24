"""OTC backend. Run: TWELVEDATA_API_KEY=... uvicorn main:app"""
import os, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

app = FastAPI(title="OTC")
KEY = os.getenv("TWELVEDATA_API_KEY", "")
NY, LDN, UTC = ZoneInfo("America/New_York"), ZoneInfo("Europe/London"), timezone.utc
SYMBOLS = "XAUUSD EURUSD GBPUSD USDJPY AUDUSD NZDUSD USDCAD USDCHF EURJPY GBPJPY".split()
SECONDS = {"15min": 900, "1h": 3600, "4h": 14400, "1day": 86400, "1week": 604800}
TTL = {"15min": 60, "1h": 300, "4h": 600, "1day": 900, "1week": 3600}
CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
cache = {}

async def get(key, ttl, url, params=None):
    if key in cache and time.time() - cache[key][0] < ttl:
        return cache[key][1]
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(url, params=params)
        r.raise_for_status()
        data = r.json()
    if isinstance(data, dict) and data.get("status") == "error":
        raise ValueError(data.get("message", "provider error"))
    cache[key] = (time.time(), data)
    return data

async def candles(sym, tf):
    data = await get((sym, tf), TTL[tf], "https://api.twelvedata.com/time_series", {
        "symbol": f"{sym[:3]}/{sym[3:]}", "interval": tf, "outputsize": 300,
        "timezone": "UTC", "apikey": KEY})
    return [{"t": datetime.fromisoformat(v["datetime"]).replace(tzinfo=UTC),
             **{k[0]: float(v[k]) for k in ("open", "high", "low", "close")}}
            for v in reversed(data["values"])]

def closed(c, tf):
    now = datetime.now(UTC)
    return [x for x in c if x["t"] + timedelta(seconds=SECONDS[tf]) <= now]

def swings(c, k=2):
    hi, lo = [], []
    for i in range(k, len(c) - k):
        w = c[i-k:i+k+1]
        if c[i]["h"] == max(x["h"] for x in w): hi.append(i)
        if c[i]["l"] == min(x["l"] for x in w): lo.append(i)
    return hi, lo

def structure(c, k=2):
    """Direction (+1/-1/0) from the last candle CLOSE beyond a confirmed swing."""
    hs, ls = map(set, swings(c, k))
    trend, label, hi, lo = 0, "unclear", None, None
    for i, x in enumerate(c):
        if i - k in hs: hi = c[i-k]["h"]
        if i - k in ls: lo = c[i-k]["l"]
        if hi is not None and x["c"] > hi:
            label, trend, hi = ("Bullish BOS" if trend == 1 else "Bullish MSS"), 1, None
        elif lo is not None and x["c"] < lo:
            label, trend, lo = ("Bearish BOS" if trend == -1 else "Bearish MSS"), -1, None
    return trend, label

def find_setup(c, d, extra):
    """Sweep -> displacement + MSS -> FVG -> discount/premium. d=+1 buy, -1 sell."""
    n = len(c)
    atr = sum(x["h"] - x["l"] for x in c[-50:]) / 50
    highs, lows = swings(c)
    own, opp = (lows, highs) if d == 1 else (highs, lows)
    ok, against = ("l", "h") if d == 1 else ("h", "l")
    for s in range(n - 3, n - 41, -1):
        levels = [c[i][ok] for i in own if s - 60 < i < s - 2] + extra
        if not any(d*(c[s][ok] - v) < 0 < d*(c[s]["c"] - v) for v in levels):
            continue
        prior = [i for i in opp if i < s - 1]
        if not prior: continue
        trigger = c[prior[-1]][against]
        m = next((i for i in range(s+1, n) if d*(c[i]["c"] - trigger) > 0), None)
        if m is None: continue
        if not any(d*(x["c"] - x["o"]) > 1.2*atr for x in c[s:m+1]): continue
        gaps = [i for i in range(s+1, min(m+2, n-1)) if d*(c[i+1][ok] - c[i-1][against]) > 0]
        if not gaps: continue
        g = gaps[-1]
        a, b = sorted((c[g-1][against], c[g+1][ok]))
        entry, stop = (a + b) / 2, c[s][ok] - d*0.1*atr
        extreme = (max if d == 1 else min)(x[against] for x in c[s:])
        if d*(entry - (c[s][ok] + extreme)/2) > 0: continue
        if any(d*(x[ok] - stop) <= 0 for x in c[s+1:]): continue
        return {"entry": entry, "stop": stop, "fvg": [a, b], "after": g + 2,
                "swept_at": c[s]["t"].isoformat()}
    return None

def session_name(now):
    ny, ldn = now.astimezone(NY), now.astimezone(LDN)
    if ny.weekday() == 5 or (ny.weekday() == 4 and ny.hour >= 17) or (ny.weekday() == 6 and ny.hour < 17):
        return "Market closed"
    names = []
    if ny.hour >= 20: names.append("Asian")
    if 8 <= ldn.hour < 17: names.append("London")
    if 8 <= ny.hour < 17: names.append("New York")
    if 2 <= ny.hour < 5: names.append("London kill zone")
    if 7 <= ny.hour < 10: names.append("New York kill zone")
    return ", ".join(names) or "Between sessions"

async def calendar(sym):
    events = await get("calendar", 3600, CAL_URL)
    ccys = {sym[:3], sym[3:]} - {"XAU"}
    now = datetime.now(UTC)
    out = [{**e, "at": datetime.fromisoformat(e["date"]).astimezone(UTC)}
           for e in events if e["country"] in ccys]
    return [{"title": e["title"], "currency": e["country"], "impact": e["impact"],
             "forecast": e.get("forecast"), "previous": e.get("previous"), "at": e["at"].isoformat(),
             "minutes": int((e["at"] - now).total_seconds() // 60)}
            for e in sorted(out, key=lambda e: e["at"]) if e["at"] > now - timedelta(hours=12)]

@app.get("/")
def index():
    return FileResponse("index.html")

@app.get("/api/analyze")
async def analyze(symbol: str, balance: float = Query(10000, gt=0), risk: float = Query(0.5, gt=0, le=5)):
    if symbol not in SYMBOLS: raise HTTPException(404, "Unknown symbol")
    if not KEY: raise HTTPException(500, "Set TWELVEDATA_API_KEY on the server")
    try:
        raw = {tf: await candles(symbol, tf) for tf in SECONDS}
        data = {tf: closed(c, tf) for tf, c in raw.items()}
        rate = 1.0  # value of 1 unit of the quote currency in USD
        if symbol[3:] != "USD":
            pair = symbol if symbol[:3] == "USD" else "USD" + symbol[3:]
            rate = 1 / (await candles(pair, "15min"))[-1]["c"]
    except Exception:
        raise HTTPException(502, "Market data unavailable (check the key, plan or rate limit). NO TRADE.")
    try:
        news = await calendar(symbol)
    except Exception:
        news = None

    now = datetime.now(UTC)
    m15, day, week = data["15min"], data["1day"], data["1week"]
    bias = {tf: structure(data[tf]) for tf in ("1week", "1day", "4h", "1h")}
    levels = {"PDH": day[-1]["h"], "PDL": day[-1]["l"], "PWH": week[-1]["h"], "PWL": week[-1]["l"],
              "Daily open": raw["1day"][-1]["o"], "Weekly open": raw["1week"][-1]["o"]}
    asia = [x for x in m15 if x["t"].astimezone(NY).hour >= 20]
    if asia:
        last = asia[-1]["t"].astimezone(NY).date()
        asia = [x for x in asia if x["t"].astimezone(NY).date() == last]
        levels |= {"Asia high": max(x["h"] for x in asia), "Asia low": min(x["l"] for x in asia)}

    d = bias["1day"][0] if bias["1day"][0] == bias["4h"][0] else 0
    reasons, signal = [], None
    if session_name(now) == "Market closed": reasons.append("Market is closed")
    if (now - m15[-1]["t"]).total_seconds() > 2700: reasons.append("Price data is stale")
    if news is None: reasons.append("Economic calendar unavailable")
    elif any(e["impact"] == "High" and -30 <= e["minutes"] <= 30 for e in news):
        reasons.append("High-impact news within 30 minutes")
    if d == 0: reasons.append("Daily and 4H structure do not agree")
    if not reasons:
        extra = [levels[k] for k in (("PDL", "Asia low") if d == 1 else ("PDH", "Asia high")) if k in levels]
        s = find_setup(m15, d, extra)
        if not s:
            reasons.append("No valid sweep, displacement, MSS and FVG in the right zone")
        else:
            entry, stop = s["entry"], s["stop"]
            dist = abs(entry - stop)
            pool = [levels["PDH" if d == 1 else "PDL"], levels["PWH" if d == 1 else "PWL"]]
            for tf in ("1h", "4h"):
                idx = swings(data[tf])[0 if d == 1 else 1]
                pool += [data[tf][i]["h" if d == 1 else "l"] for i in idx[-15:]]
            tps = sorted({p for p in pool if d*(p - entry) >= 2*dist}, reverse=d == -1)[:3]
            later = raw["15min"][s["after"]:]
            fill = next((i for i, x in enumerate(later) if d*(x["l" if d == 1 else "h"] - entry) <= 0), None)
            since = later if fill is None else later[fill:]
            if not tps:
                reasons.append("No liquidity target gives at least 1:2")
            elif any(d*(x["h" if d == 1 else "l"] - tps[0]) >= 0 for x in later) or \
                 any(d*(x["l" if d == 1 else "h"] - stop) <= 0 for x in since):
                reasons.append("Setup has already played out or been invalidated")
            else:
                lot = 100 if symbol == "XAUUSD" else 100000
                money = balance * risk / 100
                lots = int(money / (dist * lot * rate) * 100) / 100  # round down
                if lots < 0.01:
                    reasons.append("Minimum lot would exceed your risk limit")
                else:
                    loss = lots * dist * lot * rate
                    signal = {**s, "side": "BUY" if d == 1 else "SELL", "targets": tps,
                              "rr": [round(abs(t - entry)/dist, 2) for t in tps], "lots": lots,
                              "loss": round(loss, 2), "profit": round(loss*abs(tps[0]-entry)/dist, 2),
                              "status": "Waiting for entry" if fill is None else "Entry triggered"}
    return {"symbol": symbol, "price": raw["15min"][-1]["c"], "updated": raw["15min"][-1]["t"].isoformat(),
            "session": session_name(now), "bias": {k: {"dir": v[0], "label": v[1]} for k, v in bias.items()},
            "levels": levels, "signal": signal, "reasons": reasons, "news": news,
            "candles": {tf: [{"time": int(x["t"].timestamp()), "open": x["o"], "high": x["h"],
                              "low": x["l"], "close": x["c"]} for x in c] for tf, c in raw.items()}}
