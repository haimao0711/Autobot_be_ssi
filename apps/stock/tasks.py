from celery import shared_task
from celery.utils.log import get_task_logger
from django.db import close_old_connections
from .services import StockService
from .models import StockM1, StockM5, StockM15, StockH1, StockD1
from datetime import datetime, timedelta
import logging

logger = get_task_logger(__name__)

def _disable_unused_periodic_task(task_name: str) -> None:
    """Tự động tắt PeriodicTask cũ còn sót trong DB Celery Beat để không gọi VNDirect thừa nữa."""
    try:
        from django_celery_beat.models import PeriodicTask
        PeriodicTask.objects.filter(name=task_name, enabled=True).update(enabled=False)
    except Exception as e:
        logger.warning(f"Không thể tự động tắt PeriodicTask {task_name}: {e}")


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def download_stock_data_w1_task(self):
    """Đã tắt để giảm tải VNDirect (không có thành phần nào đọc bảng StockW1)."""
    close_old_connections()
    _disable_unused_periodic_task('download_stock_data_w1')
    logger.info('⏭️ Bỏ qua download_stock_data_w1_task (đã tắt để giảm tải VNDirect).')
    return None

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def download_stock_data_d1_task(self):
    """
    Celery task để download dữ liệu stock D1 (ngày)
    Chạy hàng ngày lúc 9:00
    """
    try:
        close_old_connections()
        logger.info('Celery job download D1 is running...')
        result = StockService.download_and_imported_data_to_datbase_chart_d1()
        logger.info('Celery job download D1 completed successfully')
        return result
    except Exception as exc:
        logger.error(f'Error in download_stock_data_d1_task: {exc}')
        raise self.retry(exc=exc)
    finally:
        close_old_connections()

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def download_stock_data_h1_task(self):
    """Đã tắt để giảm tải VNDirect (không có thành phần nào đọc bảng StockH1)."""
    close_old_connections()
    _disable_unused_periodic_task('download_stock_data_h1')
    logger.info('⏭️ Bỏ qua download_stock_data_h1_task (đã tắt để giảm tải VNDirect).')
    return None

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def download_stock_data_m15_task(self):
    """Đã tắt để giảm tải VNDirect (không có thành phần nào đọc bảng StockM15)."""
    close_old_connections()
    _disable_unused_periodic_task('download_stock_data_m15')
    logger.info('⏭️ Bỏ qua download_stock_data_m15_task (đã tắt để giảm tải VNDirect).')
    return None

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def download_stock_data_m5_task(self):
    """Đã tắt để giảm tải VNDirect (không có thành phần nào đọc bảng StockM5)."""
    close_old_connections()
    _disable_unused_periodic_task('download_stock_data_m5')
    logger.info('⏭️ Bỏ qua download_stock_data_m5_task (đã tắt để giảm tải VNDirect).')
    return None

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def download_stock_data_m1_task(self):
    """
    Celery task để cập nhật giá M1 (dùng VPS bulk ~0.3s, có khóa chống chồng lượt giữa 2 worker).
    Chạy mỗi phút từ 9:00-15:00.
    """
    lock_key = "stock:m1_sync_lock"
    lock_acquired = False
    redis_client = None
    try:
        close_old_connections()
        try:
            from apps.trading.service.hand_trade_state import _get_redis
            redis_client = _get_redis()
            if redis_client is not None:
                lock_acquired = bool(redis_client.set(lock_key, "1", nx=True, ex=50))
                if not lock_acquired:
                    logger.info('⏭️ Bỏ qua download_stock_data_m1_task vì lượt M1 trước chưa hoàn tất.')
                    return None
        except Exception as lock_err:
            logger.warning(f'Không thể lấy Redis lock cho M1 task: {lock_err}')

        logger.info('Celery job download M1 is running (VPS bulk)...')
        result = StockService.download_and_imported_data_to_datbase_chart_m1()
        logger.info(f'Celery job download M1 completed successfully ({result} records)')
        return result
    except Exception as exc:
        logger.error(f'Error in download_stock_data_m1_task: {exc}')
        raise self.retry(exc=exc)
    finally:
        if lock_acquired and redis_client is not None:
            try:
                redis_client.delete(lock_key)
            except Exception:
                pass
        close_old_connections()

@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def delete_old_stock_records_task(self):
    """
    Celery task để xóa các bản ghi stock cũ
    Chạy hàng giờ từ 9:00-15:00
    """
    try:
        close_old_connections()
        logger.info('Celery job delete old records is running...')
        
        # Định nghĩa chính sách lưu trữ cho mỗi model (số ngày)
        retention_policy = {
            StockM1: 5,     # 5 ngày
            StockM5: 7,     # 1 tuần
            StockM15: 7,    # 1 tuần
            StockH1: 14,    # 2 tuần
            StockD1: 60,    # 2 tháng (tạm tính là 60 ngày)
        }

        batch_size = 1000  # Số lượng bản ghi xóa mỗi lần
        logger.info("Bắt đầu xóa các bản ghi cũ...")

        for model, days in retention_policy.items():
            cutoff_datetime = datetime.now() - timedelta(days=days)
            cutoff_ts = int(cutoff_datetime.timestamp())
            model_name = model.__name__
            logger.info(f"Bắt đầu xóa các bản ghi cũ cho {model_name} (dữ liệu trước {cutoff_datetime})...")
            
            while True:
                # Lấy danh sách ID của các bản ghi cũ (theo cutoff_ts, giới hạn batch_size)
                old_records = model.objects.filter(time__lt=cutoff_ts).values_list('id', flat=True)[:batch_size]
                
                if not old_records:
                    break
                
                # Xóa các bản ghi cũ
                deleted_count = model.objects.filter(id__in=old_records).delete()[0]
                logger.info(f"Đã xóa {deleted_count} bản ghi cũ cho {model_name}")
                
                # Nếu số lượng xóa ít hơn batch_size, có nghĩa đã xóa hết
                if deleted_count < batch_size:
                    break
            
            logger.info(f"Hoàn thành xóa dữ liệu cũ cho {model_name}")
        
        logger.info('Celery job delete old records completed successfully')
        return True
        
    except Exception as exc:
        logger.error(f'Error in delete_old_stock_records_task: {exc}')
        raise self.retry(exc=exc)
    finally:
        close_old_connections()

@shared_task(bind=True, max_retries=3, default_retry_delay=300)
def sync_stocks_from_exchange_task(self):
    """
    Celery task để đồng bộ danh sách mã cổ phiếu từ sàn chứng khoán.
    Chạy định kỳ để cập nhật các mã mới niêm yết.
    """
    try:
        close_old_connections()
        logger.info('Celery job sync stocks from exchange is running...')
        result = StockService.sync_stocks_from_exchange()
        logger.info(f'Celery job sync stocks completed: {result}')
        return result
    except Exception as exc:
        logger.error(f'Error in sync_stocks_from_exchange_task: {exc}')
        raise self.retry(exc=exc)
    finally:
        close_old_connections()
