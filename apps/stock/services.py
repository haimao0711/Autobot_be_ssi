from common.errors.messages import ErrorMessages

from apps.configuration.candle.enums import CandleEnum

from django.db import models

from apps.trading.enum.enums import ChartType

from .serializers import StockSerializer
from .models import Stock, StockW1, StockD1, StockH1, StockM15, StockM5, StockM1
from .enums import (DataParamsTimeEnums, DayOfWeekEnum, DownloadCoefficientExistEnum,
                    DownloadCoefficientMondayExistEnum, DownloadCoefficientMondayNewEnum,
                    DownloadCoefficientNewEnum, DownloadCoefficientWeekendNewEnum, DownloadCoefficientWeekendExistEnum, DownloadStatusEnum,
                    SecondTimeEnums)
from django.db.models import OuterRef, Subquery, F
from datetime import datetime
from http.cookiejar import DefaultCookiePolicy
import pytz
import concurrent.futures
import threading
import requests
from requests.adapters import HTTPAdapter
import pandas as pd
import time


_HTTP_THREAD_LOCAL = threading.local()
# Giới hạn số request W1 (3000 ngày D1) gọi song song để tránh burst mạnh vào API biểu đồ
_W1_DOWNLOAD_SEMAPHORE = threading.Semaphore(6)

API_VNDIRECT_DCHART = "https://dchart-api.vndirect.com.vn/dchart/history"
API_VPS_HIST_DCHART = "https://histdatafeed.vps.com.vn/tradingview/history"
API_VPS_BULK_STOCK = "https://bgapidatafeed.vps.com.vn/getliststockdata"

_VNDIRECT_CB_COOLDOWN_SEC = 90.0
_VNDIRECT_CB_THRESHOLD = 2
_VNDIRECT_CB_REDIS_KEY = "vndirect:dchart:cb_until"
_vndirect_cb_lock = threading.Lock()
_vndirect_cb_until = 0.0
_vndirect_cb_failures = 0
_vndirect_cb_last_redis_check = 0.0


def _get_cb_redis():
    try:
        from apps.trading.service.hand_trade_state import _get_redis
        return _get_redis()
    except Exception:
        return None


def _is_vndirect_circuit_open() -> bool:
    """Kiểm tra VNDirect dchart có đang trong thời gian tạm nghỉ (Circuit Breaker 90s) hay không."""
    global _vndirect_cb_until, _vndirect_cb_last_redis_check
    now = time.time()
    if now < _vndirect_cb_until:
        return True
    # Đồng bộ trạng thái Circuit Breaker giữa celery-worker-1 và celery-worker-2 qua Redis (mỗi 3s)
    if now - _vndirect_cb_last_redis_check >= 3.0:
        with _vndirect_cb_lock:
            if now - _vndirect_cb_last_redis_check >= 3.0:
                _vndirect_cb_last_redis_check = now
                r = _get_cb_redis()
                if r is not None:
                    try:
                        raw = r.get(_VNDIRECT_CB_REDIS_KEY)
                        if raw:
                            remote_until = float(raw)
                            if remote_until > _vndirect_cb_until:
                                _vndirect_cb_until = remote_until
                    except Exception:
                        pass
    return time.time() < _vndirect_cb_until


def _record_vndirect_success() -> None:
    global _vndirect_cb_failures
    if _vndirect_cb_failures:
        with _vndirect_cb_lock:
            _vndirect_cb_failures = 0


def _record_vndirect_failure(reason: str, immediate: bool = False) -> None:
    """Ghi nhận lỗi kết nối/siết IP từ VNDirect; bật Circuit Breaker 90s để IP VPS hạ nhiệt & chuyển sang VPS."""
    global _vndirect_cb_until, _vndirect_cb_failures
    tripped = False
    until_ts = 0.0
    with _vndirect_cb_lock:
        _vndirect_cb_failures += 1
        now = time.time()
        if (immediate or _vndirect_cb_failures >= _VNDIRECT_CB_THRESHOLD) and now >= _vndirect_cb_until:
            until_ts = now + _VNDIRECT_CB_COOLDOWN_SEC
            _vndirect_cb_until = until_ts
            _vndirect_cb_failures = 0
            tripped = True
    if tripped:
        print(
            f"⚠️ VNDirect dchart tạm gián đoạn ({reason}) -> bật Circuit Breaker "
            f"{int(_VNDIRECT_CB_COOLDOWN_SEC)}s, tự động chuyển sang nguồn dự phòng VPS histdatafeed."
        )
        r = _get_cb_redis()
        if r is not None:
            try:
                r.set(_VNDIRECT_CB_REDIS_KEY, f"{until_ts:.3f}", ex=int(_VNDIRECT_CB_COOLDOWN_SEC) + 5)
            except Exception:
                pass


def _reset_vndirect_circuit_breaker() -> None:
    global _vndirect_cb_until, _vndirect_cb_failures, _vndirect_cb_last_redis_check
    with _vndirect_cb_lock:
        _vndirect_cb_until = 0.0
        _vndirect_cb_failures = 0
        _vndirect_cb_last_redis_check = 0.0


def _parse_udf_json_response(res):
    """Kiểm tra và parse phản hồi TradingView UDF JSON (`s='ok'`, `t` không rỗng). Trả về `(json_data, error_str)`."""
    if res.status_code != 200:
        return None, f"HTTP {res.status_code}"
    try:
        decoded_data = res.content.decode('utf-8')
        stripped = decoded_data.strip()
        if not stripped:
            return None, "empty body"
        if not (stripped.startswith('{') or stripped.startswith('[')):
            return None, f"non-json body: {stripped[:80]}"
        json_data = res.json()
        if not isinstance(json_data, dict):
            return None, "payload is not dict"
        status_val = json_data.get('s')
        if status_val != 'ok':
            return None, f"s={status_val}"
        t_list = json_data.get('t')
        if not isinstance(t_list, list) or len(t_list) == 0:
            return None, "empty 't'"
        return json_data, None
    except Exception as e:
        return None, f"parse_error: {type(e).__name__}: {e}"


def _fetch_chart_history_json(
    params: dict,
    headers: dict,
    connect_timeout: float = 3.0,
    read_timeout: float = 4.0,
    max_retries: int = 3,
    max_total_time: float = 12.0,
):
    """Tải nến lịch sử chuẩn TradingView UDF với cơ chế:
    - Tách connect_timeout (3s) và read_timeout để phát hiện drop TCP nhanh thay vì treo 10-21s.
    - Ưu tiên VNDirect khi khỏe mạnh; tự động fallback ngay sang VPS `histdatafeed.vps.com.vn`
      khi VNDirect bị ConnectTimeout / ConnectionError / 403 / 429 / 5xx hoặc đang trong Circuit Breaker 90s.
    """
    http_session = _get_http_session()
    start_time = time.time()
    last_error = "unknown"

    for attempt in range(max_retries):
        elapsed = time.time() - start_time
        if elapsed >= max_total_time:
            last_error = f"exceeded max_total_time ({max_total_time}s)"
            break

        cb_open = _is_vndirect_circuit_open()
        if cb_open:
            # Đang làm mát IP với VNDirect -> đi thẳng VPS; chỉ thử lại VNDirect ở lần cuối cùng nếu VPS cũng lỗi
            sources = [("vps", API_VPS_HIST_DCHART)]
            if attempt == max_retries - 1:
                sources.append(("vndirect", API_VNDIRECT_DCHART))
        else:
            sources = [("vndirect", API_VNDIRECT_DCHART), ("vps", API_VPS_HIST_DCHART)]

        for src_name, url in sources:
            remaining = max_total_time - (time.time() - start_time)
            if remaining <= 0.2:
                last_error = f"exceeded max_total_time ({max_total_time}s)"
                break

            c_to = min(float(connect_timeout), remaining)
            r_to = min(float(read_timeout), remaining)
            try:
                res = http_session.get(url, params=params, headers=headers, timeout=(c_to, r_to))
                json_data, parse_err = _parse_udf_json_response(res)
                if json_data is not None:
                    if src_name == "vndirect":
                        _record_vndirect_success()
                    return json_data, src_name, None

                last_error = f"{src_name}:{parse_err}"
                if src_name == "vndirect" and res.status_code in (403, 429, 500, 502, 503, 504):
                    _record_vndirect_failure(parse_err, immediate=res.status_code in (403, 429))
                # Nếu dữ liệu báo no_data từ nguồn chính vẫn cho fallback sang nguồn phụ kiểm tra tiếp
            except requests.exceptions.ConnectTimeout as e:
                last_error = f"{src_name}:ConnectTimeout"
                if src_name == "vndirect":
                    _record_vndirect_failure("ConnectTimeout", immediate=True)
            except requests.exceptions.ConnectionError as e:
                last_error = f"{src_name}:ConnectionError: {e}"
                if src_name == "vndirect":
                    _record_vndirect_failure("ConnectionError", immediate=True)
            except requests.exceptions.Timeout as e:
                last_error = f"{src_name}:ReadTimeout"
                if src_name == "vndirect":
                    _record_vndirect_failure("ReadTimeout", immediate=False)
            except requests.exceptions.RequestException as e:
                last_error = f"{src_name}:{type(e).__name__}: {e}"
                if src_name == "vndirect":
                    _record_vndirect_failure(type(e).__name__, immediate=False)

        if attempt < max_retries - 1 and (time.time() - start_time) < max_total_time:
            time.sleep(0.5)

    return None, None, last_error


def _build_pooled_session(pool_size: int = 10) -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    # Không lưu/chia sẻ cookie WAF F5 (Set-Cookie: TS017f7c88=...) giữa các request/luồng
    s.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    return s


def _get_http_session() -> requests.Session:
    """Mỗi thread dùng 1 requests.Session riêng (thread-safe, vẫn tái sử dụng keep-alive)."""
    session = getattr(_HTTP_THREAD_LOCAL, "session", None)
    if session is None:
        session = _build_pooled_session(10)
        _HTTP_THREAD_LOCAL.session = session
    return session


class DownloadService:

    @staticmethod
    def _convert_chart_type_to_data(chart_type, download_status):
        current_time = datetime.now()
        current_day = current_time.weekday()
        if current_day == DayOfWeekEnum.MONDAY.value and download_status == DownloadStatusEnum.NEW.value:
            match chart_type:
                case CandleEnum.W1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientMondayNewEnum.W1.value, DataParamsTimeEnums.W1.value
                case CandleEnum.D1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientMondayNewEnum.D1.value, DataParamsTimeEnums.D1.value
                case CandleEnum.H1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientMondayNewEnum.H1.value, DataParamsTimeEnums.H1.value
                case CandleEnum.M15:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientMondayNewEnum.M15.value, DataParamsTimeEnums.M15.value
                case CandleEnum.M5:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientMondayNewEnum.M5.value, DataParamsTimeEnums.M5.value
                case CandleEnum.M1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientMondayNewEnum.M1.value, DataParamsTimeEnums.M1.value
                case _:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientMondayNewEnum.M1.value, DataParamsTimeEnums.M1.value
            # DownloadCoefficientMondayNewEnum = DownloadCoefficientMondayEnum

        elif current_day == DayOfWeekEnum.MONDAY.value and download_status == DownloadStatusEnum.EXIST.value:
            match chart_type:
                case CandleEnum.W1:
                    return SecondTimeEnums.SECOND_IN_WEEK.value * DownloadCoefficientMondayExistEnum.W1.value, DataParamsTimeEnums.W1.value
                case CandleEnum.D1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientMondayExistEnum.D1.value, DataParamsTimeEnums.D1.value
                case CandleEnum.H1:
                    return SecondTimeEnums.SECOND_IN_HOUR.value * DownloadCoefficientMondayExistEnum.H1.value, DataParamsTimeEnums.H1.value
                case CandleEnum.M15:
                    return SecondTimeEnums.SECOND_IN_QUARTER_HOUR.value * DownloadCoefficientMondayExistEnum.M15.value, DataParamsTimeEnums.M15.value
                case CandleEnum.M5:
                    return SecondTimeEnums.SECOND_IN_FIVE_MINUTES.value * DownloadCoefficientMondayExistEnum.M5.value, DataParamsTimeEnums.M5.value
                case CandleEnum.M1:
                    return SecondTimeEnums.SECOND_IN_MINUTE.value * DownloadCoefficientMondayExistEnum.M1.value, DataParamsTimeEnums.M1.value
                case _:
                    return SecondTimeEnums.SECOND_IN_MINUTE.value * DownloadCoefficientMondayExistEnum.M1.value, DataParamsTimeEnums.M1.value

        elif (current_day == DayOfWeekEnum.SATURDAY.value or current_day == DayOfWeekEnum.SUNDAY.value) and download_status == DownloadStatusEnum.NEW.value:
            match chart_type:
                case CandleEnum.W1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientWeekendNewEnum.W1.value, DataParamsTimeEnums.W1.value
                case CandleEnum.D1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientWeekendNewEnum.D1.value, DataParamsTimeEnums.D1.value
                case CandleEnum.H1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientWeekendNewEnum.H1.value, DataParamsTimeEnums.H1.value
                case CandleEnum.M15:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientWeekendNewEnum.M15.value, DataParamsTimeEnums.M15.value
                case CandleEnum.M5:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientWeekendNewEnum.M5.value, DataParamsTimeEnums.M5.value
                case CandleEnum.M1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientWeekendNewEnum.M1.value, DataParamsTimeEnums.M1.value
                case _:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientWeekendNewEnum.M1.value, DataParamsTimeEnums.M1.value

        elif (current_day == DayOfWeekEnum.SATURDAY.value or current_day == DayOfWeekEnum.SUNDAY.value) and download_status == DownloadStatusEnum.EXIST.value:
            match chart_type:
                case CandleEnum.W1:
                    return SecondTimeEnums.SECOND_IN_WEEK.value * DownloadCoefficientWeekendExistEnum.W1.value, DataParamsTimeEnums.W1.value
                case CandleEnum.D1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientWeekendExistEnum.D1.value, DataParamsTimeEnums.D1.value
                case CandleEnum.H1:
                    return SecondTimeEnums.SECOND_IN_HOUR.value * DownloadCoefficientWeekendExistEnum.H1.value, DataParamsTimeEnums.H1.value
                case CandleEnum.M15:
                    return SecondTimeEnums.SECOND_IN_QUARTER_HOUR.value * DownloadCoefficientWeekendExistEnum.M15.value, DataParamsTimeEnums.M15.value
                case CandleEnum.M5:
                    return SecondTimeEnums.SECOND_IN_FIVE_MINUTES.value * DownloadCoefficientWeekendExistEnum.M5.value, DataParamsTimeEnums.M5.value
                case CandleEnum.M1:
                    return SecondTimeEnums.SECOND_IN_MINUTES.value * DownloadCoefficientWeekendExistEnum.M1.value, DataParamsTimeEnums.M1.value
                case _:
                    return SecondTimeEnums.SECOND_IN_MINUTES.value * DownloadCoefficientWeekendExistEnum.M1.value, DataParamsTimeEnums.M1.value

        elif current_day != DayOfWeekEnum.MONDAY.value and download_status == DownloadStatusEnum.NEW.value:
            match chart_type:
                case CandleEnum.W1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientNewEnum.W1.value, DataParamsTimeEnums.W1.value
                case CandleEnum.D1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientNewEnum.D1.value, DataParamsTimeEnums.D1.value
                case CandleEnum.H1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientNewEnum.H1.value, DataParamsTimeEnums.H1.value
                case CandleEnum.M15:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientNewEnum.M15.value, DataParamsTimeEnums.M15.value
                case CandleEnum.M5:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientNewEnum.M5.value, DataParamsTimeEnums.M5.value
                case CandleEnum.M1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientNewEnum.M1.value, DataParamsTimeEnums.M1.value
                case _:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientNewEnum.M1.value, DataParamsTimeEnums.M1.value

        elif current_day != DayOfWeekEnum.MONDAY.value and download_status == DownloadStatusEnum.EXIST.value:
            match chart_type:
                case CandleEnum.W1:
                    return SecondTimeEnums.SECOND_IN_WEEK.value * DownloadCoefficientExistEnum.W1.value, DataParamsTimeEnums.W1.value
                case CandleEnum.D1:
                    return SecondTimeEnums.SECOND_IN_DAY.value * DownloadCoefficientExistEnum.D1.value, DataParamsTimeEnums.D1.value
                case CandleEnum.H1:
                    return SecondTimeEnums.SECOND_IN_HOUR.value * DownloadCoefficientExistEnum.H1.value, DataParamsTimeEnums.H1.value
                case CandleEnum.M15:
                    return SecondTimeEnums.SECOND_IN_QUARTER_HOUR.value * DownloadCoefficientExistEnum.M15.value, DataParamsTimeEnums.M15.value
                case CandleEnum.M5:
                    return SecondTimeEnums.SECOND_IN_FIVE_MINUTES.value * DownloadCoefficientExistEnum.M5.value, DataParamsTimeEnums.M5.value
                case CandleEnum.M1:
                    return SecondTimeEnums.SECOND_IN_MINUTE.value * DownloadCoefficientExistEnum.M1.value, DataParamsTimeEnums.M1.value
                case _:
                    return SecondTimeEnums.SECOND_IN_MINUTE.value * DownloadCoefficientExistEnum.M1.value, DataParamsTimeEnums.M1.value

        else:
            print('đã vào else')
            return 0, DataParamsTimeEnums.D1.value

    @staticmethod
    def download_data_weekly(stock, download_status, max_retries: int = 3, timeout_per_request: int = 10):       
        """
        Download data weekly với retry, connect_timeout=3s, read_timeout=10s và tự động fallback sang VPS histdatafeed
        nếu VNDirect bị ConnectTimeout/rate-limit.
        """
        HEADERS = {
            'content-type': 'application/x-www-form-urlencoded',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }

        current_timestamp = datetime.now().timestamp()
        max_total_time = 20  # 20s: đủ cho fetch ~3000 ngày D1 (~2050 nến) kèm fallback VPS

        # Lấy khoảng thời gian cần tải (vẫn dùng hàm này từ DownloadService)
        time_to_download, _ = DownloadService._convert_chart_type_to_data(
            chart_type=CandleEnum.W1,  
            download_status=download_status
        ) 

        params = {
            "resolution": '1D',  # Luôn lấy dữ liệu ngày
            "symbol": stock.symbol,
            "from": int(current_timestamp - time_to_download),
            "to": int(current_timestamp),
        }

        with _W1_DOWNLOAD_SEMAPHORE:
            start_time = time.time()
            json_data, src_name, last_error = _fetch_chart_history_json(
                params=params,
                headers=HEADERS,
                connect_timeout=3.0,
                read_timeout=float(timeout_per_request),
                max_retries=max_retries,
                max_total_time=float(max_total_time),
            )
            if json_data is not None:
                try:
                    json_data.pop('s', None)

                    # Tạo DataFrame ban đầu, đảm bảo chuyển đổi đúng timestamp (giờ địa phương)
                    df = pd.DataFrame({
                        'time': pd.to_datetime(json_data['t'], unit='s', utc=True).tz_convert('Asia/Ho_Chi_Minh').tz_localize(None),
                        'open': json_data['o'],
                        'high': json_data['h'],
                        'low': json_data['l'],
                        'close': json_data['c'],
                        'volume': json_data['v'],
                    })

                    # Đặt time làm index để gộp theo tuần
                    df.set_index('time', inplace=True)

                    # Loại bỏ dữ liệu cuối tuần (Thứ 7=5, CN=6) nếu có
                    df = df[df.index.dayofweek < 5]

                    # Tính Thứ 2 đầu tuần (W-SUN period bắt đầu từ Thứ 2 và kết thúc vào Chủ Nhật)
                    df['week_start'] = df.index.to_period('W-SUN').start_time

                    # Gộp theo tuần và aggregate
                    weekly_df = df.groupby('week_start').agg({
                        'open': 'first',
                        'high': 'max',
                        'low': 'min',
                        'close': 'last',
                        'volume': 'sum'
                    })

                    # Sắp xếp và loại bỏ trùng lặp
                    weekly_df = weekly_df.sort_index()
                    weekly_df = weekly_df[~weekly_df.index.duplicated(keep='last')]

                    # Reset index và chuyển time về timestamp giây theo đúng timezone
                    weekly_df = weekly_df.reset_index()
                    weekly_df.rename(columns={'week_start': 'time'}, inplace=True)
                    weekly_df['time'] = weekly_df['time'].dt.tz_localize('Asia/Ho_Chi_Minh').astype('int64') // 10**9

                    # Thêm id stock
                    weekly_df['id'] = stock.id
                    return weekly_df
                except Exception as e:
                    last_error = f"weekly_agg_error({src_name}): {type(e).__name__}: {e}"

            print(f"❌ Failed to download weekly {stock.symbol} after {max_retries} attempts in {time.time() - start_time:.2f}s (reason: {last_error})")
        return pd.DataFrame()


    @staticmethod
    def download_data(stocks, chart_type, download_status):
        from datetime import datetime
        import time

        HEADERS = {
            'content-type': 'application/x-www-form-urlencoded',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
        }
        vietnam_tz = pytz.timezone('Asia/Ho_Chi_Minh')
        current_timestamp = datetime.now(vietnam_tz).timestamp()

        time_to_download, resolution = DownloadService._convert_chart_type_to_data(
            chart_type=chart_type, download_status=download_status)

        key_mapping = {'t': 'time', 'c': 'close',
                       'o': 'open', 'l': 'low', 'h': 'high', 'v': 'volume'}
        data_download = []

        for idx, stock in enumerate(stocks):
            if idx > 0:
                # Giãn nhẹ 0.03s giữa các mã để tránh burst request liên tiếp
                time.sleep(0.03)

            params = {
                "resolution": resolution,
                "symbol": stock.symbol,
                "from": int((current_timestamp - time_to_download)),
                "to": int(current_timestamp),
            }

            json_data, _, err = _fetch_chart_history_json(
                params=params,
                headers=HEADERS,
                connect_timeout=3.0,
                read_timeout=5.0,
                max_retries=2,
                max_total_time=10.0,
            )
            if json_data is None:
                print(f"Connection error when downloading {stock.symbol}: {err}")
                continue

            try:
                json_data.pop('s', None)
                n_rows = len(json_data['t'])
                renamed_data = [
                    {key_mapping.get(key, key): value[i] for key, value in json_data.items() if isinstance(value, list) and len(value) == n_rows}
                    for i in range(n_rows)
                ]
                for item in renamed_data:
                    item['id'] = stock.id
                data_download.extend(renamed_data)
            except Exception as e:
                print(f"Error xử lý dữ liệu cho {stock.symbol}: {e}")
                continue

        return data_download

    @staticmethod
    def download_data_single(stock, chart_type, download_status, max_retries: int = 3, timeout_per_request: int = None):
        """
        Download data single với retry mechanism, tách connect_timeout=3s và tự động fallback sang VPS histdatafeed:
        - W1: read_timeout mặc định 10s (tổng <= 20s) vì tải ~3000 ngày D1.
        - D1/H1/M15/M5/M1: read_timeout mặc định 4s (tổng <= 12s).
        """
        from datetime import datetime
        import time
        import pandas as pd

        HEADERS = {
            'content-type': 'application/x-www-form-urlencoded',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }

        if chart_type == CandleEnum.W1:
            w1_timeout = timeout_per_request if timeout_per_request is not None else 10
            res_week = DownloadService.download_data_weekly(stock, download_status, max_retries, w1_timeout)
            return res_week

        req_timeout = timeout_per_request if timeout_per_request is not None else 4
        current_timestamp = datetime.now().timestamp()
        start_time = time.time()
        max_total_time = 12  # Tổng thời gian tối đa 12s

        time_to_download, resolution = DownloadService._convert_chart_type_to_data(
            chart_type=chart_type, download_status=download_status)

        params = {
            "resolution": resolution,
            "symbol": stock.symbol,
            "from": int((current_timestamp - time_to_download)),
            "to": int(current_timestamp),
        }

        json_data, src_name, last_error = _fetch_chart_history_json(
            params=params,
            headers=HEADERS,
            connect_timeout=3.0,
            read_timeout=float(req_timeout),
            max_retries=max_retries,
            max_total_time=float(max_total_time),
        )
        if json_data is not None:
            try:
                json_data.pop('s', None)
                key_mapping = {'t': 'time', 'c': 'close',
                               'o': 'open', 'l': 'low', 'h': 'high', 'v': 'volume'}
                n_rows = len(json_data['t'])
                df_cols = {
                    key_mapping.get(key, key): value
                    for key, value in json_data.items()
                    if isinstance(value, list) and len(value) == n_rows
                }
                df_out = pd.DataFrame(df_cols)
                df_out['id'] = stock.id
                return df_out
            except Exception as e:
                last_error = f"df_build_error({src_name}): {type(e).__name__}: {e}"

        print(f"❌ Failed to download {stock.symbol} {chart_type} after {max_retries} attempts in {time.time() - start_time:.2f}s (reason: {last_error})")
        return pd.DataFrame()
    
    @staticmethod
    def get_stock_info(stock_code, asp_net_session): 

        headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        }

        api_url = "https://api-finfo.vndirect.com.vn/v4/effective_secinfo"
        params = {"q": f"code:{stock_code}"}

        try:
            response = _get_http_session().get(api_url, headers=headers, params=params, timeout=3)
            if response.status_code != 200:
                print(f"API trả về lỗi với mã trạng thái: {response.status_code}")
                print("Header phản hồi:", response.headers)
                print('Nội dung phản hồi:', response.text)
                return {}
            data = response.json()
            if "data" in data and len(data["data"]) > 0:
                stock_data = data["data"][0]
                result = {
                    "basicPrice": stock_data.get("basicPrice"),
                    "ceilPrice": stock_data.get("ceilPrice"),
                    "floorPrice": stock_data.get("floorPrice"),
                    "matchPrice": stock_data.get("matchPrice"),
                    "tradingDate": stock_data.get("tradingDate"),
                }
                return result
            else:
                print(f"Không tìm thấy thông tin cho mã cổ phiếu: {stock_code}")
                return {}

        except Exception as e:
            print(f"Lỗi xảy ra khi gọi API: {e}")
            return {}


class StockService:

    @staticmethod
    def get_stock_by_id(stock_id):
        try:
            stock = Stock.objects.get(id=stock_id)
            return stock
        except Stock.DoesNotExist:
            raise ValueError(ErrorMessages.STOCK_DOES_NOT_EXIST)

    @staticmethod
    def get_stocks_by_ids(stock_ids):
        try:
            stocks = Stock.objects.filter(id__in=stock_ids)
            return stocks
        except Stock.DoesNotExist:
            raise ValueError(ErrorMessages.STOCK_DOES_NOT_EXIST)

    @staticmethod
    def get_stock_by_symbol(stock_symbol):
        try:
            stock = Stock.objects.get(symbol=stock_symbol)
            return stock
        except Stock.DoesNotExist:
            raise ValueError(ErrorMessages.STOCK_DOES_NOT_EXIST)

    @staticmethod
    def get_stock_models_from_candle(candle_type):
        match candle_type:
            case CandleEnum.D1:
                return StockD1
            case CandleEnum.H1:
                return StockH1
            case CandleEnum.M15:
                return StockM15
            case CandleEnum.M5:
                return StockM5
            case CandleEnum.M1:
                return StockM1
            case _:
                return StockM1

    @staticmethod
    def get_last_stock_chart_item_by_time(StockModel: models.Model, stock_id):
        stock_data = StockModel.objects.filter(
            stock=stock_id).order_by('-time').first()
        return stock_data



    @staticmethod
    def get_last_stock_chart_items_by_time_bulk(StockModel: models.Model, stock_ids: list[int]):
        """
        Lấy dữ liệu cuối cùng cho nhiều stock_id cùng lúc.
        """
        stock_data = (
            StockModel.objects.filter(stock__in=stock_ids)
            .order_by('stock', '-time')  # Sắp xếp theo stock và thời gian giảm dần
            .distinct('stock')  # Giữ lại bản ghi mới nhất cho mỗi stock
        )
        return [{'id': item.stock.id, 'low': item.low, 'high': item.high, 'close': item.close} for item in stock_data]



    @staticmethod
    def get_second_last_stock_chart_item_by_time(StockModel: models.Model, stock_id) -> models.Model | None:
        queryset = StockModel.objects.filter(stock=stock_id).order_by('-time')

        if queryset.count() >= 2:
            second_last_item = queryset[1]
            return second_last_item
        else:
            return None

    @staticmethod
    def get_second_last_stock_chart_items_by_time_bulk(StockModel: models.Model, stock_ids: list[int]):
        """
        Lấy dữ liệu thứ hai mới nhất cho nhiều stock_id cùng lúc.
        """
        stock_data = (
            StockModel.objects.filter(stock__in=stock_ids)
            .order_by('stock', '-time')  # Sắp xếp theo stock và thời gian giảm dần
        )

        # Dữ liệu sẽ được gom nhóm theo stock_id
        result = {}
        for stock_id in stock_ids:
            items = stock_data.filter(stock=stock_id)[:2]  # Lấy tối đa 2 bản ghi
            if len(items) == 2:
                result[stock_id] = {
                    'id': items[1].stock.id,
                    'low': items[1].low,
                    'high': items[1].high,
                    'close': items[1].close,
                }
        return result.values()



    @staticmethod
    def get_yesterday_volume(stock: Stock | None):
        if stock is None:
            return 0

        data = DownloadService.download_data_single(
            stock=stock, chart_type=CandleEnum.D1, download_status=DownloadStatusEnum.NEW.value)
        vietnam_tz = pytz.timezone('Asia/Ho_Chi_Minh')
        now = datetime.now(vietnam_tz)

        start_time = now.replace(hour=14, minute=45, second=0, microsecond=0)
        end_time = now.replace(
            hour=23, minute=59, second=59, microsecond=999999)

        if start_time <= now <= end_time:
            return data.iloc[-1]['volume']
        else:
            return data.iloc[-2]['volume']


    @staticmethod
    def get_stocks_for_configuration():
        try:
            stocks = Stock.objects.filter(
                configuration__isnull=False).distinct()

            return stocks

        except Exception as e:
            print(f"Error fetching stocks for configuration: {e}")
            return []

    @staticmethod
    def update_or_create_stock(StockModel: models.Model, data):
    # Lấy thông tin cổ phiếu từ Stock model dựa trên stock_id
      stock = Stock.objects.get(id=data['id'])
    
    # Tạo bản ghi mới với thông tin cổ phiếu tại thời điểm hiện tại
      new_stock_data = StockModel.objects.create(
        time=data['time'],
        stock=stock,
        close=data['close'],
        open=data['open'],
        low=data['low'],
        high=data['high'],
        volume=data['volume']
      )
    
      return new_stock_data
   
    @staticmethod
    def create_stock(StockModel: models.Model, data):
        stock = Stock.objects.get(id=data['id'])
        new_stock_data = StockModel.objects.create(
            time=data['time'],
            stock=stock,
            close=data['close'],
            open=data['open'],
            low=data['low'],
            high=data['high'],
            volume=data['volume']
        )
        return new_stock_data

    @staticmethod
    def create_stocks(chart_type, stocks):
        stocks_download = DownloadService.download_data(
            stocks=stocks, chart_type=chart_type, download_status=DownloadStatusEnum.NEW.value)
        for stock_data in stocks_download:
            stock_model = StockService.get_stock_models_from_candle(chart_type)
            StockService.update_or_create_stock(stock_model, stock_data)

    @staticmethod
    def download_and_imported_data_to_datbase_chart_w1():
        stocks = StockService.get_stocks_for_configuration()

        stocks_download = DownloadService.download_data(
            stocks=stocks, chart_type=CandleEnum.W1, download_status=DownloadStatusEnum.EXIST.value)

        for stock_data in stocks_download:
            _ = StockService.update_or_create_stock(
                StockModel=StockW1, data=stock_data)

    @staticmethod
    def download_and_imported_data_to_datbase_chart_d1():
        stocks = StockService.get_stocks_for_configuration()

        stocks_download = DownloadService.download_data(
            stocks=stocks, chart_type=CandleEnum.D1, download_status=DownloadStatusEnum.EXIST.value)

        for stock_data in stocks_download:
            _ = StockService.update_or_create_stock(
                StockModel=StockD1, data=stock_data)

    @staticmethod
    def download_and_imported_data_to_datbase_chart_h1():
        stocks = StockService.get_stocks_for_configuration()

        stocks_download = DownloadService.download_data(
            stocks=stocks, chart_type=CandleEnum.H1, download_status=DownloadStatusEnum.EXIST.value)

        for stock_data in stocks_download:
            _ = StockService.update_or_create_stock(
                StockModel=StockH1, data=stock_data)

    @staticmethod
    def download_and_imported_data_to_datbase_chart_m15():
        stocks = StockService.get_stocks_for_configuration()
        stocks_download = DownloadService.download_data(
            stocks=stocks, chart_type=CandleEnum.M15, download_status=DownloadStatusEnum.EXIST.value)

        for stock_data in stocks_download:
            _ = StockService.update_or_create_stock(
                StockModel=StockM15, data=stock_data)

    @staticmethod
    def download_and_imported_data_to_datbase_chart_m5():
        stocks = StockService.get_stocks_for_configuration()

        stocks_download = DownloadService.download_data(
            stocks=stocks, chart_type=CandleEnum.M5, download_status=DownloadStatusEnum.EXIST.value)

        for stock_data in stocks_download:
            _ = StockService.update_or_create_stock(
                StockModel=StockM5, data=stock_data)

    @staticmethod
    def download_and_imported_data_to_datbase_chart_m1():
        """Cập nhật giá M1 mới nhất bằng VPS bulk (`getliststockdata`, chỉ 2 HTTP request ~0.3s, 0 request VNDirect).
        Chỉ fallback sang `DownloadService.download_data` nếu VPS bulk trả về rỗng.
        """
        stocks = list(StockService.get_stocks_for_configuration())
        if not stocks:
            return 0

        stock_by_sym = {
            str(s.symbol).strip().upper(): s
            for s in stocks
            if getattr(s, 'symbol', None)
        }
        all_syms = list(stock_by_sym.keys())
        headers = {
            'content-type': 'application/x-www-form-urlencoded',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
        }
        http_session = _get_http_session()
        now_ts = int(time.time())
        records = []

        def _to_float(val):
            try:
                return float(val) if val not in (None, '') else 0.0
            except (TypeError, ValueError):
                return 0.0

        for i in range(0, len(all_syms), 50):
            batch = all_syms[i:i + 50]
            url = f"{API_VPS_BULK_STOCK}/{','.join(batch)}"
            try:
                resp = http_session.get(url, headers=headers, timeout=(3.0, 5.0))
                if resp.status_code != 200:
                    continue
                items = resp.json()
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    sym = str(item.get('sym') or '').strip().upper()
                    stock_obj = stock_by_sym.get(sym)
                    if not stock_obj:
                        continue
                    close_p = _to_float(item.get('lastPrice'))
                    if close_p <= 0:
                        close_p = _to_float(item.get('r'))
                    if close_p <= 0:
                        continue
                    open_p = _to_float(item.get('openPrice')) or close_p
                    high_p = _to_float(item.get('highPrice')) or close_p
                    low_p = _to_float(item.get('lowPrice')) or close_p
                    vol = max(0.0, _to_float(item.get('lastVolume')))
                    records.append(StockM1(
                        time=now_ts,
                        stock=stock_obj,
                        close=close_p,
                        open=open_p,
                        low=low_p,
                        high=high_p,
                        volume=vol,
                    ))
            except Exception as e:
                print(f"Warning: VPS bulk M1 batch {i // 50 + 1} lỗi: {e}")

        if records:
            StockM1.objects.bulk_create(records, batch_size=200)
            return len(records)

        # Fallback an toàn nếu VPS bulk tạm lỗi
        stocks_download = DownloadService.download_data(
            stocks=stocks, chart_type=CandleEnum.M1, download_status=DownloadStatusEnum.EXIST.value)

        for stock_data in stocks_download:
            _ = StockService.update_or_create_stock(
                StockModel=StockM1, data=stock_data)
        return len(stocks_download)

    @staticmethod
    def download_imported_new_data_to_database_chart(stock_ids):
        stocks = StockService.get_stocks_by_ids(stock_ids=stock_ids)
        chart_types = [CandleEnum.D1, CandleEnum.H1,
                       CandleEnum.M15, CandleEnum.M5, CandleEnum.M1]

        with concurrent.futures.ThreadPoolExecutor() as executor:
            futures = [executor.submit(
                StockService.create_stocks, chart_type, stocks) for chart_type in chart_types]
            for future in concurrent.futures.as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    print(f"An error occurred: {e}")

    @staticmethod
    def sync_stocks_from_exchange():
        """
        Đồng bộ danh sách mã cổ phiếu từ VPS API vào database.
        Chỉ thêm mã mới, không xóa mã cũ.
        Dùng nguồn VPS: https://bgapidatafeed.vps.com.vn/getlistallstock
        """
        url = "https://bgapidatafeed.vps.com.vn/getlistallstock"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }
        try:
            print(f"🔄 Starting sync stocks from VPS exchange at {datetime.now()}...")
            response = requests.get(url, headers=headers, timeout=20)
            if response.status_code == 200:
                data = response.json()
                if not isinstance(data, list):
                    msg = f"❌ Failed to sync stocks. API response is not a list."
                    print(msg)
                    return msg

                new_count = 0
                for item in data:
                    symbol = item.get('stock_code')
                    name = item.get('name_vn')
                    asset_type = item.get('type') # S: Stock, W: Warrant, T: Bond, D: Derivative, E: ETF/Fund
                    
                    if not symbol:
                        continue
                    
                    # Lọc: Chỉ lấy Cổ phiếu (S) và ETF/Chứng chỉ quỹ (E) 
                    # Nếu bạn muốn lấy cả Trái phiếu (T) thì bỏ dòng check type này
                    if asset_type not in ['S', 'E']:
                        continue

                    # Kiểm tra xem mã này đã tồn tại chưa
                    if Stock.objects.filter(symbol=symbol).exists():
                        continue
                    
                    # Gán tên bằng đúng ký hiệu mã (Symbol) theo yêu cầu của bạn
                    final_name = symbol
                    
                    try:
                        Stock.objects.create(
                            symbol=symbol,
                            name=final_name,
                            margin=0
                        )
                        new_count += 1
                    except Exception as e:
                        print(f"⚠️ Could not add {symbol}: {str(e)}")
                        continue
                
                msg = f"✅ Sync completed (VPS). Added {new_count} new stocks."
                print(msg)
                return msg
            else:
                msg = f"❌ Failed to sync stocks. VPS API returned status {response.status_code}"
                print(msg)
                return msg
        except Exception as e:
            msg = f"❌ Error syncing stocks from VPS: {str(e)}"
            print(msg)
            return msg

