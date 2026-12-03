from collections import OrderedDict
import hashlib
import hmac
import os
import threading
import requests

from service.util.log import log

# V免签通常部署于本机或内网容器，禁用系统代理探测防止误走外部代理以及 macOS Gunicorn fork 崩溃
_VMQ_HTTP = requests.Session()
_VMQ_HTTP.trust_env = False

# 缓存商户订单号 -> V免签内部 orderId，供前端轮询 check_pay 主动查单兜底（防异步回调偶发网络抖动）
_VMQ_ORDER_CACHE = OrderedDict()
_VMQ_CACHE_LOCK = threading.Lock()
_VMQ_CACHE_MAX = 2000


def _remember_vmq_order(out_trade_no: str, vmq_order_id: str):
    if not out_trade_no or not vmq_order_id:
        return
    with _VMQ_CACHE_LOCK:
        _VMQ_ORDER_CACHE[out_trade_no] = str(vmq_order_id)
        _VMQ_ORDER_CACHE.move_to_end(out_trade_no)
        while len(_VMQ_ORDER_CACHE) > _VMQ_CACHE_MAX:
            _VMQ_ORDER_CACHE.popitem(last=False)


def get_cached_vmq_order_id(out_trade_no: str):
    with _VMQ_CACHE_LOCK:
        return _VMQ_ORDER_CACHE.get(out_trade_no)


def _format_price(val):
    num = round(float(val), 2)
    if num == int(num):
        return int(num)
    return num


class VMQ(object):
    """Java / PHP 版 V免签零费率收款对接（含签名恒定时间比对、金额防篡改校验与主动查单兜底）"""

    def __init__(self, payment="wechat"):
        from service.util.pay.pay_config import get_config

        self.web_url = (os.getenv("PUBLIC_WEB_URL") or get_config("web_url") or "").strip().rstrip("/")
        if payment == "wechat":
            config = get_config("V免签微信")
            self.v_type = 1
        else:
            config = get_config("V免签支付宝")
            self.v_type = 2

        # 支持通过环境变量覆盖数据库配置，便于容器化与线上切换（无需改库）
        self.key = (os.getenv("VMQ_API_KEY") or config.get("KEY") or "").strip()
        self.host_api = (os.getenv("VMQ_API_URL") or config.get("API") or "").strip().rstrip("/")
        # 支持内网直连回调地址 VMQ_NOTIFY_URL（避免公网套 CDN/Cloudflare 拦截服务端回调）
        custom_notify = (os.getenv("VMQ_NOTIFY_URL") or config.get("NOTIFY_URL") or "").strip()
        self.notify = custom_notify if custom_notify else f"{self.web_url}/notify/vmq"

    def create_order(self, name, out_trade_no, total_price):
        formatted_price = _format_price(total_price)
        data = {
            "payId": out_trade_no,
            "type": self.v_type,
            "price": formatted_price,
            "param": out_trade_no,
            "notifyUrl": self.notify,
        }
        sign_raw = f"{data['payId']}{data['param']}{data['type']}{data['price']}{self.key}"
        data["sign"] = hashlib.md5(sign_raw.encode("utf-8")).hexdigest()

        try:
            # Java 版 V免签只接受表单参数，设置超时防止阻塞 worker
            r = _VMQ_HTTP.post(f"{self.host_api}/createOrder", data=data, timeout=10)
        except requests.RequestException as e:
            log(f"V免签 createOrder 网络异常: {e}")
            return False

        if r.status_code == 200:
            body = r.json()
            code = body.get("code")
            if code == 1:
                res = body["data"]
                _remember_vmq_order(out_trade_no, res.get("orderId"))
                return {
                    "qr_code": res["payUrl"],
                    "payjs_order_id": res["orderId"],
                    "reallyPrice": res["reallyPrice"],
                    "redirect": 2,
                }
            if code == -1:
                msg = body.get("msg") or "手机监控端状态掉线或无可用金额二维码，请稍后重试"
                log(f"V免签下单返回 -1: {body}")
                return {"qr_code": msg}
            log(f"V免签下单失败: {body}")
            return False

        log(f"V免签 HTTP 状态异常 {r.status_code}: {r.text[:200]}")
        return False

    def check(self, orderId):
        """根据 V免签内部 orderId 主动查询订单是否已支付"""
        if not orderId:
            return False
        try:
            r = _VMQ_HTTP.post(f"{self.host_api}/checkOrder", data={"orderId": orderId}, timeout=8)
            if r.status_code == 200 and r.json().get("code") == 1:
                return True
        except Exception as e:
            log(f"V免签 checkOrder 异常: {e}")
        return False

    def check_by_out_order(self, out_trade_no: str) -> bool:
        """根据商城订单号查询缓存中的 V免签 orderId 状态"""
        vmq_order_id = get_cached_vmq_order_id(out_trade_no)
        if not vmq_order_id:
            return False
        return self.check(vmq_order_id)

    def verify(self, data, expected_price=None) -> bool:
        """异步通知校验：签名恒定时间比对 + 订单号一致性 + 订单金额防篡改校验"""
        try:
            payload = dict(data)
            signature = (payload.get("sign") or "").strip().lower()
            pay_id = str(payload.get("payId") or "")
            param = str(payload.get("param") or "")
            v_type = str(payload.get("type") or "")
            price_str = str(payload.get("price") or "")
            really_price_str = str(payload.get("reallyPrice") or "")

            if not all([signature, pay_id, v_type, price_str, really_price_str, self.key]):
                return False

            # param 创建订单时固定传入 payId，防止跨单重放
            if param and param != pay_id:
                log(f"V免签回调 param 与 payId 不一致: payId={pay_id}, param={param}")
                return False

            expected_sig = hashlib.md5(
                f"{pay_id}{param}{v_type}{price_str}{really_price_str}{self.key}".encode("utf-8")
            ).hexdigest().lower()

            if not hmac.compare_digest(signature, expected_sig):
                log(f"V免签回调签名校验失败: payId={pay_id}")
                return False

            # 校验订单原始金额及实付浮动范围（兼容 V免签金额递增/递减免输入模式，杜绝 0.01 元篡改大额单）
            if expected_price is not None:
                cb_price = float(price_str)
                cb_really = float(really_price_str)
                target = float(expected_price)
                if abs(cb_price - target) >= 0.01:
                    log(f"V免签回调金额异常: payId={pay_id}, 期望={target}, 回调price={cb_price}")
                    return False
                if cb_really <= 0 or abs(cb_really - target) > 1.0:
                    log(f"V免签实付金额超出合理浮动范围: payId={pay_id}, 期望={target}, reallyPrice={cb_really}")
                    return False

            return True
        except Exception as e:
            log(f"V免签回调校验异常: {e}")
            return False
