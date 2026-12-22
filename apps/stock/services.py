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
# Giới hạn số request W1 (3000 ngày D1) gọi song song tới VNDirect để tránh burst bị WAF F5 bóp băng thông/timeout
_W1_DOWNLOAD_SEMAPHORE = threading.Semaphore(6)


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
        Download data weekly với retry mechanism và timeout tổng cộng không quá 20s.
        Lưu ý: W1 cần fetch ~3000 ngày D1 nên timeout cần lớn hơn D1/H1.
        
        Args:
            stock: Stock object
            download_status: Trạng thái download
            max_retries: Số lần thử lại (default: 3)
            timeout_per_request: Timeout cho mỗi request (default: 10s, lớn hơn D1 vì fetch nhiều nến hơn)
        """
        API_VNDIRECT = "https://dchart-api.vndirect.com.vn/dchart/history"

        HEADERS = {
            'content-type': 'application/x-www-form-urlencoded',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }

        current_timestamp = datetime.now().timestamp()
        max_total_time = 20  # 20s: đủ cho fetch ~3000 ngày D1 (~2050 nến) qua mạng bình thường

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

        last_error = "unknown"
        with _W1_DOWNLOAD_SEMAPHORE:
            start_time = time.time()
            http_session = _get_http_session()
            for attempt in range(max_retries):
                # Kiểm tra tổng thời gian đã chạy
                elapsed_time = time.time() - start_time
                if elapsed_time >= max_total_time:
                    last_error = f"exceeded max_total_time ({max_total_time}s)"
                    break

                try:
                    remaining_time = max_total_time - elapsed_time
                    current_timeout = min(timeout_per_request, remaining_time)

                    if current_timeout <= 0:
                        last_error = "timeout budget exhausted"
                        break

                    res = http_session.get(API_VNDIRECT, params=params, headers=HEADERS, timeout=current_timeout)

                    if res.status_code == 200:
                        try:
                            json_data = res.json()
                            status_val = json_data.get('s')
                            if status_val != 'ok' or not isinstance(json_data.get('t'), list) or len(json_data['t']) == 0:
                                last_error = f"invalid payload s={status_val}"
                                if attempt < max_retries - 1:
                                    time.sleep(1)
                                    continue
                                break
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

                            # ── Loại bỏ dữ liệu cuối tuần (Thứ 7=5, CN=6) nếu có ──
                            # Một số trường hợp API trả về candle stub cho Sat/Sun,
                            # làm lệch close của tuần hiện tại.
                            df = df[df.index.dayofweek < 5]

                            # Tính Thứ 2 đầu tuần (W-SUN period bắt đầu từ Thứ 2 và kết thúc vào Chủ Nhật)
                            # Đảm bảo Monday belongs to Monday, Sunday belongs to Previous Monday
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

                            # Đổi tên cột giống format cũ
                            weekly_df.rename(columns={
                                'time': 'time',
                                'open': 'open',
                                'high': 'high',
                                'low': 'low',
                                'close': 'close',
                                'volume': 'volume'
                            }, inplace=True)

                            # Thêm id stock
                            weekly_df['id'] = stock.id

                            return weekly_df

                        except Exception as e:
                            last_error = f"parse_error: {type(e).__name__}: {e}"
                            if attempt < max_retries - 1:
                                time.sleep(1)
                                continue
                            break

                    else:
                        last_error = f"HTTP {res.status_code}"
                        if attempt < max_retries - 1:
                            time.sleep(1)
                            continue
                        break

                except requests.exceptions.RequestException as e:
                    last_error = f"{type(e).__name__}: {e}"
                    if attempt < max_retries - 1:
                        time.sleep(1)
                        continue
                    break

            print(f"❌ Failed to download weekly {stock.symbol} after {max_retries} attempts in {time.time() - start_time:.2f}s (reason: {last_error})")
        return pd.DataFrame()


    @staticmethod
    def download_data(stocks, chart_type, download_status):
        from datetime import datetime
        import json
        import requests
        import time

        API_VNDIRECT = "https://dchart-api.vndirect.com.vn/dchart/history"

        HEADERS = {
            'content-type': 'application/x-www-form-urlencoded',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
        }
        vietnam_tz = pytz.timezone('Asia/Ho_Chi_Minh')
        current_timestamp = datetime.now(vietnam_tz).timestamp()

        time_to_download, resolution = DownloadService._convert_chart_type_to_data(
            chart_type=chart_type, download_status=download_status)

        http_session = _get_http_session()
        data_download = []

        for idx, stock in enumerate(stocks):
            if idx > 0:
                # Giãn nhẹ 0.03s giữa các mã để tránh burst request liên tiếp vào WAF VNDirect
                time.sleep(0.03)

            params = {
                "resolution": resolution,
                "symbol": stock.symbol,
                "from": int((current_timestamp - time_to_download)),
                "to": int(current_timestamp),
            }

            try:
                res = http_session.get(API_VNDIRECT, params=params, headers=HEADERS, timeout=5)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, requests.exceptions.RequestException) as e:
                print(f"Connection error when downloading {stock.symbol}: {e}")
                continue

            if res.status_code == 200:
                try:
                    data = res.content
                    decoded_data = data.decode('utf-8')
                    
                    # Kiểm tra response rỗng
                    if not decoded_data.strip():
                        print(f"Empty response for {stock.symbol}")
                        continue
                    
                    # Kiểm tra response có phải JSON hợp lệ không (basic check)
                    stripped_data = decoded_data.strip()
                    if not (stripped_data.startswith('{') or stripped_data.startswith('[')):
                        print(f"Response không phải JSON format cho {stock.symbol}. Response preview: {decoded_data[:200]}")
                        continue
                    
                    # Parse JSON
                    json_data = json.loads(decoded_data)
                    
                    # Kiểm tra key 's' có tồn tại không
                    if 's' not in json_data:
                        print(f"Response thiếu key 's' cho {stock.symbol}")
                        continue
                    
                    json_data.pop('s')

                    key_mapping = {'t': 'time', 'c': 'close',
                                   'o': 'open', 'l': 'low', 'h': 'high', 'v': 'volume'}

                    # Kiểm tra key 't' có tồn tại và là list không
                    if 't' not in json_data or not isinstance(json_data['t'], list):
                        print(f"Response không có key 't' hoặc 't' không phải list cho {stock.symbol}")
                        continue

                    renamed_data = [{key_mapping.get(key, key): value[i] for key, value in json_data.items(
                    )} for i in range(len(json_data['t']))]

                    for item in renamed_data:
                        item['id'] = stock.id

                    data_download = data_download + renamed_data

                except json.JSONDecodeError as e:
                    print(f"Error parse JSON cho {stock.symbol} khi status là 200: {e}")
                    print(f"Response preview (200 chars): {decoded_data[:200]}")
                    continue
                except KeyError as e:
                    print(f"Error thiếu key trong JSON cho {stock.symbol}: {e}")
                    continue
                except (ValueError, TypeError) as e:
                    print(f"Error xử lý dữ liệu cho {stock.symbol} khi status là 200: {e}")
                    continue

            else:
                print(f"Error down d1,m5,... khi status là 200: {res.status_code}")
                continue
        return data_download

    @staticmethod
    def download_data_single(stock, chart_type, download_status, max_retries: int = 3, timeout_per_request: int = None):
        """
        Download data single với retry mechanism:
        - W1: dùng timeout_per_request mặc định 10s (tổng <= 20s) vì tải ~3000 ngày D1.
        - D1/H1/M15/M5/M1: dùng timeout_per_request mặc định 4s (tổng <= 12s).
        """
        from datetime import datetime
        import json
        import requests
        import time
        import pandas as pd

        API_VNDIRECT = "https://dchart-api.vndirect.com.vn/dchart/history"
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

        http_session = _get_http_session()
        last_error = "unknown"
        for attempt in range(max_retries):
            # Kiểm tra tổng thời gian đã chạy
            elapsed_time = time.time() - start_time
            if elapsed_time >= max_total_time:
                last_error = f"exceeded max_total_time ({max_total_time}s)"
                break

            try:
                remaining_time = max_total_time - elapsed_time
                current_timeout = min(req_timeout, remaining_time)

                if current_timeout <= 0:
                    last_error = "timeout budget exhausted"
                    break

                res = http_session.get(API_VNDIRECT, params=params, headers=HEADERS, timeout=current_timeout)

                if res.status_code == 200:
                    try:
                        data = res.content
                        decoded_data = data.decode('utf-8')

                        # Kiểm tra response rỗng
                        if not decoded_data.strip():
                            last_error = "empty body"
                            if attempt < max_retries - 1:
                                time.sleep(1)
                                continue
                            break

                        # Kiểm tra response có phải JSON hợp lệ không (basic check)
                        stripped_data = decoded_data.strip()
                        if not (stripped_data.startswith('{') or stripped_data.startswith('[')):
                            last_error = f"non-json body: {stripped_data[:80]}"
                            if attempt < max_retries - 1:
                                time.sleep(1)
                                continue
                            break

                        # Parse JSON
                        json_data = json.loads(decoded_data)

                        # Kiểm tra key 's' có tồn tại không
                        if 's' not in json_data:
                            last_error = "missing key 's'"
                            if attempt < max_retries - 1:
                                time.sleep(1)
                                continue
                            break

                        status_val = json_data.pop('s')

                        key_mapping = {'t': 'time', 'c': 'close',
                                    'o': 'open', 'l': 'low', 'h': 'high', 'v': 'volume'}

                        # Kiểm tra key 't' có tồn tại và là list không
                        if 't' not in json_data or not isinstance(json_data['t'], list):
                            last_error = f"missing 't' (s={status_val})"
                            if attempt < max_retries - 1:
                                time.sleep(1)
                                continue
                            break

                        n_rows = len(json_data['t'])
                        if n_rows == 0:
                            last_error = f"0 rows (s={status_val})"
                            break

                        df_cols = {
                            key_mapping.get(key, key): value
                            for key, value in json_data.items()
                            if isinstance(value, list) and len(value) == n_rows
                        }
                        df_out = pd.DataFrame(df_cols)
                        df_out['id'] = stock.id
                        return df_out

                    except (json.JSONDecodeError, KeyError, ValueError, TypeError) as e:
                        last_error = f"{type(e).__name__}: {e}"
                        if attempt < max_retries - 1:
                            time.sleep(1)
                            continue
                        break

                else:
                    last_error = f"HTTP {res.status_code}"
                    if attempt < max_retries - 1:
                        time.sleep(1)
                        continue
                    break

            except requests.exceptions.RequestException as e:
                last_error = f"{type(e).__name__}: {e}"
                if attempt < max_retries - 1:
                    time.sleep(1)
                    continue
                break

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
        stocks = StockService.get_stocks_for_configuration()

        stocks_download = DownloadService.download_data(
            stocks=stocks, chart_type=CandleEnum.M1, download_status=DownloadStatusEnum.EXIST.value)

        for stock_data in stocks_download:
            _ = StockService.update_or_create_stock(
                StockModel=StockM1, data=stock_data)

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

