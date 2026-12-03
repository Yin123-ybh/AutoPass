import os
import re
from datetime import datetime, timedelta
from flask import Blueprint, request, jsonify
from service.database.models import Payment, ProdInfo, Config, Order, ProdCag, TempOrder
from service.util.order.create import make_pay_url, make_tmp_order, alipay_check, xunhu_check, vmq_check


from service.util.order.handle import make_order
#异步操作
from concurrent.futures import ThreadPoolExecutor
executor = ThreadPoolExecutor(10)

#日志记录
from service.util.log import log
from service.api.db import limiter

base = Blueprint('base', __name__,url_prefix='/api/v2')

#用户访问界面
@base.route('/')
def index():
    return 'base hello'

@base.route('/theme_list', methods=['get'])
def theme_list():
    info= {}
    # 系统信息
    try:
        prods = ProdInfo.query.filter_by(isactive = True).order_by(ProdInfo.sort).all()
        cags = ProdCag.query.filter().order_by(ProdCag.sort).all()
    except Exception as e:
        log(e)
        return '数据库异常', 503    
    prod_list =[x.to_json() for x in prods]
    cag_list = [x.to_json()['name'] for x in cags]
    tmp_cags = []
    for x in prod_list:
        if {'cag_name':x['cag_name'],'shops':[]} not in tmp_cags:
            tmp_cags.append({'cag_name':x['cag_name'],'shops':[]})
    sub_num = {}
    for index,i in enumerate(tmp_cags):
        sub_num[i['cag_name']] = index
    for i in prod_list:
        tmp_cags[sub_num[i['cag_name']]]['shops'].append(i)        
    new_cags = []
    for i in cag_list:
        for x in tmp_cags:
            if x['cag_name'] == i:
                new_cags.append(x)
    info['shops'] = new_cags   
    info['shops2'] = prod_list
    # 主题
    res = Config.query.filter_by(name = 'theme').first()
    info['theme'] = res.to_json()['info']
    return jsonify(info)

@base.route('/detail/<int:shop_id>', methods=['get'])
def detail(shop_id):
    try:
        prod = ProdInfo.query.filter_by(id = shop_id).first_or_404('Product not exist')
    except Exception as e:
        log(e)
        return '数据库异常', 503   
    res = prod.detail_json()
    try:
        if len(res['price_wholesale']) >5:
            price = res['price_wholesale'].split('#')[1]
            num = res['price_wholesale'].split('#')[0]
            prices = price.split(',')
            # 处理数量列表
            nums = []
            temp = num.split(',')
            s = len(temp)
            if s == 1:
                nums.append('1~'+temp[0])
                nums.append(str(int(temp[0])+1)+'~')
            elif s == 2:
                nums.append('1~'+temp[0])
                nums.append(str(int(temp[0])+1)+'~'+temp[1])
                nums.append(str(int(temp[1])+1)+'~')
            elif s == 3:
                nums.append('1~'+temp[0])
                nums.append(str(int(temp[0])+1)+'~'+temp[1])
                nums.append(str(int(temp[1])+1)+'~'+temp[2])
                nums.append(str(int(temp[2])+1)+'~')
            else:
                pass
            res['pifa'] = {'nums':nums,'prices':prices,'slice':temp}
    except:
        pass
    return jsonify(res)

@base.route('/get_order', methods=['POST']) #联系方式查询
@limiter.limit("5 per minute", override_defaults=False)
def get_order():
    # print(request.json)
    # print(request.args)
    contact = request.json.get('contact',None)
    # contact = request.args.get('contact',None)
    if not contact:
        return '参数丢失', 404
    try:
        orders = Order.query.filter_by(contact = contact).limit(2).all()
    except Exception as e:
        log(e)
        return '数据库异常', 503   
    if orders:
        order = orders[-1].check_card() # {}
        time_count = datetime.utcnow()+timedelta(hours=8)-datetime.strptime(order['updatetime'],'%Y-%m-%d %H:%M') 
        if time_count.days:
            return 'not found', 200
        else:
            if time_count.seconds < 7200:
                return jsonify(order)
    return 'not found', 200


@base.route('/get_pay_url', methods=['post'])
@limiter.limit("10/minute;20/hour;40/day", override_defaults=False)
def get_pay_url():  # 传递名称、支付方式、订单号，购买数量，联系方式---》推算价格
    out_order_id = request.json.get('out_order_id',None)
    name = request.json.get('name',None)
    payment = request.json.get('payment',None)
    contact = request.json.get('contact',None)
    contact_txt = request.json.get('contact_txt',None)
    num = request.json.get('num',None)
    if payment not in ['支付宝当面付','虎皮椒微信','虎皮椒支付宝','码支付微信','码支付支付宝','码支付QQ','PAYJS支付宝','PAYJS微信','微信官方接口','易支付QQ','易支付微信','易支付支付宝','Mugglepay','YunGouOS','YunGouOS_WXPAY','V免签微信','V免签支付宝','QQ钱包','随便付','Stripe支付宝','Stripe微信','云免签微信','云免签支付宝','迅虎微信']:
        return '暂无该支付接口', 404
    if not all([name,out_order_id,contact,num]):
        return '参数丢失', 404
    num = int(num) 
    if num < 1:
        return '数量不正确', 404
    if len(out_order_id) != 27:
        return '不支持的订单号', 404
    # 创建临时订单
    r = make_tmp_order(out_order_id,name,payment,contact,contact_txt,num)
    if r:
        return jsonify(r)
    return '调用支付接口失败', 400

## 本地检测--》尝试改为服务器检测，避免用户支付过程退出页面
@base.route('/check_pay', methods=['post']) #检测状态或取消订单
@limiter.limit("6/minute;40/hour;400/day", override_defaults=False)
def check_pay():
    # print(request.json)
    out_order_id = request.json.get('out_order_id',None)
    payment = request.json.get('payment',None) #支付方式
    if not out_order_id or len(out_order_id) !=27:
        return '参数丢失', 404
    # 订单校验
    if TempOrder.query.filter_by(out_order_id = out_order_id,status = True).first():
        return jsonify({'msg':'success'})
    if payment and payment == '支付宝当面付':   # 未知失败原因
        executor.submit(alipay_check,out_order_id)  # 新增主动查询
    if payment in ('虎皮椒支付宝','虎皮椒微信'):  # 虎皮椒主动查询（本地部署无公网回调）
        executor.submit(xunhu_check, payment, out_order_id)
    if payment in ('V免签支付宝','V免签微信'):  # V免签主动查询兜底
        executor.submit(vmq_check, payment, out_order_id)
    return jsonify({'msg':'not paid'})  #支付状态校验            

## 自动校验
@base.route('/check_pay_auto', methods=['post']) #检测状态或取消订单
@limiter.limit("40/minute;600/hour;1000/day", override_defaults=False)
def check_pay_auto():
    # print(request.json)
    out_order_id = request.json.get('out_order_id',None)
    payment = request.json.get('payment',None) #支付方式
    if not out_order_id or len(out_order_id) !=27:
        return '参数丢失', 404
    # 订单校验
    if TempOrder.query.filter_by(out_order_id = out_order_id,status = True).first():
        return jsonify({'msg':'success'})
    if payment and payment == '支付宝当面付':   # 未知失败原因
        executor.submit(alipay_check,out_order_id)  # 新增主动查询
    if payment in ('虎皮椒支付宝','虎皮椒微信'):  # 虎皮椒主动查询（本地部署无公网回调）
        executor.submit(xunhu_check, payment, out_order_id)
    if payment in ('V免签支付宝','V免签微信'):  # V免签主动查询兜底
        executor.submit(vmq_check, payment, out_order_id)
    return jsonify({'msg':'not paid'})  #支付状态校验     


@base.route('/get_card', methods=['post']) #已售订单信息--自动查询
@limiter.limit("20/minute;120/hour", override_defaults=False)
def get_card():
    out_order_id = request.json.get('out_order_id',None)
    if not out_order_id:
        return '参数丢失', 404
    try:
        card = Order.query.filter_by(out_order_id = out_order_id).first()
        if card:
            return jsonify(card.only_card())    #返回卡密和订单时间
    except Exception as e:
        log(e)
        # time.sleep()      
        return '订单创建失败', 400        
   
    return '订单丢失', 404
    

@base.route('/get_system', methods=['get'])
def get_system():
    try:
        res = Config.query.filter().all()
        info = {}
        for i in [x.to_json2() for x in res]:
            info[i['name']] = i
        pays =  Payment.query.filter_by(isactive = True).all()
        info['pays'] = [x.enable_json() for x in pays]  # ({'pays':['支付宝当面付','码支付微信','PAYJS支付宝'],'icons':['支付宝当面付','码支付微信','PAYJS支付宝']})
        return jsonify(info)
    except:
        return '数据库异常', 503


# ========== 网页认证中心代理（转发到机器人 web_verify API） ==========
import requests as _requests

# 禁用系统代理探测（避免内网转发误走宿主机代理，同时消除 macOS Gunicorn fork 后调用 _scproxy 崩溃问题）
_INTERNAL_HTTP = _requests.Session()
_INTERNAL_HTTP.trust_env = False


def _web_verify_cfg():
    url = (os.getenv("WEB_VERIFY_URL") or "http://127.0.0.1:5001").strip().rstrip("/")
    token = (os.getenv("WEB_VERIFY_TOKEN") or "").strip()
    return url, token


@base.route('/web_verify/start', methods=['post'])
@limiter.limit("12/minute;60/hour", override_defaults=False)
def web_verify_start():
    """网页认证中心：核销卡密并启动认证任务"""
    url, token = _web_verify_cfg()
    if not token:
        log("未配置环境变量 WEB_VERIFY_TOKEN")
        return jsonify({"success": False, "message": "认证服务配置未就绪，请联系管理员"}), 503
    try:
        resp = _INTERNAL_HTTP.post(
            f"{url}/api/web_verify/start",
            json=request.get_json(silent=True) or {},
            headers={"X-Auth-Token": token},
            timeout=12,
        )
        return jsonify(resp.json()), resp.status_code
    except Exception as e:
        log(f"web_verify 代理异常: {e}")
        return jsonify({"success": False, "message": "认证服务暂不可用，请稍后再试"}), 502


@base.route('/web_verify/status/<job_id>', methods=['get'])
@limiter.limit("90/minute;1800/hour", override_defaults=False)
def web_verify_status(job_id):
    """网页认证中心：轮询认证进度"""
    if not re.fullmatch(r"[0-9a-f]{16,32}", job_id or ""):
        return jsonify({"success": False, "message": "无效的任务ID"}), 400
    url, token = _web_verify_cfg()
    if not token:
        return jsonify({"success": False, "message": "认证服务配置未就绪"}), 503
    try:
        resp = _INTERNAL_HTTP.get(
            f"{url}/api/web_verify/status/{job_id}",
            headers={"X-Auth-Token": token},
            timeout=10,
        )
        return jsonify(resp.json()), resp.status_code
    except Exception as e:
        log(f"web_verify 状态查询异常: {e}")
        return jsonify({"success": False, "message": "认证服务暂不可用，请稍后再试"}), 502
    