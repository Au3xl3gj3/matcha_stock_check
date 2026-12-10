"""
丸久小山園 抹茶庫存檢查 → 推送到 Telegram

用法：
    pip install requests beautifulsoup4
    export TG_BOT_TOKEN="123456:ABC..."
    export TG_CHAT_ID="123456789"
    python matcha_stock_bot.py                     # 正式執行，推送到 Telegram
    python matcha_stock_bot.py --debug <商品網址>   # 印出判斷依據、存 debug.html
    python matcha_stock_bot.py --selftest           # 用假資料測試「有貨」路徑與推播格式

把下面 PRODUCTS 換成你想追蹤的商品頁網址（在官網點進商品，複製網址列即可）。
"""

import json
import os
import re
import sys
import time

from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

TW = ZoneInfo("Asia/Taipei")  # GitHub 主機是 UTC，時間一律換成台灣時間

# ===== 1. 要追蹤的商品（名稱只是顯示用，可自訂） =====
PRODUCTS = {
    "和光 Wako": "https://www.marukyu-koyamaen.co.jp/english/shop/products/1161020c1",
    "雲鶴 Unkaku": "https://www.marukyu-koyamaen.co.jp/english/shop/products/1141020c1",
    # "又玄 Yugen":  "https://www.marukyu-koyamaen.co.jp/english/shop/products/yyyyyyy",
}

# 推播規則：
#   - 任何品項「缺貨 → 有貨」：立刻推播 🔔
#   - 任何品項「有貨 → 缺貨」：NOTIFY_SOLD_OUT=True 時推播
#   - 每天 DAILY_REPORT_HOUR（台灣時間）之後第一次執行：推一份完整報告，確認機器人還活著
#     （設成 None 就不推每日報告）
NOTIFY_SOLD_OUT = True
DAILY_REPORT_HOUR = 9

# True = 每次執行都推一份完整報告（每 10 分鐘一則）；False = 只在狀態改變時推
ALWAYS_NOTIFY = True

# 上次的庫存狀態存在這個檔案（GitHub Actions 會用 cache 保存它）
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,ja;q=0.8",
}

OUT_OF_STOCK_WORDS = ["out of stock", "sold out", "在庫切れ", "品切れ", "売り切れ"]


# ---------- 價格 ----------
def _fmt_yen(value) -> str:
    try:
        return f"¥{int(float(value)):,}"
    except (TypeError, ValueError):
        return ""


def _single_price(soup: BeautifulSoup) -> str:
    """單一規格商品的價格：先找結構化資料，再找頁面上的價格文字。"""
    # 1) JSON-LD（SEO 用的結構化資料，通常有 price）
    for s in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(s.string or "")
        except ValueError:
            continue
        items = data.get("@graph", [data]) if isinstance(data, dict) else data
        for it in items if isinstance(items, list) else []:
            offers = it.get("offers") if isinstance(it, dict) else None
            if isinstance(offers, list):
                offers = offers[0] if offers else None
            if isinstance(offers, dict) and offers.get("price"):
                return _fmt_yen(offers["price"])
    # 2) meta / 頁面上的價格區塊（取第一個 ¥ 金額）
    meta = soup.select_one('meta[itemprop="price"], meta[property="product:price:amount"]')
    if meta and meta.get("content"):
        return _fmt_yen(meta["content"])
    price_tag = soup.select_one(".summary .price, p.price, span.price, .price")
    if price_tag:
        m = re.search(r"¥\s?[\d,]+", price_tag.get_text(" ", strip=True))
        if m:
            return m.group(0).replace(" ", "")
    return ""


# ---------- 庫存 ----------
def parse_product(html: str) -> list[tuple[str, bool, str]]:
    """回傳 [(規格名稱, 是否有貨, 價格), ...]。單一規格商品回傳一筆。"""
    soup = BeautifulSoup(html, "html.parser")

    # (a) 多規格商品（例如 20g / 40g / 100g）：各規格的庫存和價格都在這段 JSON 裡
    form = soup.select_one("form.variations_form[data-product_variations]")
    if form:
        try:
            variations = json.loads(form["data-product_variations"])
            results = []
            for v in variations:
                label = " / ".join(str(x) for x in v.get("attributes", {}).values()) or "default"
                price = _fmt_yen(v.get("display_price"))
                results.append((label, bool(v.get("is_in_stock")), price))
            if results:
                return results
        except (ValueError, TypeError):
            pass

    price = _single_price(soup)

    # (b) 單一規格：看 <body> 或商品區塊上的 class：instock / outofstock
    for tag in [soup.body] + soup.select("div.product, div[id^=product-], li.product"):
        if not tag:
            continue
        classes = " ".join(tag.get("class", []))
        if "outofstock" in classes:
            return [("default", False, price)]
        if "instock" in classes:
            return [("default", True, price)]

    stock_tag = soup.select_one("p.stock")
    if stock_tag:
        text = stock_tag.get_text(" ", strip=True).lower()
        return [("default", not any(w in text for w in OUT_OF_STOCK_WORDS), price)]

    # (c) 最後手段：頁面沒出現缺貨字樣 → 視為有貨
    #     （未登入時官網不顯示「加入購物車」按鈕，所以不能拿按鈕判斷）
    page_text = soup.get_text(" ", strip=True).lower()
    return [("default", not any(w in page_text for w in OUT_OF_STOCK_WORDS), price)]


def check_product(url: str) -> list[tuple[str, bool, str]]:
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    return parse_product(resp.text)


# ---------- Telegram ----------
def send_telegram(text: str) -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("[warn] 未設定 TG_BOT_TOKEN / TG_CHAT_ID，沒有推播，只印出訊息。")
        print(f"       目前讀到 TG_BOT_TOKEN={'有' if TG_BOT_TOKEN else '空的'}，"
              f"TG_CHAT_ID={'有' if TG_CHAT_ID else '空的'}")
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
        data={
            "chat_id": TG_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        },
        timeout=30,
    )
    if not r.ok:
        # 把 Telegram 回傳的錯誤原因印出來，例如 chat not found / Unauthorized
        print(f"[error] Telegram 推播失敗 HTTP {r.status_code}: {r.text}")
        r.raise_for_status()
    print("[ok] 已推送到 Telegram")


def build_report(all_results: dict, title: str = "🍵 <b>丸久小山園 抹茶庫存</b>") -> tuple[str, bool]:
    """all_results: {名稱: (url, [(規格, 有貨, 價格)] 或 Exception)}"""
    lines = [title, datetime.now(TW).strftime("%Y-%m-%d %H:%M"), ""]
    any_in_stock = False
    for name, (url, results) in all_results.items():
        if isinstance(results, Exception):
            lines.append(f'⚠️ <a href="{url}">{name}</a>：檢查失敗 ({type(results).__name__})')
            continue
        for label, in_stock, price in results:
            any_in_stock |= in_stock
            icon = "✅ 有貨" if in_stock else "❌ 缺貨"
            size = "" if label == "default" else f" {label}"
            price_s = f"　{price}" if price else ""
            lines.append(f'{icon}　<a href="{url}">{name}</a>{size}{price_s}')
    return "\n".join(lines), any_in_stock


def main() -> int:
    all_results = {}
    for name, url in PRODUCTS.items():
        try:
            all_results[name] = (url, check_product(url))
        except Exception as e:  # 網站掛掉、被擋等
            all_results[name] = (url, e)
        time.sleep(2)  # 對官網客氣一點

    text, _ = build_report(all_results)
    print(re.sub(r"<[^>]+>", "", text))

    # ---- 和上次狀態比對 ----
    state = load_state()
    prev = state.get("stock", {})
    now_stock, restocked, sold_out = {}, [], []
    for name, (url, results) in all_results.items():
        if isinstance(results, Exception):
            # 檢查失敗就沿用上次狀態，避免網站暫時掛掉時誤報
            now_stock.update({k: v for k, v in prev.items() if k.startswith(name + "|")})
            continue
        for label, in_stock, price in results:
            key = f"{name}|{label}"
            now_stock[key] = in_stock
            disp = name if label == "default" else f"{name} {label}"
            line = f'<a href="{url}">{disp}</a>' + (f"　{price}" if price else "")
            if key in prev and prev[key] != in_stock:
                (restocked if in_stock else sold_out).append(line)

    msgs = []
    if restocked:
        msgs.append("🔔 <b>補貨了！</b>\n" + "\n".join("✅ " + l for l in restocked))
    if sold_out and NOTIFY_SOLD_OUT:
        msgs.append("😢 <b>又賣完了</b>\n" + "\n".join("❌ " + l for l in sold_out))

    now = datetime.now(TW)
    today = now.strftime("%Y-%m-%d")
    first_run = not prev
    daily_due = (DAILY_REPORT_HOUR is not None and now.hour >= DAILY_REPORT_HOUR
                 and state.get("last_daily") != today)
    if ALWAYS_NOTIFY or first_run or daily_due:
        msgs.append(text)
        if daily_due:
            state["last_daily"] = today

    for m in msgs:
        send_telegram(m)
    if not msgs:
        print("狀態沒變，不推播。")

    state["stock"] = now_stock
    save_state(state)
    return 0


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ---------- 除錯 / 自我測試 ----------
def debug(url: str) -> None:
    """印出判斷依據，並把 HTML 存成 debug.html，方便對照。"""
    html = requests.get(url, headers=HEADERS, timeout=30).text
    with open("debug.html", "w", encoding="utf-8") as f:
        f.write(html)
    soup = BeautifulSoup(html, "html.parser")
    print("body class      :", soup.body.get("class") if soup.body else None)
    form = soup.select_one("form.variations_form[data-product_variations]")
    if form:
        print("規格原始資料    :")
        for v in json.loads(form["data-product_variations"]):
            print("   ", v.get("attributes"), "is_in_stock =", v.get("is_in_stock"),
                  "price =", v.get("display_price"), "|", re.sub(r"<[^>]+>", "", v.get("availability_html", "")).strip())
    print("p.stock         :", [t.get_text(strip=True) for t in soup.select("p.stock")])
    print("判斷結果        :", parse_product(html))


def selftest() -> None:
    """用假的 HTML 模擬『有貨』，確認判斷邏輯和 Telegram 推播都正常。"""
    fake_variations = json.dumps([
        {"attributes": {"attribute_size": "20g"}, "is_in_stock": True, "display_price": 1620},
        {"attributes": {"attribute_size": "40g"}, "is_in_stock": False, "display_price": 3240},
    ])
    fake_multi = f"<form class='variations_form' data-product_variations='{fake_variations}'></form>"
    fake_single = '<body class="instock"><p class="price">¥2,700</p></body>'
    res = {
        "測試-多規格": ("https://example.com/a", parse_product(fake_multi)),
        "測試-單規格": ("https://example.com/b", parse_product(fake_single)),
    }
    text, any_in_stock = build_report(res)
    text = "🧪 <b>[測試訊息]</b>\n" + text
    print(re.sub(r"<[^>]+>", "", text))
    assert any_in_stock, "selftest 失敗：應判斷為有貨"
    send_telegram(text)
    print("selftest OK")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--debug":
        debug(sys.argv[2])
    elif len(sys.argv) == 2 and sys.argv[1] == "--selftest":
        selftest()
    else:
        sys.exit(main())
