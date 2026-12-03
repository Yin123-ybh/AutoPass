from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import re
import threading

from service.api.db import app, db
from service.database.models import Card, Notice, Order, ProdInfo, TempOrder
from service.util.log import log
from service.util.message.qq import qqpush
from service.util.message.sms import sms_to_admin, sms_to_user
from service.util.message.smtp import mail_to_admin, mail_to_user
from service.util.message.tg import post_tg
from service.util.message.weixin import wxpush

executor = ThreadPoolExecutor(4)
_ORDER_LOCK = threading.Lock()


def _now_cn():
    return datetime.utcnow() + timedelta(hours=8)


def notify_success(out_order_id: str) -> bool:
    """幂等、线程安全地完成临时订单转正式订单并发放卡密。成功（或已处理）返回 True。"""
    if not out_order_id:
        return False

    with app.app_context():
        try:
            with _ORDER_LOCK:
                # 若正式订单已存在，视为幂等成功（防止支付通道重复回调报错）
                if Order.query.filter_by(out_order_id=out_order_id).first():
                    return True

                res = TempOrder.query.filter_by(out_order_id=out_order_id).first()
                if not res:
                    log(f"notify_success 未找到临时订单: {out_order_id}")
                    return False

                name = res.name
                payment = res.payment
                contact = res.contact
                contact_txt = res.contact_txt
                price = res.price
                num = res.num
                total_price = res.total_price
                auto = res.auto

                if not res.status:
                    with db.auto_commit_db():
                        updated = TempOrder.query.filter_by(
                            out_order_id=out_order_id, status=False
                        ).update({"status": True, "endtime": _now_cn()})
                    if updated != 1 and Order.query.filter_by(out_order_id=out_order_id).first():
                        return True

                return make_order(
                    out_order_id, name, payment, contact, contact_txt, price, num, total_price, auto
                )
        except Exception as e:
            log(f"notify_success 处理异常 ({out_order_id}): {e}")
            return False
        finally:
            # 若在后台线程中运行，及时清理线程局部 session
            if not app._get_current_object() or threading.current_thread() is not threading.main_thread():
                db.session.remove()


def _claim_single_card(prod_name: str):
    """原子占用一张未使用的卡密（或返回可重复使用卡密）"""
    for _ in range(5):
        candidate = Card.query.filter_by(prod_name=prod_name, isused=False).first()
        if not candidate:
            return None
        if candidate.reuse:
            return candidate.card
        with db.auto_commit_db():
            claimed = Card.query.filter_by(id=candidate.id, isused=False).update({"isused": True})
        if claimed == 1:
            return candidate.card
    return None


def make_order(out_order_id, name, payment, contact, contact_txt, price, num, total_price, auto) -> bool:
    """创建正式订单并发卡"""
    if Order.query.filter_by(out_order_id=out_order_id).first():
        return True

    status = True
    nums = max(1, int(num))

    if auto:
        first_card = Card.query.filter_by(prod_name=name, isused=False).first()
        if not first_card:
            card = None
            status = False
            log(f"{contact}购买的{name}缺货，卡密信息为空 (订单 {out_order_id})")
        elif first_card.reuse:
            card = first_card.card if nums == 1 else ",".join([first_card.card] * nums)
        else:
            claimed_cards = []
            for _ in range(nums):
                c = _claim_single_card(name)
                if c is None:
                    break
                claimed_cards.append(c)

            if not claimed_cards:
                card = None
                status = False
                log(f"{contact}购买的{name}缺货，卡密信息为空 (订单 {out_order_id})")
            elif len(claimed_cards) == nums:
                card = claimed_cards[0] if nums == 1 else ",".join(claimed_cards)
            else:
                missing = nums - len(claimed_cards)
                status = False
                card = ",".join(claimed_cards + ["【缺货待补发，请联系客服】"] * missing)
                log(f"{name}部分缺货 (订单 {out_order_id}): 需{nums}张，实发{len(claimed_cards)}张")
    else:
        card = "手工发货，请主动联系客服"

    try:
        with db.auto_commit_db():
            new_order = Order(
                out_order_id, name, payment, contact, contact_txt, price, nums, total_price, card, status, _now_cn()
            )
            db.session.add(new_order)
            ProdInfo.query.filter_by(name=name).update({"sales": ProdInfo.sales + nums})
    except Exception as e:
        log(f"订单创建失败 ({out_order_id}): {e}")
        return False

    data = {
        "out_order_id": out_order_id,
        "name": name,
        "payment": payment,
        "contact": contact,
        "contact_txt": contact_txt,
        "price": price,
        "num": nums,
        "total_price": total_price,
        "card": card,
        "status": status,
    }
    try:
        task(data)
    except Exception as e:
        log(f"订单通知任务异常 ({out_order_id}): {e}")
    return True


def task(data):
    try:
        notices = [x.to_json() for x in Notice.query.filter().all()]
    except Exception as e:
        log(e)
        return
    for i in notices:
        if i["user_switch"]:
            executor.submit(send_user, i["name"], i["config"], data)
        if i["admin_switch"]:
            executor.submit(send_admin, i["name"], i["config"], i["admin_account"], data)


def send_user(notice_name, config, data):
    if notice_name == "邮箱通知":
        if not re.match(r"^1[3-9]\d{9}$", str(data["contact"] or "")):
            try:
                mail_to_user(config, data)
            except Exception as e:
                log(e)
    else:
        if re.match(r"^1[3-9]\d{9}$", str(data["contact"] or "")):
            try:
                sms_to_user(config, data)
            except Exception as e:
                log(e)


def send_admin(notice_name, config, admin_account, data):
    if notice_name == "邮箱通知":
        try:
            mail_to_admin(config, admin_account, data)
        except Exception as e:
            log("邮箱通知失败")
            log(e)
    elif notice_name == "短信通知":
        try:
            sms_to_admin(config, admin_account, data)
        except Exception as e:
            log("短信通知失败")
            log(e)
    elif notice_name == "微信通知":
        try:
            wxpush(config, admin_account, data)
        except Exception as e:
            log("微信通知失败")
            log(e)
    elif notice_name == "TG通知":
        try:
            post_tg(config, admin_account, data)
        except Exception as e:
            log("TG通知失败")
            log(e)
    elif notice_name == "QQ通知":
        try:
            qqpush(config, admin_account, data)
        except Exception as e:
            log("QQ通知失败")
            log(e)
    else:
        log("接口参数错误")
