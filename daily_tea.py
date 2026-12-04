"""
daily_tea.py - fetch market news + prices, explain them in Gen Z terms, save to SQLite.

Setup:
    pip install requests anthropic
    export FINNHUB_API_KEY=...
    export ANTHROPIC_API_KEY=...
Run:
    python daily_tea.py
"""
import json
import os
import sqlite3
import re
import time
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
from datetime import date

import requests
import anthropic

FINNHUB_KEY = os.environ["FINNHUB_API_KEY"]
FRED_KEY = os.environ.get("FRED_API_KEY")  # optional: economy section is skipped without it
MODEL = "claude-sonnet-5-5"
MAX_STORIES = 5      # stories per batch
BATCHES = 3          # 3 batches x 5 = 15 stories a day (each batch = 1 AI call + 1 Korean call)
MAX_CANDIDATES = BATCHES * 15  # pre-scored articles; each batch picks its best 5 from its slice

FINNHUB_CATEGORIES = ["general", "forex", "crypto", "merger"]
GLOBAL_FEEDS = [  # extra outlets. Listed in public RSS directories; any that fail are skipped.
    "http://feeds.bbci.co.uk/news/business/rss.xml",
    "https://www.theguardian.com/business/economics/rss",
    "https://www.theguardian.com/politics/rss",
    "https://www.cnbc.com/id/20910258/device/rss/rss.html",
    "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "https://www.investing.com/rss/news_25.rss",
    "https://www.federalreserve.gov/feeds/press_all.xml",
]

# Languages to publish. English is generated first; others are localized from it.
# To add one later, add an entry here (and its UI strings in index.html).
LANGUAGES = {
    "ko": {
        "name": "Korean",
        "flavor": (
            "Write natural Korean in a MZ/Gen Z tone (friendly 해요체, light internet slang "
            "like 찐, 레전드, 갓생, 떡상/떡락, ㅋㅋ used sparingly). Use analogies that feel "
            "Korean: 편의점, 배달앱, 학교/학원, 카페, 아이돌 팬덤. Explain finance terms in "
            "plain Korean the first time. Keep tickers and numbers unchanged."
        ),
    },
}

# Economy indicators from FRED: (series_id, friendly name, FRED units, suffix)
FRED_SERIES = [
    ("FEDFUNDS", "Fed interest rate", "lin", "%"),
    ("CPIAUCSL", "Inflation (yearly price change)", "pc1", "%"),
    ("UNRATE", "Unemployment rate", "lin", "%"),
    ("DGS10", "10-year Treasury yield", "lin", "%"),
    ("T10Y2Y", "Yield curve (10yr minus 2yr)", "lin", "%"),
    ("GDPC1", "Economic growth (yearly GDP change)", "pc1", "%"),
]

# ---- Korea market coverage ----
KR_STORIES = 3
KR_FEEDS = [  # Korean economy RSS. Segye feeds were confirmed; verify the Yonhap one in a browser.
    "https://www.segye.com/Articles/RSSList/segye_economy.xml",
    "https://www.segyefn.com/views/rss/stock.xml",
    "https://www.yna.co.kr/rss/economy.xml",
]
KR_KEYWORDS = {
    "코스피": 3, "코스닥": 3, "환율": 3, "금리": 3, "한국은행": 3, "기준금리": 3,
    "삼성전자": 3, "SK하이닉스": 3, "반도체": 2, "수출": 2, "관세": 3, "물가": 2,
    "외국인": 2, "실적": 2, "인플레이션": 2, "부동산": 1, "증시": 2, "원달러": 3,
}
KR_FRED = [("DEXKOUS", "USD/KRW exchange rate (won per $1)", "lin", " KRW")]
KR_TICKERS = [("^KS11", "KOSPI"), ("^KQ11", "KOSDAQ"), ("005930.KS", "Samsung Electronics (005930)")]
KR_FOCUS = (
    "\n\nThese stories are about the SOUTH KOREAN market. Headlines may be in Korean; "
    "write your output in English. watchlist_prices are Korean indexes/stocks. Explain "
    "KOSPI/KOSDAQ and the won exchange rate simply, since beginners may not know them."
)

# Words that tend to signal market-moving news (weight = importance)
KEYWORDS = {
    "fed": 3, "interest rate": 3, "rate cut": 3, "rate hike": 3, "inflation": 3,
    "cpi": 3, "jobs report": 3, "recession": 3, "tariff": 3, "earnings": 2,
    "guidance": 2, "merger": 2, "acquisition": 2, "lawsuit": 2, "antitrust": 2,
    "sanctions": 2, "ban": 2, "oil": 2, "layoffs": 2, "ipo": 2, "bankruptcy": 2,
    "election": 2, "regulation": 2, "sec ": 1, "forecast": 1, "stock": 1,
}
DB_PATH = "tea.db"

# Tickers we track so stories can be tied to real price moves
WATCHLIST = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META", "SPY"]

STYLE_PROMPT = """You explain stock market news to total beginners in a fun Gen Z voice,
like a best friend spilling tea. Rules:
- Casual slang, but never so much that it's confusing. Keep it readable.
- Every story gets ONE simple everyday analogy (food, school, friend groups, etc).
- Define any finance jargon in plain words the first time you use it.
- Never promise outcomes. Predictions must be framed as scenarios ("if X, then maybe Y").
- Be honest when something is uncertain or when the news is mostly hype.
- Only use facts from the provided article and price data. Do not invent numbers.

Return ONLY valid JSON (no markdown fences) in this shape:
{"stories": [{
  "title": "catchy short title",
  "category": "markets | economy | tech | politics | crypto | commodities | companies | world",
  "what_happened": "2-3 sentences",
  "who_it_affects": "companies/sectors and why",
  "analogy": "one simple analogy",
  "simpler": "the same story in 2 sentences a 10-year-old would get, no jargon at all",
  "vibe_check": "bullish | bearish | mixed | unclear",
  "scenarios": ["if ..., then maybe ...", "if ..., then maybe ..."],
  "tickers": ["AAPL"],
  "source_url": "url from the input"
}],
"economy": [{
  "name": "indicator name exactly as given",
  "latest": "value exactly as given",
  "explain": "2 sentences: what this number means for regular people, with a simple analogy",
  "vibe_check": "bullish | bearish | mixed | unclear"
}]}
If no economy_data is provided, return "economy": []. Never change the numbers."""


def parse_rss(url, limit=25):
    """Read one RSS feed into Finnhub-style article dicts."""
    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    out = []
    for it in list(ET.fromstring(r.content).iter("item"))[:limit]:
        title = (it.findtext("title") or "").strip()
        if not title:
            continue
        try:
            ts = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
        except Exception:
            ts = time.time() - 6 * 3600  # unknown date: assume a few hours old
        desc = re.sub(r"<[^>]+>", "", it.findtext("description") or "").strip()[:400]
        out.append({"headline": title, "summary": desc, "source": url.split("/")[2],
                    "url": (it.findtext("link") or "").strip(), "datetime": ts, "related": ""})
    return out


def get_all_news():
    """Finnhub (general, forex, crypto, merger) + extra RSS outlets, merged."""
    articles = []
    for cat in FINNHUB_CATEGORIES:
        try:
            r = requests.get("https://finnhub.io/api/v1/news",
                             params={"category": cat, "token": FINNHUB_KEY}, timeout=20)
            r.raise_for_status()
            articles += r.json()
        except Exception as e:
            print(f"Finnhub {cat} failed: {e}")
    for url in GLOBAL_FEEDS:
        try:
            articles += parse_rss(url)
        except Exception as e:
            print(f"Feed failed {url}: {e}")
    print(f"Fetched {len(articles)} raw articles")
    return articles


def get_economy(series=None):
    """Latest + previous reading for each FRED indicator."""
    if not FRED_KEY:
        return []
    out = []
    for sid, name, units, suffix in (series or FRED_SERIES):
        try:
            r = requests.get(
                "https://api.stlouisfed.org/fred/series/observations",
                params={"series_id": sid, "api_key": FRED_KEY, "file_type": "json",
                        "sort_order": "desc", "limit": 10, "units": units},
                timeout=20,
            )
            r.raise_for_status()
            obs = [o for o in r.json()["observations"] if o["value"] != "."]
            if len(obs) < 2:
                continue
            latest, prev = float(obs[0]["value"]), float(obs[1]["value"])
            out.append({
                "name": name,
                "latest": f"{latest:.2f}{suffix}",
                "previous": f"{prev:.2f}{suffix}",
                "as_of": obs[0]["date"],
                "direction": "up" if latest > prev else "down" if latest < prev else "flat",
            })
        except Exception as e:  # one bad series shouldn't kill the run
            print(f"FRED {sid} failed: {e}")
    return out


def fetch_kr_news(n=15):
    """Read Korean economy RSS feeds, dedupe, rank by Korean keywords."""
    items, seen = [], set()
    for url in KR_FEEDS:
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            for it in ET.fromstring(r.content).iter("item"):
                title = (it.findtext("title") or "").strip()
                if not title or title in seen:
                    continue
                seen.add(title)
                desc = (it.findtext("description") or "").strip()[:400]
                items.append({"headline": title, "summary": desc,
                              "source": url.split("/")[2], "url": (it.findtext("link") or "").strip()})
        except Exception as e:
            print(f"KR feed failed {url}: {e}")
    def score(a):
        t = a["headline"] + " " + a["summary"]
        return sum(w for k, w in KR_KEYWORDS.items() if k in t)
    items.sort(key=score, reverse=True)
    return items[:n]


def get_kr_markets():
    """KOSPI, KOSDAQ, Samsung via Yahoo's unofficial chart endpoint (may break; failures are skipped)."""
    out = []
    for sym, name in KR_TICKERS:
        try:
            r = requests.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                params={"interval": "1d", "range": "5d"},
                headers={"User-Agent": "Mozilla/5.0"}, timeout=20,
            )
            r.raise_for_status()
            closes = [c for c in r.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"] if c]
            out.append({"name": name, "price": round(closes[-1], 2),
                        "change_pct": round((closes[-1] / closes[-2] - 1) * 100, 2)})
        except Exception as e:
            print(f"KR market {sym} failed: {e}")
    return out


def get_quote(ticker):
    r = requests.get(
        "https://finnhub.io/api/v1/quote",
        params={"symbol": ticker, "token": FINNHUB_KEY},
        timeout=20,
    )
    r.raise_for_status()
    q = r.json()
    return {"ticker": ticker, "price": q.get("c"), "change_pct": q.get("dp")}


def score_article(a):
    """Heuristic market-impact score: keywords + watchlist mentions + freshness."""
    text = (a.get("headline", "") + " " + a.get("summary", "")).lower()
    score = sum(w for k, w in KEYWORDS.items() if k in text)
    related = (a.get("related") or "").upper().split(",")
    score += 3 * sum(1 for t in WATCHLIST if t in related or t.lower() in text.split())
    age_h = max(0, (time.time() - a.get("datetime", 0)) / 3600)
    score += max(0, 3 - age_h / 8)  # fresh news gets up to +3
    return score


def _words(headline):
    return set(re.findall(r"[a-z0-9]{3,}", headline.lower()))


def pick_top_news(articles, n=MAX_CANDIDATES):
    """Cluster near-duplicate headlines, count how many outlets covered each ("buzz"),
    then rank by keywords + watchlist + freshness + buzz."""
    clusters = []
    for a in articles:
        h = a.get("headline", "").strip()
        if not h:
            continue
        w = _words(h)
        for c in clusters:
            if w and c["w"] and len(w & c["w"]) / len(w | c["w"]) >= 0.6:
                c["sources"].add(a.get("source", ""))
                if a.get("datetime", 0) > c["a"].get("datetime", 0):
                    c["a"] = a
                break
        else:
            clusters.append({"a": a, "w": w, "sources": {a.get("source", "")}})
    for c in clusters:
        c["buzz"] = len(c["sources"])
        c["score"] = score_article(c["a"]) + 2 * (c["buzz"] - 1)
    clusters.sort(key=lambda c: c["score"], reverse=True)
    return [
        {"headline": c["a"]["headline"], "summary": c["a"].get("summary", ""),
         "source": c["a"].get("source", ""), "url": c["a"].get("url", ""), "buzz": c["buzz"]}
        for c in clusters[:n]
    ]


def parse_json(msg):
    """Join the text blocks (skipping any thinking blocks) and parse the JSON inside."""
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    return json.loads(text[text.index("{"): text.rindex("}") + 1])


def ask_json(system, payload, max_tokens=8000, tries=3):
    """Call Claude and parse JSON. Retries (waiting out rate limits) and prints the real error."""
    client = anthropic.Anthropic()
    last = None
    for i in range(tries):
        try:
            msg = client.messages.create(
                model=MODEL, max_tokens=max_tokens, system=system,
                messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
            )
            if getattr(msg, "stop_reason", "") == "max_tokens":
                print("WARNING: reply was cut off (max_tokens), JSON may be incomplete")
            return parse_json(msg)
        except Exception as e:
            last = e
            m = str(e).lower()
            wait = 65 if ("429" in m or "rate" in m or "overloaded" in m or "529" in m) else 3
            print(f"Claude call attempt {i + 1} failed ({type(e).__name__}): {str(e)[:300]}")
            if i < tries - 1:
                time.sleep(wait)
    raise last


def analyze(news, quotes, economy, n=MAX_STORIES, focus=""):
    payload = {
        "today": str(date.today()),
        "task": f"Pick the {n} stories most likely to move markets for "
                "everyday investors (skip fluff, ads, and duplicates), then explain them.",
        "news": news,
        "watchlist_prices": quotes,
        "economy_data": economy,
    }
    result = ask_json(STYLE_PROMPT + focus, payload)
    buzz = {x["url"]: x.get("buzz", 1) for x in news if x.get("url")}
    for st in result.get("stories", []):
        st["buzz"] = buzz.get(st.get("source_url"), 1)
    return result


def localize(result, lang_code):
    """Rewrite the finished English result in another language (same stories, same order)."""
    lang = LANGUAGES[lang_code]
    system = (
        STYLE_PROMPT
        + f"\n\nYou will receive finished stories in English. Rewrite every human-readable "
        f"text field in {lang['name']}. {lang['flavor']} Keep the SAME number of stories in "
        "the SAME order. Keep JSON keys, vibe_check and category values (keep them in English), buzz, "
        "tickers, numbers, and source_url exactly as given. Do not use double quote characters "
        "inside text values (use single quotes instead) so the JSON stays valid. Return ONLY the JSON."
    )
    return ask_json(system, result)


def save(by_lang):
    """by_lang = {"en": {"stories": [...], "economy": [...]}, "ko": {...}}"""
    today = str(date.today())
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS stories_i18n "
        "(day TEXT, lang TEXT, position INTEGER, data TEXT)"
    )
    con.execute("DELETE FROM stories_i18n WHERE day = ?", (today,))  # safe re-runs
    for lang, res in by_lang.items():
        for i, s in enumerate(res["stories"]):
            con.execute(
                "INSERT INTO stories_i18n VALUES (?, ?, ?, ?)",
                (today, lang, i, json.dumps(s, ensure_ascii=False)),
            )
    con.commit()
    con.close()
    with open("latest.json", "w", encoding="utf-8") as f:
        json.dump({"day": today, **by_lang}, f, indent=2, ensure_ascii=False)


def main():
    candidates = pick_top_news(get_all_news())
    quotes = [get_quote(t) for t in WATCHLIST]
    economy = get_economy()
    per = max(1, len(candidates) // BATCHES)

    batches = []  # English results, one per batch
    for i in range(BATCHES):
        chunk = candidates[i * per:(i + 1) * per]
        if not chunk:
            break
        try:
            r = analyze(chunk, quotes, economy if i == 0 else [])
            r.setdefault("economy", [])
            batches.append(r)
        except Exception as e:
            print(f"Batch {i + 1} failed: {e}")
    if not batches:
        raise SystemExit("No stories generated")

    def merge(parts):
        return {"stories": [s for p in parts for s in p.get("stories", [])],
                "economy": parts[0].get("economy", [])}

    english = merge(batches)

    kr = None  # Korea section is optional; failures never block the global feed
    try:
        kr_news = fetch_kr_news()
        if kr_news:
            kr = analyze(kr_news, get_kr_markets(), get_economy(KR_FRED), n=KR_STORIES, focus=KR_FOCUS)
    except Exception as e:
        print(f"Korea section failed: {e}")

    def with_kr(base, kr_part):
        if kr_part:
            base["kr_stories"] = kr_part.get("stories", [])
            base["kr_economy"] = kr_part.get("economy", [])
        return base

    by_lang = {"en": with_kr(english, kr)}
    for code in LANGUAGES:
        try:
            loc = merge([localize(b, code) for b in batches])
            loc_kr = localize({"stories": kr["stories"], "economy": kr.get("economy", [])}, code) if kr else None
            by_lang[code] = with_kr(loc, loc_kr)
        except Exception as e:  # a failed translation shouldn't block English
            print(f"LOCALIZE {code} FAILED, site will show English: {e}")
    save(by_lang)
    print(f"Saved {len(english['stories'])} stories in {list(by_lang)}; Korea section: {bool(kr)}")


if __name__ == "__main__":
    main()
