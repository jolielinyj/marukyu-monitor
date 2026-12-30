import argparse
import json
import os
import re
import sys
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

TZ = ZoneInfo("Asia/Taipei")
ALLOWED_TIMES = {time(h, 45) for h in range(8, 17)}
SKIP_START = date(2026, 12, 30)
SKIP_END = date(2027, 1, 4)

PRODUCTS = [
    {
        "id": "1171020c1",
        "name_jp": "又玄",
        "name_en": "Yugen",
        "spec": "20g 罐裝",
        "expected_qty": "20g",
        "url": "https://www.marukyu-koyamaen.co.jp/english/shop/products/1171020c1",
    },
    {
        "id": "11a1040c1",
        "name_jp": "青嵐",
        "name_en": "Aoarashi",
        "spec": "40g 罐裝",
        "expected_qty": "40g",
        "url": "https://www.marukyu-koyamaen.co.jp/english/shop/products/11a1040c1",
    },
    {
        "id": "1191040c1",
        "name_jp": "五十鈴",
        "name_en": "Isuzu",
        "spec": "40g 罐裝",
        "expected_qty": "40g",
        "url": "https://www.marukyu-koyamaen.co.jp/english/shop/products/1191040c1",
    },
]

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
HOLIDAYS_FILE = BASE_DIR / "holidays.txt"


def load_holidays() -> set[date]:
    if not HOLIDAYS_FILE.exists():
        return set()
    holidays: set[date] = set()
    for line in HOLIDAYS_FILE.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            holidays.add(date.fromisoformat(s))
    return holidays


def is_skipped_date(now: datetime, holidays: set[date]) -> bool:
    d = now.date()
    return d.weekday() >= 5 or (SKIP_START <= d <= SKIP_END) or (d in holidays)


def default_item() -> dict[str, Any]:
    return {
        "last_valid_status": "UNKNOWN",
        "last_notified_in_stock": False,
        "consecutive_unknown_days": 0,
        "last_error_date": None,
        "last_error_notified_date": None,
    }


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"items": {p["id"]: default_item() for p in PRODUCTS}}
    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    data.setdefault("items", {})
    for p in PRODUCTS:
        data["items"].setdefault(p["id"], default_item())
    return data


def save_state(state: dict[str, Any]) -> None:
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def parse_price_jpy(text: str) -> str:
    m = re.search(r"(?:JPY|¥|￥)\s*([0-9][0-9,]*)", text, re.IGNORECASE)
    return m.group(1) if m else "未確認"


def inspect_product_page(page: Any, product: dict[str, str]) -> dict[str, str]:
    try:
        resp = page.goto(product["url"], wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1500)
        if resp is None or resp.status >= 400:
            return {"status": "UNKNOWN", "price": "未確認", "reason": f"HTTP {getattr(resp, 'status', None)}"}

        body = page.inner_text("body")
        low = body.lower()
        schema = {
            s
            for sc in page.locator('script[type="application/ld+json"]').all_inner_texts()
            for s in (["IN_STOCK"] if "InStock" in sc else []) + (["OUT_OF_STOCK"] if "OutOfStock" in sc else [])
        }
        btn = page.locator(
            'button:has-text("Add to Cart"), input[type="submit"][value*="Add to Cart"], button:has-text("Add to cart")'
        ).first
        can_add = (
            btn.count() > 0
            and btn.is_visible()
            and not btn.is_disabled()
            and (btn.get_attribute("aria-disabled") or "").lower() != "true"
        )
        has_out = any(k in low for k in ("out of stock", "sold out", "currently unavailable"))
        has_in = "in stock" in low

        if product["expected_qty"].lower() not in low:
            return {"status": "UNKNOWN", "price": parse_price_jpy(body), "reason": "規格未確認"}
        if (can_add and has_out and not has_in) or ({"IN_STOCK", "OUT_OF_STOCK"} <= schema):
            return {"status": "UNKNOWN", "price": parse_price_jpy(body), "reason": "庫存資訊矛盾"}

        if can_add or "IN_STOCK" in schema or (has_in and not has_out):
            status = "IN_STOCK"
        elif has_out or "OUT_OF_STOCK" in schema:
            status = "OUT_OF_STOCK"
        else:
            status = "UNKNOWN"

        return {"status": status, "price": parse_price_jpy(body), "reason": "ok"}
    except Exception as exc:
        return {"status": "UNKNOWN", "price": "未確認", "reason": str(exc)}


def format_restock(items: list[dict[str, str]], now_str: str) -> str:
    blocks = [
        "\n".join(
            [
                "🍵 丸久小山園補貨通知",
                f"🟢 商品名稱：{it['name_jp']} {it['name_en']}",
                f"📦 容量及包裝：{it['spec']}",
                f"💴 官方售價：{it['price']} JPY",
                f"🕐 偵測時間：{now_str}（台灣時間）",
                "📍 庫存狀態：已確認有貨",
            ]
        )
        for it in items
    ]
    return (
        "\n\n---\n\n".join(blocks)
        + "\n⚠️ 提醒：請自行確認台灣配送資格及官網對自動通知工具導流訂單的相關限制（本通知不提供導購連結）。"
    )


def send_webhook(text: str) -> None:
    url = os.environ.get("NOTIFY_WEBHOOK_URL", "").strip()
    if not url:
        print("[NOTIFY - STDOUT]\n" + text)
        return
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    req = Request(
        url,
        data=json.dumps({"content": text, "text": text}, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urlopen(req, timeout=15) as r:
        r.read()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--test-notify", action="store_true")
    args = ap.parse_args()

    now = datetime.now(TZ)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    if args.test_notify:
        send_webhook(format_restock([{**PRODUCTS[0], "price": "1,620（測試通知）"}], now_str))
        return 0

    if not args.force and (
        is_skipped_date(now, load_holidays()) or time(now.hour, now.minute) not in ALLOWED_TIMES
    ):
        return 0

    state, today_str = load_state(), now.date().isoformat()
    restocked, errors = [], []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        page = ctx.new_page()
        try:
            for prod in PRODUCTS:
                st = state["items"][prod["id"]]
                prev = st.get("last_valid_status", "UNKNOWN")
                res = inspect_product_page(page, prod)
                cur = res["status"]
                print(f"[{prod['id']}] {prod['name_jp']} -> {cur} ({res['reason']})")

                if cur == "UNKNOWN":
                    if st.get("last_error_date") != today_str:
                        st["consecutive_unknown_days"] = st.get("consecutive_unknown_days", 0) + 1
                        st["last_error_date"] = today_str
                    if (
                        st.get("consecutive_unknown_days", 0) >= 3
                        and st.get("last_error_notified_date") != today_str
                    ):
                        errors.append(f"{prod['name_jp']} {prod['name_en']}（{prod['spec']}）")
                        st["last_error_notified_date"] = today_str
                    continue

                st.update({"consecutive_unknown_days": 0, "last_error_date": None, "last_error_notified_date": None})
                if cur == "IN_STOCK":
                    if prev == "OUT_OF_STOCK" or (prev == "UNKNOWN" and not st.get("last_notified_in_stock", False)):
                        restocked.append({**prod, "price": res["price"]})
                        st["last_notified_in_stock"] = True
                else:
                    st["last_notified_in_stock"] = False
                st["last_valid_status"] = cur
        finally:
            ctx.close()
            browser.close()

    save_state(state)
    if restocked:
        send_webhook(format_restock(restocked, now_str))
    if errors:
        send_webhook(
            "⚠️ 丸久小山園監控異常通知\n"
            f"🕐 偵測時間：{now_str}（台灣時間）\n"
            "📍 狀況：以下商品已連續三個營業日無法正常判讀庫存：\n- "
            + "\n- ".join(errors)
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
