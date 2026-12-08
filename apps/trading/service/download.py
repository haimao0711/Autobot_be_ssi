from apps.stock.models import Stock
from apps.configuration.candle.enums import CandleEnum
from apps.stock.enums import DownloadStatusEnum
from apps.stock.services import DownloadService
from apps.trading.service.helper import adding_idicator
import requests
import pandas as pd
from datetime import datetime, timedelta, time as dt_time
import pytz
import threading
import time

class VNIndexManager:
    """
    Quản lý Cache dữ liệu VNINDEX để tránh tải và tính toán lại nhiều lần trong các luồng.
    Sử dụng cơ chế TTL (Time To Live) và Locking để đảm bảo thread-safe.
    """
    _cache = {}  # {chart_type: {"data": df, "timestamp": float}}
    _lock = threading.Lock()
    _ttl = 60  # Cache có hiệu lực trong 60 giây

    @classmethod
    def get_data(cls, vnindex_stock, chart_type):
        now = time.time()
        
        # 1. Kiểm tra cache trước (không cần lock để nhanh)
        cache_entry = cls._cache.get(chart_type)
        if cache_entry and (now - cache_entry["timestamp"] < cls._ttl):
            # logger.info(f"VNINDEX Cache Hit: {chart_type}")
            return cache_entry["data"].copy()

        # 2. Nếu hết hạn hoặc chưa có, dùng lock để chỉ 1 luồng đi fetch
        with cls._lock:
            # Check lại một lần nữa sau khi có lock (Double-checked locking)
            cache_entry = cls._cache.get(chart_type)
            if cache_entry and (now - cache_entry["timestamp"] < cls._ttl):
                return cache_entry["data"].copy()

            # Thực hiện tải mới
            try:
                from apps.trading.service.handlers import logger # Late import to avoid circular dependency
                # logger.info(f"VNINDEX Cache Miss/Expired: Refreshing {chart_type}...")
                
                df = DownloadService.download_data_single(
                    stock=vnindex_stock, 
                    chart_type=chart_type, 
                    download_status=DownloadStatusEnum.NEW.value
                )
                
                # Patch realtime data (luôn chạy để chuẩn hóa/lọc nến giả kể cả khi chưa có matchPrice)
                vnindex_info = DownloadService.get_stock_info(vnindex_stock.symbol, None)
                match_price = vnindex_info.get('matchPrice') if isinstance(vnindex_info, dict) else None
                patch_realtime_data(df, match_price, chart_type)
                
                # Tính toán chỉ số (truyền chart_type để phân biệt timeframe)
                adding_idicator(df, chart_type=chart_type)
                
                # Cập nhật cache
                cls._cache[chart_type] = {
                    "data": df,
                    "timestamp": time.time()
                }
                return df.copy()
            except Exception as e:
                print(f"Error refreshing VNINDEX cache for {chart_type}: {e}")
                # Nếu lỗi và có cache cũ, dùng tạm cache cũ thay vì crash
                if cache_entry:
                    return cache_entry["data"].copy()
                return None

    @classmethod
    def clear_cache(cls):
        with cls._lock:
            cls._cache.clear()

def download_data_stock_only(stock: Stock, trading_chart_type: CandleEnum, following_chart_type: CandleEnum):
    """
    Chỉ tải dữ liệu cho Stock cụ thể, không tải VNINDEX.
    """
    try:
        stock_data_following = DownloadService.download_data_single(
            stock=stock, chart_type=following_chart_type, download_status=DownloadStatusEnum.NEW.value)
        stock_data_trading = DownloadService.download_data_single(
            stock=stock, chart_type=trading_chart_type, download_status=DownloadStatusEnum.NEW.value)
        
        # Patch realtime data for Stock (luôn chạy để chuẩn hóa/lọc nến giả kể cả khi chưa có matchPrice)
        match_price = None
        try:
            stock_info = DownloadService.get_stock_info(stock.symbol, None)
            if isinstance(stock_info, dict):
                match_price = stock_info.get('matchPrice')
        except Exception as e:
            print(f"Error getting Stock realtime info: {e}")

        patch_realtime_data(stock_data_following, match_price, following_chart_type)
        patch_realtime_data(stock_data_trading, match_price, trading_chart_type)

        adding_idicator(stock_data_following, chart_type=following_chart_type)
        adding_idicator(stock_data_trading, chart_type=trading_chart_type)
        
        return stock_data_trading, stock_data_following
    except Exception as e:
        print(f"Error in download_data_stock_only for {stock.symbol}: {e}")
        return None, None

def patch_realtime_data(df, match_price, chart_type, now_override=None):
    """
    Chuẩn hóa và cập nhật (in-place) nến realtime vào DataFrame `df` theo đúng
    chuẩn Unix Epoch UTC của VNDirect (độc lập hoàn toàn với timezone của OS/container).

    Xử lý triệt để các lỗi:
    1. Lệch +7h trên container UTC do xóa tzinfo trước khi gọi .timestamp() (khiến
       H1/M15/M5/M1 luôn bị append thêm 1 nến giả vào cuối df và đẩy D0 xuống D1).
    2. Lệch ngày hoặc tạo 2 nến trùng cùng 1 ngày trên khung D1 (VNDirect dùng mốc
       00:00:00 UTC cho nến ngày).
    3. Nến giả `volume == 0` mà VNDirect tạo sẵn trước giờ mở cửa (09:00) hoặc cuối tuần.
    4. Không append nến intraday giả ngoài giờ giao dịch (trước 09:00, nghỉ trưa, sau đóng cửa, cuối tuần).
    """
    if df is None or df.empty or 'time' not in df.columns:
        return

    try:
        chart_type_val = chart_type.value if hasattr(chart_type, 'value') else chart_type
        if chart_type_val == CandleEnum.W1.value:
            # ── W1: KHÔNG patch realtime ──
            # download_data_weekly đã tự aggregate D1 data (bao gồm hôm nay nếu thị trường mở),
            # hình thành nến tuần với close = close D1 cuối cùng của tuần → khớp TradingView.
            return

        tz_vn = pytz.timezone('Asia/Ho_Chi_Minh')
        if now_override is None:
            now_vn = datetime.now(tz_vn)
        elif now_override.tzinfo is None:
            now_vn = tz_vn.localize(now_override)
        else:
            now_vn = now_override.astimezone(tz_vn)

        # 1. Chuẩn hóa in-place: ép int64, sắp xếp tăng dần theo time và loại bỏ trùng lặp
        df['time'] = df['time'].astype('int64')
        df.sort_values('time', inplace=True)
        df.drop_duplicates(subset=['time'], keep='last', inplace=True)
        df.reset_index(drop=True, inplace=True)
        if df.empty:
            return

        is_weekday = now_vn.weekday() < 5
        now_t = now_vn.time()

        # Parse match_price an toàn
        try:
            price = float(match_price) if match_price is not None else 0.0
        except (TypeError, ValueError):
            price = 0.0

        # 2. Xử lý riêng cho D1 (mốc 00:00:00 UTC của ngày giao dịch VN)
        if chart_type_val == CandleEnum.D1.value:
            current_candle_ts = int(
                datetime(now_vn.year, now_vn.month, now_vn.day, 0, 0, 0, tzinfo=pytz.UTC).timestamp()
            )
            # Chỉ số ngày theo lịch Việt Nam (UTC+7 cố định, không có DST)
            today_vn_day_idx = (current_candle_ts + 7 * 3600) // 86400
            candle_vn_day_idx = (df['time'] + 7 * 3600) // 86400

            # Trước giờ mở cửa (< 09:00) hoặc cuối tuần: xóa nến stub volume=0 của hôm nay/tương lai
            if not is_weekday or now_t < dt_time(9, 0):
                if 'volume' in df.columns:
                    stub_mask = (candle_vn_day_idx >= today_vn_day_idx) & (df['volume'].fillna(0) <= 0)
                    if stub_mask.any():
                        df.drop(index=df.index[stub_mask], inplace=True)
                        df.reset_index(drop=True, inplace=True)
                return

            if price <= 0 or df.empty:
                return

            # Chuẩn hóa đơn vị giá (đồng <-> nghìn đồng)
            last_idx = df.index[-1]
            last_close = float(df.at[last_idx, 'close'])
            if last_close > 0:
                ratio = price / last_close
                if ratio > 100:
                    price = price / 1000.0
                elif ratio < 0.01:
                    price = price * 1000.0

            for col in ('open', 'high', 'low', 'close'):
                if col in df.columns and not pd.api.types.is_float_dtype(df[col]):
                    df[col] = df[col].astype('float64')

            same_day_indices = df.index[candle_vn_day_idx == today_vn_day_idx].tolist()
            if same_day_indices:
                # Nếu lỡ có >1 nến cùng ngày VN, bỏ nến trùng trước đó in-place
                if len(same_day_indices) > 1:
                    df.drop(index=same_day_indices[:-1], inplace=True)
                    df.reset_index(drop=True, inplace=True)
                    candle_vn_day_idx = (df['time'] + 7 * 3600) // 86400
                    same_day_indices = df.index[candle_vn_day_idx == today_vn_day_idx].tolist()

                idx = same_day_indices[-1]
                df.at[idx, 'close'] = price
                df.at[idx, 'high'] = max(float(df.at[idx, 'high']), price)
                df.at[idx, 'low'] = min(float(df.at[idx, 'low']), price)
            else:
                # Chỉ append nến D1 mới trong khung giờ giao dịch (09:00 - 15:00) để tránh tạo nến giả ngày lễ/ngoài giờ
                last_ts = int(df.at[last_idx, 'time'])
                if last_ts < current_candle_ts and dt_time(9, 0) <= now_t <= dt_time(15, 0):
                    new_row = {
                        'time': current_candle_ts,
                        'open': price,
                        'high': price,
                        'low': price,
                        'close': price,
                        'volume': 0,
                    }
                    for col in df.columns:
                        if col not in new_row:
                            new_row[col] = df.at[last_idx, col]
                    df.loc[len(df)] = new_row
            return

        # 3. Xử lý các khung Intraday: H1, M15, M5, M1
        # Giữ nguyên tzinfo=Asia/Ho_Chi_Minh (KHÔNG xóa tzinfo) để .timestamp() luôn ra đúng Unix Epoch UTC
        if chart_type_val == CandleEnum.H1.value:
            start_time = now_vn.replace(minute=0, second=0, microsecond=0)
        elif chart_type_val == CandleEnum.M15.value:
            minute = (now_vn.minute // 15) * 15
            start_time = now_vn.replace(minute=minute, second=0, microsecond=0)
        elif chart_type_val == CandleEnum.M5.value:
            minute = (now_vn.minute // 5) * 5
            start_time = now_vn.replace(minute=minute, second=0, microsecond=0)
        elif chart_type_val == CandleEnum.M1.value:
            start_time = now_vn.replace(second=0, microsecond=0)
        else:
            return

        if not is_weekday or now_t < dt_time(9, 0) or price <= 0:
            return

        current_candle_ts = int(start_time.timestamp())
        last_idx = df.index[-1]

        # Chuẩn hóa đơn vị giá (đồng <-> nghìn đồng)
        last_close = float(df.at[last_idx, 'close'])
        if last_close > 0:
            ratio = price / last_close
            if ratio > 100:
                price = price / 1000.0
            elif ratio < 0.01:
                price = price * 1000.0

        for col in ('open', 'high', 'low', 'close'):
            if col in df.columns and not pd.api.types.is_float_dtype(df[col]):
                df[col] = df[col].astype('float64')

        existing_indices = df.index[df['time'] == current_candle_ts].tolist()
        if existing_indices:
            idx = existing_indices[-1]
            df.at[idx, 'close'] = price
            df.at[idx, 'high'] = max(float(df.at[idx, 'high']), price)
            df.at[idx, 'low'] = min(float(df.at[idx, 'low']), price)
        else:
            # Chỉ append nến intraday mới khi đang trong phiên giao dịch hợp lệ
            in_trading_session = (
                (dt_time(9, 0) <= now_t < dt_time(11, 30))
                or (dt_time(13, 0) <= now_t <= dt_time(14, 46))
            )
            last_ts = int(df.at[last_idx, 'time'])
            if in_trading_session and last_ts < current_candle_ts:
                new_row = {
                    'time': current_candle_ts,
                    'open': price,
                    'high': price,
                    'low': price,
                    'close': price,
                    'volume': 0,
                }
                for col in df.columns:
                    if col not in new_row:
                        new_row[col] = df.at[last_idx, col]
                df.loc[len(df)] = new_row

    except Exception as e:
        print(f"Error in patch_realtime_data: {e}")

def download_data(stock: Stock, vnindex_stock: Stock, trading_chart_type: CandleEnum, following_chart_type: CandleEnum):
    """
    Hàm wrapper giữ nguyên interface cũ nhưng sử dụng VNIndexManager để tối ưu.
    """
    vnindex_data_following = VNIndexManager.get_data(vnindex_stock, following_chart_type)
    vnindex_data_trading = VNIndexManager.get_data(vnindex_stock, trading_chart_type)

    stock_data_trading, stock_data_following = download_data_stock_only(stock, trading_chart_type, following_chart_type)

    return vnindex_data_trading, vnindex_data_following, stock_data_trading, stock_data_following

def download_sales_volume(symbol: str, max_retries: int = 3, timeout_per_request: int = 3):
    """
    Download sales volume data với timeout tổng cộng không quá 10s
    
    Args:
        symbol: Mã cổ phiếu
        max_retries: Số lần thử lại (default: 3)
        timeout_per_request: Timeout cho mỗi request (default: 3s)
    """
    board_id='MAIN'
    url = f"https://bgapidatafeed.vps.com.vn/getliststockdata/{symbol}"
    HEADERS = {
        'content-type': 'application/x-www-form-urlencoded',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }
    
    import time
    start_time = time.time()
    max_total_time = 10  # Tổng thời gian tối đa 10s
    
    for attempt in range(max_retries):
        # Kiểm tra tổng thời gian đã chạy
        elapsed_time = time.time() - start_time
        if elapsed_time >= max_total_time:
            return None
            
        try:
            remaining_time = max_total_time - elapsed_time
            current_timeout = min(timeout_per_request, remaining_time)
            
            if current_timeout <= 0:
                return None
                
            response = requests.get(url, headers=HEADERS, timeout=current_timeout)
            response.raise_for_status()
            data_sales_volume = response.json()
            
            # Kiểm tra nếu là list và có phần tử đầu tiên
            if isinstance(data_sales_volume, list) and len(data_sales_volume) > 0:
                stock_data = data_sales_volume[0]  # Lấy phần tử đầu tiên trong danh sách

                data = {
                    'buyForeignQtty': stock_data.get('fBVol'),
                    'sellForeignQtty': stock_data.get('fSVolume'),
                    'ceil_price': stock_data.get('c'),
                    'floor_price': stock_data.get('f')
                }
                return data
            else:
                if attempt < max_retries - 1:
                    time.sleep(1)
                    continue
                return None

        except requests.exceptions.RequestException as e:
            print(f"Attempt {attempt+1} failed for {symbol}: {e}")
            if attempt < max_retries - 1:
                time.sleep(1)
                continue
            return None
    
    print(f"❌ Failed to download sales data for {symbol} after {max_retries} attempts in {time.time() - start_time:.2f}s")
    return None
