"""PayPal 支付模块 — 按量购买积分 + 订单记录 + 退款 + Webhook"""
import os, json, hashlib, hmac
import requests
from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import JSONResponse

from auth import get_current_user
from database import get_db, db_fetchone, db_execute, db_fetchall, DB_TYPE

router = APIRouter(prefix="/api/payment", tags=["payment"])

CREDIT_PACKS = [
    {"id": "small",  "credits": 10,  "price": 4.99,  "name": "10 Credits"},
    {"id": "medium", "credits": 30,  "price": 11.99, "name": "30 Credits"},
    {"id": "large",  "credits": 100, "price": 29.99, "name": "100 Credits"},
]

def _paypal_base():
    cid = os.getenv("PAYPAL_CLIENT_ID", "")
    sec = os.getenv("PAYPAL_SECRET", "")
    sandbox = "sandbox" in cid.lower() or not cid
    url = "https://api-m.sandbox.paypal.com" if sandbox else "https://api-m.paypal.com"
    return url, cid, sec, int(sandbox)

def _get_paypal_token():
    url, cid, sec, _ = _paypal_base()
    r = requests.post(f"{url}/v1/oauth2/token",
                      data={"grant_type": "client_credentials"},
                      auth=(cid, sec), timeout=10)
    r.raise_for_status()
    return r.json()["access_token"], url

# ─── 订单列表（用户查看自己的购买记录） ───
@router.get("/orders")
def list_orders(user=Depends(get_current_user)):
    with get_db() as db:
        rows = db_fetchall(db,
            "SELECT id, paypal_order_id, pack_name, credits, amount, currency, status, refund_amount, created_at "
            "FROM orders WHERE user_id = ? ORDER BY created_at DESC", (user["id"],))
        return {"orders": [dict(r) for r in rows]}

# ─── 消费明细 ───
@router.get("/usage")
def list_usage(user=Depends(get_current_user)):
    with get_db() as db:
        rows = db_fetchall(db,
            "SELECT id, task_id, video_name, modules, credits_used, remaining_credits, created_at "
            "FROM credit_usage WHERE user_id = ? ORDER BY created_at DESC", (user["id"],))
        return {"usage": [dict(r) for r in rows]}

# ─── 积分包列表 ───
@router.get("/packs")
def list_packs():
    return {"packs": CREDIT_PACKS}

# ─── 创建订单 ───
@router.post("/create-order")
def create_order(pack_id: str = "small", user=Depends(get_current_user)):
    pack = next((p for p in CREDIT_PACKS if p["id"] == pack_id), None)
    if not pack:
        raise HTTPException(400, "Invalid pack")

    token, base_url = _get_paypal_token()
    body = {
        "intent": "CAPTURE",
        "purchase_units": [{
            "amount": {"currency_code": "USD", "value": str(pack["price"])},
            "description": f"{pack['name']} - VideoLens AI",
            "custom_id": f"{user['id']}:{pack_id}"
        }],
        "application_context": {
            "return_url": os.getenv("SITE_URL", "http://localhost:8000") + "/app.html?paypal=success",
            "cancel_url": os.getenv("SITE_URL", "http://localhost:8000") + "/app.html?paypal=cancelled",
        }
    }
    r = requests.post(f"{base_url}/v2/checkout/orders", json=body,
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, timeout=15)
    r.raise_for_status()
    data = r.json()
    paypal_order_id = data["id"]

    # 记录订单到数据库
    with get_db() as db:
        if DB_TYPE == "mysql":
            cur = db.cursor()
            cur.execute(
                "INSERT INTO orders (user_id, paypal_order_id, pack_id, pack_name, credits, amount, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'pending')",
                (user["id"], paypal_order_id, pack_id, pack["name"], pack["credits"], pack["price"]))
            cur.close()
        else:
            db.execute(
                "INSERT INTO orders (user_id, paypal_order_id, pack_id, pack_name, credits, amount, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                (user["id"], paypal_order_id, pack_id, pack["name"], pack["credits"], pack["price"]))
        db.commit()

    approve_url = next((l["href"] for l in data.get("links", []) if l["rel"] == "approve"), None)
    return {"order_id": paypal_order_id, "approve_url": approve_url}

# ─── 捕获订单（用户支付后回调） ───
@router.post("/capture-order")
def capture_order(order_id: str = "", user=Depends(get_current_user)):
    """捕获 PayPal 订单，记录到数据库，给用户加积分"""
    if not order_id:
        raise HTTPException(400, "order_id required")

    # 检查订单状态，防止重复捕获
    with get_db() as db:
        existing = db_fetchone(db, "SELECT status FROM orders WHERE paypal_order_id = ?", (order_id,))
        if existing and existing["status"] == "completed":
            return {"success": True, "msg": "Already captured"}

    token, base_url = _get_paypal_token()
    r = requests.post(f"{base_url}/v2/checkout/orders/{order_id}/capture",
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, timeout=15)
    r.raise_for_status()
    data = r.json()

    if data.get("status") != "COMPLETED":
        with get_db() as db:
            db_execute(db, "UPDATE orders SET status = 'failed' WHERE paypal_order_id = ?", (order_id,))
            db.commit()
        raise HTTPException(400, f"Payment not completed: {data.get('status')}")

    # 解析购买信息
    unit = data.get("purchase_units", [{}])[0]
    capture_info = unit.get("payments", {}).get("captures", [{}])[0]
    capture_id = capture_info.get("id", "")
    amount_captured = float(capture_info.get("amount", {}).get("value", "0"))
    custom = unit.get("custom_id", "") or capture_info.get("custom_id", "")
    pack_id = custom.split(":")[-1] if ":" in custom else "small"
    pack = next((p for p in CREDIT_PACKS if p["id"] == pack_id), CREDIT_PACKS[0])

    with get_db() as db:
        db_execute(db,
            "UPDATE users SET credits = credits + ? WHERE id = ?",
            (pack["credits"], user["id"]))
        if DB_TYPE == "mysql":
            cur = db.cursor()
            cur.execute(
                "UPDATE orders SET status = 'completed', capture_id = %s WHERE paypal_order_id = %s",
                (capture_id, order_id))
            cur.close()
        else:
            db.execute(
                "UPDATE orders SET status = 'completed', capture_id = ? WHERE paypal_order_id = ?",
                (capture_id, order_id))
        db.commit()

    return {"success": True, "added": pack["credits"], "name": pack["name"]}

# ─── PayPal Webhook（异步通知，真正的付费监听） ───
@router.post("/webhook")
async def paypal_webhook(request: Request):
    """监听 PayPal 异步通知：支付成功 / 退款 / 争议"""
    try:
        body = await request.body()
        body_str = body.decode("utf-8")

        # 验证签名
        _, cid, sec, _ = _paypal_base()
        webhook_id = os.getenv("PAYPAL_WEBHOOK_ID", "")
        if webhook_id and sec:
            token, base_url = _get_paypal_token()
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}"
            }
            verify_data = {
                "auth_algo": request.headers.get("PAYPAL-AUTH-ALGO", ""),
                "cert_url": request.headers.get("PAYPAL-CERT-URL", ""),
                "transmission_id": request.headers.get("PAYPAL-TRANSMISSION-ID", ""),
                "transmission_sig": request.headers.get("PAYPAL-TRANSMISSION-SIG", ""),
                "transmission_time": request.headers.get("PAYPAL-TRANSMISSION-TIME", ""),
                "webhook_id": webhook_id,
                "webhook_event": json.loads(body_str)
            }
            v = requests.post(f"{base_url}/v1/notifications/verify-webhook-signature",
                              json=verify_data, headers=headers, timeout=10)
            if v.json().get("verification_status") != "SUCCESS":
                return {"status": "invalid_signature"}

        event = json.loads(body_str)
        event_type = event.get("event_type", "")

        if event_type == "CHECKOUT.ORDER.APPROVED":
            order_id = event["resource"]["id"]
            # 找到对应的用户，自动 capture
            with get_db() as db:
                order = db_fetchone(db, "SELECT user_id FROM orders WHERE paypal_order_id = ? AND status = 'pending'",
                                    (order_id,))
            if order:
                user = db_fetchone(db, "SELECT * FROM users WHERE id = ?", (order["user_id"],))
                if user:
                    # 自动捕获
                    token, base_url = _get_paypal_token()
                    cr = requests.post(f"{base_url}/v2/checkout/orders/{order_id}/capture",
                                       headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, timeout=15)
                    if cr.status_code in (200, 201):
                        cap_data = cr.json()
                        if cap_data.get("status") == "COMPLETED":
                            capture_full_order(order_id, order["user_id"], cap_data)

        elif event_type == "PAYMENT.CAPTURE.COMPLETED":
            capture_id = event["resource"]["id"]
            with get_db() as db:
                order = db_fetchone(db, "SELECT * FROM orders WHERE capture_id = ? AND status != 'completed'",
                                    (capture_id,))
            if order:
                capture_full_order(order.get("paypal_order_id", ""), order["user_id"], {"resource": event["resource"]})

        elif event_type == "PAYMENT.CAPTURE.REFUNDED":
            capture_id = event["resource"].get("id", "")
            refund_amount = float(event["resource"].get("amount", {}).get("value", "0"))
            with get_db() as db:
                if DB_TYPE == "mysql":
                    cur = db.cursor()
                    cur.execute(
                        "UPDATE orders SET status = 'refunded', refund_amount = %s WHERE capture_id = %s",
                        (refund_amount, capture_id))
                    cur.close()
                else:
                    db.execute(
                        "UPDATE orders SET status = 'refunded', refund_amount = ? WHERE capture_id = ?",
                        (refund_amount, capture_id))
                db.commit()

        return {"status": "ok"}

    except Exception as e:
        print(f"[Webhook Error] {e}")
        return {"status": "error", "detail": str(e)}

def capture_full_order(order_id: str, user_id: int, data: dict):
    """内部方法：捕获成功后的完整处理"""
    unit = data.get("purchase_units", [{}])[0] if "purchase_units" in data else data.get("resource", {})
    if not unit:
        unit = {"custom_id": f"{user_id}:small"}
    custom = unit.get("custom_id", f"{user_id}:small")
    pack_id = custom.split(":")[-1] if ":" in custom else "small"
    pack = next((p for p in CREDIT_PACKS if p["id"] == pack_id), CREDIT_PACKS[0])
    capture = unit.get("payments", {}).get("captures", [{}])[0]
    capture_id = capture.get("id", "")

    with get_db() as db:
        db_execute(db, "UPDATE users SET credits = credits + ? WHERE id = ?", (pack["credits"], user_id))
        if DB_TYPE == "mysql":
            cur = db.cursor()
            cur.execute(
                "UPDATE orders SET status = 'completed', capture_id = %s WHERE paypal_order_id = %s",
                (capture_id, order_id))
            cur.close()
        else:
            db.execute(
                "UPDATE orders SET status = 'completed', capture_id = ? WHERE paypal_order_id = ?",
                (capture_id, order_id))
        db.commit()

# ─── 退款（管理后台用） ───
@router.post("/refund")
def refund_order(order_id: str = "", user=Depends(get_current_user)):
    """退款（对已完成的订单发起退款）"""
    if not order_id:
        raise HTTPException(400, "order_id required")

    with get_db() as db:
        order = db_fetchone(db, "SELECT * FROM orders WHERE paypal_order_id = ? AND user_id = ?",
                            (order_id, user["id"]))
        if not order:
            raise HTTPException(404, "Order not found")
        if order["status"] != "completed":
            raise HTTPException(400, "Only completed orders can be refunded")
        if not order["capture_id"]:
            raise HTTPException(400, "No capture_id found")

    token, base_url = _get_paypal_token()
    refund_req = {
        "amount": {
            "value": str(order["amount"]),
            "currency_code": order.get("currency", "USD")
        }
    }
    r = requests.post(f"{base_url}/v2/payments/captures/{order['capture_id']}/refund",
                      json=refund_req,
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, timeout=15)
    if r.status_code not in (200, 201):
        raise HTTPException(400, f"Refund failed: {r.text}")

    refund_data = r.json()
    refund_id = refund_data.get("id", "")
    with get_db() as db:
        db_execute(db,
            "UPDATE users SET credits = credits - ? WHERE id = ? AND credits >= ?",
            (order["credits"], user["id"], order["credits"]))
        if DB_TYPE == "mysql":
            cur = db.cursor()
            cur.execute(
                "UPDATE orders SET status = 'refunded', refund_id = %s, refund_amount = %s WHERE id = %s",
                (refund_id, order["amount"], order["id"]))
            cur.close()
        else:
            db.execute(
                "UPDATE orders SET status = 'refunded', refund_id = ?, refund_amount = ? WHERE id = ?",
                (refund_id, order["amount"], order["id"]))
        db.commit()

    return {"success": True, "refund_id": refund_id, "amount": order["amount"]}
