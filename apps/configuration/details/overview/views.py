import apps.trading.service
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from common.success.types import SuccessType
from common.errors.types import ErrorType

from apps.account.detail.services import AccountService
from .services import ConfigurationOverviewServices
from ..serializers import ConfigurationSerializers
from ...candle.models import Candle
from ...type.models import ConfigurationType

from apps.trading.views import TradingViews, active_trading_threads
from apps.trading.service.hand_trade_state import start_hand_trade_session, stop_hand_trade_session
from common.types import CommonTypeSerivce
from common.permissions.custom_permissions import ExchangeActionPermission
from common.errors.messages import ErrorMessages
from common.success.messages import SuccessMessage


from datetime import datetime

class ConfigurationOverviewViews(APIView):
    serializers = ConfigurationSerializers
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        user = request.user
        data = ConfigurationOverviewServices.get_detail_stock_configurations(user=user)
        return Response(data, status=status.HTTP_200_OK)
        
    
    def post(self, request):
        user = request.user
        data = request.data
       
        res_type, res_data = ConfigurationOverviewServices.create_overview_configuration(user=user,init_overview_data=data)
        
        if CommonTypeSerivce.check_response_type(res_type=res_type):
            return Response({'data': res_data}, status=status.HTTP_201_CREATED)
        else:
            return Response({'error': {'message': ErrorMessages.UPDATE_CONFIGURATION_OVERVIEW_FAILED}}, status=status.HTTP_406_NOT_ACCEPTABLE)   
         
    def put(self, request):
        user = request.user
        data = request.data
        
        res_type, res_data = ConfigurationOverviewServices.update_overview_configuration(user=user, update_overview_data=data)
        
        if CommonTypeSerivce.check_response_type(res_type=res_type):
            return Response({'data': res_data}, status=status.HTTP_200_OK)
        else:
            return Response({'error': res_data}, status=status.HTTP_406_NOT_ACCEPTABLE)

#Tạm thời thêm class để đổi put thành post
class ConfigurationOverviewUpdate(APIView):
    serializers = ConfigurationSerializers
    permission_classes = [IsAuthenticated]
    def post(self, request):
        user = request.user
        data = request.data
        print('check request update data: ', data)
        res_type, res_data = ConfigurationOverviewServices.update_overview_configuration(user=user, update_overview_data=data)
      
        if CommonTypeSerivce.check_response_type(res_type=res_type):
            return Response({'data': res_data}, status=status.HTTP_200_OK)
        else:
            return Response({'error': res_data}, status=status.HTTP_406_NOT_ACCEPTABLE)

#Tạm thời thêm class để đổi delete thành post
class ConfigurationOverviewDelete(APIView):
    serializers = ConfigurationSerializers
    permission_classes = [IsAuthenticated]
    def post(self, request):
        user = request.user
        data = request.data
        
        res_type, res_data = ConfigurationOverviewServices.delete_overview_configuration(user=user, delete_overview_data=data)
        
        if CommonTypeSerivce.check_response_type(res_type=res_type):
            return Response({'data': res_data}, status=status.HTTP_200_OK)
        else:
            return Response({'error': {'message': ErrorMessages.DELETE_CONFIGURATION_OVERVIEW_FAILED}}, status=status.HTTP_406_NOT_ACCEPTABLE)

class ConfigurationOverviewBalance(APIView):
    serializers = ConfigurationSerializers
    permission_classes = [IsAuthenticated]
    def get(self, request):
        user = request.user
        data = ConfigurationOverviewServices.get_stock_balance(user=user)
        return Response(data, status=status.HTTP_200_OK)


class ConfigurationOverviewRequestViews(APIView):
    serializers = ConfigurationSerializers
    permission_classes = [IsAuthenticated]

    def request_buy(self, request):
        stock_id = request.data.get('stock_id')
        symbol = request.data.get('stock_name') or request.data.get('symbol')
        config_id = request.data.get('id')
        try:
            user = request.user
            is_use_chart_action = request.data.get('is_use_chart_action')
            stock_obj = ConfigurationOverviewServices.resolve_stock_for_request(
                user=user, stock_id=stock_id, stock_name=symbol, config_id=config_id
            )
            if stock_obj:
                stock_id = stock_obj.id
                symbol = stock_obj.name

            data_update = {
                'id': config_id,
                'stock_id': stock_id,
                'stock_name': symbol,
                'is_buy_hand': True if request.data.get('is_buy_hand') is None else request.data.get('is_buy_hand'),
                'is_sell_hand': request.data.get('is_sell_hand')
            }       
            status_code, response_data = ConfigurationOverviewServices.update_a_overview_configuration(
                user=user,
                update_overview_data=data_update
            )
            if status_code != SuccessType.UPDATED_SUCCESS:
                return Response(
                    {"error": "Cập nhật thất bại", "details": response_data},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Đồng bộ cờ is_buy_hand=True trên mọi bản ghi Overview của mã & mở phiên mua tay mới trên Redis
            if stock_obj:
                ConfigurationOverviewServices.set_hand_trade_flags(user=user, stock=stock_obj, is_buy_hand=True)
            if symbol:
                start_hand_trade_session(user.id, symbol, "B")

            is_trading_request = TradingViews.request_trading(user, stock_id=stock_id, symbol=symbol, request_buy=True, request_sell=False, volume_sell='', is_use_chart_action=is_use_chart_action)
            if is_trading_request:
                return Response(
                    {"data": response_data},
                    status=status.HTTP_200_OK
                )
            else:
                ConfigurationOverviewRequestViews.stop_request_trade(user, stock_id, stock_name=symbol, side="B")
                return Response(
                    {"data": {"message": "Yêu cầu mua không thành công"}},
                    status=status.HTTP_400_BAD_REQUEST
                )
        except Exception as e:
            print(f"Lỗi không mong muốn: {e}")
            ConfigurationOverviewRequestViews.stop_request_trade(request.user, stock_id, stock_name=symbol, side="B")
            return Response({"error": str(e)}, status=500)



    def request_sell(self, request):
        stock_id = request.data.get('stock_id')
        symbol = request.data.get('stock_name') or request.data.get('symbol')
        config_id = request.data.get('id')
        try:
            user = request.user
            volume_sell = request.data.get('volume_sell')
            is_use_chart_action = request.data.get('is_use_chart_action')
            stock_obj = ConfigurationOverviewServices.resolve_stock_for_request(
                user=user, stock_id=stock_id, stock_name=symbol, config_id=config_id
            )
            if stock_obj:
                stock_id = stock_obj.id
                symbol = stock_obj.name

            data_update = {
                'id': config_id,
                'stock_id': stock_id,
                'stock_name': symbol,
                'is_buy_hand': request.data.get('is_buy_hand'),
                'is_sell_hand': True if request.data.get('is_sell_hand') is None else request.data.get('is_sell_hand')
            }
            status_code, response_data = ConfigurationOverviewServices.update_a_overview_configuration(
                user=user,
                update_overview_data=data_update
            )
            if status_code != SuccessType.UPDATED_SUCCESS:
                return Response(
                    {"error": "Cập nhật thất bại", "details": response_data},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Đồng bộ cờ is_sell_hand=True trên mọi bản ghi Overview của mã & mở phiên bán tay mới trên Redis
            if stock_obj:
                ConfigurationOverviewServices.set_hand_trade_flags(user=user, stock=stock_obj, is_sell_hand=True)
            if symbol:
                start_hand_trade_session(user.id, symbol, "S")

            is_trading_request = TradingViews.request_trading(user, stock_id=stock_id, symbol=symbol, request_buy=False, request_sell=True, volume_sell=volume_sell, is_use_chart_action=is_use_chart_action)
            if is_trading_request:
                return Response(
                    {"data": response_data},
                    status=status.HTTP_200_OK
                )
            else:
                ConfigurationOverviewRequestViews.stop_request_trade(user, stock_id, stock_name=symbol, side="S")
                return Response(
                    {"data": {"message": "Yêu cầu bán không thành công"}},
                    status=status.HTTP_400_BAD_REQUEST
                )
        except Exception as e:
            print(f"Lỗi không mong muốn: {e}")
            ConfigurationOverviewRequestViews.stop_request_trade(request.user, stock_id, stock_name=symbol, side="S")
            return Response({"error": str(e)}, status=500)
    
    def stop_request(self, request):
        stock_id = request.data.get('stock_id')
        symbol = request.data.get('stock_name') or request.data.get('symbol')
        config_id = request.data.get('id')
        try:
            user = request.user
            stock_obj = ConfigurationOverviewServices.resolve_stock_for_request(
                user=user, stock_id=stock_id, stock_name=symbol, config_id=config_id
            )
            resolved_stock_id = stock_obj.id if stock_obj else stock_id
            resolved_symbol = stock_obj.name if stock_obj else symbol

            # Ghi nhận chiều nào đang bật trước khi tắt để chỉ hủy đúng lệnh chiều đó
            was_buy_hand, was_sell_hand = ConfigurationOverviewServices.get_hand_trade_flags(user, stock_obj)

            # 1. Phát tín hiệu dừng tức thời qua Redis + tắt cờ DB trên toàn bộ bản ghi Overview
            ConfigurationOverviewRequestViews.stop_request_trade(
                user, resolved_stock_id, stock_name=resolved_symbol, config_id=config_id
            )

            # 2. Hủy lệnh PENDING trên sàn SSI theo đúng chiều đang chạy (nếu không rõ thì hủy cả 2)
            cancel_buy = was_buy_hand or (not was_sell_hand)
            cancel_sell = was_sell_hand or (not was_buy_hand)
            if resolved_symbol:
                TradingViews.cancel_request_oder(
                    user,
                    resolved_symbol,
                    cancel_buy=cancel_buy,
                    cancel_sell=cancel_sell,
                    stock_id=resolved_stock_id,
                )
            return Response(
                {"data": {"message": "Dừng mua bán tay thành công"}},
                status=status.HTTP_200_OK
            )
        except Exception as e:
            print(f"Lỗi không mong muốn: {e}")
            ConfigurationOverviewRequestViews.stop_request_trade(
                request.user, stock_id, stock_name=symbol, config_id=config_id
            )
            return Response({"error": str(e)}, status=500)

    def post(self,request):
        if request.path.endswith('/request-stoptrade'):
            return self.stop_request(request)
        elif request.path.endswith('/request-buy'):
            return self.request_buy(request)
        elif request.path.endswith('/request-sell'):
            return self.request_sell(request)
    
    @staticmethod
    def stop_request_trade(user, stock_id=None, stock_name=None, config_id=None, side=None):
        try:
            stock_obj = ConfigurationOverviewServices.resolve_stock_for_request(
                user=user, stock_id=stock_id, stock_name=stock_name, config_id=config_id
            )
            resolved_symbol = stock_obj.name if stock_obj else stock_name

            # 1. Đánh dấu dừng tức thời trên Redis để celery-worker phát hiện ngay (< 1ms)
            if resolved_symbol:
                stop_hand_trade_session(user.id, resolved_symbol, side=side)

            # 2. Cập nhật toàn bộ bản ghi Overview của mã trong DB (không chỉ .first())
            if stock_obj:
                if side == "B":
                    ConfigurationOverviewServices.set_hand_trade_flags(user=user, stock=stock_obj, is_buy_hand=False)
                elif side == "S":
                    ConfigurationOverviewServices.set_hand_trade_flags(user=user, stock=stock_obj, is_sell_hand=False)
                else:
                    ConfigurationOverviewServices.set_hand_trade_flags(
                        user=user, stock=stock_obj, is_buy_hand=False, is_sell_hand=False
                    )
                print(f"stop_request_trade: Yêu cầu mua bán tay cho {stock_obj.name} (id={stock_obj.id}) đã được dừng.")
            else:
                # Fallback theo cơ chế cũ nếu chưa tìm được Stock object
                data_update = {
                    'id': config_id,
                    'stock_id': stock_id,
                    'stock_name': stock_name,
                    'is_buy_hand': False,
                    'is_sell_hand': False,
                }
                status_code, _ = ConfigurationOverviewServices.update_a_overview_configuration(
                    user=user,
                    update_overview_data=data_update
                )
                if status_code == SuccessType.UPDATED_SUCCESS:
                    print(f"stop_request_trade: Yêu cầu mua bán tay cho {stock_id or stock_name} đã được dừng.")
                else:
                    print(f"stop_request_trade: Không thể cập nhật trạng thái dừng giao dịch cho {stock_id or stock_name}.")

            # Kiểm tra và dừng tiến trình cục bộ nếu có
            key = f"{user.id}_{stock_obj.id if stock_obj else stock_id}"
            if key in active_trading_threads:
                stop_event = active_trading_threads[key]['stop_event']
                stop_event.set()
                active_trading_threads[key]['thread'].join(timeout=5)
                del active_trading_threads[key]
                print(f"Đã dừng tiến trình giao dịch cho {key}.")

        except Exception as e:
            print(f"Lỗi trong quá trình dừng giao dịch: {e}")