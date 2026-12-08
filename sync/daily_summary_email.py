"""
ส่งอีเมลสรุปยอดขายประจำวันของ Load Dice (อ่านจาก Supabase อย่างเดียว)

รันต่อจาก sync_loyverse.py ใน GitHub Actions ทุกเช้า สรุปยอดของ "เมื่อวาน" ตามเวลาไทย
แล้วส่งเป็นอีเมลข้อความธรรมดาผ่าน SMTP ของ Gmail เพื่อให้ผู้ช่วยอ่านไปใส่ในสรุปประจำวัน

สคริปต์นี้ "อ่าน" ข้อมูลอย่างเดียว (GET) ไม่เขียนอะไรกลับเข้า Supabase

Environment variables:
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY  - ชุดเดียวกับที่ sync ใช้
  SMTP_USER          - บัญชี Gmail ที่ใช้ส่ง (เช่น xxx@gmail.com)
  SMTP_APP_PASSWORD  - App Password 16 ตัวของบัญชีนั้น (ไม่ใช่รหัสผ่านปกติ)
  SUMMARY_TO         - อีเมลผู้รับ (คั่นหลายคนด้วย ,) ถ้าไม่ใส่จะส่งเข้า SMTP_USER
  SUMMARY_DATE       - (ไม่บังคับ) YYYY-MM-DD ถ้าต้องการสรุปวันอื่น
  SMTP_HOST, SMTP_PORT - (ไม่บังคับ) ค่าเริ่มต้น smtp.gmail.com:465

ถ้ายังไม่ได้ตั้ง SMTP_USER / SMTP_APP_PASSWORD จะพิมพ์สรุปออก log แล้วจบแบบไม่ error
เพื่อไม่ให้ workflow sync ล้มเพราะขั้นนี้
"""

import os
import smtplib
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import requests

BANGKOK = timezone(timedelta(hours=7))
SHOP_NAME = "Load Dice"
TOP_N = 5


def supabase_get(base_url, key, path, params):
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    rows, offset, page = [], 0, 1000
    while True:
        # params เป็น list ของ tuple เพราะอาจมี key ซ้ำ (เช่น receipt_date gte/lt)
        query = list(params) + [("limit", page), ("offset", offset)]
        resp = requests.get(f"{base_url}/rest/v1/{path}", headers=headers, params=query, timeout=60)
        resp.raise_for_status()
        batch = resp.json()
        rows.extend(batch)
        if len(batch) < page:
            return rows
        offset += page


def day_range_utc(date_str):
    start_local = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=BANGKOK)
    end_local = start_local + timedelta(days=1)
    fmt = "%Y-%m-%dT%H:%M:%S+00:00"
    return start_local.astimezone(timezone.utc).strftime(fmt), end_local.astimezone(timezone.utc).strftime(fmt)


def num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def summarize(receipts, line_items, low_stock, last_sync):
    """คำนวณตัวเลขสรุป (pure function ทดสอบได้โดยไม่ต่อ Supabase)"""
    sales = [r for r in receipts if not r.get("cancelled") and (r.get("receipt_type") or "SALE").upper() != "REFUND"]
    refunds = [r for r in receipts if not r.get("cancelled") and (r.get("receipt_type") or "").upper() == "REFUND"]
    cancelled = [r for r in receipts if r.get("cancelled")]
    valid_ids = {r["id"] for r in sales}

    by_type = defaultdict(float)
    items = defaultdict(lambda: [0.0, 0.0])  # name -> [qty, money]
    for li in line_items:
        if li.get("receipt_id") not in valid_ids:
            continue
        money = num(li.get("total_money"))
        by_type[li.get("revenue_type") or "product_sale"] += money
        name = li.get("item_name") or "(ไม่มีชื่อ)"
        items[name][0] += num(li.get("quantity"))
        items[name][1] += money

    top = sorted(items.items(), key=lambda kv: kv[1][1], reverse=True)[:TOP_N]
    return {
        "net_sales": sum(num(r.get("total_money")) for r in sales),
        "discount": sum(num(r.get("total_discount")) for r in sales),
        "bills": len(sales),
        "refund_count": len(refunds),
        "refund_total": sum(num(r.get("total_money")) for r in refunds),
        "cancelled_count": len(cancelled),
        "game_rental": by_type.get("game_rental", 0.0),
        "product_sale": by_type.get("product_sale", 0.0),
        "top_items": [(name, qty, money) for name, (qty, money) in top],
        "low_stock": [(s.get("item_name") or s.get("item_id"), num(s.get("in_stock")), num(s.get("threshold"))) for s in low_stock],
        "last_sync": last_sync,
    }


def baht(v):
    return f"฿{v:,.2f}"


def render(date_str, s):
    lines = [
        f"รายงานประจำวัน {SHOP_NAME} วันที่ {date_str}",
        "",
        f"ยอดขายสุทธิ: {baht(s['net_sales'])}",
        f"จำนวนบิล: {s['bills']}",
        f"ส่วนลดรวม: {baht(s['discount'])}",
        f"ค่าบริการ/ค่าเช่าเกม: {baht(s['game_rental'])}",
        f"ขายสินค้า: {baht(s['product_sale'])}",
        f"คืนเงิน: {s['refund_count']} บิล ({baht(s['refund_total'])})",
        f"บิลยกเลิก: {s['cancelled_count']}",
        "",
        f"รายการขายดี {TOP_N} อันดับ:",
    ]
    if s["top_items"]:
        for i, (name, qty, money) in enumerate(s["top_items"], 1):
            lines.append(f"  {i}. {name} x{qty:g} = {baht(money)}")
    else:
        lines.append("  (ไม่มียอดขาย)")
    lines += ["", "สินค้าสต็อกต่ำกว่าเกณฑ์:"]
    if s["low_stock"]:
        for name, in_stock, threshold in s["low_stock"]:
            lines.append(f"  - {name}: เหลือ {in_stock:g} (เกณฑ์ {threshold:g})")
    else:
        lines.append("  (ไม่มี)")
    ls = s["last_sync"]
    if ls:
        lines += ["", f"สถานะ sync ล่าสุด: {ls.get('status')} เมื่อ {ls.get('run_at')} — {ls.get('message') or ''}"]
    return "\n".join(lines)


def send_email(subject, body):
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_APP_PASSWORD")
    if not user or not password:
        print("ยังไม่ได้ตั้ง SMTP_USER / SMTP_APP_PASSWORD จึงไม่ส่งอีเมล (แสดงสรุปใน log แทน)")
        return False
    to = [a.strip() for a in (os.environ.get("SUMMARY_TO") or user).split(",") if a.strip()]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, timeout=60) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)
    print(f"ส่งอีเมลสรุปถึง {len(to)} ผู้รับแล้ว")
    return True


def main():
    base_url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not base_url or not key:
        print("ขาด SUPABASE_URL หรือ SUPABASE_SERVICE_ROLE_KEY", file=sys.stderr)
        sys.exit(1)

    date_str = os.environ.get("SUMMARY_DATE") or (datetime.now(BANGKOK) - timedelta(days=1)).strftime("%Y-%m-%d")
    start, end = day_range_utc(date_str)
    date_filter = [("receipt_date", f"gte.{start}"), ("receipt_date", f"lt.{end}")]

    receipts = supabase_get(
        base_url, key, "receipts",
        [("select", "id,total_money,total_discount,cancelled,receipt_type:raw->>receipt_type")] + date_filter,
    )
    line_items = supabase_get(
        base_url, key, "receipt_line_items",
        [("select", "receipt_id,item_name,revenue_type,quantity,total_money")] + date_filter,
    )
    low_stock = supabase_get(base_url, key, "v_low_stock", [("select", "item_id,item_name,in_stock,threshold")])
    last = supabase_get(base_url, key, "sync_log", [("select", "run_at,status,message"), ("order", "run_at.desc")])[:1]

    s = summarize(receipts, line_items, low_stock, last[0] if last else None)
    body = render(date_str, s)
    print(body)
    send_email(f"รายงานประจำวัน {SHOP_NAME} {date_str} ยอดสุทธิ {baht(s['net_sales'])} {s['bills']} บิล", body)


if __name__ == "__main__":
    main()
