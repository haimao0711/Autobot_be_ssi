from django.utils import timezone
from django.db import connection, close_old_connections
from datetime import datetime
import pytz

from apps.authencation.user.models import User
from apps.account.models import Account

from apps.stock.models import Stock
from apps.stock.enums import DownloadStatusEnum
from apps.stock.services import DownloadService, StockService

from apps.configuration.details.models import Configuration
from apps.configuration.details.services import ConfigurationServices
from apps.configuration.candle.enums import CandleEnum
from apps.stock.models import StockM1, StockD1, StockM5, StockM15, StockH1

from apps.trading.enum.enums import ChartType
from apps.trading.service.constants import VALID_TIME_REQUEST_BUY, VALID_TIME_REQUEST_SELL
from apps.trading.service.download import download_data, download_sales_volume, download_market_snapshot_bulk, VNIndexManager
from apps.trading.service.helper import (render_message, round_to_nearest_hundred, should_sell_take_profit, should_take_profit_bolinger, is_valid_time_to_buy, is_valid_time_to_sell,
                                         send_telegram_message, send_telegram_message_batch, should_buy, should_buy_following, should_buy_trading, should_sell, should_sell_trading)
from apps.trading.service.utils import round_up_to_unit, round_to_unit, revert_status_request_trade, get_percent_in_de, calculate_ladder_prices
from apps.trading.service.hand_trade_state import (
    acquire_trading_scan_lock,
    attach_hand_trade_session,
    clear_take_profit_session,
    get_active_session_symbols,
    has_active_hand_trade_session,
    has_active_take_profit_session,
    is_hand_trade_session_active,
    is_take_profit_session_active,
    release_trading_scan_lock,
    should_cleanup_hand_trade_session,
    start_take_profit_session,
)
from apps.telegram.sender import send_message, send_message_telegram

# from apps.balance.services import BalanceService

from common.signal.enums import SignalTelegramEnum
from common.success.types import SuccessType
from apps.telegram.enum.enums import MessageTypeEnum
from typing import List
from concurrent.futures import ProcessPoolExecutor, as_completed
from common.api.broker import (handle_buy_service, handle_sell_service, handle_update_order_service, handle_cancel_order_service,
                                         handle_orders_not_matched, handle_orders_matched, handle_check_orders_status,
                                         handle_stock_balance_service, handle_transaction_service, handle_cash_balance_service,
                                         handle_max_buy_qty_service, validate_session)
from apps.configuration.details.services import ConfigurationServices
from apps.stock.services import DownloadService
from apps.account.detail.services import AccountService
from apps import api
import pandas as pd
import time
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import threading
import uuid
import logging
logger = logging.getLogger(__name__)


def filter_rejected_orders_after_place(
    user: User,
    user_name: str,
    account: str,
    symbol: str,
    side_label: str,
    messages: list,
    current_batch_order_nums: list,
):
    """Đối soát trạng thái thực tế trên orderBook SSI sau khi rải lệnh.

    - Giữ nguyên tất cả các lệnh trong tin nhắn gửi Telegram, nhưng sửa trạng thái
      của các lệnh bị sàn/Sở từ chối (RJ/REJECTED/EX/CL) thành 'Bị từ chối'.
    - Loại các order_num bị từ chối khỏi current_batch_order_nums.
    - Trả về (updated_messages, has_any_detail, has_active_order):
        + has_any_detail: True nếu có ít nhất 1 lệnh (kể cả 'Bị từ chối') để gửi Telegram.
        + has_active_order: True nếu có ít nhất 1 lệnh hợp lệ trên sàn để theo dõi/sửa lệnh.
    """
    detail_signals = (SignalTelegramEnum.BUY_ORDER_DETAIL, SignalTelegramEnum.SELL_ORDER_DETAIL)
    order_status_map = {}
    if current_batch_order_nums:
        try:
            order_status_map = handle_check_orders_status(user_name, account, current_batch_order_nums)
        except Exception as e:
            logger.warning(f"[{symbol}] Không thể đối soát trạng thái lệnh sau khi đặt {side_label}: {e}")
            order_status_map = {}

    updated_messages = []
    rejected_order_ids = set()
    has_any_detail = False
    has_active_order = False

    for item in messages:
        if not isinstance(item, dict):
            updated_messages.append(item)
            continue

        msg_copy = dict(item)
        oid = msg_copy.pop('_order_num', None)
        sig = msg_copy.get('status_signal')

        if sig in detail_signals:
            has_any_detail = True
            is_item_inactive = msg_copy.get('status') in ('Bị từ chối', 'Vượt quá sức mua')

            if oid:
                oid_str = str(oid).strip()
                info = order_status_map.get(oid_str)
                if info and info.get('is_rejected'):
                    is_item_inactive = True
                    rejected_order_ids.add(oid_str)
                    msg_copy['status'] = 'Bị từ chối'
                    logger.warning(
                        f"[{symbol}] Lệnh {side_label} bị sàn từ chối sau đối soát (đổi trạng thái -> Bị từ chối): "
                        f"OrderID={oid_str}, Price={msg_copy.get('price')}, Vol={msg_copy.get('volume')}, Info={info}"
                    )
                elif info and info.get('display_status'):
                    msg_copy['status'] = info['display_status']

            if not is_item_inactive:
                has_active_order = True

        updated_messages.append(msg_copy)

    if rejected_order_ids and current_batch_order_nums:
        current_batch_order_nums[:] = [
            x for x in current_batch_order_nums if str(x).strip() not in rejected_order_ids
        ]

    if not has_any_detail:
        return [], False, False

    return updated_messages, True, has_active_order


def build_buy_order_plan(
    total_volume: int,
    number_order: int,
    price_set_buy: float,
    add_price_buy: float,
    step_price: float,
    floor_price: float,
    is_sensitive_buy: bool,
    sensitive_percentage: float,
) -> list:
    """Lập danh sách kế hoạch rải lệnh mua (giữ nguyên khối lượng từng lệnh dự kiến).

    Trả về list các dict: [{"is_sensitive": bool, "price": float, "volume": int}, ...]
    """
    planned_orders = []
    rem_vol = int(total_volume)
    rem_orders = int(number_order)
    used_prices = set()

    if rem_vol >= 100 and is_sensitive_buy:
        vol_sens = int(round_to_nearest_hundred(float(rem_vol) * sensitive_percentage))
        price_sens = round_to_unit(price_set_buy, step_price)
        if floor_price > 0 and price_sens < floor_price:
            price_sens = round(floor_price, 2)
        if vol_sens >= 100:
            planned_orders.append({
                "is_sensitive": True,
                "price": round(price_sens, 2),
                "volume": vol_sens,
            })
            used_prices.add(round(price_sens, 2))
            rem_orders -= 1
        rem_vol -= vol_sens

    number_to_order = min(int(rem_orders), rem_vol // 100)
    if rem_vol >= 100 and number_to_order > 0:
        ladder_prices = calculate_ladder_prices(
            base_start_price=price_set_buy,
            add_price=add_price_buy,
            step_price=step_price,
            count=number_to_order,
            side="B",
            min_price=floor_price,
            existing_prices=used_prices,
        )
        for i in range(number_to_order):
            divisor = number_to_order - i
            if i != number_to_order - 1:
                vol_step = int(round_to_nearest_hundred(rem_vol / divisor))
            else:
                vol_step = int(round_to_nearest_hundred(rem_vol))
            price_step = (
                ladder_prices[i]
                if i < len(ladder_prices)
                else round_to_unit(price_set_buy - add_price_buy - i * step_price, step_price)
            )
            if floor_price > 0 and price_step < floor_price:
                price_step = round(floor_price, 2)
            if vol_step >= 100:
                planned_orders.append({
                    "is_sensitive": False,
                    "price": round(price_step, 2),
                    "volume": vol_step,
                })
            rem_vol -= vol_step

    return planned_orders


def cancel_all_orders(user: User, user_name: str, account: str, symbol: str, request_url: str, session: str, asp_net_session: str, side: str):
    logger.info(f'Bắt đầu chạy hàm cancel all order cho user {user_name}, account {account}, symbol {symbol}')
    
    # Sử dụng helper function với retry
    res_not_matcheds = get_orders_not_matched_with_retry(user_name, account, symbol, request_url, session, side)
       
    if res_not_matcheds is None:
        logger.error(f'❌ Lỗi API: Không thể lấy danh sách lệnh để hủy cho user {user_name}, account {account}')
        return False

    if len(res_not_matcheds) > 0:
        logger.info(f'Da co danh sach chua khop to cancel all order: {res_not_matcheds}')

        cancel_count = 0
        order_details_lines = []
        for order in res_not_matcheds: 
            order_no = order.get('orderNo') or order.get('orderId')
            ref_id_order = f"{user_name}.I.cancel.{order_no}.{int(time.time()*1000)}"
            # Sử dụng helper execute_action_with_retry, truyền trade_account=account
            res_cancel = execute_action_with_retry(
                handle_cancel_order_service,
                user_name, request_url, session, '', order_no, ref_id_order, account,
                action_name=f"Cancel All Orders - {order.get('symbol')}"
            )
            
            o_side = str(order.get('side', '')).upper()
            side_text = "MUA" if o_side in ('B', 'BUY') else ("BÁN" if o_side in ('S', 'SELL') else o_side)
            o_sym = order.get('symbol', '')
            o_price = order.get('showPrice', 0)
            o_vol = order.get('volume', 0)

            if res_cancel:
                cancel_count += 1
                order_details_lines.append(f"• {side_text} **{o_sym}** - Giá: **{o_price}** - KL: **{int(o_vol):,}** CP")
                logger.info(f"Da huy lenh {order.get('side')} mã {order.get('symbol')}: {res_cancel}")
            else:
                order_details_lines.append(f"• ⚠️ {side_text} **{o_sym}** - Giá: **{o_price}** - KL: **{int(o_vol):,}** CP (Thất bại)")
                logger.warning(f"Chua huy duoc lenh {order.get('side')} mã {order.get('symbol')}")

        if symbol == 'calendar_cancel':
            title_cancel = f'📢📢📢 **Hủy tất cả các lệnh đang đặt hiện tại theo lịch** (Đã hủy {cancel_count}/{len(res_not_matcheds)} lệnh)'
        elif symbol == 'cancel_all_buy_orders':
            title_cancel = f'⛔ **Chặn mua, đã hủy tất cả các lệnh mua đang đặt hiện tại** (Đã hủy {cancel_count}/{len(res_not_matcheds)} lệnh)'
        elif symbol == 'cancel_all_sell_orders':
            title_cancel = f'⛔ **Chặn bán, đã hủy tất cả các lệnh bán đang đặt hiện tại** (Đã hủy {cancel_count}/{len(res_not_matcheds)} lệnh)'
        elif symbol == 'otp_cancel':
            title_cancel = f'🔑 **Nhập lại OTP thành công, đã hủy các lệnh còn sót lại** (Đã hủy {cancel_count}/{len(res_not_matcheds)} lệnh)'
        else:
            title_cancel = f'📢📢📢 **Khởi động lại Bot, đã hủy tất cả các lệnh đang đặt hiện tại** (Đã hủy {cancel_count}/{len(res_not_matcheds)} lệnh)'

        if order_details_lines:
            message_cancel = f"{title_cancel}:\n" + "\n".join(order_details_lines)
        else:
            message_cancel = title_cancel

        if len(message_cancel) > 3800:
            send_message_telegram(user, MessageTypeEnum.OVERALL, title_cancel)
            send_message_telegram(user, MessageTypeEnum.ACT, title_cancel)
            for i in range(0, len(order_details_lines), 20):
                chunk = "\n".join(order_details_lines[i:i+20])
                send_message_telegram(user, MessageTypeEnum.OVERALL, chunk)
                send_message_telegram(user, MessageTypeEnum.ACT, chunk)
        else:
            send_message_telegram(user, MessageTypeEnum.OVERALL, message_cancel)
            send_message_telegram(user, MessageTypeEnum.ACT, message_cancel)
        return True
    else:
        logger.info(f'✅ Không có lệnh nào chưa khớp trên sàn SSI để hủy cho user {user_name}, account {account}')
        return True

def cancel_all_buy_orders(user: User, user_name: str, account: str, symbol: str, request_url: str, session: str, asp_net_session: str, side: str):
    logger.info(f'Bắt đầu chạy hàm cancel all buy orders ')
    
    # Sử dụng helper function với retry
    res_not_matcheds = get_orders_not_matched_with_retry(user_name, account, symbol, request_url, session, side)
       
    if res_not_matcheds:
        logger.info(f'Da co danh sach chua khop to cancel all buy orders: {res_not_matcheds}')

        cancel_count = 0
        order_details_lines = []
        for order in res_not_matcheds: 
            order_no = order.get('orderNo') or order.get('orderId')
            ref_id_order = f"{user_name}.I.cancel.{order_no}.{int(time.time()*1000)}"
            # Sử dụng helper execute_action_with_retry, truyền trade_account=account
            res_cancel = execute_action_with_retry(
                handle_cancel_order_service,
                user_name, request_url, session, '', order_no, ref_id_order, account,
                action_name=f"Cancel All Buy Orders - {order.get('symbol')}"
            )
            
            o_sym = order.get('symbol', symbol)
            o_price = order.get('showPrice', 0)
            o_vol = order.get('volume', 0)

            if res_cancel:
                cancel_count += 1
                order_details_lines.append(f"• MUA **{o_sym}** - Giá: **{o_price}** - KL: **{int(o_vol):,}** CP")
                logger.info(f"Da huy lenh {order.get('side')} mã {order.get('symbol')}: {res_cancel}")
            else:
                order_details_lines.append(f"• ⚠️ MUA **{o_sym}** - Giá: **{o_price}** - KL: **{int(o_vol):,}** CP (Thất bại)")
                logger.warning(f"Chua huy duoc lenh {order.get('side')}  {symbol}")

        title_cancel = f'⛔ **Chặn mua, đã hủy tất cả các lệnh mua đang đặt hiện tại** (Đã hủy {cancel_count}/{len(res_not_matcheds)} lệnh)'
        if order_details_lines:
            message_cancel = f"{title_cancel}:\n" + "\n".join(order_details_lines)
        else:
            message_cancel = title_cancel

        if len(message_cancel) > 3800:
            send_message_telegram(user, MessageTypeEnum.OVERALL, title_cancel)
            send_message_telegram(user, MessageTypeEnum.ACT, title_cancel)
            for i in range(0, len(order_details_lines), 20):
                chunk = "\n".join(order_details_lines[i:i+20])
                send_message_telegram(user, MessageTypeEnum.OVERALL, chunk)
                send_message_telegram(user, MessageTypeEnum.ACT, chunk)
        else:
            send_message_telegram(user, MessageTypeEnum.OVERALL, message_cancel)
            send_message_telegram(user, MessageTypeEnum.ACT, message_cancel)
    else:
        logger.info(f'✅ Không có lệnh mua nào chưa khớp để hủy cho {account}')

def cancel_all_sell_orders(user: User, user_name: str, account: str, symbol: str, request_url: str, session: str, asp_net_session: str, side: str):
    logger.info(f'Bắt đầu chạy hàm cancel all sell orders ')
    
    # Sử dụng helper function với retry
    res_not_matcheds = get_orders_not_matched_with_retry(user_name, account, symbol, request_url, session, side)
       
    if res_not_matcheds:
        logger.info(f'Da co danh sach chua khop to cancel all sell orders: {res_not_matcheds}')

        cancel_count = 0
        order_details_lines = []
        for order in res_not_matcheds: 
            order_no = order.get('orderNo') or order.get('orderId')
            ref_id_order = f"{user_name}.I.cancel.{order_no}.{int(time.time()*1000)}"
            # Sử dụng helper execute_action_with_retry, truyền trade_account=account
            res_cancel = execute_action_with_retry(
                handle_cancel_order_service,
                user_name, request_url, session, '', order_no, ref_id_order, account,
                action_name=f"Cancel All Sell Orders - {order.get('symbol')}"
            )
            
            o_sym = order.get('symbol', symbol)
            o_price = order.get('showPrice', 0)
            o_vol = order.get('volume', 0)

            if res_cancel:
                cancel_count += 1
                order_details_lines.append(f"• BÁN **{o_sym}** - Giá: **{o_price}** - KL: **{int(o_vol):,}** CP")
                logger.info(f"Da huy lenh {order.get('side')} mã {order.get('symbol')}: {res_cancel}")
            else:
                order_details_lines.append(f"• ⚠️ BÁN **{o_sym}** - Giá: **{o_price}** - KL: **{int(o_vol):,}** CP (Thất bại)")
                logger.warning(f"Chua huy duoc lenh {order.get('side')}  {symbol}")

        title_cancel = f'⛔ **Chặn bán, đã hủy tất cả các lệnh bán đang đặt hiện tại** (Đã hủy {cancel_count}/{len(res_not_matcheds)} lệnh)'
        if order_details_lines:
            message_cancel = f"{title_cancel}:\n" + "\n".join(order_details_lines)
        else:
            message_cancel = title_cancel

        if len(message_cancel) > 3800:
            send_message_telegram(user, MessageTypeEnum.OVERALL, title_cancel)
            send_message_telegram(user, MessageTypeEnum.ACT, title_cancel)
            for i in range(0, len(order_details_lines), 20):
                chunk = "\n".join(order_details_lines[i:i+20])
                send_message_telegram(user, MessageTypeEnum.OVERALL, chunk)
                send_message_telegram(user, MessageTypeEnum.ACT, chunk)
        else:
            send_message_telegram(user, MessageTypeEnum.OVERALL, message_cancel)
            send_message_telegram(user, MessageTypeEnum.ACT, message_cancel)
    else:
        logger.info(f'✅ Không có lệnh bán nào chưa khớp để hủy cho {account}')

def get_orders_not_matched_with_retry(user_name, account, symbol, request_url, session, side, max_retry=3, retry_delay=1):
    """
    Helper function to get unmatched orders with retry mechanism.
    """
    retry_count = 0
    res_not_matcheds = None
    
    while res_not_matcheds is None and retry_count < max_retry:
        try:
            res_not_matcheds = handle_orders_not_matched(user_name, account, symbol, request_url, session, '', side)
        except Exception as e:
            logger.error(f"Lỗi khi gọi handle_orders_not_matched (Lần {retry_count + 1}/{max_retry}): {e}")
            res_not_matcheds = None

        if res_not_matcheds is None:
            retry_count += 1
            if retry_count < max_retry:
                current_delay = retry_delay * (2 ** (retry_count - 1))
                logger.info(f"Lần thử {retry_count}/{max_retry}: Lỗi kết nối hoặc API VPS lỗi. Thử lại sau {current_delay} giây...")
                time.sleep(current_delay)
    
    return res_not_matcheds

def execute_action_with_retry(action_func, *args, max_retry=3, retry_delay=2, action_name="Action"):
    """
    Helper function to execute an action (update/cancel) with retry mechanism.
    """
    retry_count = 0
    result = None
    
    while not result and retry_count < max_retry:
        try:
            result = action_func(*args)
        except Exception as e:
            logger.error(f"Lỗi khi thực hiện {action_name} (Lần {retry_count + 1}/{max_retry}): {e}")
            result = None
            
        if not result:
            retry_count += 1
            if retry_count < max_retry:
                logger.info(f"Thực hiện {action_name} thất bại. Thử lại lần {retry_count}/{max_retry} sau {retry_delay} giây...")
                time.sleep(retry_delay)
                
    return result



def update_buy_order(user_name: str, account: str, symbol: str, request_url: str, session: str, asp_net_session: str, side: str, step_price: float, limited_price: float, times_update: int, user: User = None):
    logger.info(f'Bắt đầu chạy hàm update lệnh mua {symbol} ' )    
    tz = pytz.timezone("Asia/Ho_Chi_Minh")
    start_time_update = datetime.now(tz).strftime("%H:%M:%S ngày %d-%m-%Y")
    start_time = time.time()  # Lấy thời gian bắt đầu
    logger.info(f'Nhắc lại giới hạn update lệnh mua {symbol}: {limited_price}' )
    
    # Sử dụng helper function với retry
    res_not_matcheds = get_orders_not_matched_with_retry(user_name, account, symbol, request_url, session, 'B')

    message_buy_update = []

    new_order_nums = []
    if res_not_matcheds is None:
        logger.error(f"❌ Lỗi API khi cập nhật lệnh mua {symbol}: Không thể lấy danh sách lệnh chờ khớp.")
    elif len(res_not_matcheds) > 0:
        logger.info(f"Đã có danh sách chưa khớp để update buy stock {symbol}: {res_not_matcheds}")
        buy_update_overrall_attrs = {        
            'user_account': account,
            'stock': symbol,
            'number_order': len(res_not_matcheds),
            'start_time_order': start_time_update,
            'times_update': times_update
        } 
        message_buy_update.append({
            'status_signal': SignalTelegramEnum.BUY_UPDATE_OVERRAL,
            **buy_update_overrall_attrs
        })               
        for order in res_not_matcheds:   
            ref_id = f"{user_name}.I.test.{int(time.time()*1000)}"   
            old_price = float(order['showPrice'])
            update_price = round(old_price + step_price, 2)            
            update_volume = int(order['volume'])
            order_num = order['orderNo']
            try:
            # Nếu update_price chưa vượt limited_price thì handle update order
                if update_price < limited_price:
                    # Sử dụng helper execute_action_with_retry
                    res_update_order = execute_action_with_retry(
                        handle_update_order_service, 
                        user_name, account, request_url, symbol, session, '', order_num, old_price, update_price, update_volume, ref_id, 'B',
                        action_name="Update Buy Order"
                    )
                    
                    if res_update_order:
                        # Lưu mã lệnh mới để theo dõi
                        if isinstance(res_update_order, dict) and res_update_order.get('orderNo'):
                            new_order_nums.append(res_update_order['orderNo'])
                        
                        buy_update_details_attrs = {
                            'stock': order['symbol'],
                            'old_price': old_price,
                            'update_price': update_price,
                            'volume': order['volume'],
                            'status': order['status']
                        }
                        
                        message_buy_update.append({
                                'status_signal': SignalTelegramEnum.BUY_UPDATE_DETAIL,
                                **buy_update_details_attrs
                        })
                    else:
                        error_msg = f'⚠️ {symbol}: Lỗi API không thể cập nhật giá lệnh mua {order_num}.'
                        logger.error(error_msg)
                        if user:
                            send_message_telegram(user, MessageTypeEnum.OVERALL, error_msg)
                
            # Nếu update_price vượt quá limited_price thì handle cancel order
                else:
                    logger.info(f'Huy lenh vi gia update: {update_price} da toi limited: {limited_price}')
                    # Sử dụng helper execute_action_with_retry, truyền đủ trade_account=account
                    res_cancel_order = execute_action_with_retry(
                        handle_cancel_order_service,
                        user_name, request_url, session, '', order_num, ref_id, account,
                        action_name="Cancel Buy Order (Limit Reached)"
                    )
                    
                    if res_cancel_order:
                        logger.info(f'Da huy lenh mua {symbol}: {res_cancel_order}')
                        buy_cancel_details_attrs = {
                            'stock': order['symbol'],
                            'price': order['showPrice'],
                            'volume': order['volume'],
                            'status': 'Đã hủy'
                        }
                        message_buy_update.append({
                            'status_signal': SignalTelegramEnum.BUY_CANCEL_DETAIL,
                            **buy_cancel_details_attrs
                        })
                    else:
                        error_msg = f'⚠️ {symbol}: Lỗi API không thể hủy lệnh mua {order_num} khi vượt giới hạn giá.'
                        logger.error(error_msg)
                        if user:
                            send_message_telegram(user, MessageTypeEnum.OVERALL, error_msg)
            except Exception as e:
                logger.info(f"[ERROR] Lỗi khi xử lý order {order_num}: {e}")
    else:
        logger.info(f"Không có danh sách chưa khớp để update buy stock {symbol}. Ngưng update lệnh")

    # Chỉ gửi tin nhắn nếu có ít nhất một lệnh sửa hoặc hủy thành công từ sàn
    has_success_detail = any(
        m.get('status_signal') in (SignalTelegramEnum.BUY_UPDATE_DETAIL, SignalTelegramEnum.BUY_CANCEL_DETAIL)
        for m in message_buy_update
    )
    if not has_success_detail:
        message_buy_update = []

    return message_buy_update, new_order_nums


def cancel_buy_order(user: User,user_name: str, account: str, symbol: str, request_url: str, session: str, reason: str, side: str) -> bool:
    logger.info(f'Bắt đầu chạy hàm cancel buy oders {symbol} ' )
    ref_id = f"{user_name}.I.test.{int(time.time()*1000)}"
    # start_time_cancel = datetime.now(timezone)
    tz = pytz.timezone("Asia/Ho_Chi_Minh")
    start_time_cancel = datetime.now(tz).strftime("%H:%M:%S ngày %d-%m-%Y")
    message_buy_cancel = []
    
    # Sử dụng helper function với retry (max_retry = 5 cho dọn dẹp hủy lệnh)
    res_not_matcheds = get_orders_not_matched_with_retry(user_name, account, symbol, request_url, session, 'B', max_retry=5)
        
    if res_not_matcheds is None:
        logger.error(f'❌ Lỗi API: Không thể lấy danh sách lệnh mua để hủy cho {symbol}')
        if reason and reason not in ['Hủy các lệnh mua còn sót lại', 'Đảm bảo hết lệnh còn đặt khi kết thúc mỗi vòng mua']:
            msg_notify = f'⚠️ **{symbol}**: {reason} (Gặp lỗi kết nối sàn/API VPS, không thể kiểm tra lệnh treo!)'
            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_notify)
            send_message_telegram(user, MessageTypeEnum.ACT, msg_notify)
        return False
        
    elif len(res_not_matcheds) > 0:
        logger.info(f'Da co danh sach chua khop to cancel buy stock {symbol}: {res_not_matcheds}')
        buy_cancel_overrall_attrs = {        
            'user_account': account,
            'stock': symbol,
            'reason': reason,
            'number_order': len(res_not_matcheds),
            'start_time_order': start_time_cancel
        } 
        message_buy_cancel.append({
            'status_signal': SignalTelegramEnum.BUY_CANCEL_OVERRAL,
            **buy_cancel_overrall_attrs
        })            

        all_success = True
        for order in res_not_matcheds:  
            order_no = order.get('orderNo') or order.get('orderId')
            ref_id_order = f"{user_name}.I.cancel.{order_no}.{int(time.time()*1000)}"
            # Sử dụng helper execute_action_with_retry, truyền trade_account=account
            res_cancel = execute_action_with_retry(
                handle_cancel_order_service,
                user_name, request_url, session, '', order_no, ref_id_order, account,
                action_name="Cancel Buy Order"
            )
            
            if res_cancel:
                logger.info(f'Da huy lenh mua {symbol}: {res_cancel}')
                buy_cancel_details_attrs = {
                    'stock': order['symbol'],
                    'price': order['showPrice'],
                    'volume': order['volume'],
                    'status': 'Đã hủy'
                }
                message_buy_cancel.append({
                    'status_signal': SignalTelegramEnum.BUY_CANCEL_DETAIL,
                    **buy_cancel_details_attrs
                })
            else:
                logger.info(f'Chua huy duoc lenh mua {symbol}')
                all_success = False

        # Chỉ gửi tin nhắn nếu có ít nhất một lệnh hủy thành công từ sàn
        has_success_detail = any(
            m.get('status_signal') == SignalTelegramEnum.BUY_CANCEL_DETAIL
            for m in message_buy_cancel
        )
        if has_success_detail:
            send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_buy_cancel)
            send_telegram_message_batch(user, MessageTypeEnum.ACT, message_buy_cancel)
        else:
            msg_fail = f'⚠️ **{symbol}**: Yêu cầu hủy lệnh mua ({reason}) thất bại trên sàn SSI. Vui lòng kiểm tra lại lệnh đang chờ!'
            logger.error(msg_fail)
            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_fail)
            send_message_telegram(user, MessageTypeEnum.ACT, msg_fail)
            
        logger.info(f'Kết thúc chạy hàm cancel lệnh mua {symbol} ' )
        return all_success
    else:
        logger.info(f'Không có danh sách chưa khớp to cancel buy {symbol}')  
        # Thông báo cho người dùng lý do dừng nếu có lý do cụ thể và không phải là dọn dẹp định kỳ
        if reason and reason not in ['Hủy các lệnh mua còn sót lại', 'Đảm bảo hết lệnh còn đặt khi kết thúc mỗi vòng mua', 'Dọn dẹp lệnh mua sau phiên trade']:
            msg_notify = f'🔔 **{symbol}**: {reason} (Không còn lệnh PENDING để hủy)'
            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_notify)
            send_message_telegram(user, MessageTypeEnum.ACT, msg_notify)
        logger.info(f'Kết thúc chạy hàm cancel lệnh mua {symbol} ' )
        return True

def update_sell_order(user_name: str, account: str, symbol: str, request_url: str, session: str, asp_net_session: str, side: str, step_price: float, limited_price: float, times_update: int, user: User = None):
    logger.info(f'Bắt đầu chạy hàm update lệnh bán {symbol} ' )      
    tz = pytz.timezone("Asia/Ho_Chi_Minh")
    time_now  = datetime.now(tz)
    start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")    
    
    message_sell_update = []
    new_order_nums = []
    logger.info(f'Nhắc lại giới hạn update lệnh bán {symbol}: {limited_price}')
    
    # Sử dụng helper function với retry
    res_not_matcheds = get_orders_not_matched_with_retry(user_name, account, symbol, request_url, session, 'S')
         
    if res_not_matcheds is None:
        logger.error(f"❌ Lỗi API khi cập nhật lệnh bán {symbol}: Không thể lấy danh sách lệnh chờ khớp.")
    elif len(res_not_matcheds) > 0:
        logger.info(f'da co danh sach chưa khơp to update stock {symbol}: {res_not_matcheds}') 
        sell_update_overrall_attrs = {        
            'user_account': account,
            'stock': symbol,
            'number_order': len(res_not_matcheds),
            'start_time_order': start_time_order,
            'times_update': times_update
            } 
        message_sell_update.append({
            'status_signal': SignalTelegramEnum.SELL_UPDATE_OVERRAL,
            **sell_update_overrall_attrs
        })
            
        for order in res_not_matcheds:
            try:
                ref_id = f"{user_name}.I.test.{int(time.time()*1000)}"
                show_price = order.get('showPrice', 0)
                try:
                    old_price = float(show_price)
                except (ValueError, TypeError):
                    old_price = 0
                    
                update_price = round(old_price - step_price, 2)      
                update_volume = int(order.get('volume', 0))
                order_num = order.get('orderNo')
                
                if not order_num:
                    continue

                # Nếu update_price chưa bé hơn limited_price thì handle update order
                if update_price > limited_price and update_price > 0:
                    res_update_order = execute_action_with_retry(
                        handle_update_order_service,
                        user_name, account, request_url, symbol, session, '', order_num, old_price, update_price, update_volume, ref_id, 'S',
                        action_name="Update Sell Order"
                    )
                    
                    if res_update_order:
                        # Lưu mã lệnh mới để theo dõi
                        if isinstance(res_update_order, dict) and res_update_order.get('orderNo'):
                            new_order_nums.append(res_update_order['orderNo'])
                        
                        message_sell_update.append({
                            'status_signal': SignalTelegramEnum.SELL_UPDATE_DETAIL,
                            'stock': symbol,
                            'old_price': old_price,
                            'update_price': update_price,
                            'volume': update_volume,
                            'status': 'Chưa khớp'
                        })
                    else:
                        error_msg = f"⚠️ {symbol}: Lỗi API không thể cập nhật giá lệnh bán {order_num}."
                        logger.error(error_msg)
                        if user:
                            send_message_telegram(user, MessageTypeEnum.OVERALL, error_msg)
                else:
                    logger.info(f'Huy lenh vi gia update: {update_price} da toi limited: {limited_price}')
                    res_cancel_order = execute_action_with_retry(
                        handle_cancel_order_service,
                        user_name, request_url, session, '', order_num, ref_id, account,
                        action_name="Cancel Sell Order (Limit Reached)"
                    )
                    
                    if res_cancel_order:
                        message_sell_update.append({
                            'status_signal': SignalTelegramEnum.SELL_CANCEL_DETAIL,
                            'stock': symbol,
                            'price': old_price,
                            'volume': update_volume,
                            'status': 'Đã hủy'
                        })
                    else:
                        error_msg = f"⚠️ {symbol}: Lỗi API không thể hủy lệnh bán {order_num} khi vượt giới hạn giá."
                        logger.error(error_msg)
                        if user:
                            send_message_telegram(user, MessageTypeEnum.OVERALL, error_msg)
            except Exception as e:
                logger.error(f"Lỗi khi xử lý sửa lệnh đơn lẻ {symbol}: {e}")
    else: 
        logger.info(f"Không có danh sách chưa khớp để update sell {symbol}. Ngưng update lệnh")

    # Chỉ gửi tin nhắn nếu có ít nhất một lệnh sửa hoặc hủy thành công từ sàn
    has_success_detail = any(
        m.get('status_signal') in (SignalTelegramEnum.SELL_UPDATE_DETAIL, SignalTelegramEnum.SELL_CANCEL_DETAIL)
        for m in message_sell_update
    )
    if not has_success_detail:
        message_sell_update = []

    return message_sell_update, new_order_nums

def cancel_sell_order(user: User, user_name: str, account: str, symbol: str, request_url: str, session: str, reason: str, side: str) -> bool:
    logger.info(f'Bắt đầu chạy hàm cancel lệnh sell {symbol}')
    ref_id = f"{user_name}.I.test.{int(time.time()*1000)}"
    tz = pytz.timezone("Asia/Ho_Chi_Minh")
    time_now  = datetime.now(tz)
    start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y") 
    message_cancel = []
    
    # Sử dụng helper function với retry (max_retry = 5 cho dọn dẹp hủy lệnh)
    res_not_matcheds = get_orders_not_matched_with_retry(user_name, account, symbol, request_url, session, 'S', max_retry=5)
       
    if res_not_matcheds is None:
        logger.error(f'❌ Lỗi API: Không thể lấy danh sách lệnh bán để hủy cho {symbol}')
        if reason and reason not in ['Hủy các lệnh bán còn sót lại', 'Đảm bảo hết lệnh còn đặt khi kết thúc mỗi vòng bán']:
            msg_notify = f'⚠️ **{symbol}**: {reason} (Gặp lỗi kết nối sàn/API VPS, không thể kiểm tra lệnh treo!)'
            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_notify)
            send_message_telegram(user, MessageTypeEnum.ACT, msg_notify)
        return False
    elif len(res_not_matcheds) > 0:
        logger.info(f'Da co danh sach chua khop to cancel sell stock {symbol}: {res_not_matcheds}')
        sell_cancel_overrall_attrs = {        
            'user_account': account,
            'stock': symbol,
            'reason': reason,
            'number_order': len(res_not_matcheds),
            'start_time_order': start_time_order
        } 
        message_cancel.append({
            'status_signal': SignalTelegramEnum.SELL_CANCEL_OVERRAL,
            **sell_cancel_overrall_attrs
        })            
        
        all_success = True
        for order in res_not_matcheds: 
            order_no = order.get('orderNo') or order.get('orderId')
            ref_id_order = f"{user_name}.I.cancel.{order_no}.{int(time.time()*1000)}"
            try:
                # Sử dụng helper execute_action_with_retry, truyền trade_account=account
                res_cancel = execute_action_with_retry(
                    handle_cancel_order_service,
                    user_name, request_url, session, '', order_no, ref_id_order, account,
                    action_name="Cancel Sell Order"
                )
                
                if res_cancel:
                    logger.info(f'Da huy lenh ban {symbol}: {res_cancel}')
                    message_cancel.append({
                        'status_signal': SignalTelegramEnum.SELL_CANCEL_DETAIL,
                        'stock': symbol,
                        'price': order.get('showPrice'),
                        'volume': order.get('volume'),
                        'status': 'Đã hủy'
                    })
                else:
                    logger.info(f'Chua huy duoc lenh sell {symbol}')
                    all_success = False
            except Exception as e:
                logger.error(f"Lỗi khi hủy lệnh đơn lẻ {symbol}: {e}")
                all_success = False
        # Send telegram chỉ khi có ít nhất một lệnh hủy thành công từ sàn
        has_success_detail = any(
            m.get('status_signal') == SignalTelegramEnum.SELL_CANCEL_DETAIL
            for m in message_cancel
        )
        if has_success_detail:
            send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_cancel)
            send_telegram_message_batch(user, MessageTypeEnum.ACT, message_cancel)
        else:
            msg_fail = f'⚠️ **{symbol}**: Yêu cầu hủy lệnh bán ({reason}) thất bại trên sàn SSI. Vui lòng kiểm tra lại lệnh đang chờ!'
            logger.error(msg_fail)
            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_fail)
            send_message_telegram(user, MessageTypeEnum.ACT, msg_fail)
        return all_success
    else:
        logger.info(f'Không có danh sách chưa khớp to cancel sell {symbol}')
        if reason and reason not in [
            'Hủy các lệnh bán còn sót lại',
            'Đảm bảo hết lệnh còn đặt khi kết thúc mỗi vòng bán',
            'Dọn dẹp lệnh bán sau phiên trade',
            'Hết thời gian đặt lệnh bán tay',
        ]:
            msg_notify = f'🔔 **{symbol}**: {reason} (Không còn lệnh PENDING để hủy)'
            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_notify)
            send_message_telegram(user, MessageTypeEnum.ACT, msg_notify)
        return True

def process_buy_request(prepared: dict, user: User, vnindex_stock: any, vps_account: Account, stock_id: str, limit_number_stocks: int, limit_total_market_value: int, request_buy: bool, request_sell: bool, is_use_chart_action: bool):
    # Các giá trị mặc định
    timezone = pytz.timezone('Asia/Ho_Chi_Minh')
    user_name = vps_account.name
    account = vps_account.account_num
    session = vps_account.vps_session_id
    request_url = api.TRADING_URL
    ref_id = f"{user_name}.I.test.{int(time.time() * 1000)}"    

    stock = prepared["stock"]
    symbol = stock.name


    # Lấy dữ liệu đã chuẩn bị  
    trading_candle = prepared["trading_candle"]
    trading_candle_second = prepared["trading_candle_second"]
    following_candle = prepared["following_candle"]
    following_candle_second = prepared["following_candle_second"]
    trading_chart_type = prepared["trading_chart_type"]
    trading_chart_type_second = prepared["trading_chart_type_second"]
    following_chart_type = prepared["following_chart_type"]
    following_chart_type_second = prepared["following_chart_type_second"]
    trading_config = prepared["trading_config"]
    following_config = prepared["following_config"]       
    overview_config = prepared["overview_config"]
    
    logger.info(f'check is_use_chart_action {symbol}: {is_use_chart_action}')        
    asp_net_session = ''
    max_stock_existing = limit_number_stocks
    max_total_market_value = vps_account.limit_total_market_value
    slippage_buy = trading_config.stock_config_slippage_buy
    add_price_buy = trading_config.stock_config_add_price_buy
    level = overview_config.level
    is_time_valid_to_buy = is_valid_time_to_buy(following_config)
    # HANDLE BUY
    if is_time_valid_to_buy:
        # Gán is_update_success = False ở đây để finally dùng được
        is_update_success = False 
        is_cancel_success = True
        stopped_by_user = False
        buy_session_token = attach_hand_trade_session(
            user.id, symbol, "B", db_flag_active=bool(getattr(overview_config, "is_buy_hand", True))
        )

        def _is_buy_stopped(check_db=True):
            if not is_hand_trade_session_active(user.id, symbol, "B", expected_token=buy_session_token):
                return True
            if not check_db:
                return False
            try:
                close_old_connections()
                conf_chk = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                ov_chk = conf_chk.get("overview_config") if conf_chk else None
                if ov_chk is not None and not ov_chk.is_buy_hand:
                    return True
            except Exception as chk_e:
                logger.warning(f"[{symbol}] Lỗi kiểm tra cờ is_buy_hand: {chk_e}")
            return False

        try:
            if buy_session_token is None or _is_buy_stopped(check_db=True):
                stopped_by_user = True
                logger.info(f"[{symbol}] Yêu cầu mua tay đã bị dừng trước khi bắt đầu.")
                return

            # Xác định thời gian bắt đầu và thời gian kết thúc (sau 2 tiếng)
            start_time = datetime.now()
            end_time = start_time + timedelta(hours=2)
            status_buy = SignalTelegramEnum.BUY_REQUEST_FAILED
            last_buy_check_time = None  # Dùng để giới hạn việc kiểm tra mua mỗi 60 giây
            message_stop_buy = 'Hết thời gian của lệnh mua tay'
            price_to_start = None  # Khởi tạo giá trị mặc định để tránh lỗi khi sử dụng sau vòng lặp
            is_update_success = False # Flag để kiểm tra xem đã lock thành công chưa
            vnindex_data_trading_second = None
            vnindex_data_following_second = None
            stock_data_trading_second = None
            stock_data_following_second = None
            
            logger.info(f"DEBUG: Entering process_buy_request try block for {symbol}")
            # Thử chiếm quyền giao dịch (Lock) với retry để tránh xung đột với tiến trình tự động vừa kết thúc
            max_retries = 3
            for retry_count in range(max_retries):
                update_status, update_data = ConfigurationServices.update_is_trading_configuration(user, stock_id, True)
                if update_status == SuccessType.UPDATED_SUCCESS:
                    is_update_success = True
                    break
                
                if retry_count < max_retries - 1:
                    logger.info(f"[{symbol}] Đang đợi luồng khác kết thúc để chiếm lock (Lần {retry_count + 1})...")
                    time.sleep(2)
            
            if not is_update_success:
                logger.error(f'Failed to update is_trading for {symbol}: {update_data}')
                message_fail = f'⚠️ Yêu cầu mua tay {symbol} không thành công vì mã đang chạy trong luồng auto. Vui lòng thử lại sau!'
                send_message_telegram(user, MessageTypeEnum.OVERALL, message_fail)
                send_message_telegram(user, MessageTypeEnum.ACT, message_fail)
                return
            
            # --- CHUẨN BỊ DỮ LIỆU CHUNG ---
            def prepare_data_for_buy():
                close_old_connections()
                # Tải dữ liệu chính
                v_trading, v_following, s_trading, s_following = download_data(
                    stock=stock,
                    vnindex_stock=vnindex_stock,
                    trading_chart_type=trading_chart_type,
                    following_chart_type=following_chart_type
                )
                
                # Tải dữ liệu lần 2 (nếu có)
                s_trading_second, s_following_second = None, None
                is_use_second = getattr(getattr(trading_config, 'candle_second', None), 'candle', 'OFF') != 'OFF' or \
                               getattr(getattr(following_config, 'candle_second', None), 'candle', 'OFF') != 'OFF'
                if is_use_second:
                    _, _, s_trading_second, s_following_second = download_data(
                        stock=stock, 
                        vnindex_stock=vnindex_stock, 
                        trading_chart_type=trading_chart_type_second, 
                        following_chart_type=following_chart_type_second
                    )
                
                # Cập nhật dữ liệu Real-time (Foreign, Volume trade)
                if s_trading is not None:
                    p_buy_trade = getattr(overview_config, 'percent_buy_trade', 10.0)
                    sales_data = download_sales_volume(symbol=symbol)
                    v_buy_foreign = 0
                    if sales_data:
                        buyForeignQtty = int(sales_data.get('buyForeignQtty', 0))
                        sellForeignQtty = int(sales_data.get('sellForeignQtty', 0))
                        total_foreign = buyForeignQtty + sellForeignQtty
                        if total_foreign > 0:
                            v_buy_foreign = round((buyForeignQtty / total_foreign) * 100, 2)
                    
                    # Patching
                    for df_tmp in [s_trading, s_following, s_trading_second, s_following_second]:
                        if df_tmp is not None:
                            df_tmp.loc[df_tmp.index[-3:], 'volume_trade'] = p_buy_trade
                            df_tmp.loc[df_tmp.index[-3:], 'buy_foreign'] = v_buy_foreign
                
                return v_trading, v_following, s_trading, s_following, s_trading_second, s_following_second

            if not is_use_chart_action:
                logger.info(f'Xu ly lenh mua ngay {symbol}')
                
                # Làm mới cấu hình để nhận các thay đổi mới nhất từ người dùng trước khi Mua Ngay
                conf_tmp = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                if conf_tmp:
                    trading_config = conf_tmp.get("trading_config", trading_config)
                    overview_config = conf_tmp.get("overview_config", overview_config)

                vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following, stock_data_trading_second, stock_data_following_second = prepare_data_for_buy()
                
                if _is_buy_stopped(check_db=True):
                    stopped_by_user = True
                    logger.info(f"[{symbol}] Dừng Mua ngay trước khi đặt lệnh do người dùng đã yêu cầu ngừng.")
                    return

                if stock_data_trading is None or stock_data_trading.empty:
                    logger.info('Download data không thành công (Mua ngay), bỏ qua!')
                    message_download = f'Không tải được dữ liệu mã {symbol}, hủy yêu cầu mua tay. Vui lòng thử lại sau ít phút'
                    send_message_telegram(user, MessageTypeEnum.OVERALL, message_download)
                    send_message_telegram(user, MessageTypeEnum.ACT, message_download)
                    return

                price_to_start = (stock_data_trading.iloc[-1]['open'] + stock_data_trading.iloc[-1]['close']) / 2
                status_buy = SignalTelegramEnum.BUY_REQUEST_SUCCESS
                messages_to_buy = 'Mua ngay'
                time_now = datetime.now(timezone)
                start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")

                buy_attrs = {
                    "user_account": account,
                    "platform_trading": "SSI FastConnect v3",
                    "stock": stock.name,
                    "level": level,
                    "price": price_to_start,
                    "message": messages_to_buy,
                    "start_time_order": start_time_order,
                }
                send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_buy, **buy_attrs)
            else:
                logger.info(f'Xu ly lenh mua tay theo chart {symbol} ')
                msg_start = f'🔔 **Tài khoản {account}**: Yêu cầu mua theo chart cổ phiếu **{symbol}** bắt đầu thực hiện!'
                send_message_telegram(user, MessageTypeEnum.OVERALL, msg_start)
                send_message_telegram(user, MessageTypeEnum.ACT, msg_start)

            while is_use_chart_action and datetime.now() < end_time:
                close_old_connections()
                logger.info(f'Xu ly lenh mua tay theo chart {symbol} ')
                if not is_hand_trade_session_active(user.id, symbol, "B", expected_token=buy_session_token):
                    logger.info(f'Dừng mua tay cổ phiếu {symbol} ngay lập tức theo cờ dừng Redis.')
                    stopped_by_user = True
                    message_stop_buy = 'Đã yêu cầu ngừng mua tay'
                    break
                # Kiểm tra is_buy_hand mỗi 3 giây        
                try:
                    configuration = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                    overview_config = configuration.get("overview_config", {})
                    if configuration.get("following_config"):
                        following_config = configuration.get("following_config")
                    is_buy_hand = overview_config.is_buy_hand
                    logger.info(f'check is_buy_hand overview_config {symbol}: {is_buy_hand}')
                except Exception as e:
                    logger.error(f'Lỗi khi lấy lại cấu hình mua tay cho {symbol}: {e}')
                    connection.close()  # Close connection before sleep
                    time.sleep(1)
                    continue

                if not is_buy_hand:
                    logger.info(f'Dừng mua tay cổ phiếu {symbol}: {is_buy_hand}')
                    stopped_by_user = True
                    message_stop_buy = 'Đã yêu cầu ngừng mua tay'
                    break  # Thoát khỏi vòng while và tiếp tục đoạn code phía sau

                if not is_valid_time_to_buy(following_config):
                    logger.info(f'Dừng mua tay theo chart cổ phiếu {symbol} do đã vượt khung giờ mua.')
                    message_stop_buy = 'Đã vượt khung giờ mua'
                    break

                # Kiểm tra điều kiện mua chỉ mỗi 60 giây một lần
                now = datetime.now()
                if last_buy_check_time is None or (now - last_buy_check_time).total_seconds() >= 60:
                    last_buy_check_time = now

                    vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following, stock_data_trading_second, stock_data_following_second = prepare_data_for_buy()

                    if stock_data_trading is None:
                        logger.info('Download data không thành công (Vòng lặp), bỏ qua!')
                        continue

                    price_to_start = (stock_data_trading.iloc[-1]['open'] + stock_data_trading.iloc[-1]['close']) / 2

                    # 🔄 Lấy lại prepared mới mỗi lần lặp để cập nhật cấu hình mới nhất
                    try:
                        configuration = ConfigurationServices.get_user_configuration_by_stock_symbol(
                            user=user, 
                            stock_symbol=symbol
                        )
                        if configuration:
                            refreshed_trading_config = configuration.get("trading_config")
                            refreshed_following_config = configuration.get("following_config")
                            refreshed_overview_config = configuration.get("overview_config")
                            refreshed_stock = configuration.get("stock")
                    
                            # Cập nhật các biến config nếu lấy được
                            if refreshed_trading_config:
                                trading_config = refreshed_trading_config
                                trading_candle = getattr(getattr(trading_config, "candle", None), "candle", "M5")
                                trading_candle_second = getattr(getattr(trading_config, "candle_second", None), "candle", "M5")
                                trading_chart_type = getattr(CandleEnum, trading_candle, CandleEnum.M5)
                                trading_chart_type_second = getattr(CandleEnum, trading_candle_second, CandleEnum.M5)
                            if refreshed_following_config:
                                following_config = refreshed_following_config
                                following_candle = getattr(getattr(following_config, "candle", None), "candle", "D1")
                                following_candle_second = getattr(getattr(following_config, "candle_second", None), "candle", "D1")
                                following_chart_type = getattr(CandleEnum, following_candle, CandleEnum.D1)
                                following_chart_type_second = getattr(CandleEnum, following_candle_second, CandleEnum.D1)
                            if refreshed_overview_config:
                                overview_config = refreshed_overview_config
                            if refreshed_stock:
                                stock = refreshed_stock
                    except Exception as e:
                        logger.info(f'Lỗi khi lấy lại cấu hình cho {symbol}: {e}')
                        # Tiếp tục dùng config cũ nếu lỗi

                    # Chốt kiểm tra lại cờ dừng ngay sau khi tải dữ liệu (tránh vẫn check mua & đặt lệnh khi FE vừa bấm Ngừng)
                    if _is_buy_stopped(check_db=False) or not getattr(overview_config, "is_buy_hand", True):
                        logger.info(f'Dừng mua tay theo chart {symbol} sau khi tải dữ liệu do người dùng đã yêu cầu ngừng.')
                        stopped_by_user = True
                        message_stop_buy = 'Đã yêu cầu ngừng mua tay'
                        break

                    is_buy, buy_reason = should_buy_trading(
                        trading_config=trading_config,
                        data_trading_df=stock_data_trading,
                        config_type='stock_config',
                        data_trading_df_second=stock_data_trading_second
                    )

                    if is_buy:
                        status_buy = SignalTelegramEnum.BUY_REQUEST_SUCCESS

                    messages_to_buy = render_message(
                        buy_reason, trading_chart_value=trading_candle, trading_chart_value_second=trading_candle_second, following_chart_type=following_candle, following_chart_type_second=following_candle_second
                    )
                    time_now = datetime.now(timezone)
                    start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")

                    buy_attrs = {
                        "user_account": account,
                        "platform_trading": "SSI FastConnect v3",
                        "stock": stock.name,
                        "level": level,
                        "price": price_to_start,
                        "message": messages_to_buy,
                        "start_time_order": start_time_order,
                    }

                    send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_buy, **buy_attrs)

                    if status_buy == SignalTelegramEnum.BUY_REQUEST_SUCCESS:
                        logger.info('Dừng vòng lặp do điều kiện mua thoả mãn.')
                        break

                time.sleep(3)

            if status_buy == SignalTelegramEnum.BUY_REQUEST_FAILED:
                logger.info('Dừng vòng lặp do vượt thời gian hoặc Yêu cầu ngừng mua tay .')        
                # revert_status_request_trade removed here, handled in finally
                time_now = datetime.now(timezone)
                start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
                # Nếu price_to_start chưa được khởi tạo, download data một lần nữa để lấy giá
                if price_to_start is None:
                    try:                
                        _, _, stock_data_trading_temp, _ = download_data(
                            stock=stock,
                            vnindex_stock=vnindex_stock,
                            trading_chart_type=trading_chart_type,
                            following_chart_type=following_chart_type
                        )
                        if stock_data_trading_temp is not None and len(stock_data_trading_temp) > 0:
                            price_to_start = (stock_data_trading_temp.iloc[-1]['open'] + stock_data_trading_temp.iloc[-1]['close']) / 2
                        else:
                            price_to_start = 0  # Giá trị mặc định nếu không lấy được
                    except Exception as e:
                        logger.error(f"Lỗi khi download data để lấy price_to_start: {e}")
                        price_to_start = 0  # Giá trị mặc định nếu có lỗi
                buy_attrs = {
                    "user_account": account,
                    "platform_trading": "SSI FastConnect v3",
                    "stock": stock.name,
                    "level": level,
                    "price": price_to_start if price_to_start is not None else 0,
                    "message": message_stop_buy,
                    "start_time_order": start_time_order,
                }
                try:
                    send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_buy, **buy_attrs)
                except Exception as e:
                    logger.info(f"❌ Lỗi khi gửi tin nhắn: {e}") 
  
            is_send_order_buy = False   
            if status_buy == SignalTelegramEnum.BUY_REQUEST_SUCCESS and not stopped_by_user:
                logger.info(f'bắt đầu hàm đặt lệnh mua tay {symbol}')
                
                # Refresh dữ liệu ngay trước khi đặt lệnh để lấy giá khớp mới nhất (đặc biệt quan trọng cho Mua Ngay)
                vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following, stock_data_trading_second, stock_data_following_second = prepare_data_for_buy()

                if _is_buy_stopped(check_db=True):
                    stopped_by_user = True
                    logger.info(f"[{symbol}] Dừng trước khi đặt lệnh mua tay do người dùng đã yêu cầu ngừng.")
                    return

                buy_messages = [] # Danh sách lưu trữ các tin nhắn chi tiết của lô lệnh
                timezone = pytz.timezone('Asia/Ho_Chi_Minh')
                if stock_data_trading is None or stock_data_trading.empty:
                    logger.info('Không có dữ liệu trading để xác định giá, hủy lệnh mua tay.')
                    send_message_telegram(user, MessageTypeEnum.OVERALL, f'Không tải được dữ liệu giá từ API cho {symbol}. Hủy yêu cầu mua tay.')
                    return

                last_row = stock_data_trading.iloc[-1]
                open_last_row = last_row.get('open', 0)
                close_last_row = last_row.get('close', 0)
                low_last_row = last_row.get('low', 0)
                high_last_row = last_row.get('high', 0)

                if stock_data_trading_second is not None and not stock_data_trading_second.empty:
                    last_row_second = stock_data_trading_second.iloc[-1]
                else:
                    last_row_second = last_row
                open_last_row_second = last_row_second.get('open', 0)
                close_last_row_second = last_row_second.get('close', 0)
                low_last_row_second = last_row_second.get('low', 0)
                high_last_row_second = last_row_second.get('high', 0)

                step_price = trading_config.stock_config_slippage_volume_buy_per_pid
                time_to_buy = trading_config.stock_config_time_to_buy
                time_to_buy = time_to_buy if time_to_buy > 30 else 30
                logger.info(f'time_to_buy {symbol}: {time_to_buy}')
                sleeping_time_buy = trading_config.stock_config_time_update_pid_buy
                sleeping_time_buy = sleeping_time_buy if sleeping_time_buy > 5 else 5
                
                start_price = round_up_to_unit(open_last_row, close_last_row, step_price)
                start_price_second = round_up_to_unit(open_last_row_second, close_last_row_second, step_price)
                price_current = close_last_row
                is_use_candle_trading_second = getattr(trading_config, 'is_use_candle_second', False)
                chart_trading_second = getattr(getattr(trading_config, 'candle_second', None), 'candle', 'OFF')
                if is_use_candle_trading_second and chart_trading_second != 'OFF':
                    price_set_buy = min(start_price, price_current, start_price_second)
                else:
                    price_set_buy = min(start_price, price_current)
                
                price_set_buy = round_to_unit(price_set_buy, step_price)
                percent_first_buy = trading_config.stock_config_percent_first_buy                
                logger.info(f'percent_first_buy {symbol}: {percent_first_buy}')
                number_order = trading_config.stock_config_number_pid_buy_once_time
                time_now = datetime.now(timezone)
                start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
                slippage_buy = trading_config.stock_config_slippage_buy
                # Dao động cộng trừ    
                add_price_buy = trading_config.stock_config_add_price_buy
                # Get stock balance to set volume
                res_stock_balance = handle_stock_balance_service(user_name, account, symbol, request_url, session, asp_net_session, 'B')
                stock_balance = res_stock_balance.get('stock_balance', {}).get('actual_vol', 0) if res_stock_balance else 0
                number_stock_existing = res_stock_balance.get('number_stock_existing', 0) if res_stock_balance else 0
                floor_price = res_stock_balance.get('stock_balance', {}).get('floor_price', 0) if res_stock_balance else 0
                
                # Fetch total_market_value & purchasing power
                is_valid_session, session_result = validate_session(user_name, account, request_url, session, asp_net_session)
                current_total_market_value = session_result.get("total_market_value", 0) if is_valid_session else 0
                
                cash_balance_res = handle_cash_balance_service(user_name, account, request_url, session, asp_net_session)
                cash_available = cash_balance_res.get('cash_available', 0) if cash_balance_res else 0
                logger.info(f"Debug Buy Session: is_valid_session={is_valid_session}, cash_available={cash_available}, price_set_buy={price_set_buy}")
                volume_to_buy = overview_config.volume_to_buy        
                #Kiểm tra đk số cổ phiếu giới hạn, khối lượng mua còn lại, tiền mặt, và tổng giá trị thị trường
                if current_total_market_value >= max_total_market_value:
                    msg_limit = f'⚠️ {symbol} vượt quá tổng giá trị thị trường tối đa ({current_total_market_value:,.0f}/{max_total_market_value:,.0f}). Hủy yêu cầu mua tay!'
                    logger.info(msg_limit)
                    send_message_telegram(user, MessageTypeEnum.OVERALL, msg_limit)
                    send_message_telegram(user, MessageTypeEnum.ACT, msg_limit)
                    return
                elif number_stock_existing >= max_stock_existing and stock_balance == 0:
                    msg_limit = f'⚠️ {symbol} chưa có trong danh mục và tài khoản đã vượt quá số mã cổ phiếu tối đa ({number_stock_existing}/{max_stock_existing}). Hủy yêu cầu mua tay!'
                    logger.info(msg_limit)
                    send_message_telegram(user, MessageTypeEnum.OVERALL, msg_limit)
                    send_message_telegram(user, MessageTypeEnum.ACT, msg_limit)
                    return
                elif not cash_balance_res:
                    logger.info(f'không có respon khi lấy sức mua (cash_available) {symbol}')
                    send_message_telegram(user, MessageTypeEnum.OVERALL, f'⚠️ Không lấy được sức mua cho {symbol}. Hủy yêu cầu mua tay!')
                    return
                elif cash_available <= 0:
                    msg_over_pp = f"⚠️ Tài khoản {account} - Mã {symbol}: Vượt quá sức mua"
                    logger.info(f"[{symbol}] Sức mua khả dụng <= 0 ({cash_available}), không gửi lệnh mua tay lên sàn.")
                    send_message_telegram(user, MessageTypeEnum.OVERALL, msg_over_pp)
                    send_message_telegram(user, MessageTypeEnum.ACT, msg_over_pp)
                    return
                else: 
                    volume_buy_balance = int(volume_to_buy - stock_balance)
                    volume = min(((int(volume_to_buy * percent_first_buy) + 99) // 100) * 100, (volume_buy_balance // 100) * 100)

                    if volume < 100:
                        msg_vol_err = (
                            f"⚠️ Yêu cầu mua {symbol} không thành công: Mã {symbol} đã đạt khối lượng tối đa hoặc khối lượng quá nhỏ (< 100 CP).\n"
                            f"• Đang nắm giữ: {int(stock_balance):,} CP\n"
                            f"• Cấu hình mua tối đa: {int(volume_to_buy):,} CP\n"
                            f"• Khối lượng có thể mua thêm: {int(volume_buy_balance):,} CP"
                        )
                        logger.info(f"Mã {symbol} đạt khối lượng tối đa hoặc khối lượng quá nhỏ (< 100)")
                        send_message_telegram(user, MessageTypeEnum.OVERALL, msg_vol_err)
                        send_message_telegram(user, MessageTypeEnum.ACT, msg_vol_err)
                        return

                    current_batch_order_nums = [] # Lưu các mã lệnh của phiên hiện tại
                    round_start_time_str = datetime.now(pytz.timezone('Asia/Ho_Chi_Minh')).strftime("%H:%M:%S")
                    
                    logger.info(f"Debug Buy Volume Calculation: volume_to_buy={volume_to_buy}, stock_balance={stock_balance}, planned_volume={volume}")
                    buy_attrs = {
                        "user_account": account,
                        "platform_trading": "SSI FastConnect v3",
                        "stock": stock.name,
                        "level": level,
                        "price": price_set_buy,
                        "message": "Yêu cầu mua ngay, bắt đầu đặt lệnh...",
                        "start_time_order": start_time_order,
                    }
                    buy_order_overrall_attrs = {
                        'user_account': account,
                        'stock': symbol,
                        'volume_to_buy': int(volume_to_buy),
                        'volume_set_buy': int(volume),
                        'level': level,
                        'start_price': round(start_price, 2),
                        "current_price": round(price_current, 2),
                        "percent_in_de": get_percent_in_de(stock, price_current),
                        'limit_price': round(start_price - add_price_buy + slippage_buy, 2),
                        'step_price': step_price,
                        "slippage_buy": slippage_buy,
                        "add_price_buy": add_price_buy,
                        "sleeping_time_buy": int(sleeping_time_buy),                     
                        'number_order': int(number_order),
                        'start_time_order': start_time_order,
                        'percent_first_buy': int(percent_first_buy*100)
                    }
                    buy_messages.append({'status_signal': SignalTelegramEnum.BUY_ORDER_OVERRAL,
                                    **buy_order_overrall_attrs })

                    # 4. Sử dụng Redis Lock để tránh tranh chấp sức mua giữa các luồng
                    import redis
                    redis_client = redis.StrictRedis.from_url('redis://redis:6379/0')
                    lock_name = f"buy_lock_{account}"
                    redis_lock = redis_client.lock(lock_name, timeout=10, blocking_timeout=15)

                    try:
                        acquired = redis_lock.acquire(blocking=True)
                        if not acquired:
                            msg_lock = f"⚠️ {symbol}: Quá giờ chờ quyền đặt lệnh (Lock) cho tài khoản {account}. Bỏ qua lượt mua tay này."
                            logger.warning(msg_lock)
                            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_lock)
                            return

                        # Lập kế hoạch rải lệnh theo cấu hình ban đầu (Cách 1: giữ nguyên KL từng lệnh dự kiến)
                        planned_orders = build_buy_order_plan(
                            total_volume=volume,
                            number_order=number_order,
                            price_set_buy=price_set_buy,
                            add_price_buy=add_price_buy,
                            step_price=step_price,
                            floor_price=floor_price,
                            is_sensitive_buy=trading_config.stock_config_is_mode_sensitive_buy,
                            sensitive_percentage=trading_config.stock_config_percent_sensitive_buy,
                        )

                        if not planned_orders:
                            logger.info(f'Mã {symbol} không có lệnh hợp lệ để đặt (volume={volume})')
                            msg_vol_err = (
                                f"⚠️ Yêu cầu mua {symbol} không thành công: Mã {symbol} đã đạt khối lượng tối đa hoặc khối lượng quá nhỏ (< 100 CP).\n"
                                f"• Đang nắm giữ: {int(stock_balance):,} CP\n"
                                f"• Cấu hình mua tối đa: {int(volume_to_buy):,} CP\n"
                                f"• Khối lượng có thể mua thêm: {int(volume_buy_balance):,} CP"
                            )
                            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_vol_err)
                            send_message_telegram(user, MessageTypeEnum.ACT, msg_vol_err)
                            return

                        # Tải lại sức mua mới nhất & khối lượng mua tối đa riêng cho mã này ngay sau khi lấy lock
                        cash_balance_latest = handle_cash_balance_service(user_name, account, request_url, session, asp_net_session)
                        cash_available_latest = cash_balance_latest.get('cash_available', 0) if cash_balance_latest else cash_available
                        max_planned_price = max(o['price'] for o in planned_orders)
                        max_buy_res = handle_max_buy_qty_service(
                            user_name, account, symbol, max_planned_price,
                            cash_available_fallback=cash_available_latest,
                        )
                        remaining_buyable_qty = int(max_buy_res.get('max_buy_qty', 0))
                        logger.info(
                            f"[{symbol}] Kiểm tra sức mua trước khi rải mua tay: "
                            f"max_buy_qty={remaining_buyable_qty} (source={max_buy_res.get('source')}, "
                            f"max_price={max_planned_price}, planned_orders={planned_orders})"
                        )

                        # Nếu TẤT CẢ các lệnh trong kế hoạch đều vượt quá sức mua -> chỉ gửi 1 tin nhắn chung, không đặt lệnh lên sàn
                        if not any(remaining_buyable_qty >= o['volume'] for o in planned_orders):
                            msg_over_pp = f"⚠️ Tài khoản {account} - Mã {symbol}: Vượt quá sức mua"
                            logger.info(f"[{symbol}] Toàn bộ lệnh mua tay vượt quá sức mua (max_buy_qty={remaining_buyable_qty}). Không gửi lên sàn.")
                            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_over_pp)
                            send_message_telegram(user, MessageTypeEnum.ACT, msg_over_pp)
                            return

                        # Chốt kiểm tra lại cờ dừng và khung giờ mua ngay trước khi gửi lệnh đầu tiên lên sàn
                        if _is_buy_stopped(check_db=True):
                            stopped_by_user = True
                            logger.info(f"[{symbol}] Dừng đặt lệnh mua tay ngay trước lệnh đầu tiên do người dùng đã yêu cầu ngừng.")
                            return

                        if not is_valid_time_to_buy(following_config):
                            msg_time_buy = f"⚠️ Đã vượt khung giờ mua mã {symbol}, hủy đặt lệnh mua tay!"
                            logger.info(msg_time_buy)
                            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_time_buy)
                            send_message_telegram(user, MessageTypeEnum.ACT, msg_time_buy)
                            return

                        total_planned = len(planned_orders)
                        for idx, plan in enumerate(planned_orders):
                            if _is_buy_stopped(check_db=False):
                                stopped_by_user = True
                                logger.info(f"[{symbol}] Dừng rải lệnh mua tay giữa chừng trước lệnh thứ {idx+1}/{total_planned} do người dùng đã yêu cầu ngừng.")
                                break
                            price = plan['price']
                            volume_buy = plan['volume']
                            order_label = "Lệnh mua nhạy cảm" if plan['is_sensitive'] else f"Lệnh mua lần {idx+1}/{total_planned}"

                            if remaining_buyable_qty < volume_buy:
                                logger.info(
                                    f"[{symbol}] Không gửi {order_label} lên sàn do Vượt quá sức mua "
                                    f"(Price={price}, Volume={volume_buy}, Sức mua còn={remaining_buyable_qty} CP)"
                                )
                                buy_messages.append({
                                    'status_signal': SignalTelegramEnum.BUY_ORDER_DETAIL,
                                    'stock': symbol,
                                    'price': price,
                                    'volume': volume_buy,
                                    'status': 'Vượt quá sức mua',
                                })
                                continue

                            ref_id_step = f"{user_name}.I.test.{int(time.time()*1000)}"
                            logger.info(f"Thực hiện {order_label} cho {symbol}: Price={price}, Volume={volume_buy}, RefID={ref_id_step}")
                            res_buy = handle_buy_service(user_name, account, request_url, symbol, session, asp_net_session, price, volume_buy, ref_id_step)
                            logger.info(f"[{symbol}] KẾT QUẢ GỌI handle_buy_service ({order_label}): {res_buy}")
                            if res_buy and res_buy.get('order_num'):
                                is_send_order_buy = True
                                buy_order_details_attrs = {
                                    'stock': res_buy['symbol'],
                                    'price': round(res_buy['price'], 2),
                                    'volume': res_buy['volume'],
                                    'status': res_buy['status'],
                                    '_order_num': str(res_buy['order_num']),
                                }
                                buy_messages.append({
                                    'status_signal': SignalTelegramEnum.BUY_ORDER_DETAIL,
                                    **buy_order_details_attrs
                                })
                                current_batch_order_nums.append(res_buy['order_num'])
                                remaining_buyable_qty = max(0, remaining_buyable_qty - int(res_buy['volume']))
                                logger.info(f"[{symbol}] Đặt {order_label} THÀNH CÔNG -> OrderID: {res_buy.get('order_num')}, Price: {res_buy.get('price')}, Volume: {res_buy.get('volume')}, Sức mua còn: {remaining_buyable_qty}")
                            else:
                                error_msg = res_buy.get('error') if (res_buy and isinstance(res_buy, dict)) else "API không phản hồi"
                                msg_error = f"{order_label} cho {symbol} thất bại: {error_msg}"
                                logger.error(f"Error: {msg_error}")
                                if isinstance(res_buy, dict) and res_buy.get('is_rejected'):
                                    buy_messages.append({
                                        'status_signal': SignalTelegramEnum.BUY_ORDER_DETAIL,
                                        'stock': res_buy.get('symbol', symbol),
                                        'price': round(res_buy.get('price', price), 2),
                                        'volume': res_buy.get('volume', volume_buy),
                                        'status': 'Bị từ chối',
                                    })
                                else:
                                    send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ {msg_error}")

                            time.sleep(0.2)

                        if is_send_order_buy:
                            # Đợi 2s để SSI/Sở cập nhật trạng thái lệnh & vị thế mới trước khi nhả lock và đối soát
                            time.sleep(2)
                    except Exception as e:
                        logger.error(f"Lỗi trong quá trình đặt lệnh mua tay {symbol}: {e}")
                    finally:
                        if redis_lock.owned():
                            redis_lock.release()


                # Đối soát orderBook cập nhật trạng thái lệnh ('Chưa khớp' / 'Bị từ chối') trước khi gửi Telegram tổng hợp
                has_any_buy_detail = False
                if is_send_order_buy or len(buy_messages) > 1:
                    buy_messages, has_any_buy_detail, is_send_order_buy = filter_rejected_orders_after_place(
                        user, user_name, account, symbol, "MUA", buy_messages, current_batch_order_nums
                    )
                if has_any_buy_detail:
                    send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_buy, **buy_attrs)
                    send_telegram_message(user, MessageTypeEnum.ACT, status_signal=status_buy, **buy_attrs)             
                    send_telegram_message_batch(user, MessageTypeEnum.OVERALL, buy_messages)
                    send_telegram_message_batch(user, MessageTypeEnum.ACT, buy_messages)
        
                # Nếu người dùng bấm Ngừng đúng lúc đang rải lệnh -> hủy ngay các lệnh vừa lỡ gửi trong batch
                if stopped_by_user and is_send_order_buy:
                    pending_after_stop = handle_orders_not_matched(user_name, account, symbol, request_url, session, asp_net_session, 'B')
                    if isinstance(pending_after_stop, list) and len(pending_after_stop) > 0:
                        cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Người dùng dừng mua tay', "B")

                logger.info(f'kết thúc hàm đặt lệnh request buy {symbol}')        

            # Update buy order
            if is_send_order_buy and not stopped_by_user: 
                limited_times = time_to_buy // sleeping_time_buy
                limited_price_to_buy = start_price - add_price_buy + slippage_buy
                interval_check = 10  # Kiểm tra tổng quát mỗi 10 giây
                interval_stock_check = 2  # Kiểm tra cờ dừng & khớp lệnh mỗi 2 giây
                should_break_loop = False  # Flag để thoát khỏi vòng for
                is_matched_all = False
                
                for i in range(int(limited_times)):
                    if should_break_loop:
                        break
                    if is_matched_all:
                        logger.info(f"[{symbol}] Tất cả lệnh mua tay đã khớp, bỏ qua sửa lệnh.")
                        break
                    start_sleep = time.time()
                    last_general_check = time.time()
                    
                    while time.time() - start_sleep < sleeping_time_buy:
                        # connection.close()  # Close connection before sleep (Bỏ đi để tránh DB deadlock)
                        remaining = sleeping_time_buy - (time.time() - start_sleep)
                        sleep_time = min(interval_stock_check, remaining)
                        if sleep_time <= 0:
                            break
                        time.sleep(sleep_time)
                        try:
                            # 0. Kiểm tra cờ dừng mua tay mỗi 2 giây cho CẢ Mua ngay lẫn Mua theo chart
                            if _is_buy_stopped(check_db=True):
                                logger.info(f'Dừng mua tay {symbol} do người dùng đã yêu cầu ngừng (is_buy_hand=False / Redis stop).')
                                stopped_by_user = True
                                pending_left = handle_orders_not_matched(user_name, account, symbol, request_url, session, asp_net_session, 'B')
                                if isinstance(pending_left, list) and len(pending_left) > 0:
                                    if cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Người dùng dừng mua tay', "B") is False:
                                        is_cancel_success = False
                                should_break_loop = True
                                break

                            # 1. Kiểm tra giới hạn giá trị thị trường
                            current_time = time.time()
                            if current_time - last_general_check >= interval_check:
                                last_general_check = current_time
                                logger.info(f"[{symbol}] Đang trong chu kỳ chờ sửa lệnh. Đã qua {int(current_time - start_sleep)}s / {int(sleeping_time_buy)}s")
                                
                                is_valid_loop, session_result_loop = validate_session(user_name, account, request_url, session, asp_net_session)
                                loop_total_market_value = session_result_loop.get("total_market_value", 0) if is_valid_loop else 0
                                if loop_total_market_value >= max_total_market_value:
                                    msg_limit_loop = f'⚠️ {symbol} vượt giới hạn giá trị cổ phiếu tối đa ({loop_total_market_value:,.0f}/{max_total_market_value:,.0f}), dừng mua tay.'
                                    logger.info(msg_limit_loop)
                                    send_message_telegram(user, MessageTypeEnum.OVERALL, msg_limit_loop)
                                    send_message_telegram(user, MessageTypeEnum.ACT, msg_limit_loop)
                                    if cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Vượt giới hạn giá trị cổ phiếu tối đa', "B") is False:
                                        is_cancel_success = False
                                    should_break_loop = True
                                    break
                                
                                # 3. Kiểm tra giới hạn số lượng mã cổ phiếu (max_stock_existing)
                                res_stock_loop = handle_stock_balance_service(user_name, account, symbol, request_url, session, asp_net_session, 'B')
                                loop_number_stock = res_stock_loop.get('number_stock_existing', 0) if res_stock_loop else 0
                                loop_stock_balance = res_stock_loop.get('stock_balance', {}).get('actual_vol', 0) if res_stock_loop else 0
                                
                                if loop_number_stock >= max_stock_existing and loop_stock_balance == 0:
                                    msg_limit_stock = f'⚠️ {symbol} chưa có trong danh mục và tài khoản đã đạt giới hạn số mã cổ phiếu ({loop_number_stock}/{max_stock_existing}). Dừng mua tay!'
                                    logger.info(msg_limit_stock)
                                    send_message_telegram(user, MessageTypeEnum.OVERALL, msg_limit_stock)
                                    send_message_telegram(user, MessageTypeEnum.ACT, msg_limit_stock)
                                    if cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Vượt giới hạn số lượng mã cổ phiếu', "B") is False:
                                        is_cancel_success = False
                                    should_break_loop = True
                                    break
                        except Exception as e:
                            logger.warning(f"Lỗi khi kiểm tra trạng thái trong lúc chờ mua tay {symbol}: {e}")
                            continue

                    if should_break_loop:
                        break

                    # Chốt kiểm tra lại cờ dừng ngay trước khi sửa lệnh (tránh nhầm lệnh đã hủy là đã khớp hết)
                    if _is_buy_stopped(check_db=True):
                        logger.info(f'Dừng sửa lệnh mua tay {symbol} do người dùng đã yêu cầu ngừng.')
                        stopped_by_user = True
                        break

                    # === THỰC HIỆN CẬP NHẬT GIÁ VÀ SỬA LỆNH ===
                    try:
                        # Làm mới cấu hình để nhận add_price, slippage mới nhất
                        conf_tmp = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                        if conf_tmp:
                            trading_config = conf_tmp.get("trading_config")
                            add_price_buy = trading_config.stock_config_add_price_buy
                            slippage_buy = trading_config.stock_config_slippage_buy
                            step_price = trading_config.stock_config_slippage_volume_buy_per_pid

                        vnindex_data_trading_tmp, _, stock_data_trading_tmp, _ = download_data(
                            stock=stock, vnindex_stock=vnindex_stock,
                            trading_chart_type=trading_chart_type, following_chart_type=following_chart_type
                        )
                        
                        if stock_data_trading_tmp is not None and not stock_data_trading_tmp.empty:
                            last_row_tmp = stock_data_trading_tmp.iloc[-1]
                            start_price_tmp = round_up_to_unit(last_row_tmp.get('open', 0), last_row_tmp.get('close', 0), step_price)
                            limited_price_to_buy = start_price - add_price_buy + slippage_buy
                        
                        times_update = i + 1
                        message_update, new_order_nums = update_buy_order(user_name, account, symbol, request_url, session, asp_net_session, "B", 
                                                            step_price, limited_price_to_buy, times_update, user=user)
                        if new_order_nums:
                            current_batch_order_nums.extend(new_order_nums)
                            
                        if message_update:
                            send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_update)
                            send_telegram_message_batch(user, MessageTypeEnum.ACT, message_update)
                        else:
                            # Kiểm tra kỹ nguyên nhân không sửa được lệnh
                            pending_check = handle_orders_not_matched(user_name, account, symbol, request_url, session, asp_net_session, 'B')
                            if isinstance(pending_check, list) and len(pending_check) == 0:
                                logger.info(f"[{symbol}] Đã khớp hết toàn bộ lệnh trong quá trình sửa.")
                                is_matched_all = True
                                break
                            else:
                                # Đây có thể là lỗi API hoặc Session
                                logger.error(f"[{symbol}] Sửa lệnh thất bại và không tìm thấy lệnh PENDING. Có thể do lỗi API.")
                                send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ **Thông báo {symbol}**: Không tìm thấy lệnh chờ để sửa (có thể đã khớp hoặc API lỗi). Bot sẽ dừng kiểm tra.")
                                cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Lỗi không sửa được lệnh mua tay', "B")
                                break
                    except Exception as e:
                        logger.error(f"Lỗi khi thực hiện sửa lệnh mua tay cho {symbol}: {e}")
                
                else:
                    # Chạy hết vòng for mà không break (hết retry/time) -> Cho lệnh cuối ở lại thêm 10s trước khi hủy
                    logger.info(f"[{symbol}] Hết lượt sửa giá, chờ 10s cuối trước khi dọn dẹp lệnh mua tay...")
                    time.sleep(10)
                    cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Vượt giới hạn thời gian đặt lệnh tối đa', "B")

                # Tổng kết cuối cùng
                try:
                    time.sleep(2)
                    res_matcheds_raw = handle_orders_matched(user_name, account, symbol, request_url, session, '', 'B') 
                    batch_order_set = {str(x) for x in current_batch_order_nums} if current_batch_order_nums else set()
                    res_matcheds = []
                    if res_matcheds_raw:
                        for o in res_matcheds_raw:
                            o_id = str(o.get('orderNo', '')) or str(o.get('orderId', ''))
                            o_time = o.get('orderTime', '')
                            if batch_order_set and o_id in batch_order_set:
                                res_matcheds.append(o)
                            elif o_time and round_start_time_str and o_time >= round_start_time_str:
                                res_matcheds.append(o)
                    msg_end = (
                        f'🛑 Đã dừng tiến trình mua tay mã {symbol} theo yêu cầu người dùng.'
                        if stopped_by_user
                        else f'✅ Hoàn tất tiến trình mua tay mã {symbol}.'
                    )
                    time_now = datetime.now(timezone)
                    start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
                    message_buy_matched = []
                    if res_matcheds:
                        buy_matched_overrall_attrs = {
                            'user_account': account, 'stock': symbol,
                            'number_order': len(res_matcheds), 'start_time_order': start_time_order,
                        } 
                        message_buy_matched.append({'status_signal': SignalTelegramEnum.BUY_MATCHED_OVERRAL, **buy_matched_overrall_attrs})
                        for order in res_matcheds:
                            message_buy_matched.append({
                                'status_signal': SignalTelegramEnum.BUY_MATCHED_DETAIL,
                                'stock': order['symbol'], 'price': order['showPrice'],
                                'volume': order['volume'], 'status': order['status']
                            })
                    elif not stopped_by_user:
                        buy_matched_overrall_attrs = {
                            'user_account': account, 'stock': symbol,
                            'number_order': '0 (Không có lệnh nào khớp)', 'start_time_order': start_time_order,
                        }
                        message_buy_matched.append({'status_signal': SignalTelegramEnum.BUY_MATCHED_OVERRAL, **buy_matched_overrall_attrs})
                    message_buy_matched.append({'raw_text': msg_end})
                    send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_buy_matched)
                    send_telegram_message_batch(user, MessageTypeEnum.ACT, message_buy_matched)
                    
                    # Chỉ mở chốt lãi khi hoàn tất bình thường hoặc thực sự có lệnh khớp trước lúc dừng
                    if not stopped_by_user or res_matcheds:
                        ConfigurationServices.update_all_take_profit_flags_true(user, stock_id)
                    # Hủy lệnh sót nếu còn PENDING
                    if not stopped_by_user:
                        cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Hủy các lệnh mua còn sót lại', "B")
                except Exception as e:
                    logger.error(f"Lỗi tổng kết matched orders cho {symbol}: {e}")
        except Exception as e:
            logger.error(f'⚠️ FATAL ERROR in process_buy_request {symbol}: {e}', exc_info=True)
            message_fatal = f'🔴 **Lỗi hệ thống khi MUA TAY mã {symbol}**: {str(e)[:200]}...\nTiến trình đã tạm dừng để đảm bảo an toàn.'
            send_message_telegram(user, MessageTypeEnum.OVERALL, message_fatal)
            send_message_telegram(user, MessageTypeEnum.ACT, message_fatal)
        finally:
            logger.info(f'Finalizing process_buy_request for {symbol}')
            if should_cleanup_hand_trade_session(user.id, symbol, "B", buy_session_token):
                revert_status_request_trade(user, stock_id, reset_is_trading=is_update_success, stock_name=symbol, side="B")
            else:
                logger.info(f'[{symbol}] Bỏ qua revert_status_request_trade (B) vì đã có phiên mua tay mới hơn đang chạy.')
    else:
        message_cancel = f'Ngoài khung giờ mua mã {symbol}, hủy yêu cầu mua tay.'
        send_message_telegram(user, MessageTypeEnum.OVERALL, message_cancel)
        send_message_telegram(user, MessageTypeEnum.ACT, message_cancel)
        revert_status_request_trade(user, stock_id, reset_is_trading=False, stock_name=symbol, side="B")

def process_sell_request(prepared: dict, user: User, vnindex_stock: any, vps_account: Account, stock_id: str, limit_number_stocks: int, limit_total_market_value: int, request_buy: bool, request_sell: bool, volume_sell: str, is_use_chart_action: bool):
    # Các giá trị mặc định    
    user_name = vps_account.name
    account = vps_account.account_num
    session = vps_account.vps_session_id
    request_url = api.TRADING_URL
    ref_id = f"{user_name}.I.test.{int(time.time() * 1000)}"
    timezone = pytz.timezone('Asia/Ho_Chi_Minh')
    
    
    # Lấy dữ liệu đã chuẩn bị  
    trading_candle_sell = prepared["trading_candle_sell"]
    trading_candle_sell_second = prepared["trading_candle_sell_second"]
    following_candle_sell = prepared["following_candle_sell"]
    following_candle_sell_second = prepared["following_candle_sell_second"]
    trading_chart_type_sell = prepared["trading_chart_type_sell"]
    trading_chart_type_sell_second = prepared["trading_chart_type_sell_second"]
    following_chart_type_sell = prepared["following_chart_type_sell"]
    following_chart_type_sell_second = prepared["following_chart_type_sell_second"]
    trading_config = prepared["trading_config"]
    following_config = prepared["following_config"]        
    overview_config = prepared["overview_config"]
    stock = prepared["stock"]
    symbol = stock.name        
    asp_net_session = ''

    logger.info(f'Đang request sell: {symbol} với khối lượng: {volume_sell}')  

    slippage_sell = trading_config.stock_config_slippage_sell
    add_price_sell = trading_config.stock_config_add_price_sell
    is_time_valid_to_sell = is_valid_time_to_sell(following_config)
    #HANDLE SELL
    if is_time_valid_to_sell:
        start_time = datetime.now()
        end_time = start_time + timedelta(hours=2)
        status_sell = SignalTelegramEnum.SELL_REQUEST_FAILED
        last_buy_check_time = None  # Dùng để giới hạn việc kiểm tra bán mỗi 60 giây
        message_stop_sell = 'Hết thời gian của lệnh bán tay'
        messages_to_sell = 'Bán tay'
        price_to_start = None  # Khởi tạo giá trị mặc định
        is_update_success = False # Flag để kiểm tra xem đã lock thành công chưa
        stopped_by_user = False
        sell_session_token = attach_hand_trade_session(
            user.id, symbol, "S", db_flag_active=bool(getattr(overview_config, "is_sell_hand", True))
        )
        vnindex_data_trading_second = None
        vnindex_data_following_second = None
        stock_data_trading_second = None
        stock_data_following_second = None

        def _is_sell_stopped(check_db=True):
            if not is_hand_trade_session_active(user.id, symbol, "S", expected_token=sell_session_token):
                return True
            if not check_db:
                return False
            try:
                close_old_connections()
                conf_chk = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                ov_chk = conf_chk.get("overview_config") if conf_chk else None
                if ov_chk is not None and not ov_chk.is_sell_hand:
                    return True
            except Exception as chk_e:
                logger.warning(f"[{symbol}] Lỗi kiểm tra cờ is_sell_hand: {chk_e}")
            return False

        try:
            if sell_session_token is None or _is_sell_stopped(check_db=True):
                stopped_by_user = True
                logger.info(f"[{symbol}] Yêu cầu bán tay đã bị dừng trước khi bắt đầu.")
                return

            # Thử chiếm quyền giao dịch (Lock) với retry để tránh xung đột với tiến trình tự động vừa kết thúc
            max_retries = 3
            for retry_count in range(max_retries):
                update_status, update_data = ConfigurationServices.update_is_trading_configuration(user, stock_id, True)
                if update_status == SuccessType.UPDATED_SUCCESS:
                    is_update_success = True
                    break
                
                if retry_count < max_retries - 1:
                    logger.info(f"[{symbol}] Đang đợi luồng khác kết thúc để chiếm lock (Lần {retry_count + 1})...")
                    time.sleep(2)
            
            if not is_update_success:
                logger.error(f'Failed to update is_trading for {symbol}: {update_data}')
                message_fail = f'⚠️ Yêu cầu bán tay {symbol} không thành công vì mã đang chạy trong luồng auto. Vui lòng thử lại sau!'
                send_message_telegram(user, MessageTypeEnum.OVERALL, message_fail)
                send_message_telegram(user, MessageTypeEnum.ACT, message_fail)
                return
            
            # --- CHUẨN BỊ DỮ LIỆU CHUNG ---
            def prepare_data_for_sell():
                close_old_connections()
                # Tải dữ liệu chính
                v_trading, v_following, s_trading, s_following = download_data(
                    stock=stock, 
                    vnindex_stock=vnindex_stock, 
                    trading_chart_type=trading_chart_type_sell, 
                    following_chart_type=following_chart_type_sell
                )
                
                # Tải dữ liệu lần 2 (nếu có)
                s_trading_second, s_following_second = None, None
                is_use_second = getattr(getattr(trading_config, 'candle_second', None), 'candle', 'OFF') != 'OFF' or \
                               getattr(getattr(following_config, 'candle_second', None), 'candle', 'OFF') != 'OFF'
                if is_use_second:
                    _, _, s_trading_second, s_following_second = download_data(
                        stock=stock, 
                        vnindex_stock=vnindex_stock, 
                        trading_chart_type=trading_chart_type_sell_second, 
                        following_chart_type=following_chart_type_sell_second
                    )
                
                # Cập nhật dữ liệu Real-time (Volume trade)
                if s_trading is not None:
                    p_buy_trade = getattr(overview_config, 'percent_buy_trade', 10.0)
                    # Patching
                    for df_tmp in [s_trading, s_following, s_trading_second, s_following_second]:
                        if df_tmp is not None:
                            df_tmp.loc[df_tmp.index[-3:], 'volume_trade'] = p_buy_trade
                
                return v_trading, v_following, s_trading, s_following, s_trading_second, s_following_second

            if not is_use_chart_action:
                logger.info(f'Xu ly lenh ban ngay {symbol}')
                
                # Làm mới cấu hình để nhận các thay đổi mới nhất từ người dùng trước khi Bán Ngay
                conf_tmp = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                if conf_tmp:
                    trading_config = conf_tmp.get("trading_config", trading_config)
                    overview_config = conf_tmp.get("overview_config", overview_config)
                    
                vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following, stock_data_trading_second, stock_data_following_second = prepare_data_for_sell()

                if _is_sell_stopped(check_db=True):
                    stopped_by_user = True
                    logger.info(f"[{symbol}] Dừng Bán ngay trước khi đặt lệnh do người dùng đã yêu cầu ngừng.")
                    return

                if stock_data_trading is None or stock_data_trading.empty:
                    logger.info('Download data không thành công (Bán ngay), bỏ qua!')
                    message_download = f'Không tải được dữ liệu mã {symbol}, hủy yêu cầu bán tay. Vui lòng thử lại sau ít phút!'
                    send_message_telegram(user, MessageTypeEnum.OVERALL, message_download)
                    send_message_telegram(user, MessageTypeEnum.ACT, message_download)
                    return
                
                price_to_start = (stock_data_trading.iloc[-1]['open'] + stock_data_trading.iloc[-1]['close'])/2
                status_sell = SignalTelegramEnum.SELL_REQUEST_SUCCESS
                messages_to_sell = 'Bán ngay'
                
                time_now = datetime.now(timezone)
                start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
                sell_attrs = {
                    "user_account": account,
                    "platform_trading": "SSI FastConnect v3",
                    "stock": stock.name,
                    "volume": 0,
                    "price": price_to_start,
                    "message": messages_to_sell,
                    "start_time_order": start_time_order,
                }
                send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_sell, **sell_attrs) 
            else:
                logger.info(f'Xu ly lenh ban tay theo chart {symbol}')
                msg_start = f'🔔 **Tài khoản {account}**: Yêu cầu bán theo chart cổ phiếu **{symbol}** bắt đầu thực hiện!'
                send_message_telegram(user, MessageTypeEnum.OVERALL, msg_start)
                send_message_telegram(user, MessageTypeEnum.ACT, msg_start)

            while is_use_chart_action and datetime.now() < end_time:
                close_old_connections()
                if not is_hand_trade_session_active(user.id, symbol, "S", expected_token=sell_session_token):
                    logger.info(f'Dừng bán tay cổ phiếu {symbol} ngay lập tức theo cờ dừng Redis.')
                    stopped_by_user = True
                    message_stop_sell = 'Yêu cầu dừng bán tay'
                    break
                # Kiểm tra is_sell_hand mỗi 3 giây
                try:
                    configuration = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                    overview_config = configuration.get("overview_config", {})
                    if configuration.get("following_config"):
                        following_config = configuration.get("following_config")
                    is_sell_hand = overview_config.is_sell_hand
                    logger.info(f'check is_sell_hand overview_config {symbol} : {is_sell_hand}')
                except Exception as e:
                    logger.error(f'Lỗi khi lấy lại cấu hình bán tay cho {symbol}: {e}')
                    connection.close()
                    time.sleep(1)
                    continue
            
                if not is_sell_hand:
                    logger.info(f'Dừng bán tay cổ phiếu {symbol} : {is_sell_hand}')
                    stopped_by_user = True
                    message_stop_sell = 'Yêu cầu dừng bán tay'
                    break  # Thoát khỏi vòng while và tiếp tục đoạn code phía sau

                if not is_valid_time_to_sell(following_config):
                    logger.info(f'Dừng bán tay theo chart cổ phiếu {symbol} do đã vượt khung giờ bán.')
                    message_stop_sell = 'Đã vượt khung giờ bán'
                    break
            
                # Kiểm tra điều kiện bán chỉ mỗi 60 giây một lần
                now = datetime.now()
                if last_buy_check_time is None or (now - last_buy_check_time).total_seconds() >= 60:
                    last_buy_check_time = now

                    vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following, stock_data_trading_second, stock_data_following_second = prepare_data_for_sell()

                    if stock_data_trading is None:
                        logger.info('Download data không thành công (Vòng lặp Bán), bỏ qua!')
                        continue

                    logger.info('Download data thành công!')
                    price_to_start = (stock_data_trading.iloc[-1]['open'] + stock_data_trading.iloc[-1]['close'])/2
                
                    # 🔄 Lấy lại prepared mới mỗi lần lặp để cập nhật cấu hình mới nhất
                    try:
                        configuration = ConfigurationServices.get_user_configuration_by_stock_symbol(
                            user=user, 
                            stock_symbol=symbol
                        )
                        if configuration:
                            refreshed_trading_config = configuration.get("trading_config")
                            refreshed_following_config = configuration.get("following_config")
                            refreshed_overview_config = configuration.get("overview_config")
                            refreshed_stock = configuration.get("stock")
                        
                            # Cập nhật các biến config nếu lấy được
                            if refreshed_trading_config:
                                trading_config = refreshed_trading_config
                                trading_candle_sell = getattr(getattr(trading_config, "candle_sell", None), "candle_sell", "M5")
                                trading_candle_sell_second = getattr(getattr(trading_config, "candle_sell_second", None), "candle_sell", "M5")
                                trading_chart_type_sell = getattr(CandleEnum, trading_candle_sell, CandleEnum.M5)
                                trading_chart_type_sell_second = getattr(CandleEnum, trading_candle_sell_second, CandleEnum.M5)
                            if refreshed_following_config:
                                following_config = refreshed_following_config
                                following_candle_sell = getattr(getattr(following_config, "candle_sell", None), "candle_sell", "D1")
                                following_candle_sell_second = getattr(getattr(following_config, "candle_sell_second", None), "candle_sell", "D1")
                                following_chart_type_sell = getattr(CandleEnum, following_candle_sell, CandleEnum.D1)
                                following_chart_type_sell_second = getattr(CandleEnum, following_candle_sell_second, CandleEnum.D1)
                            if refreshed_overview_config:
                                overview_config = refreshed_overview_config
                            if refreshed_stock:
                                stock = refreshed_stock
                    except Exception as e:
                        logger.info(f'Lỗi khi lấy lại cấu hình cho {symbol}: {e}')
                        # Tiếp tục dùng config cũ nếu lỗi

                    # Chốt kiểm tra lại cờ dừng ngay sau khi tải dữ liệu (tránh vẫn check bán & đặt lệnh khi FE vừa bấm Ngừng)
                    if _is_sell_stopped(check_db=False) or not getattr(overview_config, "is_sell_hand", True):
                        logger.info(f'Dừng bán tay theo chart {symbol} sau khi tải dữ liệu do người dùng đã yêu cầu ngừng.')
                        stopped_by_user = True
                        message_stop_sell = 'Yêu cầu dừng bán tay'
                        break

                    is_sell, sell_reason = should_sell_trading(
                        trading_config=trading_config,
                        data_trading_df=stock_data_trading,
                        config_type='stock_config',
                        data_trading_df_second=stock_data_trading_second
                    )
                    if is_sell:
                        status_sell = SignalTelegramEnum.SELL_REQUEST_SUCCESS
                    messages_to_sell = render_message(
                        sell_reason, trading_chart_value=trading_candle_sell, trading_chart_value_second=trading_candle_sell_second, following_chart_type=following_candle_sell, following_chart_type_second=following_candle_sell_second
                    )
                    time_now = datetime.now(timezone)
                    start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")

                    sell_attrs = {
                        "user_account": account,
                        "platform_trading": "SSI FastConnect v3",
                        "stock": stock.name,
                        "volume": 0,
                        "price": price_to_start,
                        "message": messages_to_sell,
                        "start_time_order": start_time_order,
                    }

                    send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_sell, **sell_attrs)

                    if status_sell == SignalTelegramEnum.SELL_REQUEST_SUCCESS:              
                        logger.info('Dừng vòng lặp do điều kiện bán thỏa mãn.')
                        break

                time.sleep(3) 

            if status_sell == SignalTelegramEnum.SELL_REQUEST_FAILED:
                logger.info('Dừng vòng lặp do vượt thời gian hoặc yêu cầu ngừng bán tay.')
                # Nếu price_to_start chưa được khởi tạo, download data một lần nữa để lấy giá
                if price_to_start is None:
                    try:
                        vnindex_data_trading_temp, vnindex_data_following_temp, stock_data_trading_temp, stock_data_following_temp = download_data(
                            stock=stock, 
                            vnindex_stock=vnindex_stock, 
                            trading_chart_type=trading_chart_type_sell, 
                            following_chart_type=following_chart_type_sell,
                        )
                        if stock_data_trading_temp is not None and len(stock_data_trading_temp) > 0:
                            price_to_start = (stock_data_trading_temp.iloc[-1]['open'] + stock_data_trading_temp.iloc[-1]['close']) / 2
                        else:
                            price_to_start = 0  # Giá trị mặc định nếu không lấy được
                    except Exception as e:
                        logger.error(f"Lỗi khi download data để lấy price_to_start: {e}")
                        price_to_start = 0  # Giá trị mặc định nếu có lỗi
                time_now = datetime.now(timezone)
                start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
                sell_attrs = {
                    "user_account": account,
                    "platform_trading": "SSI FastConnect v3",
                    "stock": stock.name,
                    "volume": 0,
                    "price": price_to_start if price_to_start is not None else 0,
                    "message": message_stop_sell,
                    "start_time_order": start_time_order,
                }
                try:
                    send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_sell, **sell_attrs)
                except Exception as e:
                    logger.info(f"❌ Lỗi khi gửi tin nhắn: {e}") 
            is_send_order_sell = False   
            if status_sell == SignalTelegramEnum.SELL_REQUEST_SUCCESS and not stopped_by_user:
                logger.info(f'bắt đầu đặt lệnh sell request {symbol}')
                
                # Refresh dữ liệu ngay trước khi đặt lệnh để lấy giá khớp mới nhất (đặc biệt quan trọng cho Bán Ngay)
                vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following, stock_data_trading_second, stock_data_following_second = prepare_data_for_sell()

                if _is_sell_stopped(check_db=True):
                    stopped_by_user = True
                    logger.info(f"[{symbol}] Dừng trước khi đặt lệnh bán tay do người dùng đã yêu cầu ngừng.")
                    return
                
                timezone = pytz.timezone('Asia/Ho_Chi_Minh')
                if stock_data_trading is None or stock_data_trading.empty:
                    logger.info('Không có dữ liệu trading để xác định giá, hủy lệnh bán tay.')
                    send_message_telegram(user, MessageTypeEnum.OVERALL, f'Không tải được dữ liệu giá từ API cho {symbol}. Hủy yêu cầu bán tay.')
                    return

                last_row = stock_data_trading.iloc[-1]
                open_last_row = last_row.get('open', 0)
                close_last_row = last_row.get('close', 0)
                low_last_row = last_row.get('low', 0)
                high_last_row = last_row.get('high', 0)

                if stock_data_trading_second is not None and not stock_data_trading_second.empty:
                    last_row_second = stock_data_trading_second.iloc[-1]
                else:
                    last_row_second = last_row
                open_last_row_second = last_row_second.get('open', 0)
                close_last_row_second = last_row_second.get('close', 0)
                low_last_row_second = last_row_second.get('low', 0)
                high_last_row_second = last_row_second.get('high', 0)
                
                step_price = trading_config.stock_config_slippage_volume_sell_per_pid
                sleeping_time_sell= trading_config.stock_config_time_update_pid_sell
            
                sleeping_time_sell = sleeping_time_sell if sleeping_time_sell > 5 else 5
                time_to_sell = trading_config.stock_config_time_to_sell
                time_to_sell = time_to_sell if time_to_sell >= 30 else 30
                
                start_price = round_up_to_unit(open_last_row, close_last_row, step_price)       
                start_price_second = round_up_to_unit(open_last_row_second, close_last_row_second, step_price)
                price_current = close_last_row
                is_use_candle_trading_sell_second = getattr(trading_config, 'is_use_candle_second', False)
                chart_trading_sell_second = getattr(getattr(trading_config, 'candle_sell_second', None), 'candle', 'OFF')
                if is_use_candle_trading_sell_second and chart_trading_sell_second != 'OFF':
                    price_set_sell = max(start_price, price_current, start_price_second)
                else:
                    price_set_sell = max(start_price, price_current) 
                price_set_sell = round_to_unit(price_set_sell, step_price)
                
                price_set_sell = round_to_unit(price_set_sell, step_price)
                number_order = trading_config.stock_config_number_pid_sell_once_time 
                start_time_order = datetime.now(timezone).strftime("%H:%M:%S ngày %d-%m-%Y")
                slippage_sell = trading_config.stock_config_slippage_sell
            # Dao động cộng trừ     
                add_price_sell = trading_config.stock_config_add_price_sell


                # Get stock balance to set volume
                res_stock_balance = handle_stock_balance_service(user_name, account, symbol, request_url, session, asp_net_session, 'S')
                if not res_stock_balance:
                    logger.error(f"[{symbol}] Không lấy được số dư cổ phiếu. Có thể do lỗi API hoặc Session.")
                    return
                
                stock_balance_data = res_stock_balance.get('stock_balance', {})
                available_vol = stock_balance_data.get('available_vol', 0)
                ceil_price = stock_balance_data.get('ceil_price', 0)
                volume_balance = (available_vol // 100) * 100
                half = volume_balance / 2
                volume = int(volume_balance) if volume_sell == 'all' else int(half + 50) if half % 100 == 50 else int(half)
                if volume < 100:
                    msg_sell_err = f"⚠️ Yêu cầu bán {symbol} không thành công: Khối lượng khả dụng để bán quá nhỏ (< 100 CP). (Khả dụng: {int(available_vol):,} CP)"
                    logger.info(msg_sell_err)
                    send_message_telegram(user, MessageTypeEnum.OVERALL, msg_sell_err)
                    send_message_telegram(user, MessageTypeEnum.ACT, msg_sell_err)
                    return
                sell_messages = []
                sell_attrs = {
                    "user_account": account,
                    "platform_trading": "SSI FastConnect v3",
                    "stock": stock.name,
                    "volume": volume,
                    "price": price_to_start if price_to_start is not None else price_set_sell,
                    "message": messages_to_sell,
                    "start_time_order": start_time_order,
                }
                sell_order_overrall_attrs = {
                    'user_account': account,
                    'stock': symbol,
                    'volume': int(volume),
                    'start_price': round(start_price, 2),
                    "current_price": round(price_current, 2),
                    "percent_in_de": get_percent_in_de(stock, price_current),
                    'step_price': step_price,
                    "slippage_sell": slippage_sell,
                    "add_price_sell": add_price_sell,
                    "sleeping_time_sell": int(sleeping_time_sell),
                    'limit_price': round(start_price + add_price_sell - slippage_sell, 2),  
                    'number_order': int(number_order),
                    'start_time_order': start_time_order
                }
                sell_messages.append({'status_signal': SignalTelegramEnum.SELL_ORDER_OVERRAL,
                                    **sell_order_overrall_attrs })
            
                # 4. Sử dụng Redis Lock để tránh tranh chấp dữ liệu giữa các luồng
                import redis
                redis_client = redis.StrictRedis.from_url('redis://redis:6379/0')
                lock_name = f"sell_lock_{account}"
                redis_lock = redis_client.lock(lock_name, timeout=10, blocking_timeout=15)

                try:
                    acquired = redis_lock.acquire(blocking=True)
                    if not acquired:
                        msg_lock = f"⚠️ {symbol}: Quá giờ chờ quyền đặt lệnh (Lock) cho tài khoản {account}. Bỏ qua lượt bán tay này."
                        logger.warning(msg_lock)
                        send_message_telegram(user, MessageTypeEnum.OVERALL, msg_lock)
                        return

                    # Chốt kiểm tra lại cờ dừng và khung giờ bán ngay trước khi gửi lệnh đầu tiên lên sàn
                    if _is_sell_stopped(check_db=True):
                        stopped_by_user = True
                        logger.info(f"[{symbol}] Dừng đặt lệnh bán tay ngay trước lệnh đầu tiên do người dùng đã yêu cầu ngừng.")
                        return

                    if not is_valid_time_to_sell(following_config):
                        msg_time_sell = f"⚠️ Đã vượt khung giờ bán mã {symbol}, hủy đặt lệnh bán tay!"
                        logger.info(msg_time_sell)
                        send_message_telegram(user, MessageTypeEnum.OVERALL, msg_time_sell)
                        send_message_telegram(user, MessageTypeEnum.ACT, msg_time_sell)
                        return

                    if volume >= 100:
                        current_batch_order_nums = [] # Lưu các mã lệnh của phiên hiện tại
                        round_start_time_str = datetime.now(pytz.timezone('Asia/Ho_Chi_Minh')).strftime("%H:%M:%S")
                        # Xử lý bán nhạy cảm 
                        if trading_config.stock_config_is_mode_sensitive_sell:
                            sensitive_percentage = trading_config.stock_config_percent_sensitive_sell
                            volume_sell_sensitive = round_to_nearest_hundred(float(volume) * sensitive_percentage)
                            volume_sell_sensitive = volume_sell_sensitive if volume_sell_sensitive >= 100 else 100                        
                            
                            # Gửi lệnh bán nhạy cảm tương tự process_trading
                            ref_id = f"{user_name}.I.test.{int(time.time()*1000)}"
                            price = round_to_unit(price_set_sell, step_price)
                            
                            logger.info(f"Thực hiện lệnh bán nhạy cảm cho {symbol}: Price={price}, Volume={volume_sell_sensitive}, RefID={ref_id}")
                            res_sell = handle_sell_service(user_name, account, request_url, symbol, session, asp_net_session, price, int(volume_sell_sensitive), ref_id)
                            if res_sell and res_sell.get('order_num'):
                                is_send_order_sell = True
                                sell_order_sensitive_attrs = {
                                    'stock': res_sell['symbol'],
                                    'price': round(res_sell['price'], 2),
                                    'volume': res_sell['volume'],
                                    'status': res_sell['status'],
                                    '_order_num': str(res_sell['order_num']),
                                }
                                sell_messages.append({'status_signal': SignalTelegramEnum.SELL_ORDER_DETAIL,
                                                    **sell_order_sensitive_attrs })
                                current_batch_order_nums.append(res_sell['order_num'])
                                volume -= int(res_sell['volume'])
                                number_order -= 1
                            else:
                                error_msg = res_sell.get('error') if (res_sell and isinstance(res_sell, dict)) else "API không phản hồi"
                                logger.info(f"Lệnh bán nhạy cảm handle_sell_service của {symbol} thất bại: {error_msg}")
                                if isinstance(res_sell, dict) and res_sell.get('is_rejected'):
                                    sell_messages.append({
                                        'status_signal': SignalTelegramEnum.SELL_ORDER_DETAIL,
                                        'stock': res_sell.get('symbol', symbol),
                                        'price': round(res_sell.get('price', price), 2),
                                        'volume': res_sell.get('volume', int(volume_sell_sensitive)),
                                        'status': 'Bị từ chối',
                                    })
                                else:
                                    send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ Lệnh bán nhạy cảm cho {symbol} thất bại: {error_msg}")

                        # Chia đều phần còn lại của volume to sell
                        number_to_order = min(int(number_order), volume // 100)
                        if volume >= 100 and number_to_order > 0:
                            used_sell_prices = set()
                            if is_send_order_sell and 'sell_order_sensitive_attrs' in locals():
                                used_sell_prices.add(sell_order_sensitive_attrs.get('price'))

                            ladder_prices = calculate_ladder_prices(
                                base_start_price=price_set_sell,
                                add_price=add_price_sell,
                                step_price=step_price,
                                count=number_to_order,
                                side="S",
                                max_price=ceil_price,
                                existing_prices=used_sell_prices
                            )

                            for i in range(number_to_order):
                                if _is_sell_stopped(check_db=False):
                                    stopped_by_user = True
                                    logger.info(f"[{symbol}] Dừng rải lệnh bán tay giữa chừng trước lệnh thứ {i+1}/{number_to_order} do người dùng đã yêu cầu ngừng.")
                                    break
                                divisor = number_to_order - i
                                if i != number_to_order - 1:
                                    volume_sell_step = round_to_nearest_hundred(volume / divisor)
                                else:
                                    volume_sell_step = int(volume)
                                
                                # Gửi các lệnh sell tương tự process_trading
                                ref_id = f"{user_name}.I.test.{int(time.time()*1000)}"
                                price = ladder_prices[i] if i < len(ladder_prices) else round_to_unit(price_set_sell + add_price_sell + i * step_price, step_price)
                                if price > ceil_price:
                                    price = round(ceil_price, 2)
                                    
                                if volume_sell_step >= 100:
                                    logger.info(f"Thực hiện lệnh bán lần thứ {i+1}/{number_to_order} cho {symbol}: Price={price}, Volume={volume_sell_step}, RefID={ref_id}")
                                    res_sell = handle_sell_service(user_name, account, request_url, symbol, session, asp_net_session, price, volume_sell_step, ref_id)
                                    if res_sell and res_sell.get('order_num'):
                                        is_send_order_sell = True
                                        sell_order_details_attrs = {
                                            'stock': res_sell['symbol'],
                                            'price': round(res_sell['price'], 2),
                                            'volume': res_sell['volume'],
                                            'status': res_sell['status'],
                                            '_order_num': str(res_sell['order_num']),
                                        }
                                        sell_messages.append({
                                            'status_signal': SignalTelegramEnum.SELL_ORDER_DETAIL,
                                            **sell_order_details_attrs
                                        })
                                        volume -= int(res_sell['volume'])
                                        current_batch_order_nums.append(res_sell['order_num'])
                                    else:
                                        error_msg = res_sell.get('error') if (res_sell and isinstance(res_sell, dict)) else "API không phản hồi"
                                        msg_error = f"Lệnh bán lần thứ {i+1} cho {symbol} thất bại: {error_msg}"
                                        logger.error(f"Error: {msg_error}")
                                        if isinstance(res_sell, dict) and res_sell.get('is_rejected'):
                                            sell_messages.append({
                                                'status_signal': SignalTelegramEnum.SELL_ORDER_DETAIL,
                                                'stock': res_sell.get('symbol', symbol),
                                                'price': round(res_sell.get('price', price), 2),
                                                'volume': res_sell.get('volume', volume_sell_step),
                                                'status': 'Bị từ chối',
                                            })
                                        else:
                                            send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ {msg_error}")
                                
                                time.sleep(0.2)
                        if is_send_order_sell:
                            # Đợi 2s để SSI/Sở cập nhật trạng thái lệnh & vị thế mới trước khi nhả lock và đối soát
                            time.sleep(2)
                except Exception as e:
                    logger.error(f"Lỗi trong quá trình đặt lệnh bán tay {symbol}: {e}")
                finally:
                    if redis_lock.owned():
                        redis_lock.release()
                # Đối soát orderBook cập nhật trạng thái lệnh ('Chưa khớp' / 'Bị từ chối') trước khi gửi Telegram tổng hợp
                has_any_sell_detail = False
                if is_send_order_sell or len(sell_messages) > 1:
                    sell_messages, has_any_sell_detail, is_send_order_sell = filter_rejected_orders_after_place(
                        user, user_name, account, symbol, "BÁN", sell_messages, current_batch_order_nums
                    )
                if has_any_sell_detail:
                    send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_sell, **sell_attrs)
                    send_telegram_message(user, MessageTypeEnum.ACT, status_signal=status_sell, **sell_attrs)
                    send_telegram_message_batch(user, MessageTypeEnum.OVERALL, sell_messages)
                    send_telegram_message_batch(user, MessageTypeEnum.ACT, sell_messages) 
                if stopped_by_user and is_send_order_sell:
                    pending_after_stop = handle_orders_not_matched(user_name, account, symbol, request_url, session, asp_net_session, 'S')
                    if isinstance(pending_after_stop, list) and len(pending_after_stop) > 0:
                        cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Người dùng dừng bán tay', "S")

                logger.info('kết thúc hàm đặt lệnh sell')
        
            if is_send_order_sell and not stopped_by_user:
                limited_times = time_to_sell // sleeping_time_sell
                limited_price_to_sell = start_price + add_price_sell - slippage_sell
                logger.info(f'check limit_price_to_sell {symbol}: {limited_price_to_sell}')
                interval_check = 10  # Kiểm tra tổng quát mỗi 10 giây
                interval_stop_check = 2  # Kiểm tra cờ dừng mỗi 2 giây
                should_break_loop = False  # Flag để thoát khỏi vòng for
                is_matched_all = False
            
                for i in range(int(limited_times)):
                    if should_break_loop:
                        break
                    
                    # Sleep period with fast 2s stop checks & 10s periodic status checks
                    start_sleep_time = time.time()
                    last_general_check = time.time()
                    while time.time() - start_sleep_time < sleeping_time_sell:
                        # connection.close()  # Close connection before sleep (Bỏ đi để tránh DB deadlock)
                        remaining = sleeping_time_sell - (time.time() - start_sleep_time)
                        sleep_time = min(interval_stop_check, remaining)
                        if sleep_time <= 0:
                            break
                        time.sleep(sleep_time)
                        
                        try:
                            # 0. Kiểm tra cờ dừng bán tay mỗi 2 giây cho CẢ Bán ngay lẫn Bán theo chart
                            if _is_sell_stopped(check_db=True):
                                logger.info(f'{symbol} Đã tắt bán tay, dừng tiến trình bán tay.')
                                stopped_by_user = True
                                pending_left = handle_orders_not_matched(user_name, account, symbol, request_url, session, asp_net_session, 'S')
                                if isinstance(pending_left, list) and len(pending_left) > 0:
                                    cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Đã tắt bán tay', "S")
                                should_break_loop = True
                                break

                            current_time = time.time()
                            if current_time - last_general_check >= interval_check:
                                last_general_check = current_time
                                logger.info(f"[{symbol}] Đang trong chu kỳ chờ sửa lệnh bán. Đã qua {int(current_time - start_sleep_time)}s / {int(sleeping_time_sell)}s")
                                # 1. Kiểm tra chặn bán & khung giờ bán
                                configuration = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                                if configuration:
                                    overview_config = configuration.get("overview_config", {})
                                    if configuration.get("following_config"):
                                        following_config = configuration.get("following_config")
                                    is_block_sell_stock = overview_config.is_block_sell
                                    
                                    if is_block_sell_stock:
                                        logger.info(f'{symbol} đã bị chặn bán, hủy lệnh bán tay.')
                                        cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Đã bị chặn bán', "S")
                                        should_break_loop = True
                                        break
                                
                                if not is_valid_time_to_sell(following_config):
                                    logger.info(f'{symbol} Đã vượt khung giờ bán, hủy lệnh bán tay.')
                                    cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Đã vượt khung giờ bán', "S")
                                    should_break_loop = True
                                    break
                                
                        except Exception as loop_e:
                            logger.warning(f"Lỗi trong vòng lặp chờ bán tay {symbol}: {loop_e}")
                            # Tiếp tục chờ nếu có lỗi nhỏ trong check status

                    if should_break_loop:
                        break

                    # Chốt kiểm tra lại cờ dừng ngay trước khi sửa lệnh bán
                    if _is_sell_stopped(check_db=True):
                        logger.info(f'Dừng sửa lệnh bán tay {symbol} do người dùng đã yêu cầu ngừng.')
                        stopped_by_user = True
                        break

                    # Download data once per modification iteration (not every 10s)
                    try:
                        vnindex_data_trading_tmp, vnindex_data_following_tmp, stock_data_trading_tmp, stock_data_following_tmp = download_data(
                            stock=stock, 
                            vnindex_stock=vnindex_stock, 
                            trading_chart_type=trading_chart_type_sell, 
                            following_chart_type=following_chart_type_sell
                        )
                        
                        if stock_data_trading_tmp is not None and not stock_data_trading_tmp.empty:
                            last_row_tmp = stock_data_trading_tmp.iloc[-1]
                            close_last_row_tmp = last_row_tmp.get('close', 0)
                            open_last_row_tmp = last_row_tmp.get('open', 0)
                            
                            start_price_tmp = round_up_to_unit(open_last_row_tmp, close_last_row_tmp, step_price)
                            price_current = close_last_row_tmp
                            
                            limited_price_to_sell = start_price + add_price_sell - slippage_sell
                        else:
                            logger.info(f"Không lấy được dữ liệu mới để tính lại giá cho {symbol}. Tiếp tục sử dụng giá cũ.")
                    except Exception as data_e:
                        logger.warning(f"Lỗi tải dữ liệu trong quá trình sửa lệnh {symbol}: {data_e}")
                
                    if is_matched_all:
                        logger.info(f"[{symbol}] Tất cả lệnh bán tay đã khớp, bỏ qua sửa lệnh.")
                        break

                    status_sell = SignalTelegramEnum.SELL_SUCCESS
                    times_update = i + 1
                    message_update, new_order_nums = update_sell_order(user_name, account, symbol, request_url, session, asp_net_session, "S", step_price, limited_price_to_sell, times_update, user=user)
                    if new_order_nums:
                        current_batch_order_nums.extend(new_order_nums)
                        
                    if message_update:
                        send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_update)
                        send_telegram_message_batch(user, MessageTypeEnum.ACT, message_update)
                    else:
                        # Kiểm tra kỹ nguyên nhân không sửa được lệnh
                        pending_check = handle_orders_not_matched(user_name, account, symbol, request_url, session, asp_net_session, 'S')
                        if isinstance(pending_check, list) and len(pending_check) == 0:
                            logger.info(f"[{symbol}] Đã khớp hết toàn bộ lệnh trong quá trình sửa.")
                            is_matched_all = True
                            break
                        else:
                            # Đây có thể là lỗi API hoặc Session
                            logger.error(f"[{symbol}] Sửa lệnh thất bại và không tìm thấy lệnh PENDING. Có thể do lỗi API.")
                            send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ **Thông báo {symbol}**: Không tìm thấy lệnh chờ để sửa (có thể đã khớp hoặc API lỗi). Bot sẽ dừng kiểm tra.")
                            cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Lỗi không sửa được lệnh bán tay', "S")
                            break 
                else:
                    logger.info(f"[{symbol}] Vượt giới hạn thời gian đặt lệnh tối đa.")
                    cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Vượt giới hạn thời gian đặt lệnh tối đa', "S")

                #Tổng kết các lệnh đã khớp theo symbol để send telegram 
                try:          
                    res_matcheds_raw = handle_orders_matched(user_name, account, symbol, request_url, session, '', 'S')
                    batch_order_set = {str(x) for x in current_batch_order_nums} if current_batch_order_nums else set()
                    res_matcheds = []
                    if res_matcheds_raw:
                        for o in res_matcheds_raw:
                            o_id = str(o.get('orderNo', '')) or str(o.get('orderId', ''))
                            o_time = o.get('orderTime', '')
                            if batch_order_set and o_id in batch_order_set:
                                res_matcheds.append(o)
                            elif o_time and round_start_time_str and o_time >= round_start_time_str:
                                res_matcheds.append(o)
                    msg_end = (
                        f'🛑 Đã dừng tiến trình bán tay mã {symbol} theo yêu cầu người dùng.'
                        if stopped_by_user
                        else f'✅ Hoàn tất tiến trình bán tay mã {symbol}.'
                    )
                    time_now = datetime.now(timezone)
                    start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
                    message_sell_matched = []
                    if res_matcheds:
                        logger.info(f'danh sách các lệnh bán {symbol} đã khớp: {res_matcheds}')
                        sell_matched_overrall_attrs = {
                            'user_account': account,
                            'stock': symbol,
                            'number_order': len(res_matcheds),
                            'start_time_order': start_time_order,
                        } 
                        message_sell_matched.append({
                            'status_signal': SignalTelegramEnum.SELL_MATCHED_OVERRAL,
                            **sell_matched_overrall_attrs
                        })
                        for order in res_matcheds:
                            message_sell_matched.append({
                                'status_signal': SignalTelegramEnum.SELL_MATCHED_DETAIL,
                                'stock': order['symbol'],
                                'price': order['showPrice'],
                                'volume': order['volume'],
                                'status': order['status']
                            })
                    elif not stopped_by_user:
                        sell_matched_overrall_attrs = {
                            'user_account': account,
                            'stock': symbol,
                            'number_order': '0 (Không có lệnh nào khớp)',
                            'start_time_order': start_time_order,
                        }
                        message_sell_matched.append({
                            'status_signal': SignalTelegramEnum.SELL_MATCHED_OVERRAL,
                            **sell_matched_overrall_attrs
                        })
                    message_sell_matched.append({'raw_text': msg_end})
                    send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_sell_matched)
                    send_telegram_message_batch(user, MessageTypeEnum.ACT, message_sell_matched)

                except Exception as e:
                    logger.info(f"Lỗi khi xử lý matched orders: {e}")
                    message = f'Không lấy được thông tin các lệnh bán tay đã khớp mã {symbol}'
                    send_message_telegram(user, MessageTypeEnum.OVERALL, message)
                    send_message_telegram(user, MessageTypeEnum.ACT, message)
                # Hủy tất cả các lệnh nếu còn đặt
                if not stopped_by_user:
                    cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Hết thời gian đặt lệnh bán tay', "S")
        except Exception as e:
            logger.error(f'⚠️ FATAL ERROR in process_sell_request {symbol}: {e}', exc_info=True)
            message_fatal = f'🔴 **Lỗi hệ thống khi BÁN TAY mã {symbol}**: {str(e)[:200]}...\nTiến trình đã tạm dừng để đảm bảo an toàn.'
            send_message_telegram(user, MessageTypeEnum.OVERALL, message_fatal)
            send_message_telegram(user, MessageTypeEnum.ACT, message_fatal)
        finally:
            logger.info(f'Finalizing process_sell_request for {symbol}')
            if should_cleanup_hand_trade_session(user.id, symbol, "S", sell_session_token):
                revert_status_request_trade(user, stock_id, reset_is_trading=is_update_success, stock_name=symbol, side="S")
            else:
                logger.info(f'[{symbol}] Bỏ qua revert_status_request_trade (S) vì đã có phiên bán tay mới hơn đang chạy.')
    else:
        message_cancel = f'Ngoài khung giờ bán mã {symbol}, hủy yêu cầu bán tay.'
        send_message_telegram(user, MessageTypeEnum.OVERALL, message_cancel)
        send_message_telegram(user, MessageTypeEnum.ACT, message_cancel)
        revert_status_request_trade(user, stock_id, reset_is_trading=False, stock_name=symbol, side="S")

_BUY_FOLLOWING_TTL_SECONDS = 180  # 3 phút: đủ cho phút kế tiếp, tự làm sạch khi nghỉ trưa / sang ngày mới
_BUY_FOLLOWING_FALLBACK_LOCK = threading.Lock()
_BUY_FOLLOWING_FALLBACK_LAST_KEY = {}   # {user_id: cycle_key}
_BUY_FOLLOWING_FALLBACK_BUCKETS = {}    # {cycle_key: (expire_ts, set_of_symbols)}


def _rotate_buy_following_cycle(user_id):
    """Đầu mỗi lượt chạy phút mới:
    - Đọc danh sách mã thỏa mãn `is_buy_following and not is_buy` của lượt phút trước.
    - Khởi tạo 1 `cycle_key` hoàn toàn mới cho lượt hiện tại để không trộn dữ liệu giữa 2 phút.
    """
    last_ptr_key = f"trading:buy_following_last_key:{user_id}"
    current_cycle_key = f"trading:buy_following_only:{user_id}:{int(time.time() * 1000)}:{uuid.uuid4().hex[:6]}"
    prev_symbols = []

    try:
        import redis
        r = redis.StrictRedis.from_url(
            'redis://redis:6379/0',
            socket_connect_timeout=2,
            socket_timeout=2,
            decode_responses=True,
        )
        prev_key = r.get(last_ptr_key)
        if prev_key:
            raw_members = r.smembers(prev_key) or set()
            prev_symbols = sorted(str(s) for s in raw_members if s)
        r.set(last_ptr_key, current_cycle_key, ex=_BUY_FOLLOWING_TTL_SECONDS)
        return prev_symbols, current_cycle_key
    except Exception as e:
        logger.warning(f"[buy_following_cycle] Redis fallback sang memory cho user {user_id}: {e}")

    now_ts = time.time()
    with _BUY_FOLLOWING_FALLBACK_LOCK:
        expired_keys = [k for k, (exp, _) in _BUY_FOLLOWING_FALLBACK_BUCKETS.items() if exp <= now_ts]
        for k in expired_keys:
            _BUY_FOLLOWING_FALLBACK_BUCKETS.pop(k, None)

        prev_key = _BUY_FOLLOWING_FALLBACK_LAST_KEY.get(user_id)
        if prev_key and prev_key in _BUY_FOLLOWING_FALLBACK_BUCKETS:
            exp, syms = _BUY_FOLLOWING_FALLBACK_BUCKETS[prev_key]
            if exp > now_ts:
                prev_symbols = sorted(syms)

        _BUY_FOLLOWING_FALLBACK_LAST_KEY[user_id] = current_cycle_key
        _BUY_FOLLOWING_FALLBACK_BUCKETS[current_cycle_key] = (now_ts + _BUY_FOLLOWING_TTL_SECONDS, set())

    return prev_symbols, current_cycle_key


def _record_buy_following_symbol(cycle_key: str, symbol: str) -> None:
    """Ghi nhận mã thỏa mãn `if is_buy_following and not is_buy` vào bucket riêng của lượt chạy hiện tại."""
    if not cycle_key or not symbol:
        return
    sym = str(symbol).strip().upper()
    if not sym:
        return

    try:
        import redis
        r = redis.StrictRedis.from_url(
            'redis://redis:6379/0',
            socket_connect_timeout=2,
            socket_timeout=2,
            decode_responses=True,
        )
        pipe = r.pipeline()
        pipe.sadd(cycle_key, sym)
        pipe.expire(cycle_key, _BUY_FOLLOWING_TTL_SECONDS)
        pipe.execute()
        return
    except Exception as e:
        logger.warning(f"[buy_following_cycle] Redis ghi {sym} lỗi, fallback sang memory: {e}")

    now_ts = time.time()
    with _BUY_FOLLOWING_FALLBACK_LOCK:
        _, syms = _BUY_FOLLOWING_FALLBACK_BUCKETS.get(cycle_key, (now_ts + _BUY_FOLLOWING_TTL_SECONDS, set()))
        syms.add(sym)
        _BUY_FOLLOWING_FALLBACK_BUCKETS[cycle_key] = (now_ts + _BUY_FOLLOWING_TTL_SECONDS, syms)


def _is_manual_trade_active(user: User, symbol: str) -> bool:
    """Kiểm tra mã đang có yêu cầu mua tay hoặc bán tay (qua Redis session hoặc cờ DB) hay không."""
    if has_active_hand_trade_session(user.id, symbol):
        return True
    try:
        close_old_connections()
        conf = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
        ov = conf.get("overview_config") if conf else None
        if ov is not None and (ov.is_buy_hand or ov.is_sell_hand):
            return True
    except Exception as e:
        logger.warning(f"[{symbol}] Lỗi kiểm tra trạng thái mua/bán tay trong process_trading: {e}")
    return False


def process_trading(
    prepared: dict,
    user: User,
    vnindex_stock: any,
    vps_account: Account,
    percent_buy_trade: float,
    buy_following_key: str = None,
    account_snapshot: dict = None,
    market_snapshot: dict = None,
    on_scan_complete=None,
):
    # Khởi tạo stock_id = None và lock_acquired = False để tránh lỗi trong finally
    stock_id = None
    lock_acquired = False
    take_profit_session_token = None
    scan_completed = False
    symbol = ''
    current_thread_name = threading.current_thread().name

    def _mark_scan_done():
        nonlocal scan_completed
        if not scan_completed:
            scan_completed = True
            if on_scan_complete:
                try:
                    on_scan_complete()
                except Exception:
                    pass

    try:        
        # Các giá trị mặc định
        timezone = pytz.timezone('Asia/Ho_Chi_Minh')
        user_name = vps_account.name
        account = vps_account.account_num
        session = vps_account.vps_session_id
        request_url = api.TRADING_URL
        ref_id = f"{user_name}.I.test.{int(time.time() * 1000)}"
        current_batch_order_nums = [] # Lưu các mã lệnh của phiên hiện tại
        round_start_time_str = datetime.now(timezone).strftime("%H:%M:%S")
        
        # Lấy tên luồng hiện tại
        current_thread_name = threading.current_thread().name
        # Lấy dữ liệu đã chuẩn bị  
        trading_candle = prepared["trading_candle"]
        trading_candle_second = prepared["trading_candle_second"]
        trading_candle_sell = prepared["trading_candle_sell"]
        trading_candle_sell_second = prepared["trading_candle_sell_second"]
        following_candle = prepared["following_candle"]
        following_candle_second = prepared["following_candle_second"]
        following_candle_sell = prepared["following_candle_sell"]
        following_candle_sell_second = prepared["following_candle_sell_second"]
        trading_chart_type = prepared["trading_chart_type"]
        trading_chart_type_second = prepared["trading_chart_type_second"]
        trading_chart_type_sell = prepared["trading_chart_type_sell"]
        trading_chart_type_sell_second = prepared["trading_chart_type_sell_second"]
        following_chart_type = prepared["following_chart_type"]
        following_chart_type_second = prepared["following_chart_type_second"]
        following_chart_type_sell = prepared["following_chart_type_sell"]
        following_chart_type_sell_second = prepared["following_chart_type_sell_second"]
        trading_config = prepared["trading_config"]
        following_config = prepared["following_config"]        
        overview_config = prepared["overview_config"]
        stock = prepared["stock"]
        symbol = stock.name        
        asp_net_session = ''
        percent_first_buy = trading_config.stock_config_percent_first_buy
        
        logger.info(f'Bắt đầu process_trading: {symbol}')
        is_block_buy_stock = overview_config.is_block_buy
        is_block_sell_stock = overview_config.is_block_sell
        stock_id = trading_config.stock_id

        # Không cho chạy luồng auto nếu mã đang có yêu cầu mua tay/bán tay hoặc đang chạy chart hành động chốt lãi
        if _is_manual_trade_active(user, symbol) or has_active_take_profit_session(user.id, symbol):
            logger.info(f"[{symbol}] Đang có yêu cầu mua/bán tay hoặc đang chạy chốt lãi -> bỏ qua luồng auto process_trading.")
            return

        # 1-2. Dùng chung snapshot số dư/danh mục SSI đã tải 1 lần ở đầu trading() để tránh gọi 540 HTTP SSI/phút
        # (Khi mã thực sự đạt tín hiệu BUY_SUCCESS hoặc SELL_SUCCESS sẽ gọi lại SSI live ngay trước khi đặt lệnh)
        used_account_snapshot = isinstance(account_snapshot, dict)
        symbol_upper = str(symbol or "").strip().upper()
        if used_account_snapshot:
            current_total_market_value = account_snapshot.get("total_market_value", 0)
            cash_available = account_snapshot.get("cash_available", 0)
            symbols_existing = account_snapshot.get("symbols_existing", [])
            positions_map = account_snapshot.get("positions_map", {})
            sb_item = positions_map.get(symbol_upper) or {
                "available_vol": 0,
                "actual_vol": 0,
                "percentage_loss": 0,
                "ceil_price": 10 ** 9,
                "floor_price": 0,
            }
            res_stock_balance = {
                "number_stock_existing": account_snapshot.get("number_stock_existing", len(symbols_existing)),
                "stock_balance": sb_item,
                "symbols_existing": symbols_existing,
                "percent_buy_trade": account_snapshot.get("percent_buy_trade", percent_buy_trade),
            }
            volume_stock_balance = sb_item.get("actual_vol", 0)
            volume_balance_trade = sb_item.get("available_vol", 0)
            ceil_price = sb_item.get("ceil_price", 10 ** 9)
            floor_price = sb_item.get("floor_price", 0)
        else:
            _, session_result = validate_session(user_name, account, request_url, session, asp_net_session)
            current_total_market_value = session_result.get("total_market_value", 0)

            res_stock_balance = handle_stock_balance_service(user_name, account, symbol, request_url, session, asp_net_session, 'B')
            if not res_stock_balance:
                logger.error(f"[{symbol}] Không lấy được số dư cổ phiếu ở đầu process_trading.")
                return

            volume_stock_balance = res_stock_balance.get('stock_balance', {}).get('actual_vol', 0)
            volume_balance_trade = res_stock_balance.get('stock_balance', {}).get('available_vol', 0)
            ceil_price = res_stock_balance.get('stock_balance', {}).get('ceil_price', 0)
            floor_price = res_stock_balance.get('stock_balance', {}).get('floor_price', 0)
            symbols_existing = res_stock_balance.get('symbols_existing', [])

            cash_balance = handle_cash_balance_service(user_name, account, request_url, session, '')
            cash_available = cash_balance.get('cash_available', 0) if cash_balance else 0

        # Snapshot thị trường (matchPrice + nước ngoài + trần/sàn) đã tải hàng loạt từ VPS
        market_item = market_snapshot.get(symbol_upper) if isinstance(market_snapshot, dict) else None
        bulk_match_price = market_item.get('matchPrice') if isinstance(market_item, dict) else None
        stock_raw_cache = {}


        # === EARLY LOCKING ===
        # Cố gắng acquire lock ngay từ đầu để tránh race condition và tính toán vô ích
        lock_status, lock_data = ConfigurationServices.update_is_trading_configuration(user, stock_id, True)
        if lock_status != SuccessType.UPDATED_SUCCESS:
            logger.warning(f"⚠️ Không thể chiếm quyền giao dịch (lock) cho {symbol}. Có thể tiến trình khác đang chạy hoặc đã bị khóa.")
            # Không làm gì thêm, return để kết thúc task này (lock_acquired=False nên finally không phá lock luồng khác)
            return
        lock_acquired = True

        # Kiểm tra lại ngay sau khi chiếm lock: nếu vừa phát sinh mua/bán tay thì nhả lock ngay cho luồng tay
        if _is_manual_trade_active(user, symbol):
            logger.info(f"[{symbol}] Vừa phát sinh yêu cầu mua/bán tay -> nhả lock và bỏ qua luồng auto.")
            return

    #HANDLE BUY
        is_time_valid_to_buy = is_valid_time_to_buy(following_config)
        is_send_order_buy = False
        if not is_block_buy_stock and is_time_valid_to_buy:
            # Tải dữ liệu lần 1 (tái sử dụng matchPrice từ VPS bulk & raw_cache của mã)
            vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following = download_data(
                stock=stock, 
                vnindex_stock=vnindex_stock, 
                trading_chart_type=trading_chart_type, 
                following_chart_type=following_chart_type,
                match_price_override=bulk_match_price,
                raw_cache=stock_raw_cache,
            )
            # Kiểm tra dữ liệu lần 1 ngay để tránh tải thừa candle_second / sales_data khi đã fail
            if stock_data_following is None or stock_data_following.empty:
                logger.info(f'❌ Download following_data cho {symbol} không thành công hoặc dữ liệu trống!')
                message_download = f'⚠️ Download following to buy symbol {symbol} failed or empty. Skipping!'
                send_message_telegram(user, MessageTypeEnum.OVERALL, message_download)  
                return
            if stock_data_trading is None or stock_data_trading.empty:
                logger.info(f'❌ Download trading_data cho {symbol} không thành công hoặc dữ liệu trống!')
                return

            # Tải dữ liệu lần 2 (Conditional)
            vnindex_data_trading_second, vnindex_data_following_second, stock_data_trading_second, stock_data_following_second = None, None, None, None
            if getattr(getattr(trading_config, 'candle_second', None), 'candle', 'OFF') != 'OFF' or getattr(getattr(following_config, 'candle_second', None), 'candle', 'OFF') != 'OFF':
                vnindex_data_trading_second, vnindex_data_following_second, stock_data_trading_second, stock_data_following_second = download_data(
                    stock=stock, 
                    vnindex_stock=vnindex_stock, 
                    trading_chart_type=trading_chart_type_second, 
                    following_chart_type=following_chart_type_second,
                    match_price_override=bulk_match_price,
                    raw_cache=stock_raw_cache,
                )
            sales_data = market_item if isinstance(market_item, dict) else download_sales_volume(symbol=symbol)
            if sales_data is None:
                logger.info(f'❌ Download sales_data cho {symbol} không thành công sau 3 lần thử!')
                message_download = f'⚠️ Download sales_data to buy symbol {symbol} failed after 3 attempts. Skipping!'
                send_message_telegram(user, MessageTypeEnum.OVERALL, message_download)  
                return
            def safe_int(val):
                try:
                    return int(val) if val is not None else 0
                except (ValueError, TypeError):
                    return 0   
            buyForeignQtty = safe_int(sales_data.get('buyForeignQtty'))
            sellForeignQtty = safe_int(sales_data.get('sellForeignQtty'))
            total_foreign = buyForeignQtty + sellForeignQtty
            if total_foreign > 0:
                value_buy_foreign = round((buyForeignQtty / total_foreign) * 100, 2)
            else:
                value_buy_foreign = 0

            # Gán cho 3 dòng cuối
            if stock_data_following is not None:
                stock_data_following.loc[stock_data_following.index[-3:], 'buy_foreign'] = value_buy_foreign          
                stock_data_following.loc[stock_data_following.index[-3:], 'volume_trade'] = percent_buy_trade
            
            if stock_data_following_second is not None:
                stock_data_following_second.loc[stock_data_following_second.index[-3:], 'buy_foreign'] = value_buy_foreign
                stock_data_following_second.loc[stock_data_following_second.index[-3:], 'volume_trade'] = percent_buy_trade
            
            if stock_data_trading is not None:
                stock_data_trading.loc[stock_data_trading.index[-3:], 'volume_trade'] = percent_buy_trade
            
            if stock_data_trading_second is not None:
                stock_data_trading_second.loc[stock_data_trading_second.index[-3:], 'volume_trade'] = percent_buy_trade
            is_use_vnindex_following = following_config.is_use_vnindex_config
            logger.info(f'bắt đầu hàm should buy {symbol}')            
            is_buy_following, is_buy, buy_reason = should_buy(
                        trading_config = trading_config,
                        following_config = following_config,
                        data_following_df = stock_data_following,
                        data_following_df_second = stock_data_following_second,
                        data_trading_df = stock_data_trading,            
                        data_trading_df_second = stock_data_trading_second,            
                        config_type = 'stock_config'
                    )  
                    
            messages_to_buy_vnindex = ''
            if is_use_vnindex_following:
                is_buy_vnindex, buy_reason_vnindex = should_buy_following(
                    following_config = following_config,
                    data_following_df = vnindex_data_following,
                    config_type = 'vnindex_config',
                    data_following_df_second = vnindex_data_following_second
                )
                messages_to_buy_vnindex = render_message(
                buy_reason_vnindex, trading_chart_value=trading_candle, following_chart_type=following_candle, following_chart_type_second=following_candle_second)
                # logger.info(f'check buy_reason_vnindex {symbol}: {buy_reason_vnindex}') 
                if not is_buy_vnindex:
                    is_buy = is_buy_vnindex  

            logger.info(f'check is_buy {symbol}: {is_buy}')
            # logger.info(f'check buy_reason {symbol}: {buy_reason}') 
            # if symbol in ['PC1', 'BVH']:
            #     logger.info(f'check buy_reason {symbol}: {buy_reason}')     

            number_order = trading_config.stock_config_number_pid_buy_once_time
            if is_buy:
                status_buy = SignalTelegramEnum.BUY_SUCCESS
            else:
                status_buy = SignalTelegramEnum.BUY_FAILED
            messages_to_buy = render_message(
                buy_reason, trading_chart_value=trading_candle, trading_chart_value_second=trading_candle_second, following_chart_type=following_candle, following_chart_type_second=following_candle_second)
           
            if stock_data_trading is None or stock_data_trading.empty:
                logger.info('Không có dữ liệu trading để xác định giá, hủy lệnh mua ở process_trading.')
                status_buy = SignalTelegramEnum.BUY_FAILED
                price_to_start = 0
                price_current = 0
            else:
                last_trading_row = stock_data_trading.iloc[-1]
                price_to_start = (last_trading_row.get('open', 0) + last_trading_row.get('close', 0)) / 2
                price_current = last_trading_row.get('close', 0)
            
            level = overview_config.level         
            time_now = datetime.now(timezone)
            start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
            buy_attrs = {
                "user_account": account,
                "platform_trading": "SSI FastConnect v3",
                "stock": stock.name,
                "level": level,
                "current_price": round(price_current, 2),
                "percent_in_de": get_percent_in_de(stock, price_current),
                "price": price_to_start,
                "times": 'first',
                "message": messages_to_buy,
                "message_vnindex": messages_to_buy_vnindex,
                "start_time_order": start_time_order,
            }
            if is_buy_following and not is_buy:
                _record_buy_following_symbol(buy_following_key, stock.name)
                send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_buy, **buy_attrs)
            
            # if symbol in ['VND', 'PVS','TPB', 'VIB', 'TCB', 'EIB']:
            #     send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_buy, **buy_attrs)
            is_send_order_buy = False   
            if status_buy == SignalTelegramEnum.BUY_SUCCESS:
                if _is_manual_trade_active(user, symbol):
                    logger.info(f"[{symbol}] Đang có yêu cầu mua/bán tay -> hủy đặt lệnh mua auto để nhường luồng tay.")
                    return
                # Mã chuyển từ pha quét sang pha đặt/theo dõi lệnh mua -> báo xong pha quét để không giữ scan_lock của phút sau
                _mark_scan_done()
                logger.info(f'bắt đầu hàm đặt lệnh buy {symbol} (Đã có lock từ đầu)')                
                round_start_time_str = datetime.now(timezone).strftime("%H:%M:%S")
                
                import redis
                redis_client = redis.StrictRedis.from_url('redis://redis:6379/0')
                lock_name = f"buy_lock_{account}"
                redis_lock = redis_client.lock(lock_name, timeout=10, blocking_timeout=15)
                
                try:
                    acquired = redis_lock.acquire(blocking=True)
                    if not acquired:
                        msg_lock = f"⚠️ {symbol}: Quá giờ chờ quyền đặt lệnh (Lock) cho tài khoản {account}. Bỏ qua lượt này."
                        logger.warning(msg_lock)
                        send_message_telegram(user, MessageTypeEnum.OVERALL, msg_lock)
                        return
                    
                    # 1. ĐÃ VÀO TRONG LOCK DÀNH RIÊNG CHO ACCOUNT -> Lấy lại Số dư Cổ Phiếu Mới Nhất từ VPS
                    res_stock_check = handle_stock_balance_service(user_name, account, symbol, request_url, session, asp_net_session, 'B')
                    current_stock_count = res_stock_check.get('number_stock_existing', 0) if res_stock_check else 0
                    current_symbols = res_stock_check.get('symbols_existing', []) if res_stock_check else []
                    
                    # 🚀 BỔ SUNG: Lấy lại giá trị thị trường NGAY LÚC NÀY để số liệu Real-time
                    is_valid_session_latest, session_result_latest = validate_session(user_name, account, request_url, session, asp_net_session)
                    current_total_market_value = session_result_latest.get("total_market_value", 0) if is_valid_session_latest else current_total_market_value
                    
                    # 2. Kiểm Tra Cửa Vào Cuối Cùng
                    if current_total_market_value >= vps_account.limit_total_market_value:
                        msg_limit_val = f"🚫 Mã {symbol} không thể mua vì vượt giới hạn giá trị cổ phiếu tối đa ({current_total_market_value:,.0f}/{vps_account.limit_total_market_value:,.0f})!"
                        logger.info(msg_limit_val)
                        send_message_telegram(user, MessageTypeEnum.OVERALL, msg_limit_val)
                        send_message_telegram(user, MessageTypeEnum.ACT, msg_limit_val)
                        # Trả lại lock và rời đi, không mua gì cả
                        redis_lock.release()
                        return
                    elif current_stock_count >= vps_account.limit_number_stocks and symbol not in current_symbols:
                        msg_limit_stock = f"🚫 Mã {symbol} không thể mua vì đã đạt giới hạn số mã cổ phiếu ({current_stock_count}/{vps_account.limit_number_stocks})!"
                        logger.info(msg_limit_stock)
                        send_message_telegram(user, MessageTypeEnum.OVERALL, msg_limit_stock)
                        send_message_telegram(user, MessageTypeEnum.ACT, msg_limit_stock)
                        # Trả lại lock và rời đi, không mua gì cả
                        redis_lock.release()
                        return

                    # Nếu hợp lệ -> Tiến hành Mua
                    # Vì đã lock từ đầu hàm, nên ở đây ta coi như update success
                    is_update_success = True
                    
                    # (Đã xóa đoạn code update_is_trading_configuration cũ ở đây để tránh dư thừa/lỗi)
                    
                    if not is_update_success:
                        # Logic cũ (giữ lại 1 phần cấu trúc nếu cần, nhưng thực tế is_update_success luôn True ở đây)
                        logger.error(f"⛔ Logic Error: is_update_success should be True.")
                        send_message_telegram(user, MessageTypeEnum.OVERALL, "Internal Error in Locking Logic")

                        send_message_telegram(user, MessageTypeEnum.ACT, message_fail)
                        is_send_order_buy = False # Skip the buying part
                    else: 
                        last_row = stock_data_trading.iloc[-1]
                        open_last_row = last_row.get('open', 0)
                        close_last_row = last_row.get('close', 0)
                        low_last_row = last_row.get('low', 0)
                        high_last_row = last_row.get('high', 0)

                        if stock_data_trading_second is not None and not stock_data_trading_second.empty:
                            last_row_second = stock_data_trading_second.iloc[-1]
                        else:
                            last_row_second = last_row
                        open_last_row_second = last_row_second.get('open', 0)
                        close_last_row_second = last_row_second.get('close', 0)
                        low_last_row_second = last_row_second.get('low', 0)
                        high_last_row_second = last_row_second.get('high', 0)
                        step_price = trading_config.stock_config_slippage_volume_buy_per_pid
                        time_to_buy = trading_config.stock_config_time_to_buy
                        time_to_buy = time_to_buy if time_to_buy > 30 else 30
                        logger.info(f'time_to_buy {symbol}: {time_to_buy}')
                        sleeping_time_buy = trading_config.stock_config_time_update_pid_buy
                        sleeping_time_buy = sleeping_time_buy if sleeping_time_buy > 5 else 5
                        start_price = round_up_to_unit(open_last_row, close_last_row, step_price)
                        start_price_second = round_up_to_unit(open_last_row_second, close_last_row_second, step_price)
                        price_current = close_last_row
                        is_use_candle_trading_second = getattr(trading_config, 'is_use_candle_second', False)
                        chart_trading_second = getattr(getattr(trading_config, 'candle_second', None), 'candle', 'OFF')
                        if is_use_candle_trading_second and chart_trading_second != 'OFF':
                            price_set_buy = min(start_price, price_current, start_price_second)
                        else:
                            price_set_buy = min(start_price, price_current)
                        price_set_buy = round_to_unit(price_set_buy, step_price)
                        number_order = trading_config.stock_config_number_pid_buy_once_time
                        slippage_buy = trading_config.stock_config_slippage_buy
                        # Dao động cộng trừ    
                        add_price_buy = trading_config.stock_config_add_price_buy
                        volume_to_buy = overview_config.volume_to_buy                
                        volume_buy_balance = int(volume_to_buy - volume_stock_balance)
                        volume = min(((int(volume_to_buy * percent_first_buy) + 99) // 100) * 100, (volume_buy_balance // 100) * 100)

                        if volume < 100:
                            msg_vol_err = (
                                f"⚠️ [Auto] Không thể mua {symbol}: Mã {symbol} đã đạt khối lượng tối đa hoặc khối lượng quá nhỏ (< 100 CP).\n"
                                f"• Đang nắm giữ: {int(volume_stock_balance):,} CP\n"
                                f"• Cấu hình mua tối đa: {int(volume_to_buy):,} CP\n"
                                f"• Khối lượng có thể mua thêm: {int(volume_buy_balance):,} CP"
                            )
                            logger.info(f"Mã {symbol} đạt khối lượng tối đa hoặc khối lượng quá nhỏ (< 100)")
                            send_message_telegram(user, MessageTypeEnum.OVERALL, msg_vol_err)
                            send_message_telegram(user, MessageTypeEnum.ACT, msg_vol_err)
                            return

                        buy_order_overrall_attrs = {
                            'user_account': account,
                            'stock': symbol,
                            'volume_to_buy': int(volume_to_buy),
                            'volume_set_buy': int(volume),
                            'level': level,
                            'start_price': round(start_price, 2),
                            'limit_price': round(start_price - add_price_buy + slippage_buy, 2),
                            "current_price": round(price_current, 2),
                            "percent_in_de": get_percent_in_de(stock, price_current),
                            'step_price': step_price,
                            "slippage_buy": slippage_buy,
                            "add_price_buy": add_price_buy, 
                            "sleeping_time_buy": int(sleeping_time_buy),                   
                            'number_order': int(number_order),
                            'start_time_order': start_time_order,
                            'percent_first_buy': int(percent_first_buy*100)
                        }
                        buy_messages = []
                        buy_messages.append({'status_signal': SignalTelegramEnum.BUY_ORDER_OVERRAL,
                                        **buy_order_overrall_attrs })  

                        # Lập kế hoạch rải lệnh theo cấu hình ban đầu (Cách 1: giữ nguyên KL từng lệnh dự kiến)
                        planned_orders = build_buy_order_plan(
                            total_volume=volume,
                            number_order=number_order,
                            price_set_buy=price_set_buy,
                            add_price_buy=add_price_buy,
                            step_price=step_price,
                            floor_price=floor_price,
                            is_sensitive_buy=trading_config.stock_config_is_mode_sensitive_buy,
                            sensitive_percentage=trading_config.stock_config_percent_sensitive_buy,
                        )

                        if planned_orders:
                            # Tải lại sức mua mới nhất & khối lượng mua tối đa riêng cho mã này ngay sau khi lấy lock
                            cash_balance_latest = handle_cash_balance_service(user_name, account, request_url, session, asp_net_session)
                            cash_available_latest = cash_balance_latest.get('cash_available', 0) if cash_balance_latest else cash_available
                            max_planned_price = max(o['price'] for o in planned_orders)
                            max_buy_res = handle_max_buy_qty_service(
                                user_name, account, symbol, max_planned_price,
                                cash_available_fallback=cash_available_latest,
                            )
                            remaining_buyable_qty = int(max_buy_res.get('max_buy_qty', 0))
                            logger.info(
                                f"[{symbol}] [Auto] Kiểm tra sức mua trước khi rải mua tự động: "
                                f"max_buy_qty={remaining_buyable_qty} (source={max_buy_res.get('source')}, "
                                f"max_price={max_planned_price}, planned_orders={planned_orders})"
                            )

                            # Nếu TẤT CẢ các lệnh trong kế hoạch đều vượt quá sức mua -> chỉ gửi 1 tin nhắn chung, không đặt lệnh lên sàn
                            if not any(remaining_buyable_qty >= o['volume'] for o in planned_orders):
                                msg_over_pp = f"⚠️ Tài khoản {account} - Mã {symbol}: Vượt quá sức mua"
                                logger.info(f"[{symbol}] [Auto] Toàn bộ lệnh mua tự động vượt quá sức mua (max_buy_qty={remaining_buyable_qty}). Không gửi lên sàn.")
                                send_message_telegram(user, MessageTypeEnum.OVERALL, msg_over_pp)
                                send_message_telegram(user, MessageTypeEnum.ACT, msg_over_pp)
                                buy_messages = []
                            elif not is_valid_time_to_buy(following_config):
                                # Chốt kiểm tra lại khung giờ mua ngay trước khi gửi lệnh đầu tiên lên sàn
                                msg_time_buy = f"⚠️ Đã vượt khung giờ mua mã {symbol}, hủy đặt lệnh mua tự động!"
                                logger.info(msg_time_buy)
                                send_message_telegram(user, MessageTypeEnum.OVERALL, msg_time_buy)
                                send_message_telegram(user, MessageTypeEnum.ACT, msg_time_buy)
                                buy_messages = []
                            else:
                                total_planned = len(planned_orders)
                                for idx, plan in enumerate(planned_orders):
                                    price = plan['price']
                                    volume_buy = plan['volume']
                                    order_label = "Lệnh mua nhạy cảm" if plan['is_sensitive'] else f"Lệnh mua lần {idx+1}/{total_planned}"

                                    if remaining_buyable_qty < volume_buy:
                                        logger.info(
                                            f"[{symbol}] [Auto] Không gửi {order_label} lên sàn do Vượt quá sức mua "
                                            f"(Price={price}, Volume={volume_buy}, Sức mua còn={remaining_buyable_qty} CP)"
                                        )
                                        buy_messages.append({
                                            'status_signal': SignalTelegramEnum.BUY_ORDER_DETAIL,
                                            'stock': symbol,
                                            'price': price,
                                            'volume': volume_buy,
                                            'status': 'Vượt quá sức mua',
                                        })
                                        continue

                                    ref_id_step = f"{user_name}.I.test.{int(time.time()*1000)}"
                                    res_buy = handle_buy_service(user_name, account, request_url, symbol, session, asp_net_session, price, volume_buy, ref_id_step)
                                    logger.info(f"[{symbol}] [Auto] KẾT QUẢ GỌI handle_buy_service ({order_label}): {res_buy}")
                                    if res_buy and res_buy.get('order_num'):
                                        is_send_order_buy = True
                                        buy_order_details_attrs = {
                                            'stock': res_buy['symbol'],
                                            'price': round(res_buy['price'], 2),
                                            'volume': res_buy['volume'],
                                            'status': res_buy['status'],
                                            '_order_num': str(res_buy['order_num']),
                                        }
                                        buy_messages.append({'status_signal': SignalTelegramEnum.BUY_ORDER_DETAIL,
                                                        **buy_order_details_attrs })
                                        current_batch_order_nums.append(res_buy['order_num'])
                                        remaining_buyable_qty = max(0, remaining_buyable_qty - int(res_buy['volume']))
                                        logger.info(f"[{symbol}] [Auto] Đặt {order_label} THÀNH CÔNG -> OrderID: {res_buy.get('order_num')}, Sức mua còn: {remaining_buyable_qty}")
                                    else:
                                        error_msg = res_buy.get('error') if (res_buy and isinstance(res_buy, dict)) else "API không phản hồi"
                                        logger.error(f"[{symbol}] [Auto] Error: {order_label} hàm handle_buy_service thất bại: {error_msg}")
                                        if isinstance(res_buy, dict) and res_buy.get('is_rejected'):
                                            buy_messages.append({
                                                'status_signal': SignalTelegramEnum.BUY_ORDER_DETAIL,
                                                'stock': res_buy.get('symbol', symbol),
                                                'price': round(res_buy.get('price', price), 2),
                                                'volume': res_buy.get('volume', volume_buy),
                                                'status': 'Bị từ chối',
                                            })
                                    time.sleep(0.2)

                        # Đợi 2s để SSI/Sở cập nhật trạng thái lệnh & vị thế mới, rồi đối soát cập nhật trạng thái ('Chưa khớp' / 'Bị từ chối' / 'Vượt quá sức mua')
                        has_any_buy_detail = False
                        if is_send_order_buy or len(buy_messages) > 1:
                            if is_send_order_buy:
                                time.sleep(2)
                            buy_messages, has_any_buy_detail, is_send_order_buy = filter_rejected_orders_after_place(
                                user, user_name, account, symbol, "MUA", buy_messages, current_batch_order_nums
                            )
                        # Send telegram tổng hợp khi thực hiện đặt xong các lệnh mua
                        if has_any_buy_detail:
                            send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_buy, **buy_attrs)              
                            send_telegram_message_batch(user, MessageTypeEnum.OVERALL, buy_messages)
                        # Send telegram hành động
                            send_telegram_message(user, MessageTypeEnum.ACT, status_signal=status_buy, **buy_attrs)              
                            send_telegram_message_batch(user, MessageTypeEnum.ACT, buy_messages)
                        # logger.info(f'kết thúc hàm đặt lệnh buy {symbol}')
                
                except redis.exceptions.LockError as le:
                    logger.error(f"Redis Lock Error for {symbol}: {le}")
                finally:
                    # Trả lại Khóa Cho Mã Tiếp Theo (Hoặc Xong Việc Mình)
                    if redis_lock.owned():
                        redis_lock.release()
          
            
            # Update buy order
            if is_send_order_buy:                  
                limited_times = time_to_buy // sleeping_time_buy
                limited_price_to_buy = start_price - add_price_buy + slippage_buy  
                interval_check = 10  # kiểm tra mỗi 10 giây
                interval_stock_check = 2  # kiểm tra cổ phiếu mỗi 2 giây
                should_break_loop = False  # Flag để thoát khỏi vòng for
                is_matched_all = False
                for i in range(int(limited_times) - 1):
                    if should_break_loop:
                        break
                    start_sleep = time.time()
                    last_general_check = time.time()
                    while time.time() - start_sleep < sleeping_time_buy:
                        connection.close()

                        remaining = sleeping_time_buy - (time.time() - start_sleep)
                        sleep_time = min(interval_stock_check, remaining)

                        if sleep_time <= 0:
                            break
                        
                        time.sleep(sleep_time)

                        res_stock = handle_stock_balance_service(user_name, account, symbol, request_url, session, asp_net_session, 'B')
                        number_stock_existing = res_stock.get('number_stock_existing', 0) if res_stock else 0
                        symbols_existing = res_stock.get('symbols_existing', []) if res_stock else []
                        
                        # 🚀 BỔ SUNG: Cập nhật lại giá trị thị trường mỗi vòng lặp check
                        is_valid_loop, session_result_loop = validate_session(user_name, account, request_url, session, asp_net_session)
                        loop_total_market_value = session_result_loop.get("total_market_value", 0) if is_valid_loop else 0
                        if loop_total_market_value >= vps_account.limit_total_market_value:
                            logger.info(f'Vượt giới hạn giá trị cổ phiếu tối đa, hủy lệnh {symbol}')
                            message_cancel = f'Vượt giới hạn giá trị cổ phiếu tối đa, hủy lệnh mua {symbol}'
                            send_message_telegram(user, MessageTypeEnum.OVERALL, message_cancel)
                            send_message_telegram(user, MessageTypeEnum.ACT, message_cancel)                            
                            cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Vượt giới hạn giá trị cổ phiếu tối đa', "B")
                            should_break_loop = True
                            break
                        elif number_stock_existing >= vps_account.limit_number_stocks and symbol not in symbols_existing:
                            logger.info(f'Vượt giới hạn cổ phiếu tối đa, hủy lệnh {symbol}')
                            message_cancel = f'Vượt giới hạn cổ phiếu tối đa, hủy lệnh mua {symbol}'
                            send_message_telegram(user, MessageTypeEnum.OVERALL, message_cancel)
                            send_message_telegram(user, MessageTypeEnum.ACT, message_cancel)                            
                            cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Vượt giới hạn cổ phiếu tối đa', "B")
                            should_break_loop = True
                            break
                        
                        current_time = time.time()
                        if current_time - last_general_check < interval_check:
                            continue
                        
                        last_general_check = current_time

                        # 🔄 Lấy lại prepared mới mỗi lần lặp để cập nhật cấu hình mới nhất
                        try:
                            configuration = ConfigurationServices.get_user_configuration_by_stock_symbol(
                                user=user, 
                                stock_symbol=symbol
                            )
                            if configuration:
                                refreshed_trading_config = configuration.get("trading_config")
                                refreshed_following_config = configuration.get("following_config")
                                refreshed_overview_config = configuration.get("overview_config")
                                refreshed_stock = configuration.get("stock")
                                
                                # Cập nhật các biến config nếu lấy được
                                if refreshed_trading_config:
                                    trading_config = refreshed_trading_config
                                    trading_candle = getattr(getattr(trading_config, "candle", None), "candle", "M5")
                                    trading_candle_second = getattr(getattr(trading_config, "candle_second", None), "candle", "M5")
                                    trading_chart_type = getattr(CandleEnum, trading_candle, CandleEnum.M5)
                                    trading_chart_type_second = getattr(CandleEnum, trading_candle_second, CandleEnum.M5)
                                if refreshed_following_config:
                                    following_config = refreshed_following_config
                                    following_candle = getattr(getattr(following_config, "candle", None), "candle", "D1")
                                    following_candle_second = getattr(getattr(following_config, "candle_second", None), "candle", "D1")
                                    following_chart_type = getattr(CandleEnum, following_candle, CandleEnum.D1)
                                    following_chart_type_second = getattr(CandleEnum, following_candle_second, CandleEnum.D1)
                                if refreshed_overview_config:
                                    overview_config = refreshed_overview_config
                                if refreshed_stock:
                                    stock = refreshed_stock
                        except Exception as e:
                            logger.info(f'Lỗi khi lấy lại cấu hình cho {symbol}: {e}')
                            connection.close()
                            # Tiếp tục dùng config cũ nếu lỗi
                        is_block_buy_stock = overview_config.is_block_buy
                        if is_block_buy_stock:
                            logger.info(f'{symbol} đã bị chặn mua, hủy lệnh mua {symbol}')
                            cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Đã bị chặn mua', "B")
                            should_break_loop = True
                            break
                        is_time_valid_to_buy = is_valid_time_to_buy(following_config)
                        if not is_time_valid_to_buy:
                            logger.info(f'{symbol} đã vượt khung giờ mua, hủy lệnh mua {symbol}')
                            cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Đã vượt khung giờ mua', "B")
                            should_break_loop = True
                            break
                        # --- Tải dữ liệu lần 1 ---
                        vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following = download_data(
                            stock=stock, 
                            vnindex_stock=vnindex_stock, 
                            trading_chart_type=trading_chart_type, 
                            following_chart_type=following_chart_type
                        )
                        # Tải dữ liệu lần 2 (Conditional)
                        vnindex_data_trading_second, vnindex_data_following_second, stock_data_trading_second, stock_data_following_second = None, None, None, None
                        if getattr(getattr(trading_config, 'candle_second', None), 'candle', 'OFF') != 'OFF' or getattr(getattr(following_config, 'candle_second', None), 'candle', 'OFF') != 'OFF':
                            vnindex_data_trading_second, vnindex_data_following_second, stock_data_trading_second, stock_data_following_second = download_data(
                                stock=stock, 
                                vnindex_stock=vnindex_stock, 
                                trading_chart_type=trading_chart_type_second, 
                                following_chart_type=following_chart_type_second
                            )
                        sales_data = download_sales_volume(symbol=symbol)
                        if sales_data is None or stock_data_following is None:
                            logger.info(f'❌ Không tải được dữ liệu cho {symbol}, bỏ qua vòng này.')
                            continue
                        
                        if stock_data_trading is not None and not stock_data_trading.empty:
                            last_row_tmp = stock_data_trading.iloc[-1]
                            close_last_row_tmp = last_row_tmp.get('close', 0)
                            open_last_row_tmp = last_row_tmp.get('open', 0)
                            
                            start_price_tmp = round_up_to_unit(open_last_row_tmp, close_last_row_tmp, step_price)
                            price_current = close_last_row_tmp
                            
                            limited_price_to_buy = start_price - add_price_buy + slippage_buy
                        else:
                            logger.info(f"Không lấy được dữ liệu mới để tính lại giá cho {symbol}. Tiếp tục sử dụng giá cũ.")
                        
                        def safe_int(val):
                            try:
                                return int(val) if val is not None else 0
                            except (ValueError, TypeError):
                                return 0   
                        buyForeignQtty = safe_int(sales_data.get('buyForeignQtty'))
                        sellForeignQtty = safe_int(sales_data.get('sellForeignQtty'))
                        total_foreign = buyForeignQtty + sellForeignQtty
                        value_buy_foreign = round((buyForeignQtty / total_foreign) * 100, 2) if total_foreign > 0 else 0

                        stock_data_following.loc[stock_data_following.index[-3:], 'buy_foreign'] = value_buy_foreign
                        stock_data_following.loc[stock_data_following.index[-3:], 'volume_trade'] = percent_buy_trade
                        stock_data_following_second.loc[stock_data_following_second.index[-3:], 'buy_foreign'] = value_buy_foreign
                        stock_data_following_second.loc[stock_data_following_second.index[-3:], 'volume_trade'] = percent_buy_trade
                        
                        stock_data_trading.loc[stock_data_trading.index[-3:], 'volume_trade'] = percent_buy_trade
                        stock_data_trading_second.loc[stock_data_trading_second.index[-3:], 'volume_trade'] = percent_buy_trade
                        is_use_vnindex_following = following_config.is_use_vnindex_config
                        is_buy, reason_buy = should_buy_following(following_config, stock_data_following, 'stock_config', stock_data_following_second) 
                        messages_to_cancel_update = render_message(
                            reason_buy, trading_chart_value=trading_candle, trading_chart_value_second=trading_candle_second, following_chart_type=following_candle, following_chart_type_second=following_candle_second) 
                        messages_to_cancel_update_vnindex = ''                  
                        if is_use_vnindex_following:
                            is_buy_vnindex, reason_buy_vnindex = should_buy_following(following_config, vnindex_data_following, 'vnindex_config', vnindex_data_following_second)
                            logger.info(f'⏱ Kiểm tra {interval_check}s - is_buy_vnindex {symbol}: {is_buy_vnindex}')
                            logger.info(f'⏱ Kiểm tra {interval_check}s - reason_buy_vnindex {symbol}: {reason_buy_vnindex}')
                            messages_to_cancel_update_vnindex = render_message(
                                reason_buy_vnindex, trading_chart_value=trading_candle, trading_chart_value_second=trading_candle_second, following_chart_type=following_candle, following_chart_type_second=following_candle_second)
                            if not is_buy_vnindex:
                                is_buy = False

                        logger.info(f'⏱ Kiểm tra {interval_check}s - is_buy {symbol}: {is_buy}')
                        logger.info(f'⏱ Kiểm tra {interval_check}s - reason_buy {symbol}: {reason_buy}')
                        
                        if not is_buy:                            
                            # Xây dựng reason với f-string và xử lý trường hợp rỗng
                            reason_parts = []
                            if messages_to_cancel_update_vnindex:
                                reason_parts.append(f"- **Lí do VNINDEX:** {messages_to_cancel_update_vnindex}")
                            if messages_to_cancel_update:
                                reason_parts.append(f"- **Lí do STOCK:**{messages_to_cancel_update}")
                            
                            # Format với xuống dòng và thụt lề đúng cách (sau "Lí do:" sẽ xuống dòng)
                            if reason_parts:
                                reason_cancel_update = "\n    " + "\n    ".join(reason_parts)
                            else:
                                reason_cancel_update = "\n    Không có lý do cụ thể"
                            
                            logger.info(f'⚠️ Điều kiện mua không còn thỏa mãn, hủy lệnh {symbol} ngay!')
                            cancel_buy_order(user, user_name, account, symbol, request_url, session, reason_cancel_update, "B")
                            should_break_loop = True
                            break  # thoát vòng kiểm tra, không update nữa
                    
                    if should_break_loop:
                        break
                    if is_matched_all:
                        logger.info(f"[{symbol}] Đã khớp hết, chuyển thẳng đến phần tổng kết.")
                        break

                    times_update = i + 1
                    message_update, new_order_nums = update_buy_order(
                        user_name, account, symbol, request_url, session, asp_net_session, "B",
                        step_price, limited_price_to_buy, times_update, user=user
                    )
                    if new_order_nums:
                        current_batch_order_nums.extend(new_order_nums)
                        
                    if message_update:
                        send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_update)
                        send_telegram_message_batch(user, MessageTypeEnum.ACT, message_update)
                    else:
                        # Kiểm tra kỹ nguyên nhân không sửa được lệnh
                        pending_check = handle_orders_not_matched(user_name, account, symbol, request_url, session, asp_net_session, 'B')
                        if isinstance(pending_check, list) and len(pending_check) == 0:
                            logger.info(f"[{symbol}] Đã khớp hết toàn bộ lệnh trong quá trình sửa.")
                            is_matched_all = True
                            break
                        else:
                            # Đây có thể là lỗi API hoặc Session
                            logger.error(f"[{symbol}] Sửa lệnh thất bại và không tìm thấy lệnh PENDING. Có thể do lỗi API.")
                            send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ **Thông báo {symbol}**: Không tìm thấy lệnh chờ để sửa (có thể đã khớp hoặc API lỗi). Bot sẽ dừng kiểm tra.")
                            cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Lỗi không sửa được lệnh mua', "B")
                            break
                else:
                    logger.info(f"[{symbol}] Vượt giới hạn thời gian đặt lệnh tối đa.")
                    cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Vượt giới hạn thời gian đặt lệnh tối đa', "B")

                # Tổng kết các lệnh đã khớp theo symbol để send telegram   
                if is_send_order_buy:
                    try:
                        time.sleep(2) # Chờ 2s để SSI đồng bộ
                        res_matcheds_raw = handle_orders_matched(user_name, account, symbol, request_url, session, '', 'B') 
                        batch_order_set = {str(x) for x in current_batch_order_nums} if current_batch_order_nums else set()
                        res_matcheds = []
                        if res_matcheds_raw:
                            for o in res_matcheds_raw:
                                o_id = str(o.get('orderNo', '')) or str(o.get('orderId', ''))
                                o_time = o.get('orderTime', '')
                                if batch_order_set and o_id in batch_order_set:
                                    res_matcheds.append(o)
                                elif o_time and round_start_time_str and o_time >= round_start_time_str:
                                    res_matcheds.append(o)
                        msg_end_buy = f'✅ Hoàn tất pha mua tự động mã {symbol}.'
                        time_now = datetime.now(timezone)
                        start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
                        message_buy_matched = []
                        if res_matcheds:
                            logger.info(f'danh sách các lệnh mua {symbol} đã khớp: {res_matcheds}')
                            buy_matched_overrall_attrs = {
                                'user_account': account,
                                'stock': symbol,
                                'number_order': len(res_matcheds),
                                'start_time_order': start_time_order,
                            } 
                            message_buy_matched.append({'status_signal': SignalTelegramEnum.BUY_MATCHED_OVERRAL, **buy_matched_overrall_attrs})
                            for order in res_matcheds:
                                message_buy_matched.append({
                                    'status_signal': SignalTelegramEnum.BUY_MATCHED_DETAIL,
                                    'stock': order['symbol'],
                                    'price': order['showPrice'],
                                    'volume': order['volume'],
                                    'status': order['status']
                                })
                        else:
                            logger.info(f'Không có lệnh mua {symbol} nào khớp trong đợt này.')
                            buy_matched_overrall_attrs = {
                                'user_account': account,
                                'stock': symbol,
                                'number_order': '0 (Không có lệnh nào khớp)',
                                'start_time_order': start_time_order,
                            }
                            message_buy_matched.append({'status_signal': SignalTelegramEnum.BUY_MATCHED_OVERRAL, **buy_matched_overrall_attrs})
                        message_buy_matched.append({'raw_text': msg_end_buy})
                        send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_buy_matched)
                        send_telegram_message_batch(user, MessageTypeEnum.ACT, message_buy_matched)
                        
                        # Luôn hủy các lệnh mua còn sót lại sau mỗi đợt
                        cancel_buy_order(user, user_name, account, symbol, request_url, session, 'Dọn dẹp lệnh mua sau phiên trade', "B")

                    except Exception as e:
                        logger.error(f"Lỗi tổng kết matched orders (BUY) cho {symbol}: {e}")

                # Mở chốt lãi lần 1 và lần 2
                logger.info('Tiến hành mở chốt lãi lần 1 và lần 2') 
                ConfigurationServices.update_all_take_profit_flags_true(user, stock_id)


    #HANDLE SELL
        if _is_manual_trade_active(user, symbol):
            logger.info(f"[{symbol}] Đang có yêu cầu mua/bán tay -> bỏ qua pha bán auto.")
            return
        is_send_order_sell = False
        is_time_valid_to_sell  = is_valid_time_to_sell(following_config)
        if not is_block_sell_stock and is_time_valid_to_sell  and symbol in symbols_existing and volume_balance_trade > 0:
            logger.info(f'bắt đầu hàm kiểm tra thực hiện sell {symbol}')
            # Handle take profit
            volume_balance_trade = (volume_balance_trade // 100) * 100 
            volume_balance_purchased = (volume_stock_balance  // 100) * 100            
            use_take_profit_first_part = trading_config.stock_config_use_take_profit_first_part
            use_take_profit_first_part_two = trading_config.stock_config_use_take_profit_first_part_two
            use_bolinger_a_part_to_take_profit = trading_config.stock_config_use_bolinger_a_part_to_take_profit
            use_stoch_rsi_to_take_profit = trading_config.stock_config_use_stoch_rsi_to_take_profit
            use_rsi_decrease_to_take_profit = trading_config.stock_config_use_rsi_decrease_to_take_profit
            value_stoch_rsi_to_take_profit = trading_config.stock_config_value_stoch_rsi_to_take_profit
            percent_stoch_rsi_to_take_profit = trading_config.stock_config_percent_stoch_rsi_to_take_profit
            percent_rsi_decrease_to_take_profit = trading_config.stock_config_percent_rsi_decrease_to_take_profit
            percentage_loss = res_stock_balance.get('stock_balance', {}).get('percentage_loss', 0) if res_stock_balance else 0            
            percent_take_profit_sell_first = trading_config.stock_config_percent_take_profit_sell_first*100
            percent_take_profit_sell_first_two = trading_config.stock_config_percent_take_profit_sell_first_two*100
            percent_take_profit_sell_second = trading_config.stock_config_percent_take_profit_sell_second
            percent_take_profit_sell_second_two = trading_config.stock_config_percent_take_profit_sell_second_two
            use_take_profit_trigger = trading_config.stock_config_use_take_profit_trigger
            take_profit_percent = trading_config.stock_config_take_profit_percent*100
            #Tiến hành kiểm tra cách bán
            is_take_profit = False 
            percent_take_profit = percent_take_profit_sell_second  
            messages_take_profit = 'Không chốt lãi' 
            # Tải dữ liệu (tái sử dụng matchPrice từ VPS bulk & raw_cache đã tải trong lượt)
            vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following = download_data(
                stock=stock, 
                vnindex_stock=vnindex_stock, 
                trading_chart_type=trading_chart_type_sell, 
                following_chart_type=following_chart_type_sell,
                match_price_override=bulk_match_price,
                raw_cache=stock_raw_cache,
            )
            # Tải dữ liệu lần 2 (Conditional sell)
            vnindex_data_trading_second, vnindex_data_following_second, stock_data_trading_second, stock_data_following_second = None, None, None, None
            if getattr(getattr(trading_config, 'candle_second', None), 'candle', 'OFF') != 'OFF' or getattr(getattr(following_config, 'candle_second', None), 'candle', 'OFF') != 'OFF':
                vnindex_data_trading_second, vnindex_data_following_second, stock_data_trading_second, stock_data_following_second = download_data(
                    stock=stock, 
                    vnindex_stock=vnindex_stock, 
                    trading_chart_type=trading_chart_type_sell_second, 
                    following_chart_type=following_chart_type_sell_second,
                    match_price_override=bulk_match_price,
                    raw_cache=stock_raw_cache,
                )
            if stock_data_trading is None or stock_data_trading.empty or stock_data_following is None or stock_data_following.empty:
                logger.info('Download data không thành công hoặc dữ liệu rỗng, bỏ qua!')
                message_download_sell = f'Download data symbol {symbol } to sell không thành công hoặc dữ liệu rỗng. Bỏ qua lượt trade này!'
                send_message_telegram(user, MessageTypeEnum.OVERALL, message_download_sell)                 
                return

            try:
                sales_data = market_item if isinstance(market_item, dict) else download_sales_volume(symbol=symbol)
                def safe_int(val):
                    try: return int(val) if val is not None else 0
                    except (ValueError, TypeError): return 0
                buyForeignQtty = safe_int(sales_data.get('buyForeignQtty')) if sales_data else 0
                sellForeignQtty = safe_int(sales_data.get('sellForeignQtty')) if sales_data else 0
                total_foreign = buyForeignQtty + sellForeignQtty
                value_buy_foreign = round((buyForeignQtty / total_foreign) * 100, 2) if total_foreign > 0 else 0
            except Exception as e:
                logger.warning(f"Lỗi tải sales volume cho {symbol}: {e}")
                value_buy_foreign = 0

            stock_data_following.loc[stock_data_following.index[-3:], 'buy_foreign'] = value_buy_foreign
            stock_data_following.loc[stock_data_following.index[-3:], 'volume_trade'] = percent_buy_trade
            if stock_data_following_second is not None and not stock_data_following_second.empty:
                stock_data_following_second.loc[stock_data_following_second.index[-3:], 'buy_foreign'] = value_buy_foreign
                stock_data_following_second.loc[stock_data_following_second.index[-3:], 'volume_trade'] = percent_buy_trade
            
            stock_data_trading.loc[stock_data_trading.index[-3:], 'buy_foreign'] = value_buy_foreign
            stock_data_trading.loc[stock_data_trading.index[-3:], 'volume_trade'] = percent_buy_trade
            if stock_data_trading_second is not None and not stock_data_trading_second.empty:
                stock_data_trading_second.loc[stock_data_trading_second.index[-3:], 'buy_foreign'] = value_buy_foreign
                stock_data_trading_second.loc[stock_data_trading_second.index[-3:], 'volume_trade'] = percent_buy_trade
            price_current = stock_data_trading.iloc[-1].get('close', 0)
            upper_bolinger = stock_data_following.iloc[-1]['upper_bolinger']
            latest_stoch_rsi_following  = stock_data_following.iloc[-1]['stoch_rsi']
            current_rsi_following  = stock_data_following.iloc[-1]['rsi']
            previous_rsi_following = stock_data_following.iloc[-2]['rsi']
            following_chart_label = (
                following_chart_type_sell.value
                if hasattr(following_chart_type_sell, 'value')
                else str(following_candle_sell)
            )
            take_profit_type = ''
            if  ( (percentage_loss >= take_profit_percent and use_take_profit_trigger) 
                 or (use_take_profit_first_part_two and percentage_loss >= percent_take_profit_sell_first_two) 
                 or (use_take_profit_first_part and percentage_loss >= percent_take_profit_sell_first)
                ):
                # Chốt lãi khi giá hiện tại tăng so với giá vốn 
                logger.info(f'Chốt lãi khi giá hiện tại tăng so với giá vốn {symbol}')
                is_take_profit, percent_take_profit, messages_take_profit = should_sell_take_profit(symbol, trading_config, percentage_loss)
                take_profit_type = (
                    'Bán lần 1 theo phần trăm lời'
                    if use_take_profit_first_part
                    else ('Bán lần 2 theo phần trăm lời' if use_take_profit_first_part_two else 'Bán hết theo phần trăm lời')
                )
            elif use_stoch_rsi_to_take_profit and latest_stoch_rsi_following >= value_stoch_rsi_to_take_profit:
                # Chốt lãi khi stoch_rsi hiện tại >= 
                logger.info(f'Chốt lãi khi stoch_rsi hiện tại >= {symbol}')
                is_take_profit, percent_take_profit = True, percent_stoch_rsi_to_take_profit
                messages_take_profit = (
                    f'Bắt đầu chạy chart hành động chốt lãi lần 1 {symbol} '
                    f'vì stoch_rsi(chart theo dõi {following_chart_label}) hiện tại({latest_stoch_rsi_following}) >= '
                    f'stoch rsi cấu hình({value_stoch_rsi_to_take_profit})'
                )
                take_profit_type = 'Bán một phần khi stoch_rsi >='
            elif use_bolinger_a_part_to_take_profit and price_current >= upper_bolinger:
                # Chốt lãi khi giá hiện tại chạm bolllinger
                logger.info(f'Chốt lãi khi giá hiện tại chạm bolllinger {symbol}')    
                is_take_profit, percent_take_profit, messages_take_profit = should_take_profit_bolinger(
                    symbol, trading_config, price_current, upper_bolinger, following_chart_label=following_chart_label
                )
                take_profit_type = 'Bán một phần khi chạm bollinger trên'
            if use_rsi_decrease_to_take_profit and current_rsi_following < previous_rsi_following:
                # Chốt lãi khi giá rsi giảm
                logger.info(f'Chốt lãi khi giá rsi giảm {symbol}')                
                is_take_profit, percent_take_profit = True, percent_rsi_decrease_to_take_profit
                messages_take_profit = (
                    f'Bắt đầu chạy chart hành động chốt lãi lần 1 {symbol} '
                    f'vì RSI(chart theo dõi {following_chart_label}) giảm, '
                    f'RSI {following_chart_label} (nến trước): {previous_rsi_following} > '
                    f'RSI {following_chart_label} (hiện tại): {current_rsi_following}'
                )
                take_profit_type = 'Bán một phần khi RSI giảm'
            volume_take_profit = min(int(volume_balance_purchased * percent_take_profit), int(volume_balance_trade))
            volume_take_profit = ((volume_take_profit + 99) // 100) * 100     
            is_trading_take_profit = False
            is_sell, sell_reason = False, ''
            is_sell_following = False  
            if is_take_profit:
                take_profit_session_token = start_take_profit_session(user.id, symbol)
                # Mã chuyển sang vòng chờ chốt lãi dài hạn (tối đa 1h) -> báo xong pha quét để nhả scan_lock cho các mã khác
                _mark_scan_done()
                ConfigurationServices.update_is_trading_configuration(user, stock_id, True)
                send_message_telegram(user, MessageTypeEnum.OVERALL, messages_take_profit)
                send_message_telegram(user, MessageTypeEnum.ACT, messages_take_profit)
                start_time = datetime.now()
                end_time = start_time + timedelta(hours=1)
                status_sell = SignalTelegramEnum.TAKE_PROFIT_FAILED
                is_exceeded_sell_time = False
                tp_stop_reason = None
                while datetime.now() < end_time:
                    # Kiểm tra nếu bot vừa được Reset/Restart hoặc người dùng kích hoạt mua/bán tay trong lúc đang chờ chốt lãi
                    if take_profit_session_token and not is_take_profit_session_active(user.id, symbol, expected_token=take_profit_session_token):
                        logger.info(f'Dừng theo dõi chốt lời theo chart cho {symbol} do bot đã được reset/dừng phiên.')
                        tp_stop_reason = f'Đã dừng theo dõi chốt lời cho {symbol} do bot được reset.'
                        break
                    if _is_manual_trade_active(user, symbol):
                        logger.info(f'Dừng theo dõi chốt lời theo chart cho {symbol} do phát sinh yêu cầu mua/bán tay.')
                        tp_stop_reason = f'Đã dừng theo dõi chốt lời cho {symbol} do phát sinh yêu cầu mua/bán tay.'
                        break
                    try:
                        close_old_connections()
                        conf_tp = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
                        if conf_tp:
                            ov_tp = conf_tp.get("overview_config")
                            if ov_tp is not None and ov_tp.is_block_sell:
                                logger.info(f'Dừng theo dõi chốt lời theo chart cho {symbol} do đã bật chặn bán.')
                                tp_stop_reason = f'Đã dừng theo dõi chốt lời cho {symbol} do đã bật chặn bán.'
                                break
                            if conf_tp.get("following_config"):
                                following_config = conf_tp.get("following_config")
                    except Exception as tp_cfg_e:
                        logger.warning(f'Lỗi kiểm tra cấu hình chốt lời cho {symbol}: {tp_cfg_e}')

                    if not is_valid_time_to_sell(following_config):
                        logger.info(f'Dừng theo dõi chốt lời theo chart cho {symbol} do đã vượt khung giờ bán.')
                        is_exceeded_sell_time = True
                        break
                    # Tải dữ liệu lần 1
                    vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following = download_data(
                        stock=stock, 
                        vnindex_stock=vnindex_stock, 
                        trading_chart_type=trading_chart_type_sell, 
                        following_chart_type=following_chart_type_sell,
                    )
                    # Tải dữ liệu lần 2 (Conditional sell)
                    vnindex_data_trading_second, vnindex_data_following_second, stock_data_trading_second, stock_data_following_second = None, None, None, None
                    if getattr(getattr(trading_config, 'candle_second', None), 'candle', 'OFF') != 'OFF' or getattr(getattr(following_config, 'candle_second', None), 'candle', 'OFF') != 'OFF':
                        vnindex_data_trading_second, vnindex_data_following_second, stock_data_trading_second, stock_data_following_second = download_data(
                            stock=stock, 
                            vnindex_stock=vnindex_stock, 
                            trading_chart_type=trading_chart_type_sell_second, 
                            following_chart_type=following_chart_type_sell_second
                        )
                    if stock_data_trading is None or stock_data_trading_second is None:
                        logger.info('Download data không thành công, bỏ qua!')
                        message_download = f'Không tải được dữ liệu mã {symbol}, hủy bán chốt lời lượt chạy này!'
                        send_message_telegram(user, MessageTypeEnum.OVERALL, message_download)
                        send_message_telegram(user, MessageTypeEnum.ACT, message_download)
                        break
                    logger.info('Download data thành công!')

                    try:
                        sales_data = download_sales_volume(symbol=symbol)
                        buyForeignQtty = safe_int(sales_data.get('buyForeignQtty')) if sales_data else 0
                        sellForeignQtty = safe_int(sales_data.get('sellForeignQtty')) if sales_data else 0
                        total_foreign = buyForeignQtty + sellForeignQtty
                        value_buy_foreign = round((buyForeignQtty / total_foreign) * 100, 2) if total_foreign > 0 else 0
                    except Exception as e:
                        logger.warning(f"Lỗi tải sales volume (vòng lặp chốt lời) cho {symbol}: {e}")
                        value_buy_foreign = 0

                    stock_data_following.loc[stock_data_following.index[-3:], 'buy_foreign'] = value_buy_foreign
                    stock_data_following.loc[stock_data_following.index[-3:], 'volume_trade'] = percent_buy_trade
                    stock_data_following_second.loc[stock_data_following_second.index[-3:], 'buy_foreign'] = value_buy_foreign
                    stock_data_following_second.loc[stock_data_following_second.index[-3:], 'volume_trade'] = percent_buy_trade
                    
                    stock_data_trading.loc[stock_data_trading.index[-3:], 'buy_foreign'] = value_buy_foreign
                    stock_data_trading.loc[stock_data_trading.index[-3:], 'volume_trade'] = percent_buy_trade
                    stock_data_trading_second.loc[stock_data_trading_second.index[-3:], 'buy_foreign'] = value_buy_foreign
                    stock_data_trading_second.loc[stock_data_trading_second.index[-3:], 'volume_trade'] = percent_buy_trade
                    is_sell, sell_reason = should_sell_trading(
                        trading_config=trading_config,
                        data_trading_df=stock_data_trading,            
                        config_type='stock_config',
                        data_trading_df_second=stock_data_trading_second
                    )
                    if is_sell:
                        is_trading_take_profit = True            
                        break
                    else:
                        status_sell = SignalTelegramEnum.TAKE_PROFIT_FAILED
                        messages_to_sell = render_message(
                            sell_reason, trading_chart_value=trading_candle_sell, trading_chart_value_second=trading_candle_sell_second, following_chart_type=following_candle_sell, following_chart_type_second=following_candle_sell_second
                        )
                        take_profit_attrs = {
                            "user_account": account,
                            "stock": stock.name,
                            "message": messages_to_sell,
                        }
                        send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_sell, **take_profit_attrs) 
                    connection.close()
                    time.sleep(30)
                
                if not is_trading_take_profit:
                    if tp_stop_reason:
                        message_timeout_take_profit = tp_stop_reason
                    elif is_exceeded_sell_time:
                        message_timeout_take_profit = f'Đã vượt khung giờ bán cho {symbol}. Hủy theo dõi chốt lời đợt này.'
                    else:
                        message_timeout_take_profit = f'Đã hết thời gian chờ chốt lời (1 tiếng) cho {symbol}. Hủy theo dõi chốt lời đợt này.'
                    send_message_telegram(user, MessageTypeEnum.OVERALL, message_timeout_take_profit)
                    send_message_telegram(user, MessageTypeEnum.ACT, message_timeout_take_profit)  
            else:
                is_sell_following, is_sell, sell_reason = should_sell(
                    trading_config=trading_config,
                    following_config=following_config,
                    data_trading_df=stock_data_trading,
                    data_trading_df_second=stock_data_trading_second,
                    data_following_df=stock_data_following,
                    data_following_df_second=stock_data_following_second,
                    config_type='stock_config'
                )


            if is_trading_take_profit:
                status_sell = SignalTelegramEnum.TAKEPROFIT
            elif is_sell:
                status_sell = SignalTelegramEnum.SELL_SUCCESS
            else:
                status_sell = SignalTelegramEnum.SELL_FAILED
            #Tiến hành các bước kế tiếp            
            messages_to_sell = render_message(
                sell_reason, trading_chart_value=trading_candle_sell, following_chart_type=following_candle_sell, trading_chart_value_second=trading_candle_sell_second, following_chart_type_second=following_candle_sell_second)
            price_to_start = (stock_data_trading.iloc[-1].get('open', 0) + stock_data_trading.iloc[-1].get('close', 0))/2           
            sell_attrs = {
                "user_account": account,
                "platform_trading": "SSI FastConnect v3",
                "stock": stock.name,
                "volume": int(volume_balance_trade),
                "price": price_to_start,
                "message": messages_to_sell
            }
            sell_take_profit = {
                "user_account": account,
                "platform_trading": "SSI FastConnect v3",
                "stock": stock.name,
                "volume": volume_take_profit,
                "price": price_to_start,                
                "take_profit_type": take_profit_type,
                "message": messages_to_sell
            }
            if is_sell_following:           
               send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_sell, **sell_attrs)    
            is_send_order_sell = False   

            if status_sell in [SignalTelegramEnum.SELL_SUCCESS, SignalTelegramEnum.TAKEPROFIT]:
                # Mã chuyển sang pha đặt/theo dõi lệnh bán -> báo xong pha quét để nhả scan_lock cho các mã khác
                _mark_scan_done()
                # Chốt kiểm tra lại khung giờ bán ngay trước khi gửi lệnh đầu tiên lên sàn
                if not is_valid_time_to_sell(following_config):
                    msg_time_sell = f"⚠️ Đã vượt khung giờ bán mã {symbol}, hủy đặt lệnh bán tự động!"
                    logger.info(msg_time_sell)
                    send_message_telegram(user, MessageTypeEnum.OVERALL, msg_time_sell)
                    send_message_telegram(user, MessageTypeEnum.ACT, msg_time_sell)
                    return

                # Refresh số dư khả dụng trực tiếp từ SSI ngay trước khi đặt lệnh bán thực tế
                if used_account_snapshot:
                    live_sell_bal = handle_stock_balance_service(user_name, account, symbol, request_url, session, asp_net_session, 'S')
                    if live_sell_bal and live_sell_bal.get('stock_balance'):
                        live_sb = live_sell_bal['stock_balance']
                        volume_stock_balance = live_sb.get('actual_vol', volume_stock_balance)
                        volume_balance_trade = (live_sb.get('available_vol', volume_balance_trade) // 100) * 100
                        ceil_price = live_sb.get('ceil_price', ceil_price)
                        floor_price = live_sb.get('floor_price', floor_price)
                        volume_balance_purchased = (volume_stock_balance // 100) * 100
                        if status_sell == SignalTelegramEnum.TAKEPROFIT:
                            volume_take_profit = min(int(volume_balance_purchased * percent_take_profit), int(volume_balance_trade))
                            volume_take_profit = ((volume_take_profit + 99) // 100) * 100
                        if volume_balance_trade < 100:
                            logger.info(f"[{symbol}] Kiểm tra lại số dư live SSI trước khi bán: khả dụng < 100 ({volume_balance_trade}), hủy bán.")
                            return

                logger.info(f'bắt đầu đặt lệnh sell {symbol} (Đã có lock từ đầu)')                
                timezone = pytz.timezone('Asia/Ho_Chi_Minh')
                round_start_time_str = datetime.now(timezone).strftime("%H:%M:%S")
                current_batch_order_nums = [] # Reset lại mã lệnh cho phiên bán tự động này
                if stock_data_trading is None or stock_data_trading.empty:
                    logger.info('Không có dữ liệu trading để xác định giá, hủy lệnh bán ở process_trading.')
                    send_message_telegram(user, MessageTypeEnum.OVERALL, f'Không tải được dữ liệu giá từ API cho {symbol}. Hủy yêu cầu bán tự động.')
                    return

                last_row = stock_data_trading.iloc[-1]
                open_last_row = last_row.get('open', 0)
                close_last_row = last_row.get('close', 0)
                low_last_row = last_row.get('low', 0)
                high_last_row = last_row.get('high', 0)

                if stock_data_trading_second is not None and not stock_data_trading_second.empty:
                    last_row_second = stock_data_trading_second.iloc[-1]
                else:
                    last_row_second = last_row
                open_last_row_second = last_row_second.get('open', 0)
                close_last_row_second = last_row_second.get('close', 0)
                low_last_row_second = last_row_second.get('low', 0)
                high_last_row_second = last_row_second.get('high', 0)
                
                step_price = trading_config.stock_config_slippage_volume_sell_per_pid
                sleeping_time_sell= trading_config.stock_config_time_update_pid_sell
                sleeping_time_sell = sleeping_time_sell if sleeping_time_sell > 5 else 5
                time_to_sell = trading_config.stock_config_time_to_sell
                time_to_sell = time_to_sell if time_to_sell >= 30 else 30   
                
                start_price = round_up_to_unit(open_last_row, close_last_row, step_price)
                start_price_second = round_up_to_unit(open_last_row_second, close_last_row_second, step_price)
                # Dao động cộng trừ     
                add_price_sell = trading_config.stock_config_add_price_sell
                slippage_sell = trading_config.stock_config_slippage_sell
                price_current = close_last_row                
                is_use_candle_trading_sell_second = getattr(trading_config, 'is_use_candle_second', False)
                chart_trading_sell_second = getattr(getattr(trading_config, 'candle_sell_second', None), 'candle', 'OFF')
                if is_use_candle_trading_sell_second and chart_trading_sell_second != 'OFF':
                    price_set_sell = max(start_price, price_current, start_price_second)
                else:
                    price_set_sell = max(start_price, price_current) 
                price_set_sell = round_to_unit(price_set_sell, step_price) 
                number_order = trading_config.stock_config_number_pid_sell_once_time
                time_now = datetime.now(timezone)
                start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")                
                   
                # Get stock balance to set volume
                volume = volume_take_profit if is_take_profit else int(volume_balance_trade)
                sell_order_overrall_attrs = {
                    'user_account': account,
                    'stock': symbol,
                    'volume': int(volume),
                    'start_price': round(start_price, 2),
                    'limit_price': round(start_price + add_price_sell - slippage_sell, 2),
                    "current_price": round(price_current, 2),
                    "percent_in_de": get_percent_in_de(stock, price_current),
                    'step_price': step_price,
                    "slippage_sell": slippage_sell,
                    "add_price_sell": add_price_sell,
                    "sleeping_time_sell": int(sleeping_time_sell), 
                    'number_order': int(number_order),
                    'start_time_order': start_time_order
                }
                sell_messages = []
                sell_messages.append({'status_signal': SignalTelegramEnum.SELL_ORDER_OVERRAL,
                                    **sell_order_overrall_attrs })
                
                if volume >= 100:
                    # Xử lý bán nhạy cảm 
                    if trading_config.stock_config_is_mode_sensitive_sell:
                        sensitive_percentage = trading_config.stock_config_percent_sensitive_sell
                        volume_sell_sensitive = round_to_nearest_hundred(float(volume) * sensitive_percentage)
                        volume_sell_sensitive = volume_sell_sensitive if volume_sell_sensitive >= 100 else 100                        
                        ref_id_sens = f"{user_name}.I.test.{int(time.time()*1000)}"
                        sell_order_attrs_send = {
                            'stock': symbol,
                            'price': round_to_unit(price_set_sell, step_price), 
                            'volume': int(volume_sell_sensitive)
                        }
                        res_sell = handle_sell_service(user_name, account, request_url, symbol, session, asp_net_session, sell_order_attrs_send['price'],  sell_order_attrs_send['volume'], ref_id_sens)
                        logger.info(f"[{symbol}] [Auto] KẾT QUẢ GỌI handle_sell_service (Lệnh bán nhạy cảm): {res_sell}")
                        if res_sell and res_sell.get('order_num'):
                            is_send_order_sell = True
                            sell_order_sensitive_attrs = {
                                'stock': res_sell['symbol'],
                                'price': round(res_sell['price'], 2),
                                'volume': res_sell['volume'],
                                'status': res_sell['status'],
                                '_order_num': str(res_sell['order_num']),
                            }
                            sell_messages.append({'status_signal': SignalTelegramEnum.SELL_ORDER_DETAIL,
                                                **sell_order_sensitive_attrs })
                            volume -= int(res_sell['volume'])
                            current_batch_order_nums.append(res_sell['order_num'])
                            number_order -= 1
                            logger.info(f"[{symbol}] [Auto] Đặt lệnh bán nhạy cảm THÀNH CÔNG -> OrderID: {res_sell.get('order_num')}")
                        else:
                            error_msg = res_sell.get('error') if (res_sell and isinstance(res_sell, dict)) else "API không phản hồi"
                            logger.info(f"[{symbol}] [Auto] Lệnh bán nhạy cảm handle_sell_service thất bại: {error_msg}")
                            if isinstance(res_sell, dict) and res_sell.get('is_rejected'):
                                sell_messages.append({
                                    'status_signal': SignalTelegramEnum.SELL_ORDER_DETAIL,
                                    'stock': res_sell.get('symbol', symbol),
                                    'price': round(res_sell.get('price', sell_order_attrs_send['price']), 2),
                                    'volume': res_sell.get('volume', sell_order_attrs_send['volume']),
                                    'status': 'Bị từ chối',
                                })
                            else:
                                send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ Lệnh bán nhạy cảm cho {symbol} thất bại: {error_msg}")
                # Chia đều phần còn lại của volume to sell
                if volume >= 100:
                    number_to_order = min(int(number_order), volume // 100)
                    if number_to_order > 0:
                        used_sell_prices = set()
                        if is_send_order_sell and 'sell_order_sensitive_attrs' in locals():
                            used_sell_prices.add(sell_order_sensitive_attrs.get('price'))

                        ladder_prices = calculate_ladder_prices(
                            base_start_price=price_set_sell,
                            add_price=add_price_sell,
                            step_price=step_price,
                            count=number_to_order,
                            side="S",
                            max_price=ceil_price,
                            existing_prices=used_sell_prices
                        )

                        for i in range(number_to_order):
                            divisor = number_to_order - i
                            if i != number_to_order - 1:
                                volume_sell_step = round_to_nearest_hundred(volume / divisor)
                            else:
                                volume_sell_step = round_to_nearest_hundred(volume) if volume % 100 != 0 else int(volume)
                            # Gửi các lệnh sell sử dụng round_to_unit
                            ref_id_step = f"{user_name}.I.test.{int(time.time()*1000)}"
                            price = ladder_prices[i] if i < len(ladder_prices) else round_to_unit(price_set_sell + add_price_sell + i*step_price, step_price)
                            if price > ceil_price:
                                price = round(ceil_price, 2)
                            if volume_sell_step >= 100:
                                logger.info(f"[{symbol}] [Auto] Thực hiện lệnh bán lần thứ {i+1}/{number_to_order}: Price={price}, Volume={volume_sell_step}, RefID={ref_id_step}")
                                res_sell = handle_sell_service(user_name, account, request_url, symbol, session, asp_net_session, price, volume_sell_step, ref_id_step)
                                logger.info(f"[{symbol}] [Auto] KẾT QUẢ GỌI handle_sell_service (Lệnh bán lần {i+1}): {res_sell}")
                                if res_sell and res_sell.get('order_num'):
                                    is_send_order_sell = True
                                    sell_order_details_attrs = {
                                        'stock': res_sell['symbol'],
                                        'price': round(res_sell['price'], 2),
                                        'volume': res_sell['volume'],
                                        'status': res_sell['status'],
                                        '_order_num': str(res_sell['order_num']),
                                    }
                                    sell_messages.append({'status_signal': SignalTelegramEnum.SELL_ORDER_DETAIL,
                                                        **sell_order_details_attrs })
                                    volume -= int(res_sell['volume'])
                                    current_batch_order_nums.append(res_sell['order_num'])
                                    logger.info(f"[{symbol}] [Auto] Đặt lệnh bán lần {i+1} THÀNH CÔNG -> OrderID: {res_sell.get('order_num')}")
                                else:
                                    error_msg = res_sell.get('error') if (res_sell and isinstance(res_sell, dict)) else "API không phản hồi"
                                    msg_error = f"Lệnh bán lần thứ {i+1} cho {symbol} thất bại: {error_msg}"
                                    logger.error(f"[{symbol}] [Auto] Error: {msg_error}")
                                    if isinstance(res_sell, dict) and res_sell.get('is_rejected'):
                                        sell_messages.append({
                                            'status_signal': SignalTelegramEnum.SELL_ORDER_DETAIL,
                                            'stock': res_sell.get('symbol', symbol),
                                            'price': round(res_sell.get('price', price), 2),
                                            'volume': res_sell.get('volume', volume_sell_step),
                                            'status': 'Bị từ chối',
                                        })
                                    else:
                                        send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ {msg_error}")
                            time.sleep(0.2)
                # Đợi 2s để SSI/Sở cập nhật trạng thái lệnh, sau đó đối soát cập nhật trạng thái ('Chưa khớp' / 'Bị từ chối')
                has_any_sell_detail = False
                if is_send_order_sell or len(sell_messages) > 1:
                    if is_send_order_sell:
                        time.sleep(2)
                    sell_messages, has_any_sell_detail, is_send_order_sell = filter_rejected_orders_after_place(
                        user, user_name, account, symbol, "BÁN", sell_messages, current_batch_order_nums
                    )
                # Send telegram tổng hợp khi thực hiện đặt xong các lệnh bán
                if has_any_sell_detail:
                    if status_sell == SignalTelegramEnum.TAKEPROFIT: 
                        send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_sell, **sell_take_profit) 
                        send_telegram_message(user, MessageTypeEnum.ACT, status_signal=status_sell, **sell_take_profit) 
                    else: 
                        send_telegram_message(user, MessageTypeEnum.OVERALL, status_signal=status_sell, **sell_attrs)
                        send_telegram_message(user, MessageTypeEnum.ACT, status_signal=status_sell, **sell_attrs)

                    send_telegram_message_batch(user, MessageTypeEnum.OVERALL, sell_messages)
                    send_telegram_message_batch(user, MessageTypeEnum.ACT, sell_messages) 
                logger.info('kết thúc hàm đặt lệnh sell')
               
            # Xử lý sửa lệnh
            if is_send_order_sell:
                limited_times = time_to_sell // sleeping_time_sell
                limited_price_to_sell = start_price + add_price_sell - slippage_sell
                interval_check = 10  # kiểm tra mỗi 10 giây
                should_break_loop = False  # Flag để thoát khỏi vòng for                
                is_matched_all = False
                for i in range(int(limited_times)):
                    if should_break_loop:
                        break
                    start_sleep = time.time()
                    while time.time() - start_sleep < sleeping_time_sell:
                        # connection.close()  # Close connection before sleep (Bỏ đi để tránh DB deadlock)
                        
                        remaining = sleeping_time_sell - (time.time() - start_sleep)
                        sleep_time = min(interval_check, remaining)
                        
                        if sleep_time <= 0:
                            break
                            
                        time.sleep(sleep_time)                        

                        # 🔄 Lấy lại prepared mới mỗi lần lặp để cập nhật cấu hình mới nhất
                        try:
                            configuration = ConfigurationServices.get_user_configuration_by_stock_symbol(
                                user=user, 
                                stock_symbol=symbol
                            )
                            if configuration:
                                refreshed_overview_config = configuration.get("overview_config")                             
                                if refreshed_overview_config:
                                    overview_config = refreshed_overview_config
                        except Exception as e:
                            logger.info(f'Lỗi khi lấy lại cấu hình bán cho {symbol}: {e}')
                            # Tiếp tục dùng config cũ nếu lỗi
                        is_block_sell_stock = overview_config.is_block_sell
                        logger.info(f'check is_block_sell_stock mỗi {interval_check}s {symbol}: {is_block_sell_stock}')
                        if is_block_sell_stock:
                            logger.info(f'{symbol} đã bị chặn bán, hủy lệnh bán {symbol}')
                            cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Đã bị chặn bán', "S")
                            should_break_loop = True
                            break
                        is_time_valid_to_sell  = is_valid_time_to_sell(following_config)
                        if not is_time_valid_to_sell:
                            logger.info(f'{symbol} đã vượt khung giờ bán, hủy lệnh bán {symbol}')
                            cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Đã vượt khung giờ bán', "S")
                            should_break_loop = True
                            break
                            
                    if should_break_loop:
                        break
                    if is_matched_all:
                        logger.info(f"[{symbol}] Tất cả lệnh bán đã khớp, chuyển thẳng đến phần tổng kết.")
                        break

                    times_update = i + 1
                    message_update, new_order_nums = update_sell_order(user_name, account, symbol, request_url, session, asp_net_session, "S", step_price, limited_price_to_sell, times_update, user=user)
                    if new_order_nums:
                        current_batch_order_nums.extend(new_order_nums)
                        
                    if message_update:
                        send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_update)
                        send_telegram_message_batch(user, MessageTypeEnum.ACT, message_update)
                    else:
                        # Kiểm tra kỹ nguyên nhân không sửa được lệnh
                        pending_check = handle_orders_not_matched(user_name, account, symbol, request_url, session, asp_net_session, 'S')
                        if isinstance(pending_check, list) and len(pending_check) == 0:
                            logger.info(f"[{symbol}] Đã khớp hết toàn bộ lệnh trong quá trình sửa.")
                            is_matched_all = True
                            break
                        else:
                            # Đây có thể là lỗi API hoặc Session
                            logger.error(f"[{symbol}] Sửa lệnh thất bại và không tìm thấy lệnh PENDING. Có thể do lỗi API.")
                            send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ **Thông báo {symbol}**: Không tìm thấy lệnh chờ để sửa (có thể đã khớp hoặc API lỗi). Bot sẽ dừng kiểm tra.")
                            cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Lỗi không sửa được lệnh bán', "S")
                            break  
                else:
                    logger.info(f"[{symbol}] Vượt giới hạn thời gian đặt lệnh tối đa.")
                    cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Vượt giới hạn thời gian đặt lệnh tối đa', "S")
             #Tổng kết các lệnh đã khớp theo symbol để send telegram           
                if is_send_order_sell:
                    try:
                        time.sleep(2) # Chờ 2s để SSI đồng bộ
                        res_matcheds_raw = handle_orders_matched(user_name, account, symbol, request_url, session, '', 'S')
                        batch_order_set = {str(x) for x in current_batch_order_nums} if current_batch_order_nums else set()
                        res_matcheds = []
                        if res_matcheds_raw:
                            for o in res_matcheds_raw:
                                o_id = str(o.get('orderNo', '')) or str(o.get('orderId', ''))
                                o_time = o.get('orderTime', '')
                                if batch_order_set and o_id in batch_order_set:
                                    res_matcheds.append(o)
                                elif o_time and round_start_time_str and o_time >= round_start_time_str:
                                    res_matcheds.append(o)
                        msg_end_sell = f'✅ Hoàn tất pha bán tự động mã {symbol}.'
                        time_now = datetime.now(timezone)
                        start_time_order = time_now.strftime("%H:%M:%S ngày %d-%m-%Y")
                        message_sell_matched = []
                        if res_matcheds:
                            logger.info(f'danh sách các lệnh bán {symbol} đã khớp: {res_matcheds}')
                            sell_matched_overrall_attrs = {
                                'user_account': account,
                                'stock': symbol,
                                'number_order': len(res_matcheds),
                                'start_time_order': start_time_order,
                            } 
                            message_sell_matched.append({'status_signal': SignalTelegramEnum.SELL_MATCHED_OVERRAL, **sell_matched_overrall_attrs})
                            for order in res_matcheds:
                                message_sell_matched.append({
                                    'status_signal': SignalTelegramEnum.SELL_MATCHED_DETAIL,
                                    'stock': order['symbol'],
                                    'price': order['showPrice'],
                                    'volume': order['volume'],
                                    'status': order['status']
                                })
                        else:
                            logger.info(f'Không có lệnh bán {symbol} nào khớp trong đợt này.')
                            sell_matched_overrall_attrs = {
                                'user_account': account,
                                'stock': symbol,
                                'number_order': '0 (Không có lệnh nào khớp)',
                                'start_time_order': start_time_order,
                            }
                            message_sell_matched.append({'status_signal': SignalTelegramEnum.SELL_MATCHED_OVERRAL, **sell_matched_overrall_attrs})
                        message_sell_matched.append({'raw_text': msg_end_sell})
                        send_telegram_message_batch(user, MessageTypeEnum.OVERALL, message_sell_matched)
                        send_telegram_message_batch(user, MessageTypeEnum.ACT, message_sell_matched)
                        
                        # Hủy các lệnh bán còn sót lại
                        cancel_sell_order(user, user_name, account, symbol, request_url, session, 'Dọn dẹp lệnh bán sau phiên trade', "S")
                    except Exception as e:
                        logger.error(f"Lỗi tổng kết matched orders (SELL) cho {symbol}: {e}")

             #Trả lại trạng thái
                if status_sell == SignalTelegramEnum.TAKEPROFIT and take_profit_type != 'Bán hết theo phần trăm lời': 
                    logger.info('Tiến hành đóng chốt lãi một phần cho 4 loại ....') 
                    ConfigurationServices.update_all_take_profit_flags_false(user, stock_id, use_take_profit_first_part)

        logger.info(f'Kết thúc process_trading: {symbol}')
    except Exception as e:
        logger.info(f"Error in {current_thread_name}: {str(e)}")
    finally:
        _mark_scan_done()
        if take_profit_session_token and symbol:
            clear_take_profit_session(user.id, symbol, expected_token=take_profit_session_token)
        if stock_id and lock_acquired:
             # Chỉ reset is_trading=False khi CHÍNH luồng process_trading này đã chiếm lock thành công
             # (tuyệt đối không phá lock của process_buy_request / process_sell_request đang chạy song song!)
             for retry_attempt in range(3):
                 try:
                    # Đóng kết nối cũ để đảm bảo có kết nối mới sạch sẽ cho việc reset trạng thái
                    close_old_connections()
                    
                    # Luôn reset is_trading=False để giải phóng lock cho các tiến trình khác (bao gồm cả Mua/Bán tay đang đợi)
                    ConfigurationServices.update_is_trading_configuration(user, stock_id, False)
                    logger.info(f"Đã reset is_trading cho {symbol} trong finally block")
                    
                    # Nếu thành công thì thoát vòng lặp retry
                    break
                 except Exception as e_final:
                    logger.error(f"Lỗi khi reset is_trading trong finally cho {symbol} (Lần {retry_attempt+1}/3): {e_final}")
                    if retry_attempt < 2:
                        time.sleep(1)

        # Đóng connection của thread hiện tại
        connection.close()


def trading_configurations(
    user: User,
    configurations: object,
    vps_account: Account,
    percent_buy_trade: float,
    buy_following_key: str = None,
    account_snapshot: dict = None,
    market_snapshot: dict = None,
    scan_lock_token: str = None,
) -> None:
    logger.info('Job trading_configurations is running...')
    scan_start_ts = time.time()

    # Lấy dữ liệu cần thiết
    vnindex_stock = StockService.get_stock_by_symbol('VNINDEX')

    # Chuẩn bị dữ liệu cấu hình cho từng cổ phiếu
    prepared_configs = []
    for configuration in configurations:
        trading_config = configuration.get("trading_config")
        following_config = configuration.get("following_config")
        overview_config = configuration.get("overview_config")
        stock = configuration.get("stock")

        # Lấy giá trị candle từ trading_config và following_config, dùng giá trị mặc định nếu chưa có
        # candle và candle_sell: lấy từ trường tương ứng của Candle object
        trading_candle = getattr(getattr(trading_config, "candle", None), "candle", "M5")
        trading_candle_sell = getattr(getattr(trading_config, "candle_sell", None), "candle_sell", "M5")
        following_candle = getattr(getattr(following_config, "candle", None), "candle", "D1")
        following_candle_sell = getattr(getattr(following_config, "candle_sell", None), "candle_sell", "D1")
        
        # candle_second và candle_sell_second: lấy từ trường candle/candle_sell của Candle object (giống logic trong services.py)
        # Vì get_candle_second() tìm Candle object có candle="D1", nên cần lấy từ trường candle, không phải candle_second
        trading_candle_second = getattr(getattr(trading_config, "candle_second", None), "candle", "M5")
        trading_candle_sell_second = getattr(getattr(trading_config, "candle_sell_second", None), "candle_sell", "M5")
        following_candle_second = getattr(getattr(following_config, "candle_second", None), "candle", "D1")
        following_candle_sell_second = getattr(getattr(following_config, "candle_sell_second", None), "candle_sell", "D1")

        # Xác định kiểu biểu đồ dựa trên enum (có thể điều chỉnh theo logic cụ thể)
        trading_chart_type = getattr(CandleEnum, trading_candle, CandleEnum.M5)
        trading_chart_type_second = getattr(CandleEnum, trading_candle_second, CandleEnum.M5)
        trading_chart_type_sell = getattr(CandleEnum, trading_candle_sell, CandleEnum.M5)
        trading_chart_type_sell_second = getattr(CandleEnum, trading_candle_sell_second, CandleEnum.M5)
        following_chart_type = getattr(CandleEnum, following_candle, CandleEnum.D1)
        following_chart_type_second = getattr(CandleEnum, following_candle_second, CandleEnum.D1)
        following_chart_type_sell = getattr(CandleEnum, following_candle_sell, CandleEnum.D1)
        following_chart_type_sell_second = getattr(CandleEnum, following_candle_sell_second, CandleEnum.D1)
        prepared_configs.append({
            "trading_candle": trading_candle,
            "trading_candle_second": trading_candle_second,
            "trading_candle_sell": trading_candle_sell,
            "trading_candle_sell_second": trading_candle_sell_second,
            "following_candle": following_candle,
            "following_candle_second": following_candle_second,
            "following_candle_sell": following_candle_sell,
            "following_candle_sell_second": following_candle_sell_second,
            "trading_chart_type": trading_chart_type,
            "trading_chart_type_second": trading_chart_type_second,
            "trading_chart_type_sell": trading_chart_type_sell,
            "trading_chart_type_sell_second": trading_chart_type_sell_second,
            "following_chart_type": following_chart_type,
            "following_chart_type_second": following_chart_type_second,
            "following_chart_type_sell": following_chart_type_sell,
            "following_chart_type_sell_second": following_chart_type_sell_second,
            "stock": stock,
            "trading_config": trading_config,
            "following_config": following_config,
            "overview_config": overview_config,
        })

    total_configs = len(prepared_configs)
    if total_configs == 0:
        if scan_lock_token:
            release_trading_scan_lock(user.id, scan_lock_token)
        return

    # Bộ đếm tiến độ pha quét: tự nhả scan_lock ngay khi tất cả mã quét xong
    # (kể cả khi 1 mã chuyển sang đặt lệnh 5 phút hoặc chờ chốt lãi 1 tiếng -> phút sau vẫn quét bình thường các mã khác!)
    scan_counter_lock = threading.Lock()
    remaining_scans = [total_configs]
    scan_lock_released = [False]

    def on_one_scan_complete():
        with scan_counter_lock:
            remaining_scans[0] -= 1
            if remaining_scans[0] <= 0 and not scan_lock_released[0]:
                scan_lock_released[0] = True
                elapsed = time.time() - scan_start_ts
                logger.info(f"⏱ Hoàn tất pha quét {total_configs} mã cho user {user.username} trong {elapsed:.2f}s")
                if scan_lock_token:
                    release_trading_scan_lock(user.id, scan_lock_token)

    # Hàm worker cho mỗi cấu hình
    def worker(prepared):
        close_old_connections()
        try:
            process_trading(
                prepared,
                user,
                vnindex_stock,
                vps_account,
                percent_buy_trade,
                buy_following_key=buy_following_key,
                account_snapshot=account_snapshot,
                market_snapshot=market_snapshot,
                on_scan_complete=on_one_scan_complete,
            )
        finally:
            # Đóng connections của thread hiện tại
            connection.close()

    # Tải trước cache VNINDEX 1 lần cho các khung cần thiết để tránh 12 thread cùng đứng chờ VNIndexManager._lock
    vnindex_charts_needed = []
    for cfg in prepared_configs:
        vnindex_charts_needed.append(cfg["following_chart_type"])
        vnindex_charts_needed.append(cfg["trading_chart_type"])
        t_cfg = cfg["trading_config"]
        f_cfg = cfg["following_config"]
        if getattr(getattr(t_cfg, 'candle_second', None), 'candle', 'OFF') != 'OFF' or getattr(getattr(f_cfg, 'candle_second', None), 'candle', 'OFF') != 'OFF':
            vnindex_charts_needed.append(cfg["following_chart_type_second"])
            vnindex_charts_needed.append(cfg["trading_chart_type_second"])
    VNIndexManager.prewarm(vnindex_stock, vnindex_charts_needed)

    # Giữ max_workers ở mức 12 (kết hợp semaphore W1=6) để vừa quét 90 mã < 15s vừa tránh burst quá mạnh vào WAF VNDirect
    max_pool_workers = min(12, max(1, total_configs))
    try:
        with ThreadPoolExecutor(max_workers=max_pool_workers) as executor:
            futures = []
            for config in prepared_configs:
                try:
                    # Giãn cách submit nhẹ 0.02s (~1.8s cho 90 mã) giúp trải đều tải tới VNDirect
                    time.sleep(0.02)
                    futures.append(executor.submit(worker, config))
                except RuntimeError as e:
                    logger.info(f"Cannot submit new task: {e}")
                    on_one_scan_complete()
                    break

            # Chờ các task hoàn thành và xử lý ngoại lệ (nếu có)
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    logger.info(f"Error in thread: {e}")
    finally:
        if scan_lock_token and not scan_lock_released[0]:
            scan_lock_released[0] = True
            release_trading_scan_lock(user.id, scan_lock_token)


def trading(user: User, vps_account: Account, symbol: str) -> None:
    logger.info('Job trading is running...')

    # Khóa chống chồng lượt quét theo user_id (TTL 180s, tự nhả ngay khi pha quét 90 mã xong trong ~10-20s)
    scan_lock_token = acquire_trading_scan_lock(user.id)
    if not scan_lock_token:
        logger.warning(f"⚠️ [{user.username}] Lượt quét trước chưa hoàn tất, bỏ qua lượt chạy mới để tránh chồng chéo!")
        return

    handed_off_to_configs = False
    try:
        # Cache cấu hình người dùng và thông tin cổ phiếu VNINDEX
        user_configurations = ConfigurationServices.get_and_sort_user_configuration_by_level(user=user)
        account_name = vps_account.name
        account_num = vps_account.account_num
        session_id = vps_account.vps_session_id
        limit_number_stocks = vps_account.limit_number_stocks
        limit_total_market_value = vps_account.limit_total_market_value
        # Lấy ds symbol đang trading
        request_url = api.TRADING_URL

        # Kiểm tra toàn bộ phiên mua/bán tay & chốt lãi trong 1 lệnh Redis MGET duy nhất (thay vì ~546 kết nối lẻ)
        all_config_symbols = [
            cfg["stock"].name
            for cfg in user_configurations
            if cfg.get("stock") and cfg["stock"].name
        ]
        active_redis_symbols = get_active_session_symbols(user.id, all_config_symbols)

        configurations_is_trading = []
        configurations_handle_trading = []
        for config in user_configurations:
            trading_cfg = config.get("trading_config")
            overview_cfg = config.get("overview_config")
            stock_obj = config.get("stock")
            stock_sym = str(stock_obj.name).strip().upper() if (stock_obj and stock_obj.name) else ""
            is_active = bool(
                (trading_cfg and trading_cfg.is_trading is True)
                or (overview_cfg and (overview_cfg.is_buy_hand or overview_cfg.is_sell_hand))
                or (stock_sym and stock_sym in active_redis_symbols)
            )
            if is_active:
                configurations_is_trading.append(config)
            elif trading_cfg:
                configurations_handle_trading.append(config)

        list_symbol_is_trading = list(dict.fromkeys(
            config["stock"].name
            for config in configurations_is_trading
            if config.get("stock")
        ))
        logger.info(f'List symbol_is_trading của user {user.username}: {list_symbol_is_trading}  ')

        # 0. Kiểm tra Session 1 lần duy nhất cho toàn bộ lượt chạy (lấy sẵn total_market_value & cash_available)
        is_valid_session, session_result = validate_session(account_name, account_num, request_url, session_id, '')
        if not is_valid_session:
            logger.error(f"[{user.username}] Kiểm tra session SSI không thành công: {session_result}")
            if isinstance(session_result, dict) and session_result.get("auth_error"):
                send_message_telegram(user, MessageTypeEnum.OVERALL, f"⚠️ **Thông báo**: Session SSI đã hết hạn. Bot không thể kiểm tra số dư và thực hiện trading tự động. Vui lòng nhập OTP để tiếp tục.")
                send_message_telegram(user, MessageTypeEnum.ACT, f"⚠️ **Thông báo**: Session SSI đã hết hạn. Bot không thể kiểm tra số dư và thực hiện trading tự động. Vui lòng nhập OTP để tiếp tục.")
            else:
                err_msg = session_result.get("error") if isinstance(session_result, dict) else "Timeout"
                logger.warning(f"[{user.username}] Lấy số dư hoặc kết nối SSI tạm thời gián đoạn ({err_msg}). Bot sẽ tự thử lại ở chu kỳ tiếp theo.")
            return

        current_total_market_value = session_result.get("total_market_value", 0)
        current_cash_available = session_result.get("cash_available", 0)

        # Lấy danh mục cổ phiếu 1 lần duy nhất (kèm positions_map cho mọi mã đang giữ)
        res_stock_balance = handle_stock_balance_service(account_name, account_num, '', request_url, session_id, '', '')
        number_stock_existing = res_stock_balance.get('number_stock_existing', 0) if res_stock_balance else 0
        percent_buy_trade = res_stock_balance.get('percent_buy_trade', 0) if res_stock_balance else 0
        symbols_existing = res_stock_balance.get('symbols_existing', []) if res_stock_balance else []
        positions_map = res_stock_balance.get('positions_map', {}) if res_stock_balance else {}

        account_snapshot = {
            "total_market_value": current_total_market_value,
            "cash_available": current_cash_available,
            "number_stock_existing": number_stock_existing,
            "percent_buy_trade": percent_buy_trade,
            "symbols_existing": symbols_existing,
            "positions_map": positions_map,
        }

        if number_stock_existing >= limit_number_stocks:
            configurations_handle_trading = [
                config for config in configurations_handle_trading
                if (stock := config.get("stock")) and stock.name in symbols_existing
            ]
        list_symbols_process_trading = [
            config["stock"].name
            for config in configurations_handle_trading
        ]

        # Tải hàng loạt giá khớp + khối lượng nước ngoài từ VPS trong 1-2 HTTP request cho toàn bộ các mã
        market_snapshot = download_market_snapshot_bulk(list_symbols_process_trading)

        list_buy_following_prev, current_buy_following_key = _rotate_buy_following_cycle(user.id)
        logger.info(f'List list_symbols_process_trading của user {user.username} : {list_symbols_process_trading} ')
        logger.info(f'List buy_following_only (phút trước) của user {user.username} : {list_buy_following_prev} ')
        message_process_trading = (
            f'⚡ *Danh sách các mã đang hoạt động:* {list_symbol_is_trading}\n'
            f'👀 *Danh sách các mã đang theo dõi:* {list_symbols_process_trading}\n'
            f'🎯 *Danh sách các mã đủ điều kiện mua (chart theo dõi):* {list_buy_following_prev}'
        )
        send_message_telegram(user, MessageTypeEnum.OVERALL, message_process_trading)

        handed_off_to_configs = True
        trading_configurations(
            user,
            configurations_handle_trading,
            vps_account,
            percent_buy_trade,
            buy_following_key=current_buy_following_key,
            account_snapshot=account_snapshot,
            market_snapshot=market_snapshot,
            scan_lock_token=scan_lock_token,
        )
    finally:
        if not handed_off_to_configs:
            release_trading_scan_lock(user.id, scan_lock_token)


def trading_request(user: User, vps_account: Account, stock_id: str, symbol: str, request_buy: bool, request_sell: bool, volume_sell: str, is_use_chart_action: bool) -> bool:
    logger.info('Job request trading is running...')

    vnindex_stock = StockService.get_stock_by_symbol('VNINDEX')
    limit_number_stocks = vps_account.limit_number_stocks
    limit_total_market_value = vps_account.limit_total_market_value
    prepared_configs = []

    configuration = ConfigurationServices.get_user_configuration_by_stock_symbol(user=user, stock_symbol=symbol)
    trading_config = configuration.get("trading_config", {})
    following_config = configuration.get("following_config", {})
    overview_config = configuration.get("overview_config", {})

    stock = configuration.get("stock")

    # candle và candle_sell: lấy từ trường tương ứng của Candle object
    trading_candle = getattr(getattr(trading_config, "candle", None), "candle", "M5")
    trading_candle_sell = getattr(getattr(trading_config, "candle_sell", None), "candle_sell", "M5")
    following_candle = getattr(getattr(following_config, "candle", None), "candle", "D1")
    following_candle_sell = getattr(getattr(following_config, "candle_sell", None), "candle_sell", "D1")
    
    # candle_second và candle_sell_second: lấy từ trường candle/candle_sell của Candle object (giống logic trong services.py)
    trading_candle_second = getattr(getattr(trading_config, "candle_second", None), "candle", "M5")
    trading_candle_sell_second = getattr(getattr(trading_config, "candle_sell_second", None), "candle_sell", "M5")
    following_candle_second = getattr(getattr(following_config, "candle_second", None), "candle", "D1")
    following_candle_sell_second = getattr(getattr(following_config, "candle_sell_second", None), "candle_sell", "D1")

    trading_chart_type = getattr(CandleEnum, trading_candle, CandleEnum.M5)
    trading_chart_type_second = getattr(CandleEnum, trading_candle_second, CandleEnum.M5)
    trading_chart_type_sell = getattr(CandleEnum, trading_candle_sell, CandleEnum.M5)
    trading_chart_type_sell_second = getattr(CandleEnum, trading_candle_sell_second, CandleEnum.M5)
    following_chart_type = getattr(CandleEnum, following_candle, CandleEnum.D1)
    following_chart_type_second = getattr(CandleEnum, following_candle_second, CandleEnum.D1)
    following_chart_type_sell = getattr(CandleEnum, following_candle_sell, CandleEnum.D1)
    following_chart_type_sell_second = getattr(CandleEnum, following_candle_sell_second, CandleEnum.D1)

    prepared_configs.append({
        "trading_candle": trading_candle,
        "trading_candle_second": trading_candle_second,
        "trading_candle_sell": trading_candle_sell,
        "trading_candle_sell_second": trading_candle_sell_second,
        "following_candle": following_candle,
        "following_candle_second": following_candle_second,
        "following_candle_sell": following_candle_sell,
        "following_candle_sell_second": following_candle_sell_second,
        "trading_chart_type": trading_chart_type,
        "trading_chart_type_second": trading_chart_type_second,
        "trading_chart_type_sell": trading_chart_type_sell,
        "trading_chart_type_sell_second": trading_chart_type_sell_second,
        "following_chart_type": following_chart_type,
        "following_chart_type_second": following_chart_type_second,
        "following_chart_type_sell": following_chart_type_sell,
        "following_chart_type_sell_second": following_chart_type_sell_second,
        "stock": stock,
        "trading_config": trading_config,
        "following_config": following_config,
        "overview_config": overview_config,
    })

    def run_process_buy():
        close_old_connections()
        process_buy_request(
            prepared_configs[0], user, vnindex_stock, vps_account, stock_id, limit_number_stocks, limit_total_market_value, request_buy, request_sell, is_use_chart_action
        )

    def run_process_sell():
        close_old_connections()
        process_sell_request(
            prepared_configs[0], user, vnindex_stock, vps_account, stock_id, limit_number_stocks, limit_total_market_value, request_buy, request_sell, volume_sell, is_use_chart_action
        )

    if prepared_configs:
        logger.info(f'check length prepared_configs: {len(prepared_configs)}')
        if request_buy:
            threading.Thread(target=run_process_buy).start()
            return True
        elif request_sell:
            threading.Thread(target=run_process_sell).start()
            return True
    else:
        logger.info("Không có dữ liệu trong prepared_configs, bỏ qua process_trade_request.")
        return False




