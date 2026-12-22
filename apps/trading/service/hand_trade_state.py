"""Quản lý trạng thái phiên mua/bán tay (session token & cờ dừng tức thời) qua Redis.

Mục tiêu:
- Truyền tín hiệu dừng từ API (`POST /request-stoptrade`) sang luồng `process_buy_request` /
  `process_sell_request` trong `celery-worker` tức thì (< 1ms) mà không phụ thuộc `active_trading_threads`.
- Phân biệt rạch ròi giữa phiên mua/bán cũ và phiên mới khi người dùng bấm Ngừng rồi bấm Mua/Bán lại ngay,
  tránh 2 luồng chạy song song hoặc `finally` của luồng cũ ghi đè cờ `is_buy_hand`/`is_trading` của luồng mới.
- Có fallback thread-safe trong memory (kèm circuit breaker 30s) nếu Redis tạm thời không khả dụng.
"""
import logging
import os
import threading
import time
import uuid

logger = logging.getLogger(__name__)

HAND_SESSION_TTL_SECONDS = 3 * 3600  # 3 giờ (lớn hơn timeout tối đa 2 giờ chờ chart)
STOPPED_SENTINEL = "STOPPED"

_local_lock = threading.Lock()
_local_sessions = {}  # {redis_key: (expire_ts, value)}
_redis_unavailable_until = 0.0
_redis_client_lock = threading.Lock()
_redis_client_by_pid = {}  # {pid: redis.StrictRedis}


def _session_key(user_id, symbol: str, side: str) -> str:
    sym = str(symbol or "").strip().upper()
    s = str(side or "").strip().upper()
    return f"trading:hand_session:{s}:{user_id}:{sym}"


def _get_redis():
    """Trả về Redis client dùng chung ConnectionPool theo PID (an toàn cho Celery prefork & đa luồng)."""
    global _redis_unavailable_until
    if time.time() < _redis_unavailable_until:
        return None
    pid = os.getpid()
    client = _redis_client_by_pid.get(pid)
    if client is not None:
        return client
    with _redis_client_lock:
        client = _redis_client_by_pid.get(pid)
        if client is not None:
            return client
        try:
            import redis
            pool = redis.ConnectionPool.from_url(
                "redis://redis:6379/0",
                max_connections=32,
                socket_connect_timeout=1,
                socket_timeout=1,
                decode_responses=True,
            )
            client = redis.StrictRedis(connection_pool=pool)
            _redis_client_by_pid[pid] = client
            return client
        except Exception:
            _redis_unavailable_until = time.time() + 30.0
            return None


def _read_key(key: str):
    global _redis_unavailable_until
    r = _get_redis()
    if r is not None:
        try:
            val = r.get(key)
            if val is None:
                # Redis khỏe mạnh xác nhận key không tồn tại -> dọn bản cache cũ trong RAM (nếu có)
                with _local_lock:
                    _local_sessions.pop(key, None)
            return val
        except Exception:
            _redis_unavailable_until = time.time() + 30.0

    now = time.time()
    with _local_lock:
        entry = _local_sessions.get(key)
        if not entry:
            return None
        exp, val = entry
        if exp <= now:
            _local_sessions.pop(key, None)
            return None
        return val


def _write_key(key: str, value: str, ttl: int = HAND_SESSION_TTL_SECONDS) -> None:
    global _redis_unavailable_until
    now = time.time()
    with _local_lock:
        _local_sessions[key] = (now + ttl, value)

    r = _get_redis()
    if r is not None:
        try:
            r.set(key, value, ex=ttl)
        except Exception:
            _redis_unavailable_until = time.time() + 30.0


def _delete_key(key: str) -> None:
    global _redis_unavailable_until
    with _local_lock:
        _local_sessions.pop(key, None)

    r = _get_redis()
    if r is not None:
        try:
            r.delete(key)
        except Exception:
            _redis_unavailable_until = time.time() + 30.0


def start_hand_trade_session(user_id, symbol: str, side: str) -> str:
    """Khởi tạo 1 phiên mua/bán tay mới khi Frontend bấm Yêu cầu mua/bán."""
    token = f"{int(time.time() * 1000)}:{uuid.uuid4().hex[:8]}"
    key = _session_key(user_id, symbol, side)
    _write_key(key, token)
    return token


def attach_hand_trade_session(user_id, symbol: str, side: str, db_flag_active: bool = True):
    """Gắn luồng `process_buy_request` / `process_sell_request` vào phiên đang mở.

    - Nếu phiên đã bị đánh dấu `STOPPED` trước khi luồng kịp chạy -> trả về `None` (dừng ngay!).
    - Nếu đã có `token` từ `request_buy`/`request_sell` -> trả về đúng `token` đó.
    - Nếu chưa có key trong Redis (vd gọi trực tiếp hoặc Redis vừa restart):
      - Nếu `db_flag_active` là True -> tạo token mới và trả về.
      - Nếu `db_flag_active` là False -> trả về `None`.
    """
    key = _session_key(user_id, symbol, side)
    current = _read_key(key)
    if current == STOPPED_SENTINEL:
        return None
    if current:
        return current
    if not db_flag_active:
        return None
    return start_hand_trade_session(user_id, symbol, side)


def stop_hand_trade_session(user_id, symbol: str, side: str = None) -> None:
    """Đánh dấu dừng ngay lập tức phiên mua/bán tay của mã `symbol`."""
    if not symbol:
        return
    sides = (side,) if side in ("B", "S") else ("B", "S")
    for s in sides:
        _write_key(_session_key(user_id, symbol, s), STOPPED_SENTINEL)


def is_hand_trade_session_active(user_id, symbol: str, side: str, expected_token: str = None) -> bool:
    """Kiểm tra phiên mua/bán tay còn hợp lệ để tiếp tục chạy không."""
    if expected_token is None:
        return False
    current = _read_key(_session_key(user_id, symbol, side))
    if current == STOPPED_SENTINEL:
        return False
    if current is not None and current != expected_token:
        # Đã có phiên mua/bán mới hơn ghi đè -> luồng cũ phải dừng ngay
        return False
    return True


def has_active_hand_trade_session(user_id, symbol: str) -> bool:
    """Kiểm tra nhanh xem mã `symbol` có đang chạy phiên mua tay (B) hoặc bán tay (S) nào không."""
    if not symbol:
        return False
    for side in ("B", "S"):
        val = _read_key(_session_key(user_id, symbol, side))
        if val and val != STOPPED_SENTINEL:
            return True
    return False


TAKE_PROFIT_TTL_SECONDS = 2 * 3600  # 2 giờ (vòng chờ chốt lãi tối đa 1 giờ + thời gian rải/sửa lệnh)


def _take_profit_key(user_id, symbol: str) -> str:
    sym = str(symbol or "").strip().upper()
    return f"trading:take_profit_active:{user_id}:{sym}"


def start_take_profit_session(user_id, symbol: str) -> str:
    """Đánh dấu mã đang chạy kiểm tra chart hành động chốt lãi để hiển thị trong danh sách đang hoạt động."""
    token = f"{int(time.time() * 1000)}:{uuid.uuid4().hex[:8]}"
    if symbol:
        _write_key(_take_profit_key(user_id, symbol), token, ttl=TAKE_PROFIT_TTL_SECONDS)
    return token


def clear_take_profit_session(user_id, symbol: str, expected_token: str = None) -> None:
    """Xóa cờ đang chạy chốt lãi khi tiến trình chốt lãi kết thúc."""
    if not symbol:
        return
    key = _take_profit_key(user_id, symbol)
    if expected_token is not None:
        current = _read_key(key)
        if current is not None and current != expected_token:
            return
    _delete_key(key)


def has_active_take_profit_session(user_id, symbol: str) -> bool:
    """Kiểm tra mã có đang chạy kiểm tra chart hành động chốt lãi không."""
    if not symbol:
        return False
    return bool(_read_key(_take_profit_key(user_id, symbol)))


def is_take_profit_session_active(user_id, symbol: str, expected_token: str = None) -> bool:
    """Kiểm tra phiên theo dõi chốt lãi hiện tại còn hợp lệ hay đã bị reset/ghi đè."""
    if not symbol or not expected_token:
        return False
    current = _read_key(_take_profit_key(user_id, symbol))
    return current == expected_token


def reset_all_user_trading_states(user_id, symbols=None) -> dict:
    """Dọn sạch toàn bộ trạng thái phiên giao dịch trên Redis (và RAM fallback) cho `user_id` khi Reset/Restart bot:
    1. Đánh dấu STOPPED cho mọi phiên mua/bán tay đang chạy (`trading:hand_session:B/S:<uid>:*`) để luồng worker dừng ngay.
    2. Xóa mọi phiên theo dõi chốt lãi (`trading:take_profit_active:<uid>:*`) để vòng chờ chốt lãi dừng & không dính danh sách hoạt động.
    3. Xóa khóa chống chồng lượt quét (`trading:scan_lock:<uid>`) để lượt quét mới chạy được ngay lập tức.
    """
    global _redis_unavailable_until
    clean_syms = list(dict.fromkeys(str(s).strip().upper() for s in (symbols or []) if s))
    hand_keys_to_stop = set()
    tp_keys_to_delete = set()
    scan_key = _scan_lock_key(user_id)

    for sym in clean_syms:
        tp_keys_to_delete.add(_take_profit_key(user_id, sym))

    r = _get_redis()
    if r is not None:
        try:
            for k in r.scan_iter(match=f"trading:hand_session:*:{user_id}:*"):
                hand_keys_to_stop.add(k)
            for k in r.scan_iter(match=f"trading:take_profit_active:{user_id}:*"):
                tp_keys_to_delete.add(k)

            # Kiểm tra thêm các mã truyền vào (phòng trường hợp cần đánh dấu dừng tường minh)
            if clean_syms:
                sym_hand_keys = []
                for sym in clean_syms:
                    sym_hand_keys.append(_session_key(user_id, sym, "B"))
                    sym_hand_keys.append(_session_key(user_id, sym, "S"))
                vals = r.mget(sym_hand_keys)
                for k, v in zip(sym_hand_keys, vals):
                    if v and v != STOPPED_SENTINEL:
                        hand_keys_to_stop.add(k)

            pipe = r.pipeline()
            for k in hand_keys_to_stop:
                pipe.set(k, STOPPED_SENTINEL, ex=HAND_SESSION_TTL_SECONDS)
            keys_to_del = list(tp_keys_to_delete) + [scan_key]
            if keys_to_del:
                pipe.delete(*keys_to_del)
            pipe.execute()
        except Exception as e:
            logger.warning("reset_all_user_trading_states Redis lỗi cho user %s: %s", user_id, e)
            _redis_unavailable_until = time.time() + 30.0

    # Đồng bộ luôn bộ nhớ cục bộ _local_sessions
    now = time.time()
    hand_prefix_b = f"trading:hand_session:B:{user_id}:"
    hand_prefix_s = f"trading:hand_session:S:{user_id}:"
    tp_prefix = f"trading:take_profit_active:{user_id}:"
    with _local_lock:
        for k, entry in list(_local_sessions.items()):
            if k.startswith(hand_prefix_b) or k.startswith(hand_prefix_s):
                if entry and entry[1] != STOPPED_SENTINEL:
                    hand_keys_to_stop.add(k)
            elif k.startswith(tp_prefix):
                tp_keys_to_delete.add(k)
        for k in hand_keys_to_stop:
            _local_sessions[k] = (now + HAND_SESSION_TTL_SECONDS, STOPPED_SENTINEL)
        for k in tp_keys_to_delete:
            _local_sessions.pop(k, None)
        _local_sessions.pop(scan_key, None)

    return {
        "stopped_hand_sessions": len(hand_keys_to_stop),
        "cleared_take_profit_sessions": len(tp_keys_to_delete),
        "cleared_scan_lock": True,
    }


def get_active_session_symbols(user_id, symbols) -> set:
    """Lấy tập hợp các mã (UPPER) đang có phiên mua tay, bán tay hoặc chốt lãi chỉ bằng 1 lệnh Redis MGET.

    Giảm từ ~546 kết nối Redis lẻ xuống 1 round-trip duy nhất cho toàn bộ danh sách 90 mã.
    """
    global _redis_unavailable_until
    clean_syms = list(dict.fromkeys(str(s).strip().upper() for s in (symbols or []) if s))
    if not clean_syms:
        return set()

    keys = []
    key_meta = []  # [(sym, is_hand)]
    for sym in clean_syms:
        keys.append(_session_key(user_id, sym, "B"))
        key_meta.append((sym, True))
        keys.append(_session_key(user_id, sym, "S"))
        key_meta.append((sym, True))
        keys.append(_take_profit_key(user_id, sym))
        key_meta.append((sym, False))

    values = None
    r = _get_redis()
    if r is not None:
        try:
            values = r.mget(keys)
        except Exception:
            _redis_unavailable_until = time.time() + 30.0
            values = None

    active = set()
    if values is not None and len(values) == len(keys):
        for (sym, is_hand), val in zip(key_meta, values):
            if val is not None:
                if (not is_hand and bool(val)) or (is_hand and val != STOPPED_SENTINEL):
                    active.add(sym)
        return active

    # Fallback kiểm tra _local_sessions chỉ khi Redis không khả dụng
    now = time.time()
    with _local_lock:
        for key, (sym, is_hand) in zip(keys, key_meta):
            if sym in active:
                continue
            entry = _local_sessions.get(key)
            if not entry:
                continue
            exp, val = entry
            if exp <= now:
                _local_sessions.pop(key, None)
                continue
            if (not is_hand and bool(val)) or (is_hand and val and val != STOPPED_SENTINEL):
                active.add(sym)

    return active


SCAN_LOCK_DEFAULT_TTL = 180  # 180s: tự nhả ngay khi pha quét xong (~10-20s), đủ dài để không hết hạn sớm ở giây 55 gây chạy chồng lượt


def _scan_lock_key(user_id) -> str:
    return f"trading:scan_lock:{user_id}"


def acquire_trading_scan_lock(user_id, ttl_seconds: int = SCAN_LOCK_DEFAULT_TTL):
    """Chiếm khóa chống chồng chéo lượt quét cho `user_id` (atomic NX trên Redis, fallback memory).

    - Trả về `token` (str) nếu chiếm khóa thành công -> được phép bắt đầu lượt quét mới.
    - Trả về `None` nếu lượt quét trước của user này vẫn chưa xong -> bỏ qua lượt mới để tránh chạy đè.
    """
    global _redis_unavailable_until
    key = _scan_lock_key(user_id)
    token = f"{int(time.time() * 1000)}:{uuid.uuid4().hex[:8]}"

    r = _get_redis()
    if r is not None:
        try:
            ok = r.set(key, token, nx=True, ex=ttl_seconds)
            return token if ok else None
        except Exception:
            _redis_unavailable_until = time.time() + 30.0

    now = time.time()
    with _local_lock:
        entry = _local_sessions.get(key)
        if entry and entry[0] > now:
            return None
        _local_sessions[key] = (now + ttl_seconds, token)
        return token


def is_trading_scan_locked(user_id) -> bool:
    """Kiểm tra nhanh xem user có đang chạy pha quét cổ phiếu chưa kết thúc hay không."""
    return bool(_read_key(_scan_lock_key(user_id)))


def release_trading_scan_lock(user_id, token: str) -> None:
    """Nhả khóa lượt quét đúng token (chỉ xóa nếu khóa vẫn thuộc về lượt chạy này)."""
    global _redis_unavailable_until
    if not token:
        return
    key = _scan_lock_key(user_id)

    r = _get_redis()
    if r is not None:
        try:
            current = r.get(key)
            if current == token:
                r.delete(key)
        except Exception:
            _redis_unavailable_until = time.time() + 30.0

    with _local_lock:
        entry = _local_sessions.get(key)
        if entry and entry[1] == token:
            _local_sessions.pop(key, None)


def should_cleanup_hand_trade_session(user_id, symbol: str, side: str, expected_token: str) -> bool:
    """Kiểm tra trong block `finally`: chỉ được reset DB (`is_buy_hand`/`is_trading`) nếu chưa có phiên mới ghi đè.

    - Trả về True nếu key vẫn là `expected_token`, hoặc `STOPPED`, hoặc rỗng.
    - Trả về False nếu đã có một `token` KHÁC đang chạy (người dùng bấm Ngừng rồi bấm Mua/Bán lại ngay).
    """
    if not expected_token:
        return False
    key = _session_key(user_id, symbol, side)
    current = _read_key(key)
    if current is None or current == STOPPED_SENTINEL:
        return True
    if current == expected_token:
        _delete_key(key)
        return True
    # Đang có 1 phiên mới khác token -> KHÔNG được dọn đè lên phiên mới!
    return False

