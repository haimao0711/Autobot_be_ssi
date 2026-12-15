import atexit
import hashlib
import logging
import os
import queue
import requests
import time
import threading

logger = logging.getLogger(__name__)
api_lock = threading.Lock()
from common.signal.enums import SignalTelegramEnum
from apps.telegram.enum.enums import MessageTypeEnum
from apps.authencation.user.models import User
from apps.telegram.messages import (BUY_FAILED_SIGNAL, BUY_REQUEST_FAILED_SIGNAL, BUY_FAILED_UPDATE, BUY_ORDER_DETAIL, BUY_UPDATE_DETAIL, BUY_CANCEL_DETAIL, BUY_MATCHED_DETAIL,
                                    BUY_ORDER_OVERRAL, BUY_CANCEL_OVERRAL, BUY_UPDATE_OVERRAL, BUY_MATCHED_OVERRAL, BUY_SIGNAL, BUY_REQUEST_SIGNAL,
                                    DEFAULT_MESSAGE, LOGIN_FAILED, LOGIN_SUCCESS, SESSION_FAILED, NOTIFY_LOGIN, NOTIFY_RUNNING,
                                    SELL_FAILED_SIGNAL, SELL_REQUEST_FAILED_SIGNAL, TAKE_PROFIT_FAILED_SIGNAL, SELL_FAILED_UPDATE, SELL_ORDER_OVERRAL, SELL_UPDATE_OVERRAL, SELL_CANCEL_OVERRAL, SELL_MATCHED_OVERRAL,
                                    SELL_ORDER_DETAIL, SELL_UPDATE_DETAIL, SELL_CANCEL_DETAIL, SELL_MATCHED_DETAIL, SELL_SIGNAL, SELL_REQUEST_SIGNAL, STOPLOSS_SIGNAL, TAKEPROFIT_SIGNAL)
'''
BOT TELEGRAM USED TO TEST
https://t.me/testbotalert
'''
# TELEGRAM_BOT_TOKEN = "7185215713:AAEr2rF8AxohXesTNyV_vqYJgJdRcNUVZMI"
# TELEGRAM_CHANNEL_ID = "-1002249258520"

#Bot Mao
# TELEGRAM_BOT_TOKEN = '7510360148:AAHYGFK1oaJpUXFwsneFNui7jEVR7MzkIBo'
# TELEGRAM_CHANNEL_ID = '7789695074'

#Group Bot A Nguyen
# TELEGRAM_BOT_TOKEN = '7510360148:AAHYGFK1oaJpUXFwsneFNui7jEVR7MzkIBo'
# TELEGRAM_CHANNEL_ID = '-1002305526353'

#Hành động Bot A Nguyen
TELEGRAM_BOT_TOKEN_ATC = '7985837809:AAG8IQT71-LAudSXXqiS3z3dnKLwiFsPeEo'
TELEGRAM_CHANNEL_ID_ATC = '-1002334297234'



#Bot cũ
# TELEGRAM_BOT_TOKEN = '6834862302:AAGc2ShKff8AmfVo44f2TfXlD9qYZAfaycE'
# TELEGRAM_CHANNEL_ID = '-1002026273140'

PLATFROM = 'smartOne'
WEBSITE = 'https://smartone.vps.com.vn'


def define_message(type: SignalTelegramEnum, **kwargs):
    params = kwargs.get("kwargs", {})
    if isinstance(params, dict) and "percent_in_de" not in params:
        try:
            from apps.trading.service.utils import get_percent_in_de
            params["percent_in_de"] = get_percent_in_de(
                params.get("stock"),
                params.get("current_price"),
                params.get("ref_price")
            )
        except Exception:
            params["percent_in_de"] = "0.00%"

    match type:
        case SignalTelegramEnum.NOTIFY_RUNNING.value:
            return NOTIFY_RUNNING.format(**kwargs["kwargs"])

        case SignalTelegramEnum.NOTIFY_LOGIN.value:
            return NOTIFY_LOGIN.format(**kwargs["kwargs"])

        case SignalTelegramEnum.LOGIN_SUCCESS.value:
            return LOGIN_SUCCESS.format(**kwargs["kwargs"])
        case SignalTelegramEnum.LOGIN_FAILED.value:
            return LOGIN_FAILED.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SESSION_FAILED.value:
            return SESSION_FAILED.format(**kwargs["kwargs"])

        case SignalTelegramEnum.BUY_SUCCESS.value:
            return BUY_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_REQUEST_SUCCESS.value:
            return BUY_REQUEST_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_FAILED.value:
            return BUY_FAILED_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_REQUEST_FAILED.value:
            return BUY_REQUEST_FAILED_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_FAILED_UPDATE.value:
            return BUY_FAILED_UPDATE.format(**kwargs["kwargs"])

        case SignalTelegramEnum.BUY_ORDER_DETAIL.value:
            return BUY_ORDER_DETAIL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_UPDATE_DETAIL.value:
            return BUY_UPDATE_DETAIL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_CANCEL_DETAIL.value:
            return BUY_CANCEL_DETAIL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_MATCHED_DETAIL.value:
            return BUY_MATCHED_DETAIL.format(**kwargs["kwargs"])
        
        case SignalTelegramEnum.BUY_ORDER_OVERRAL.value:
            return BUY_ORDER_OVERRAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_UPDATE_OVERRAL.value:
            return BUY_UPDATE_OVERRAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_CANCEL_OVERRAL.value:
            return BUY_CANCEL_OVERRAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.BUY_MATCHED_OVERRAL.value:
            return BUY_MATCHED_OVERRAL.format(**kwargs["kwargs"])

        case SignalTelegramEnum.SELL_SUCCESS.value:
            return SELL_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SELL_REQUEST_SUCCESS.value:
            return SELL_REQUEST_SIGNAL.format(**kwargs["kwargs"])       
        case SignalTelegramEnum.SELL_FAILED.value:
            return SELL_FAILED_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SELL_REQUEST_FAILED.value:
            return SELL_REQUEST_FAILED_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.TAKE_PROFIT_FAILED.value:
            return TAKE_PROFIT_FAILED_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SELL_FAILED_UPDATE.value:
            return SELL_FAILED_UPDATE.format(**kwargs["kwargs"])
              
        case SignalTelegramEnum.SELL_ORDER_OVERRAL.value:
            return SELL_ORDER_OVERRAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SELL_UPDATE_OVERRAL.value:
            return SELL_UPDATE_OVERRAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SELL_CANCEL_OVERRAL.value:
            return SELL_CANCEL_OVERRAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SELL_MATCHED_OVERRAL.value:
            return SELL_MATCHED_OVERRAL.format(**kwargs["kwargs"])
        
        case SignalTelegramEnum.SELL_ORDER_DETAIL.value:
            return SELL_ORDER_DETAIL.format(**kwargs["kwargs"]) 
        case SignalTelegramEnum.SELL_UPDATE_DETAIL.value:
            return SELL_UPDATE_DETAIL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SELL_CANCEL_DETAIL.value:
            return SELL_CANCEL_DETAIL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.SELL_MATCHED_DETAIL.value:
            return SELL_MATCHED_DETAIL.format(**kwargs["kwargs"])

        case SignalTelegramEnum.STOPLOSS.value:
            return STOPLOSS_SIGNAL.format(**kwargs["kwargs"])
        case SignalTelegramEnum.TAKEPROFIT.value:
            return TAKEPROFIT_SIGNAL.format(**kwargs["kwargs"])

        case _:
            return DEFAULT_MESSAGE



# def send_message_telegram(user: User, message_type: MessageTypeEnum, message: str, timeout_per_request=3, max_duration=15) -> None:
            
#     # webhook_url = 'https://discord.com/api/webhooks/1377123602570285147/Z1A-20yyLW5HLeXGcC3MUDYPWv8_uDv_Sd59A-l8C1h0DBGRPzeYPyqzxtAndnpJ-9LQ'
#     webhook_url = user.telegram_bot_token
#     if message_type == MessageTypeEnum.ACT:
#         if not user.telegram_bot_token_atc or not user.telegram_channel_id_atc:
#             print("❌ Thiếu token hoặc channel ID ATC — không gửi tin nhắn.")
#             return  # Thoát nếu thiếu thông tin
        
#         # webhook_url = 'https://discord.com/api/webhooks/1377464762421481542/llZDUX33gS1lDHyUYlvOaILDvrTbwRo3Tt7HtvCbHsye3VN4wnOaO19m4VEnQJ5jEqrh'
#         webhook_url = user.telegram_bot_token_atc

#     json_data = {
#         "content": message
#     }

#     start_time = time.time()

#     while time.time() - start_time < max_duration:
#         try:
#             response = requests.post(url=webhook_url, json=json_data, timeout=timeout_per_request)

#             if response.status_code in (200, 204):
#                 print("📩 Gửi tin nhắn Discord thành công!")
#                 return
            
#             print(f"⚠️ Lỗi HTTP {response.status_code}: {response.text}")

#         except requests.RequestException as error:
#             print(f"🚨 Lỗi mạng: {error}")

#         if time.time() - start_time + 2 < max_duration:
#             print("🔄 Thử lại sau 2 giây...")
#             time.sleep(2)
#         else:
#             break

#     print("❌ Hết thời gian! Bỏ qua tin nhắn.")

DISCORD_MAX_CONTENT_LEN = 1950
DISCORD_MIN_SPACING_SEC = 0.25
DISCORD_MAX_RETRY_AFTER_SEC = 65.0
DISCORD_QUEUE_MAXSIZE = 500
_PERMANENT_HTTP_ERRORS = {400, 401, 403, 404, 405}

_dispatcher_lock = threading.Lock()
_dispatchers = {}           # {(pid, webhook_url): _WebhookDispatcher}
_local_next_ts = {}         # {webhook_url: float}
_local_next_ts_lock = threading.Lock()
_redis_unavailable_until = 0.0
_atexit_registered = False


def _get_redis_client():
    """Trả về Redis client dùng chung để đồng bộ rate limit giữa các Celery worker (có circuit breaker 30s nếu mất Redis)."""
    global _redis_unavailable_until
    if time.time() < _redis_unavailable_until:
        return None
    try:
        import redis
        return redis.StrictRedis.from_url(
            'redis://redis:6379/0',
            socket_connect_timeout=1,
            socket_timeout=1,
            decode_responses=True,
        )
    except Exception:
        _redis_unavailable_until = time.time() + 30.0
        return None


def _rl_redis_key(webhook_url: str) -> str:
    digest = hashlib.sha1(webhook_url.encode('utf-8')).hexdigest()[:16]
    return f"discord:rl:{digest}"


def _get_webhook_next_ts(webhook_url: str) -> float:
    global _redis_unavailable_until
    with _local_next_ts_lock:
        next_ts = _local_next_ts.get(webhook_url, 0.0)
    r = _get_redis_client()
    if r is not None:
        try:
            raw = r.get(_rl_redis_key(webhook_url))
            if raw:
                next_ts = max(next_ts, float(raw))
        except Exception:
            _redis_unavailable_until = time.time() + 30.0
    return next_ts


def _set_webhook_next_ts(webhook_url: str, next_ts: float) -> None:
    global _redis_unavailable_until
    with _local_next_ts_lock:
        prev = _local_next_ts.get(webhook_url, 0.0)
        if next_ts > prev:
            _local_next_ts[webhook_url] = next_ts
    r = _get_redis_client()
    if r is not None:
        try:
            ttl = max(5, int(next_ts - time.time()) + 5)
            r.set(_rl_redis_key(webhook_url), f"{next_ts:.3f}", ex=ttl)
        except Exception:
            _redis_unavailable_until = time.time() + 30.0


def _split_discord_message(message: str, max_len: int = DISCORD_MAX_CONTENT_LEN) -> list:
    """Tự động chia nhỏ tin nhắn vượt quá giới hạn 2000 ký tự của Discord theo ranh giới dòng."""
    if message is None:
        return []
    text = str(message).strip()
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    chunks = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > max_len:
            if current:
                chunks.append(current.rstrip('\n'))
                current = ""
            for i in range(0, len(line), max_len):
                part = line[i:i + max_len].rstrip('\n')
                if part:
                    chunks.append(part)
        elif len(current) + len(line) > max_len:
            if current:
                chunks.append(current.rstrip('\n'))
            current = line
        else:
            current += line
    if current.strip():
        chunks.append(current.rstrip('\n'))
    return chunks


def _extract_retry_after(response, default: float = 2.0) -> float:
    """Lấy thời gian chờ chính xác khi Discord trả HTTP 429 (JSON retry_after -> Header Retry-After / Reset-After)."""
    retry_after = None
    try:
        err_data = response.json()
        if isinstance(err_data, dict) and err_data.get("retry_after") is not None:
            retry_after = float(err_data["retry_after"])
    except Exception:
        pass
    if retry_after is None:
        for hdr in ("Retry-After", "X-RateLimit-Reset-After"):
            val = response.headers.get(hdr) if hasattr(response, "headers") and response.headers else None
            if val is not None:
                try:
                    retry_after = float(val)
                    break
                except (TypeError, ValueError):
                    pass
    if retry_after is None:
        retry_after = default
    # Một số phiên bản cũ trả ms (> 1000)
    if retry_after > 1000:
        retry_after = retry_after / 1000.0
    return max(0.2, min(retry_after, DISCORD_MAX_RETRY_AFTER_SEC))


def _update_pacing_from_headers(webhook_url: str, response) -> None:
    """Đọc header X-RateLimit-Remaining / X-RateLimit-Reset-After để giãn nhịp chủ động trước khi dính 429."""
    now = time.time()
    next_ts = now + DISCORD_MIN_SPACING_SEC
    headers = getattr(response, "headers", None) or {}
    try:
        remaining = headers.get("X-RateLimit-Remaining")
        reset_after = headers.get("X-RateLimit-Reset-After")
        if remaining is not None and int(float(remaining)) <= 0 and reset_after is not None:
            wait = max(0.0, min(float(reset_after), DISCORD_MAX_RETRY_AFTER_SEC))
            next_ts = max(next_ts, now + wait + 0.1)
    except (TypeError, ValueError):
        pass
    _set_webhook_next_ts(webhook_url, next_ts)


def _send_webhook_chunk(
    session,
    webhook_url: str,
    content: str,
    timeout_per_request: float = 5.0,
    max_retries: int = 5,
) -> bool:
    """Gửi 1 chunk tin nhắn tới Discord Webhook với cơ chế retry thông minh:
    - Chờ hết cooldown rate-limit (nếu có) trước khi gửi.
    - HTTP 200/204: cập nhật nhịp chủ động theo X-RateLimit-Remaining.
    - HTTP 429: cập nhật cooldown chung (cả Redis), đợi đúng retry_after rồi thử lại (không bỏ rơi tin).
    - HTTP 400/401/403/404/405: dừng ngay, không retry vô ích.
    - HTTP 5xx / Timeout / Lỗi mạng: retry theo exponential backoff (1s -> 2s -> 4s).
    """
    payload = {"content": content}
    for attempt in range(1, max_retries + 1):
        # 1. Giãn nhịp chủ động theo cooldown hiện tại của webhook
        wait_before = _get_webhook_next_ts(webhook_url) - time.time()
        if wait_before > 0:
            time.sleep(min(wait_before, DISCORD_MAX_RETRY_AFTER_SEC))

        try:
            response = session.post(
                url=webhook_url,
                json=payload,
                timeout=timeout_per_request,
            )

            if response.status_code in (200, 204):
                _update_pacing_from_headers(webhook_url, response)
                return True

            if response.status_code == 429:
                retry_after = _extract_retry_after(response, default=2.0)
                wait_sec = retry_after + 0.15
                _set_webhook_next_ts(webhook_url, time.time() + wait_sec)
                logger.warning(
                    "[Discord] HTTP 429 Rate Limit (lần %s/%s). Đợi %.2fs rồi gửi lại...",
                    attempt, max_retries, wait_sec,
                )
                if attempt < max_retries:
                    time.sleep(wait_sec)
                    continue
                return False

            if response.status_code in _PERMANENT_HTTP_ERRORS:
                err_text = getattr(response, "text", "")[:200]
                logger.error(
                    "[Discord] Lỗi vĩnh viễn HTTP %s (không retry): %s",
                    response.status_code, err_text,
                )
                return False

            # Lỗi tạm thời 5xx hoặc mã lạ -> exponential backoff
            err_text = getattr(response, "text", "")[:200]
            logger.warning(
                "[Discord] Lỗi tạm thời HTTP %s (lần %s/%s): %s",
                response.status_code, attempt, max_retries, err_text,
            )

        except requests.Timeout:
            logger.warning("[Discord] Timeout lần %s/%s.", attempt, max_retries)
        except requests.RequestException as error:
            logger.warning("[Discord] Lỗi mạng/kết nối lần %s/%s: %s", attempt, max_retries, error)

        if attempt < max_retries:
            backoff = min(2 ** (attempt - 1), 8)
            time.sleep(backoff)

    logger.error("[Discord] Thất bại sau %s lần thử, bỏ qua tin nhắn.", max_retries)
    return False


class _WebhookDispatcher:
    """Hàng đợi nền riêng cho từng webhook URL (tách biệt kênh OVERALL và kênh ACT, không chặn luồng đặt lệnh)."""

    def __init__(self, webhook_url: str):
        self.webhook_url = webhook_url
        self._queue = queue.Queue(maxsize=DISCORD_QUEUE_MAXSIZE)
        self._session = requests.Session()
        self._thread = threading.Thread(
            target=self._run,
            name=f"discord-sender-{_rl_redis_key(webhook_url)[-6:]}",
            daemon=True,
        )
        self._thread.start()

    def enqueue(self, content: str, timeout_per_request: float = 5.0) -> bool:
        try:
            self._queue.put_nowait((content, timeout_per_request))
            return True
        except queue.Full:
            # Nếu hàng đợi đầy (Discord sập lâu), bỏ tin cũ nhất để ưu tiên tin mới nhất
            try:
                self._queue.get_nowait()
                self._queue.task_done()
                self._queue.put_nowait((content, timeout_per_request))
                logger.warning("[Discord] Hàng đợi đầy (%s tin), đã bỏ tin cũ nhất để giữ tin mới.", DISCORD_QUEUE_MAXSIZE)
                return True
            except Exception:
                logger.error("[Discord] Hàng đợi đầy, không thể thêm tin nhắn.")
                return False

    def flush(self, timeout: float = 3.0) -> None:
        deadline = time.time() + timeout
        while not self._queue.empty() and time.time() < deadline:
            time.sleep(0.05)

    def _run(self) -> None:
        while True:
            content, timeout_per_request = self._queue.get()
            try:
                _send_webhook_chunk(
                    session=self._session,
                    webhook_url=self.webhook_url,
                    content=content,
                    timeout_per_request=timeout_per_request,
                )
            except Exception as e:
                logger.error("[Discord] Ngoại lệ trong luồng gửi nền: %s", e)
            finally:
                self._queue.task_done()


def _flush_all_dispatchers():
    with _dispatcher_lock:
        current_dispatchers = list(_dispatchers.values())
    for d in current_dispatchers:
        try:
            d.flush(timeout=2.0)
        except Exception:
            pass


def _get_dispatcher(webhook_url: str) -> _WebhookDispatcher:
    global _atexit_registered
    pid = os.getpid()
    key = (pid, webhook_url)
    with _dispatcher_lock:
        dispatcher = _dispatchers.get(key)
        if dispatcher is None or not dispatcher._thread.is_alive():
            dispatcher = _WebhookDispatcher(webhook_url)
            _dispatchers[key] = dispatcher
        if not _atexit_registered:
            atexit.register(_flush_all_dispatchers)
            _atexit_registered = True
        return dispatcher


def send_message_telegram(
    user: User,
    message_type: MessageTypeEnum,
    message: str,
    timeout_per_request=5,
    max_duration=10,
    async_send=True,
) -> None:
    """
    Gửi tin nhắn Discord Webhook tối ưu:
    - Tách hàng đợi nền riêng cho từng webhook (OVERALL và ACT không chặn lẫn nhau và không làm chậm luồng đặt lệnh).
    - Tự động chia nhỏ tin > 1950 ký tự để tránh lỗi HTTP 400.
    - Giãn nhịp chủ động theo X-RateLimit-Remaining + đồng bộ cooldown 429 qua Redis giữa các worker.
    - Không retry vô ích với lỗi vĩnh viễn 4xx; retry đầy đủ cho 429 và lỗi tạm thời 5xx/mạng.
    """
    try:
        # Xác định webhook URL
        webhook_url = getattr(user, "telegram_bot_token", None)
        if message_type == MessageTypeEnum.ACT:
            if not getattr(user, "telegram_bot_token_atc", None) or not getattr(user, "telegram_channel_id_atc", None):
                logger.warning("❌ Thiếu token hoặc channel ID ATC — không gửi tin nhắn.")
                return
            webhook_url = user.telegram_bot_token_atc

        if not webhook_url:
            logger.warning("❌ Không tìm thấy webhook_url — bỏ qua gửi tin nhắn.")
            return

        chunks = _split_discord_message(message)
        if not chunks:
            return

        if async_send:
            dispatcher = _get_dispatcher(webhook_url)
            for chunk in chunks:
                dispatcher.enqueue(chunk, timeout_per_request=timeout_per_request)
        else:
            with requests.Session() as session:
                for chunk in chunks:
                    _send_webhook_chunk(
                        session=session,
                        webhook_url=webhook_url,
                        content=chunk,
                        timeout_per_request=timeout_per_request,
                    )

    except Exception as e:
        # Bắt mọi lỗi bất ngờ, không cho treo luồng chính
        logger.error("[Error] send_message_telegram gặp lỗi nghiêm trọng: %s", e)

def send_message(user: User, message_type: MessageTypeEnum, type: SignalTelegramEnum, **kwargs):
    message = define_message(type, kwargs=kwargs)
    send_message_telegram(user=user, message_type=message_type, message=message)
