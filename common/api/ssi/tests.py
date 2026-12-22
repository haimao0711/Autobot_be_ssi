"""Unit tests cho SSI FastConnect API v3 client, signature và handler."""
import base64
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
from Crypto.PublicKey import RSA

from common.api.ssi import client as ssi_client
from common.api.ssi import handler
from common.api.ssi import signature


# Sinh 1 key RSA mẫu để test
_RSA_TEST = RSA.generate(1024)
_N_B64 = base64.b64encode(_RSA_TEST.n.to_bytes((_RSA_TEST.n.bit_length() + 7) // 8, "big")).decode()
_E_B64 = base64.b64encode(_RSA_TEST.e.to_bytes((_RSA_TEST.e.bit_length() + 7) // 8, "big")).decode()
_D_B64 = base64.b64encode(_RSA_TEST.d.to_bytes((_RSA_TEST.d.bit_length() + 7) // 8, "big")).decode()
_P_B64 = base64.b64encode(_RSA_TEST.p.to_bytes((_RSA_TEST.p.bit_length() + 7) // 8, "big")).decode()
_Q_B64 = base64.b64encode(_RSA_TEST.q.to_bytes((_RSA_TEST.q.bit_length() + 7) // 8, "big")).decode()
_XML_KEY = f"<RSAKeyValue><Modulus>{_N_B64}</Modulus><Exponent>{_E_B64}</Exponent><D>{_D_B64}</D><P>{_P_B64}</P><Q>{_Q_B64}</Q></RSAKeyValue>"


ACCOUNT = SimpleNamespace(
    name="user_test",
    account_num="0901351",
    broker="ssi",
    ssi_consumer_id="test_api_key",
    ssi_consumer_secret="test_api_secret",
    ssi_private_key_path=_XML_KEY,
    ssi_two_fa_type=1,
    ssi_pin="",
)


class SSISignatureTest(TestCase):
    def test_load_and_sign_xml_key(self):
        sig = signature.sign_payload(ACCOUNT.ssi_consumer_secret, '{"symbol":"SSI"}', _XML_KEY)
        self.assertTrue(len(sig) > 0)
        # Verify base64
        decoded_sig = base64.b64decode(sig)
        self.assertEqual(len(decoded_sig), 128)  # 1024-bit key = 128 bytes


class SSIClientTest(TestCase):
    def test_ensure_token_fails_without_login(self):
        with patch.object(ssi_client.cache, "get", return_value=None):
            with self.assertRaises(ssi_client.SSIAuthError):
                ssi_client.ensure_token(ACCOUNT)

    def test_ensure_token_success_when_cached(self):
        with patch.object(ssi_client.cache, "get", return_value="jwt_test_token"):
            token = ssi_client.ensure_token(ACCOUNT)
            self.assertEqual(token, "jwt_test_token")

    @patch("requests.post")
    def test_get_access_token_saves_to_cache(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": 200,
            "data": {
                "accessToken": "new_jwt_token",
                "refreshToken": "new_refresh_token",
            },
        }
        mock_post.return_value = mock_resp

        with patch.object(ssi_client.cache, "set") as mock_cache_set:
            token = ssi_client.get_access_token(ACCOUNT, otp="123456")
            self.assertEqual(token, "new_jwt_token")
            self.assertTrue(mock_cache_set.called)

    @patch("requests.post")
    def test_refresh_token_retains_on_network_error(self, mock_post):
        mock_post.side_effect = Exception("Connection timed out")
        with patch.object(ssi_client.cache, "get", side_effect=lambda k: "existing_refresh" if "refresh" in k else None):
            with patch.object(ssi_client.cache, "delete") as mock_delete:
                with self.assertRaises(ssi_client.SSIAuthError):
                    ssi_client.refresh_access_token(ACCOUNT)
                # Đảm bảo không xóa refresh token khi lỗi mạng
                for call_arg in mock_delete.call_args_list:
                    self.assertNotIn("refresh-token", call_arg[0][0])

    @patch("requests.post")
    def test_refresh_token_retains_on_429_or_403(self, mock_post):
        for status_code in (403, 429, 500, 502):
            mock_resp = MagicMock()
            mock_resp.status_code = status_code
            mock_resp.json.return_value = {"status": status_code, "message": "Temporarily unavailable"}
            mock_post.return_value = mock_resp

            with patch.object(ssi_client.cache, "get", side_effect=lambda k: "existing_refresh" if "refresh" in k else None):
                with patch.object(ssi_client.cache, "delete") as mock_delete:
                    with self.assertRaises(ssi_client.SSIAuthError):
                        ssi_client.refresh_access_token(ACCOUNT)
                    for call_arg in mock_delete.call_args_list:
                        self.assertNotIn("refresh-token", call_arg[0][0])

    @patch("requests.post")
    def test_refresh_token_deleted_only_on_400_or_401(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.json.return_value = {"status": 401, "message": "Invalid refresh token"}
        mock_post.return_value = mock_resp

        with patch.object(ssi_client.cache, "get", side_effect=lambda k: "bad_refresh" if "refresh" in k else None):
            with patch.object(ssi_client.cache, "delete") as mock_delete:
                with self.assertRaises(ssi_client.SSIAuthError):
                    ssi_client.refresh_access_token(ACCOUNT)
                deleted_keys = [c[0][0] for c in mock_delete.call_args_list]
                self.assertTrue(any("refresh-token" in k for k in deleted_keys))

    def test_double_check_returns_new_token_without_api_call(self):
        # Khi luồng khác đã cập nhật access token mới, không gọi post mà return ngay
        with patch.object(ssi_client.cache, "get", return_value="refreshed_by_other_thread"):
            with patch("requests.post") as mock_post:
                token = ssi_client.refresh_access_token(ACCOUNT, old_token="old_expired_token")
                self.assertEqual(token, "refreshed_by_other_thread")
                mock_post.assert_not_called()


class SSIHandlerTest(TestCase):
    def setUp(self):
        self.patches = [
            patch("common.api.ssi.client.get_account", return_value=ACCOUNT),
            patch("common.api.ssi.client.ensure_token", return_value="fake_jwt_token"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    @patch("common.api.ssi.client.send_request")
    def test_handle_buy_service(self, mock_send):
        mock_send.return_value = {
            "status": 200,
            "data": {"orderId": "123456", "clientRequestId": "req-01"},
        }
        res = handler.handle_buy_service("u", "0901351", "", "SSI", "", "", 21.5, 100, "req-01")
        self.assertEqual(res["order_num"], "123456")
        self.assertEqual(res["symbol"], "SSI")
        self.assertEqual(res["price"], 21.5)
        self.assertEqual(res["volume"], 100)

        # Kiểm tra body gửi đi đổi giá 21.5 thành "21500" (string) và buySell="B"
        call_kwargs = mock_send.call_args[1]
        self.assertEqual(call_kwargs["json_body"]["price"], "21500")
        self.assertEqual(call_kwargs["json_body"]["side"], "B")
        self.assertNotIn("buySell", call_kwargs["json_body"])
        self.assertEqual(call_kwargs["json_body"]["quantity"], 100)

    @patch("common.api.ssi.client.send_request")
    def test_handle_orders_not_matched(self, mock_send):
        mock_send.return_value = {
            "status": 200,
            "data": {
                "orders": [
                    {
                        "orderId": "O1",
                        "symbol": "SSI",
                        "side": "B",
                        "price": 21500,
                        "quantity": 100,
                        "filledQuantity": 0,
                        "orderStatus": "NEW",
                    },
                    {
                        "orderId": "O2",
                        "symbol": "SSI",
                        "side": "B",
                        "price": 21500,
                        "quantity": 100,
                        "filledQuantity": 100,
                        "orderStatus": "FILLED",
                    },
                ]
            },
        }
        orders = handler.handle_orders_not_matched("u", "0901351", "SSI", "", "", "", "B")
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["orderNo"], "O1")
        self.assertEqual(orders[0]["showPrice"], 21.5)
        self.assertEqual(orders[0]["volume"], 100)

    @patch("common.api.ssi.client.send_request")
    def test_handle_orders_matched_with_ssi_v3(self, mock_send):
        mock_send.return_value = {
            "status": 200,
            "data": {
                "orderList": [
                    {
                        "orderId": "ORD001",
                        "symbol": "EIB",
                        "side": "S",
                        "filledQty": 100,
                        "avgPrice": 15.15,
                        "inputTime": "2026/11/30 11:28:05",
                        "orderStatus": "FF",
                    },
                    {
                        "orderId": "ORD002",
                        "symbol": "TPB",
                        "side": "B",
                        "filledQuantity": 200,
                        "price": 12.1,
                        "modifiedTime": "2026/11/30 11:30:15",
                        "orderStatus": "FF",
                    },
                ]
            },
        }
        matched_s = handler.handle_orders_matched("u", "0901351", "EIB", "", "", "", "S")
        self.assertEqual(len(matched_s), 1)
        self.assertEqual(matched_s[0]["orderNo"], "ORD001")
        self.assertEqual(matched_s[0]["volume"], 100)
        self.assertEqual(matched_s[0]["showPrice"], 15.15)
        self.assertEqual(matched_s[0]["orderTime"], "11:28:05")

        matched_b = handler.handle_orders_matched("u", "0901351", "TPB", "", "", "", "B")
        self.assertEqual(len(matched_b), 1)
        self.assertEqual(matched_b[0]["orderNo"], "ORD002")
        self.assertEqual(matched_b[0]["volume"], 200)
        self.assertEqual(matched_b[0]["showPrice"], 12.1)
        self.assertEqual(matched_b[0]["orderTime"], "11:30:15")

    def test_extract_time_str(self):
        self.assertEqual(handler._extract_time_str("2026/11/30 11:28:05"), "11:28:05")
        self.assertEqual(handler._extract_time_str("2026-11-30T11:28:05.123Z"), "11:28:05")
        self.assertEqual(handler._extract_time_str("11:28:05"), "11:28:05")
        self.assertEqual(handler._extract_time_str(""), "")
        self.assertEqual(handler._extract_time_str(None), "")

    @patch("common.api.ssi.client.ensure_token", return_value="tok")
    @patch("common.api.ssi.client.send_request")
    def test_place_order_rejected_in_200_response(self, mock_send, _mock_tok):
        mock_send.return_value = {
            "clientRequestId": "req-1",
            "orderId": "ORD_RJ_1",
            "orderStatus": "RJ",
            "message": "Không đủ sức mua",
        }
        res = handler.handle_buy_service("u", "0901351", "", "FPT", "", "", 44.2, 100, "ref1")
        self.assertIsNone(res.get("order_num"))
        self.assertTrue(res.get("is_rejected"))
        self.assertEqual(res.get("status"), "Bị từ chối")
        self.assertIn("RJ", res.get("error", ""))
        self.assertIn("Không đủ sức mua", res.get("error", ""))

    @patch("common.api.ssi.client.send_request")
    def test_handle_check_orders_status(self, mock_send):
        mock_send.return_value = {
            "status": 200,
            "data": {
                "orderList": [
                    {
                        "orderId": "ORD_OK",
                        "symbol": "FPT",
                        "side": "B",
                        "quantity": 200,
                        "filledQty": 0,
                        "orderStatus": "PD",
                        "message": "",
                    },
                    {
                        "orderId": "ORD_RJ",
                        "symbol": "FPT",
                        "side": "B",
                        "quantity": 300,
                        "filledQty": 0,
                        "orderStatus": "RJ",
                        "message": "Vượt sức mua",
                    },
                    {
                        "orderId": "ORD_FF",
                        "symbol": "FPT",
                        "side": "S",
                        "quantity": 100,
                        "filledQty": 100,
                        "orderStatus": "FF",
                        "message": "",
                    },
                ]
            },
        }
        status_map = handler.handle_check_orders_status("u", "0901351", ["ORD_OK", "ORD_RJ", "ORD_FF"])
        self.assertFalse(status_map["ORD_OK"]["is_rejected"])
        self.assertEqual(status_map["ORD_OK"]["display_status"], "Chưa khớp")
        self.assertTrue(status_map["ORD_RJ"]["is_rejected"])
        self.assertEqual(status_map["ORD_RJ"]["display_status"], "Bị từ chối")
        self.assertEqual(status_map["ORD_RJ"]["reason"], "Vượt sức mua")
        self.assertFalse(status_map["ORD_FF"]["is_rejected"])
        self.assertEqual(status_map["ORD_FF"]["display_status"], "Đã khớp")

    @patch("common.api.ssi.client.send_request")
    def test_handle_max_buy_qty_service(self, mock_send):
        # 1. maxBuySell trả về bình thường và làm tròn xuống bội 100
        mock_send.return_value = {
            "status": 200,
            "data": {"maxBuyQty": 560, "purchasingPower": 10000000, "marginRatio": "50%"},
        }
        res = handler.handle_max_buy_qty_service("u", "0901351", "NTL", 12.0, cash_available_fallback=999999999)
        self.assertEqual(res["max_buy_qty"], 500)
        self.assertEqual(res["source"], "maxBuySell")

        # 2. maxBuySell trả về 0 (hết sức mua) phải giữ nguyên 0, KHÔNG fallback nhầm
        mock_send.return_value = {
            "status": 200,
            "data": {"maxBuyQty": 0, "purchasingPower": 0},
        }
        res_zero = handler.handle_max_buy_qty_service("u", "0901351", "NTL", 12.0, cash_available_fallback=50000000)
        self.assertEqual(res_zero["max_buy_qty"], 0)
        self.assertEqual(res_zero["source"], "maxBuySell")

        # 3. Fallback khi API maxBuySell lỗi -> phải tính đúng đơn vị VND (price * 1000 * 1.003)
        mock_send.return_value = {"status": 500, "error": "Service unavailable"}
        res_fb = handler.handle_max_buy_qty_service("u", "0901351", "NTL", 12.0, cash_available_fallback=10000000)
        # 10,000,000 / (12,000 * 1.003) = 830.8 -> làm tròn xuống bội 100 = 800
        self.assertEqual(res_fb["max_buy_qty"], 800)
        self.assertEqual(res_fb["source"], "cash_fallback")

        # 4. Fallback khi còn 1 triệu VND mua NTL giá 12.0 -> 0 CP (không bị lỗi lệch 1000 lần)
        res_fb_low = handler.handle_max_buy_qty_service("u", "0901351", "NTL", 12.0, cash_available_fallback=1000000)
        self.assertEqual(res_fb_low["max_buy_qty"], 0)

    def test_position_metrics_no_t0_double_count(self):
        # 1. Ngày T0 vừa mua khớp 2000 PDR: SSI trả đồng thời boughtQuantity=2000 và t2BuyQuantity=2000
        m1 = handler._position_metrics({
            "symbol": "PDR",
            "quantity": 0,
            "sellableQuantity": 0,
            "boughtQuantity": 2000,
            "t1BuyQuantity": 0,
            "t2BuyQuantity": 2000,
            "avgPrice": 10600,
            "marketPrice": 10750,
        })
        self.assertEqual(m1["quantity"], 2000)
        self.assertEqual(m1["sellable"], 0)

        # 2. Ngày T0 SSI gộp sẵn quantity=2000 (sellable=0) kèm boughtQuantity=2000
        m2 = handler._position_metrics({
            "symbol": "PDR",
            "quantity": 2000,
            "sellableQuantity": 0,
            "boughtQuantity": 2000,
            "t1BuyQuantity": 0,
            "t2BuyQuantity": 0,
            "avgPrice": 10600,
            "marketPrice": 10750,
        })
        self.assertEqual(m2["quantity"], 2000)
        self.assertEqual(m2["sellable"], 0)

        # 3. Ngày T0 SSI gộp sẵn quantity=2000 (sellable=0) kèm boughtQuantity=2000 và t2BuyQuantity=2000
        m3 = handler._position_metrics({
            "symbol": "PDR",
            "quantity": 2000,
            "sellableQuantity": 0,
            "boughtQuantity": 2000,
            "t1BuyQuantity": 0,
            "t2BuyQuantity": 2000,
        })
        self.assertEqual(m3["quantity"], 2000)

        # 4. Ngày T1 hôm sau: boughtQuantity=0, t1BuyQuantity=2000
        m4 = handler._position_metrics({
            "symbol": "PDR",
            "quantity": 0,
            "sellableQuantity": 0,
            "boughtQuantity": 0,
            "t1BuyQuantity": 2000,
            "t2BuyQuantity": 0,
        })
        self.assertEqual(m4["quantity"], 2000)
        self.assertEqual(m4["sellable"], 0)

        # 5. Đang có sẵn 1000 bán được + hôm nay mua thêm 2000 (boughtQuantity=2000, t2BuyQuantity=2000)
        m5 = handler._position_metrics({
            "symbol": "PDR",
            "quantity": 1000,
            "sellableQuantity": 1000,
            "boughtQuantity": 2000,
            "t1BuyQuantity": 0,
            "t2BuyQuantity": 2000,
        })
        self.assertEqual(m5["quantity"], 3000)
        self.assertEqual(m5["sellable"], 1000)

        # 6. Đang có sẵn 1000 bán được + hôm qua mua 1000 (t1=1000) + hôm nay mua 2000 (t0=2000, t2=2000)
        m6 = handler._position_metrics({
            "symbol": "PDR",
            "quantity": 1000,
            "sellableQuantity": 1000,
            "boughtQuantity": 2000,
            "t1BuyQuantity": 1000,
            "t2BuyQuantity": 2000,
        })
        self.assertEqual(m6["quantity"], 4000)
        self.assertEqual(m6["sellable"], 1000)

    def test_position_metrics_csv_sell_and_buy_t1_scenarios(self):
        # Kịch bản thực tế CSV: có sẵn 500, Thứ 6 mua thêm 600 (T1), Thứ 2 bán 500 (T0 bán) -> phải còn 600, sellable=0
        # 1a. SSI trả quantity=600 (đã trừ 500 bán, gộp 600 T1), soldQuantity=500, t2SellQuantity=500, t1BuyQuantity=600
        c1 = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 600,
            "sellableQuantity": 0,
            "soldQuantity": 500,
            "t2SellQuantity": 500,
            "t1BuyQuantity": 600,
        })
        self.assertEqual(c1["quantity"], 600)
        self.assertEqual(c1["sellable"], 0)

        # 1b. SSI trả quantity=1100 (chưa trừ 500 bán, gộp 600 T1)
        c2 = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 1100,
            "sellableQuantity": 0,
            "soldQuantity": 500,
            "t2SellQuantity": 500,
            "t1BuyQuantity": 600,
        })
        self.assertEqual(c2["quantity"], 600)
        self.assertEqual(c2["sellable"], 0)

        # 1c. SSI trả quantity=500 (chỉ hàng đã về chưa trừ bán), t1BuyQuantity=600
        c3 = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 500,
            "sellableQuantity": 0,
            "soldQuantity": 500,
            "t2SellQuantity": 500,
            "t1BuyQuantity": 600,
        })
        self.assertEqual(c3["quantity"], 600)
        self.assertEqual(c3["sellable"], 0)

        # 1d. SSI trả quantity=0 (đã trừ 500 bán khỏi settled), t1BuyQuantity=600
        c4 = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 0,
            "sellableQuantity": 0,
            "soldQuantity": 500,
            "t2SellQuantity": 500,
            "t1BuyQuantity": 600,
        })
        self.assertEqual(c4["quantity"], 600)
        self.assertEqual(c4["sellable"], 0)

        # 2. sellableQuantity=0 KHÔNG được fallback nhầm sang tradableQuantity
        c_trad = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 600,
            "sellableQuantity": 0,
            "tradableQuantity": 600,
            "t1BuyQuantity": 600,
        })
        self.assertEqual(c_trad["quantity"], 600)
        self.assertEqual(c_trad["sellable"], 0)

        # 3. Mua gom 2 phiên bằng nhau (2000 đã về + 2000 T1) -> phải là 4000, không bị xóa t1
        c_eq = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 2000,
            "sellableQuantity": 2000,
            "t1BuyQuantity": 2000,
        })
        self.assertEqual(c_eq["quantity"], 4000)
        self.assertEqual(c_eq["sellable"], 2000)

        # 4. Bán hết 500 CP trong ngày (không có T1/T2), dù totalQuantity vẫn là 500 -> qty=0
        c_sold_all = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 500,
            "sellableQuantity": 0,
            "soldQuantity": 500,
            "t2SellQuantity": 500,
            "totalQuantity": 500,
        })
        self.assertEqual(c_sold_all["quantity"], 0)
        self.assertEqual(c_sold_all["sellable"], 0)

        # 5. Bán 1 phần 500 trên 2000 CP (cả trường hợp quantity chưa trừ lẫn đã trừ) -> 1500
        c_part1 = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 2000,
            "sellableQuantity": 1500,
            "soldQuantity": 500,
            "t2SellQuantity": 500,
            "totalQuantity": 2000,
        })
        self.assertEqual(c_part1["quantity"], 1500)
        self.assertEqual(c_part1["sellable"], 1500)

        c_part2 = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 1500,
            "sellableQuantity": 1500,
            "soldQuantity": 500,
            "t2SellQuantity": 500,
        })
        self.assertEqual(c_part2["quantity"], 1500)
        self.assertEqual(c_part2["sellable"], 1500)

        # 6. Đang treo lệnh bán 1000 chưa khớp (sellingQuantity=1000) + mua thêm 1000 T0 -> 3000, sellable=1000
        c_open_sell = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 2000,
            "sellableQuantity": 1000,
            "sellingQuantity": 1000,
            "boughtQuantity": 1000,
            "t2BuyQuantity": 1000,
        })
        self.assertEqual(c_open_sell["quantity"], 3000)
        self.assertEqual(c_open_sell["sellable"], 1000)

        # 7. Bán 1000 và mua lại 1000 cùng ngày Thứ 6, xem vào Thứ 2 (T1) -> phải còn 1000
        c_flip = handler._position_metrics({
            "symbol": "CSV",
            "quantity": 1000,
            "sellableQuantity": 0,
            "t1SellQuantity": 1000,
            "t1BuyQuantity": 1000,
        })
        self.assertEqual(c_flip["quantity"], 1000)
        self.assertEqual(c_flip["sellable"], 0)

    @patch("common.api.ssi.handler._get_positions")
    def test_handle_stock_balance_aggregates_and_ignores_sold_out(self, mock_get_pos):
        mock_get_pos.return_value = [
            {"symbol": "CSV", "quantity": 400, "sellableQuantity": 400, "avgPrice": 40000, "marketPrice": 42000},
            {"symbol": "CSV", "quantity": 200, "sellableQuantity": 0, "t1BuyQuantity": 200, "avgPrice": 43000, "marketPrice": 42000},
            # Mã đã bán hết nhưng SSI vẫn giữ avgPrice > 0 -> không được đếm vào danh mục
            {"symbol": "HPG", "quantity": 0, "sellableQuantity": 0, "avgPrice": 26000, "marketPrice": 26500},
        ]
        res = handler.handle_stock_balance_service("u", "0901351", "CSV", "", "", "", "S")
        self.assertEqual(res["number_stock_existing"], 1)
        self.assertEqual(res["symbols_existing"], ["CSV"])
        self.assertEqual(res["stock_balance"]["actual_vol"], 600)
        self.assertEqual(res["stock_balance"]["available_vol"], 400)
        self.assertAlmostEqual(res["stock_balance"]["avg_price"], 41.0)

    @patch("common.api.ssi.client.send_request")
    def test_handle_cash_balance_service(self, mock_send):
        mock_send.return_value = {
            "status": 200,
            "data": {
                "equity": {
                    "accountBalance": 100000000,
                    "withdrawable": 50000000,
                    "purchasingPower": 80000000,
                }
            },
        }
        res = handler.handle_cash_balance_service("u", "0901351", "", "", "")
        self.assertEqual(res["cash_balance"], 50000000)
        self.assertEqual(res["total_assets"], 100000000)
        self.assertEqual(res["cash_available"], 80000000)


class LadderPricesTest(TestCase):
    def test_ladder_prices_no_duplicate(self):
        from apps.trading.service.math_utils import calculate_ladder_prices
        # Test case thực tế FPT giá 44.65, add 0.4, step 0.1, 6 lệnh
        buy_prices = calculate_ladder_prices(44.65, 0.4, 0.1, 6, "B", min_price=40.0)
        self.assertEqual(buy_prices, [44.2, 44.1, 44.0, 43.9, 43.8, 43.7])
        self.assertEqual(len(buy_prices), len(set(buy_prices)))

        # Test case bán
        sell_prices = calculate_ladder_prices(44.65, 0.4, 0.1, 6, "S", max_price=50.0)
        self.assertEqual(sell_prices, [45.0, 45.1, 45.2, 45.3, 45.4, 45.5])
        self.assertEqual(len(sell_prices), len(set(sell_prices)))

        # Test case tránh trùng với giá lệnh nhạy cảm đã đặt
        buy_with_sens = calculate_ladder_prices(44.65, 0.4, 0.1, 6, "B", min_price=40.0, existing_prices={44.2})
        self.assertNotIn(44.2, buy_with_sens)
        self.assertEqual(len(buy_with_sens), len(set(buy_with_sens)))


def _load_patch_realtime_data():
    """Load patch_realtime_data từ apps/trading/service/download.py không cần khởi tạo Django DB."""
    import importlib.util
    import os
    import sys
    import types
    import pandas  # noqa: F401 - pre-import để patch.dict không unload pandas/numpy
    import pytz  # noqa: F401
    import requests  # noqa: F401
    from apps.configuration.candle.enums import CandleEnum  # noqa: F401

    module_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "apps", "trading", "service", "download.py")
    )
    stub_stock_models = types.ModuleType("apps.stock.models")
    stub_stock_models.Stock = object
    stub_stock_enums = types.ModuleType("apps.stock.enums")
    stub_stock_enums.DownloadStatusEnum = SimpleNamespace(NEW=SimpleNamespace(value="NEW"))
    stub_stock_services = types.ModuleType("apps.stock.services")
    stub_stock_services.DownloadService = object
    stub_helper = types.ModuleType("apps.trading.service.helper")
    stub_helper.adding_idicator = lambda *a, **kw: None

    stubs = {
        "apps.stock.models": stub_stock_models,
        "apps.stock.enums": stub_stock_enums,
        "apps.stock.services": stub_stock_services,
        "apps.trading.service.helper": stub_helper,
    }
    with patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("_test_download_module", module_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.patch_realtime_data


class PatchRealtimeDataTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.patch_realtime_data = staticmethod(_load_patch_realtime_data())

    def test_h1_matches_existing_candle_no_fake_append(self):
        from datetime import datetime
        import pandas as pd
        import pytz
        from apps.configuration.candle.enums import CandleEnum

        tz_vn = pytz.timezone("Asia/Ho_Chi_Minh")
        # 2026-12-07 09:00 VN = 02:00 UTC (1796608800), 10:00 VN = 03:00 UTC (1796612400)
        ts_09 = int(tz_vn.localize(datetime(2026, 12, 7, 9, 0, 0)).timestamp())
        ts_10 = int(tz_vn.localize(datetime(2026, 12, 7, 10, 0, 0)).timestamp())
        df = pd.DataFrame([
            {"time": ts_09, "open": 54.8, "high": 55.3, "low": 54.7, "close": 55.2, "volume": 100000},
            {"time": ts_10, "open": 55.2, "high": 55.2, "low": 55.0, "close": 55.1, "volume": 50000},
        ])
        now_vn = tz_vn.localize(datetime(2026, 12, 7, 10, 50, 17))
        # Truyền giá 55000 (đồng) để kiểm tra luôn bước chuẩn hóa về 55.0 (nghìn đồng)
        self.patch_realtime_data(df, 55000, CandleEnum.H1, now_override=now_vn)

        # Phải giữ nguyên 2 nến (KHÔNG append nến giả +7h), D1 vẫn là nến 09:00 VN
        self.assertEqual(len(df), 2)
        self.assertEqual(int(df.iloc[-2]["time"]), ts_09)
        self.assertAlmostEqual(float(df.iloc[-2]["close"]), 55.2)
        self.assertEqual(int(df.iloc[-1]["time"]), ts_10)
        self.assertAlmostEqual(float(df.iloc[-1]["close"]), 55.0)
        self.assertAlmostEqual(float(df.iloc[-1]["low"]), 55.0)

    def test_m5_matches_and_appends_within_session(self):
        from datetime import datetime
        import pandas as pd
        import pytz
        from apps.configuration.candle.enums import CandleEnum

        tz_vn = pytz.timezone("Asia/Ho_Chi_Minh")
        ts_1425 = int(tz_vn.localize(datetime(2026, 12, 7, 14, 25, 0)).timestamp())
        ts_1430 = int(tz_vn.localize(datetime(2026, 12, 7, 14, 30, 0)).timestamp())
        ts_1445 = int(tz_vn.localize(datetime(2026, 12, 7, 14, 45, 0)).timestamp())

        # Trường hợp 1: chưa có nến 14:30 -> append đúng 1 nến 14:30 VN (07:30 UTC)
        df = pd.DataFrame([
            {"time": ts_1425, "open": 55.0, "high": 55.1, "low": 54.9, "close": 55.0, "volume": 12000},
        ])
        self.patch_realtime_data(df, 55.4, CandleEnum.M5, now_override=tz_vn.localize(datetime(2026, 12, 7, 14, 32, 10)))
        self.assertEqual(len(df), 2)
        self.assertEqual(int(df.iloc[-1]["time"]), ts_1430)
        self.assertAlmostEqual(float(df.iloc[-1]["close"]), 55.4)

        # Trường hợp 2: đã có nến 14:45 -> update in-place, không append
        df2 = pd.DataFrame([
            {"time": ts_1445, "open": 55.1, "high": 55.2, "low": 55.0, "close": 55.1, "volume": 20000},
        ])
        self.patch_realtime_data(df2, 55.5, CandleEnum.M5, now_override=tz_vn.localize(datetime(2026, 12, 7, 14, 45, 45)))
        self.assertEqual(len(df2), 1)
        self.assertAlmostEqual(float(df2.iloc[-1]["close"]), 55.5)
        self.assertAlmostEqual(float(df2.iloc[-1]["high"]), 55.5)

    def test_intraday_no_append_outside_trading_hours(self):
        from datetime import datetime
        import pandas as pd
        import pytz
        from apps.configuration.candle.enums import CandleEnum

        tz_vn = pytz.timezone("Asia/Ho_Chi_Minh")
        ts_1100 = int(tz_vn.localize(datetime(2026, 12, 7, 11, 0, 0)).timestamp())
        base_rows = [{"time": ts_1100, "open": 55.0, "high": 55.2, "low": 54.9, "close": 55.1, "volume": 30000}]

        for dt_case in (
            datetime(2026, 12, 7, 8, 45, 0),   # Trước giờ mở cửa
            datetime(2026, 12, 7, 12, 15, 0),  # Nghỉ trưa
            datetime(2026, 12, 7, 16, 0, 0),   # Sau giờ đóng cửa
            datetime(2026, 12, 5, 10, 30, 0),  # Thứ 7
        ):
            df = pd.DataFrame(base_rows)
            self.patch_realtime_data(df, 56.0, CandleEnum.H1, now_override=tz_vn.localize(dt_case))
            self.assertEqual(len(df), 1, f"Không được append nến giả lúc {dt_case}")

    def test_d1_removes_preopen_zero_volume_stub_candle(self):
        from datetime import datetime
        import pandas as pd
        import pytz
        from apps.configuration.candle.enums import CandleEnum

        tz_vn = pytz.timezone("Asia/Ho_Chi_Minh")
        ts_dec04 = int(datetime(2026, 12, 4, 0, 0, 0, tzinfo=pytz.UTC).timestamp())
        ts_dec07 = int(datetime(2026, 12, 7, 0, 0, 0, tzinfo=pytz.UTC).timestamp())
        ts_dec08 = int(datetime(2026, 12, 8, 0, 0, 0, tzinfo=pytz.UTC).timestamp())

        df = pd.DataFrame([
            {"time": ts_dec04, "open": 53.5, "high": 54.2, "low": 53.4, "close": 54.0, "volume": 2000000},
            {"time": ts_dec07, "open": 54.2, "high": 55.4, "low": 54.1, "close": 55.3, "volume": 2500000},
            {"time": ts_dec08, "open": 55.3, "high": 55.3, "low": 55.3, "close": 55.3, "volume": 0},
        ])
        # Lúc 08:56 sáng 08/12 (trước giờ mở cửa), kể cả khi match_price=None
        self.patch_realtime_data(df, None, CandleEnum.D1, now_override=tz_vn.localize(datetime(2026, 12, 8, 8, 56, 0)))

        self.assertEqual(len(df), 2)
        self.assertEqual(int(df.iloc[-1]["time"]), ts_dec07)
        self.assertEqual(int(df.iloc[-2]["time"]), ts_dec04)

    def test_d1_updates_same_day_in_place_and_no_duplicate(self):
        from datetime import datetime
        import pandas as pd
        import pytz
        from apps.configuration.candle.enums import CandleEnum

        tz_vn = pytz.timezone("Asia/Ho_Chi_Minh")
        ts_dec04 = int(datetime(2026, 12, 4, 0, 0, 0, tzinfo=pytz.UTC).timestamp())
        ts_dec07_utc = int(datetime(2026, 12, 7, 0, 0, 0, tzinfo=pytz.UTC).timestamp())

        df = pd.DataFrame([
            {"time": ts_dec04, "open": 53.5, "high": 54.2, "low": 53.4, "close": 54.0, "volume": 2000000},
            {"time": ts_dec07_utc, "open": 54.2, "high": 55.2, "low": 54.1, "close": 55.0, "volume": 1000000},
        ])
        self.patch_realtime_data(df, 55.6, CandleEnum.D1, now_override=tz_vn.localize(datetime(2026, 12, 7, 10, 50, 17)))

        self.assertEqual(len(df), 2)
        self.assertEqual(int(df.iloc[-1]["time"]), ts_dec07_utc)
        self.assertAlmostEqual(float(df.iloc[-1]["close"]), 55.6)
        self.assertAlmostEqual(float(df.iloc[-1]["high"]), 55.6)

        # Trường hợp chưa có nến hôm nay trong giờ giao dịch -> append đúng 1 nến mốc 00:00 UTC
        df_missing = pd.DataFrame([
            {"time": ts_dec04, "open": 53.5, "high": 54.2, "low": 53.4, "close": 54.0, "volume": 2000000},
        ])
        self.patch_realtime_data(df_missing, 54.8, CandleEnum.D1, now_override=tz_vn.localize(datetime(2026, 12, 7, 10, 15, 0)))
        self.assertEqual(len(df_missing), 2)
        self.assertEqual(int(df_missing.iloc[-1]["time"]), ts_dec07_utc)
        self.assertAlmostEqual(float(df_missing.iloc[-1]["close"]), 54.8)

        # Sau 15:00 (ví dụ ngày lễ trùng ngày thường) không append nến giả
        df_holiday = pd.DataFrame([
            {"time": ts_dec04, "open": 53.5, "high": 54.2, "low": 53.4, "close": 54.0, "volume": 2000000},
        ])
        self.patch_realtime_data(df_holiday, 54.0, CandleEnum.D1, now_override=tz_vn.localize(datetime(2026, 12, 7, 16, 0, 0)))
        self.assertEqual(len(df_holiday), 1)

    def test_w1_untouched(self):
        from datetime import datetime
        import pandas as pd
        import pytz
        from apps.configuration.candle.enums import CandleEnum

        tz_vn = pytz.timezone("Asia/Ho_Chi_Minh")
        ts_week = int(tz_vn.localize(datetime(2026, 12, 7, 0, 0, 0)).timestamp())
        df = pd.DataFrame([
            {"time": ts_week, "open": 54.0, "high": 55.0, "low": 53.5, "close": 54.5, "volume": 5000000},
        ])
        self.patch_realtime_data(df, 60.0, CandleEnum.W1, now_override=tz_vn.localize(datetime(2026, 12, 7, 10, 50, 0)))
        self.assertEqual(len(df), 1)
        self.assertAlmostEqual(float(df.iloc[-1]["close"]), 54.5)


def _load_discord_sender_module():
    """Load apps/telegram/sender.py không cần khởi tạo Django DB."""
    import importlib.util
    import os
    import sys
    import types
    import requests  # noqa: F401
    from common.signal.enums import SignalTelegramEnum  # noqa: F401
    from apps.telegram.enum.enums import MessageTypeEnum  # noqa: F401
    from apps.telegram import messages as _tg_messages  # noqa: F401

    module_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "apps", "telegram", "sender.py")
    )
    stub_user_models = types.ModuleType("apps.authencation.user.models")
    stub_user_models.User = object

    with patch.dict(sys.modules, {"apps.authencation.user.models": stub_user_models}):
        spec = importlib.util.spec_from_file_location("_test_discord_sender_module", module_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


class DiscordSenderTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.sender = _load_discord_sender_module()

    def setUp(self):
        # Reset local rate-limit state và tránh gọi Redis thật trong unit test
        self.sender._local_next_ts.clear()
        self.sender._redis_unavailable_until = float("inf")

    def test_split_discord_message_long_multiline_and_single_line(self):
        lines = [f"Dong {i}: " + ("A" * 100) for i in range(30)]
        long_msg = "\n".join(lines)
        chunks = self.sender._split_discord_message(long_msg, max_len=1950)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            self.assertLessEqual(len(ch), 1950)
        self.assertEqual("\n".join(chunks), long_msg)

        # Single line > 1950 chars
        huge_line = "X" * 4200
        chunks2 = self.sender._split_discord_message(huge_line, max_len=1950)
        self.assertEqual(len(chunks2), 3)
        self.assertEqual("".join(chunks2), huge_line)

    def test_429_retries_after_long_cooldown_and_succeeds(self):
        resp_429 = MagicMock(status_code=429, headers={})
        resp_429.json.return_value = {"retry_after": 12.5}
        resp_204 = MagicMock(status_code=204, headers={"X-RateLimit-Remaining": "4", "X-RateLimit-Reset-After": "1.5"})

        mock_session = MagicMock()
        mock_session.post.side_effect = [resp_429, resp_204]

        with patch.object(self.sender.time, "sleep") as mock_sleep:
            ok = self.sender._send_webhook_chunk(mock_session, "https://discord.com/api/webhooks/test/429", "hello")
            self.assertTrue(ok)
            self.assertEqual(mock_session.post.call_count, 2)
            # Đảm bảo đã sleep đúng retry_after (~12.65s) và không bị cắt ở 10s như code cũ
            slept_values = [call[0][0] for call in mock_sleep.call_args_list]
            self.assertTrue(any(v >= 12.5 for v in slept_values))

    def test_permanent_4xx_fails_fast_without_retry(self):
        for code in (400, 401, 403, 404):
            resp_err = MagicMock(status_code=code, text="Bad Request", headers={})
            mock_session = MagicMock()
            mock_session.post.return_value = resp_err
            with patch.object(self.sender.time, "sleep") as mock_sleep:
                ok = self.sender._send_webhook_chunk(mock_session, f"https://discord.com/api/webhooks/test/{code}", "bad")
                self.assertFalse(ok)
                self.assertEqual(mock_session.post.call_count, 1)
                mock_sleep.assert_not_called()

    def test_transient_5xx_retries_and_succeeds(self):
        resp_502 = MagicMock(status_code=502, text="Bad Gateway", headers={})
        resp_204 = MagicMock(status_code=204, headers={"X-RateLimit-Remaining": "3"})
        mock_session = MagicMock()
        mock_session.post.side_effect = [resp_502, resp_204]

        with patch.object(self.sender.time, "sleep") as mock_sleep:
            ok = self.sender._send_webhook_chunk(mock_session, "https://discord.com/api/webhooks/test/502", "retry-ok")
            self.assertTrue(ok)
            self.assertEqual(mock_session.post.call_count, 2)
            self.assertTrue(mock_sleep.called)

    def test_proactive_pacing_on_remaining_zero(self):
        url = "https://discord.com/api/webhooks/test/pacing"
        resp_204 = MagicMock(status_code=204, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "3.5"})
        before = self.sender.time.time()
        self.sender._update_pacing_from_headers(url, resp_204)
        next_ts = self.sender._get_webhook_next_ts(url)
        self.assertGreaterEqual(next_ts - before, 3.5)


class HandTradeStateTest(TestCase):
    def setUp(self):
        from apps.trading.service import hand_trade_state
        self.state = hand_trade_state
        self.state._local_sessions.clear()
        self.state._redis_unavailable_until = float("inf")

    def test_normal_start_attach_and_cleanup(self):
        tok = self.state.start_hand_trade_session(1, "pdr", "B")
        attached = self.state.attach_hand_trade_session(1, "PDR", "B")
        self.assertEqual(attached, tok)
        self.assertTrue(self.state.is_hand_trade_session_active(1, "PDR", "B", expected_token=tok))
        self.assertTrue(self.state.should_cleanup_hand_trade_session(1, "PDR", "B", expected_token=tok))

    def test_stop_before_worker_attaches_blocks_execution(self):
        self.state.start_hand_trade_session(1, "CSV", "B")
        self.state.stop_hand_trade_session(1, "CSV", side="B")
        attached = self.state.attach_hand_trade_session(1, "CSV", "B", db_flag_active=True)
        self.assertIsNone(attached)
        self.assertFalse(self.state.is_hand_trade_session_active(1, "CSV", "B", expected_token=attached))

    def test_stop_then_immediate_restart_does_not_clobber_new_session(self):
        t1 = self.state.start_hand_trade_session(1, "VNM", "B")
        attached_1 = self.state.attach_hand_trade_session(1, "VNM", "B")
        self.assertEqual(attached_1, t1)

        # User bấm Ngừng rồi bấm Mua lại ngay trước khi luồng cũ kịp thoát
        self.state.stop_hand_trade_session(1, "VNM", side="B")
        t2 = self.state.start_hand_trade_session(1, "VNM", "B")
        self.assertNotEqual(t1, t2)

        # Luồng cũ phải phát hiện đã bị thay thế và KHÔNG được cleanup đè lên phiên mới
        self.assertFalse(self.state.is_hand_trade_session_active(1, "VNM", "B", expected_token=t1))
        self.assertFalse(self.state.should_cleanup_hand_trade_session(1, "VNM", "B", expected_token=t1))

        # Phiên mới vẫn hoạt động bình thường
        self.assertTrue(self.state.is_hand_trade_session_active(1, "VNM", "B", expected_token=t2))

    def test_buy_and_sell_sides_isolated(self):
        tb = self.state.start_hand_trade_session(1, "FPT", "B")
        ts = self.state.start_hand_trade_session(1, "FPT", "S")
        self.state.stop_hand_trade_session(1, "FPT", side="B")
        self.assertFalse(self.state.is_hand_trade_session_active(1, "FPT", "B", expected_token=tb))
        self.assertTrue(self.state.is_hand_trade_session_active(1, "FPT", "S", expected_token=ts))

        # Stop không truyền side -> dừng cả 2 chiều
        self.state.stop_hand_trade_session(1, "FPT", side=None)
        self.assertFalse(self.state.is_hand_trade_session_active(1, "FPT", "S", expected_token=ts))

    def test_has_active_hand_trade_session_blocks_auto_until_finished(self):
        self.assertFalse(self.state.has_active_hand_trade_session(1, "CEO"))

        tok_buy = self.state.start_hand_trade_session(1, "CEO", "B")
        self.assertTrue(self.state.has_active_hand_trade_session(1, "CEO"))

        # Khi luồng mua tay kết thúc bình thường -> cleanup xóa key -> trả lại cho luồng auto
        self.assertTrue(self.state.should_cleanup_hand_trade_session(1, "CEO", "B", expected_token=tok_buy))
        self.assertFalse(self.state.has_active_hand_trade_session(1, "CEO"))

        # Khi đang bán tay -> chặn auto, khi bấm Ngừng -> trả lại cho auto sau khi thoát
        tok_sell = self.state.start_hand_trade_session(1, "CEO", "S")
        self.assertTrue(self.state.has_active_hand_trade_session(1, "CEO"))
        self.state.stop_hand_trade_session(1, "CEO", side="S")
        self.assertFalse(self.state.has_active_hand_trade_session(1, "CEO"))
        self.assertTrue(self.state.should_cleanup_hand_trade_session(1, "CEO", "S", expected_token=tok_sell))

    def test_take_profit_active_session_lifecycle(self):
        self.assertFalse(self.state.has_active_take_profit_session(1, "VNM"))
        tok = self.state.start_take_profit_session(1, "vnm")
        self.assertTrue(self.state.has_active_take_profit_session(1, "VNM"))

        # Clear sai token không được xóa nhầm phiên đang chạy
        self.state.clear_take_profit_session(1, "VNM", expected_token="wrong-token")
        self.assertTrue(self.state.has_active_take_profit_session(1, "VNM"))

        # Clear đúng token -> xóa sạch và trả về bình thường
        self.state.clear_take_profit_session(1, "VNM", expected_token=tok)
        self.assertFalse(self.state.has_active_take_profit_session(1, "VNM"))

    def test_trading_scan_lock_prevents_overlap_and_validates_token(self):
        self.assertFalse(self.state.is_trading_scan_locked(99))
        tok1 = self.state.acquire_trading_scan_lock(99, ttl_seconds=55)
        self.assertIsNotNone(tok1)
        self.assertTrue(self.state.is_trading_scan_locked(99))

        # Lượt mới đến khi lượt cũ chưa xong -> không chiếm được khóa
        tok2 = self.state.acquire_trading_scan_lock(99, ttl_seconds=55)
        self.assertIsNone(tok2)

        # Nhả sai token không được giải phóng khóa
        self.state.release_trading_scan_lock(99, "wrong-token")
        self.assertTrue(self.state.is_trading_scan_locked(99))

        # Nhả đúng token -> mở khóa cho lượt tiếp theo
        self.state.release_trading_scan_lock(99, tok1)
        self.assertFalse(self.state.is_trading_scan_locked(99))
        tok3 = self.state.acquire_trading_scan_lock(99, ttl_seconds=55)
        self.assertIsNotNone(tok3)
        self.state.release_trading_scan_lock(99, tok3)

    def test_bulk_vps_snapshot_and_raw_candle_cache(self):
        import importlib.util
        import os
        import sys
        import types
        import pandas as pd
        import pytz  # noqa: F401
        import requests  # noqa: F401
        from apps.configuration.candle.enums import CandleEnum

        module_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "apps", "trading", "service", "download.py")
        )
        stub_stock_models = types.ModuleType("apps.stock.models")
        stub_stock_models.Stock = object
        stub_stock_enums = types.ModuleType("apps.stock.enums")
        stub_stock_enums.DownloadStatusEnum = SimpleNamespace(NEW=SimpleNamespace(value="NEW"))
        stub_stock_services = types.ModuleType("apps.stock.services")
        stub_stock_services.DownloadService = object
        stub_helper = types.ModuleType("apps.trading.service.helper")
        stub_helper.adding_idicator = lambda *a, **kw: None
        stubs = {
            "apps.stock.models": stub_stock_models,
            "apps.stock.enums": stub_stock_enums,
            "apps.stock.services": stub_stock_services,
            "apps.trading.service.helper": stub_helper,
        }
        with patch.dict(sys.modules, stubs):
            spec = importlib.util.spec_from_file_location("_test_download_opt_module", module_path)
            dl_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(dl_mod)

        # 1. Test download_market_snapshot_bulk (dùng thread-local _get_vps_session)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = [
            {"sym": "VNM", "lastPrice": 52.3, "fBVol": "84030", "fSVolume": "74130", "c": 55.4, "f": 48.2},
            {"sym": "PDR", "lastPrice": 0, "fBVol": "0", "fSVolume": "190", "c": 11.0, "f": 9.58},
        ]
        vps_sess = dl_mod._get_vps_session()
        with patch.object(vps_sess, "get", return_value=mock_resp) as mock_get:
            snap = dl_mod.download_market_snapshot_bulk(["VNM", "PDR", "VNM"], batch_size=50)
            self.assertEqual(mock_get.call_count, 1)
            self.assertAlmostEqual(snap["VNM"]["matchPrice"], 52.3)
            self.assertEqual(snap["VNM"]["buyForeignQtty"], "84030")
            self.assertIsNone(snap["PDR"]["matchPrice"])

        # 2. Test _StockRawCandleCache: cache D1/W1 (trả copy độc lập, có jitter), KHÔNG cache H1/M5
        dl_mod._StockRawCandleCache.clear()
        df_d1 = pd.DataFrame([{"time": 1796601600, "open": 50.0, "high": 51.0, "low": 49.0, "close": 50.5, "volume": 1000}])
        dl_mod._StockRawCandleCache.set("VNM", CandleEnum.D1.value, df_d1)
        dl_mod._StockRawCandleCache.set("VNM", CandleEnum.H1.value, df_d1)

        got_d1 = dl_mod._StockRawCandleCache.get("VNM", CandleEnum.D1.value)
        self.assertIsNotNone(got_d1)
        got_d1.at[0, "close"] = 99.9
        # Bản trong cache gốc không bị sửa theo
        self.assertAlmostEqual(float(dl_mod._StockRawCandleCache.get("VNM", CandleEnum.D1.value).at[0, "close"]), 50.5)
        # Intraday H1 không được cache
        self.assertIsNone(dl_mod._StockRawCandleCache.get("VNM", CandleEnum.H1.value))

        # 3. Test VNIndexManager.prewarm deduplicate & bỏ qua OFF
        vn_calls = []
        with patch.object(dl_mod.VNIndexManager, "get_data", side_effect=lambda s, c: vn_calls.append(c)):
            dl_mod.VNIndexManager.prewarm(
                SimpleNamespace(symbol="VNINDEX"),
                [CandleEnum.W1, CandleEnum.H1, CandleEnum.W1, "OFF", None, CandleEnum.M5],
            )
        self.assertEqual(vn_calls, [CandleEnum.W1, CandleEnum.H1, CandleEnum.M5])

    def test_get_active_session_symbols_batch_and_scan_lock_ttl(self):
        # TTL mặc định phải >= 180s để không tự hết hạn ở giây 55 gây chồng lượt
        self.assertGreaterEqual(self.state.SCAN_LOCK_DEFAULT_TTL, 180)

        # Kiểm tra batch lấy các mã đang có phiên mua/bán tay hoặc chốt lãi
        self.state.start_hand_trade_session(7, "HSG", "B")
        self.state.start_hand_trade_session(7, "CII", "S")
        self.state.stop_hand_trade_session(7, "CII", "S")
        self.state.start_take_profit_session(7, "VCI")

        active = self.state.get_active_session_symbols(7, ["hsg", "CII", "VCI", "HAG"])
        self.assertEqual(active, {"HSG", "VCI"})

    def test_download_data_single_w1_uses_10s_timeout_and_thread_local_session(self):
        import importlib.util
        import os
        import sys
        import threading
        import types
        from apps.configuration.candle.enums import CandleEnum
        from apps.stock import enums as stock_enums

        module_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "apps", "stock", "services.py")
        )
        stub_pkg = types.ModuleType("apps.stock")
        stub_pkg.__path__ = [os.path.dirname(module_path)]
        stub_serializers = types.ModuleType("apps.stock.serializers")
        stub_serializers.StockSerializer = object
        stub_models = types.ModuleType("apps.stock.models")
        for attr in ("Stock", "StockW1", "StockD1", "StockH1", "StockM15", "StockM5", "StockM1"):
            setattr(stub_models, attr, object)
        stub_trading_enums = types.ModuleType("apps.trading.enum.enums")
        stub_trading_enums.ChartType = object

        stubs = {
            "apps.stock": stub_pkg,
            "apps.stock.serializers": stub_serializers,
            "apps.stock.models": stub_models,
            "apps.stock.enums": stock_enums,
            "apps.trading.enum.enums": stub_trading_enums,
        }
        with patch.dict(sys.modules, stubs):
            spec = importlib.util.spec_from_file_location("apps.stock.services", module_path)
            stock_services = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(stock_services)

        # 1. Mỗi thread phải có session riêng và từ chối lưu cookie WAF
        sessions = []
        def _collect():
            sessions.append(stock_services._get_http_session())

        t1 = threading.Thread(target=_collect)
        t2 = threading.Thread(target=_collect)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(len(sessions), 2)
        self.assertIsNot(sessions[0], sessions[1])
        self.assertEqual(tuple(sessions[0].cookies._policy.allowed_domains()), ())

        # 2. download_data_single(W1) phải truyền timeout_per_request=10 (không ghi đè thành 3s)
        dummy_stock = SimpleNamespace(id=1, symbol="HSG")
        with patch.object(stock_services.DownloadService, "download_data_weekly", return_value="OK") as mock_w1:
            res = stock_services.DownloadService.download_data_single(dummy_stock, CandleEnum.W1, 0)
            self.assertEqual(res, "OK")
            mock_w1.assert_called_once_with(dummy_stock, 0, 3, 10)

        # 3. download_data phải tái sử dụng _get_http_session() với tuple (connect_timeout, read_timeout)
        stock_services._reset_vndirect_circuit_breaker()
        mock_http_resp = MagicMock()
        mock_http_resp.status_code = 200
        mock_http_resp.content = b'{"s":"ok","t":[1797908000],"o":[10.0],"h":[10.5],"l":[9.9],"c":[10.2],"v":[1000]}'
        mock_http_resp.json.side_effect = lambda: {"s": "ok", "t": [1797908000], "o": [10.0], "h": [10.5], "l": [9.9], "c": [10.2], "v": [1000]}
        sess = stock_services._get_http_session()
        with patch.object(sess, "get", return_value=mock_http_resp) as mock_sess_get:
            rows = stock_services.DownloadService.download_data([dummy_stock], CandleEnum.M1, 1)
            self.assertEqual(mock_sess_get.call_count, 1)
            self.assertEqual(mock_sess_get.call_args.kwargs.get("timeout"), (3.0, 5.0))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["close"], 10.2)

        # 4. Khi VNDirect bị ConnectTimeout -> fallback ngay sang VPS histdatafeed và bật Circuit Breaker 90s
        import requests as _req
        stock_services._reset_vndirect_circuit_breaker()
        called_urls = []

        def _fake_get(url, **kwargs):
            called_urls.append(url)
            if "vndirect" in url:
                raise _req.exceptions.ConnectTimeout("Connection timed out")
            return mock_http_resp

        with patch.object(sess, "get", side_effect=_fake_get):
            df1 = stock_services.DownloadService.download_data_single(dummy_stock, CandleEnum.D1, 0)
            self.assertFalse(df1.empty)
            self.assertAlmostEqual(float(df1.iloc[-1]["close"]), 10.2)
            # Lần 1 gọi VNDirect (ConnectTimeout) -> lập tức fallback sang VPS trong cùng lần thử
            self.assertEqual(called_urls, [stock_services.API_VNDIRECT_DCHART, stock_services.API_VPS_HIST_DCHART])
            self.assertTrue(stock_services._is_vndirect_circuit_open())

            # Lần 2 khi Circuit Breaker đang mở -> đi thẳng VPS, KHÔNG gọi VNDirect nữa
            called_urls.clear()
            df2 = stock_services.DownloadService.download_data_single(dummy_stock, CandleEnum.H1, 0)
            self.assertFalse(df2.empty)
            self.assertEqual(called_urls, [stock_services.API_VPS_HIST_DCHART])

        stock_services._reset_vndirect_circuit_breaker()

        # 5. download_and_imported_data_to_datbase_chart_m1 dùng VPS bulk (2 request thay vì 91 request VNDirect)
        created_batches = []

        class _FakeStockM1:
            def __init__(self, **kw):
                self.__dict__.update(kw)

            class objects:
                @staticmethod
                def bulk_create(recs, batch_size=200):
                    created_batches.append(recs)

        vps_bulk_resp = MagicMock()
        vps_bulk_resp.status_code = 200
        vps_bulk_resp.json.return_value = [
            {"sym": "HSG", "lastPrice": 10.05, "r": 10.0, "openPrice": 10.0, "highPrice": 10.1, "lowPrice": 9.95, "lastVolume": 500},
            {"sym": "NKG", "lastPrice": 0, "r": 10.2, "openPrice": 0, "highPrice": 0, "lowPrice": 0, "lastVolume": 0},
        ]
        s_hsg = SimpleNamespace(id=1, symbol="HSG")
        s_nkg = SimpleNamespace(id=2, symbol="NKG")
        with patch.object(stock_services, "StockM1", _FakeStockM1), \
             patch.object(stock_services.StockService, "get_stocks_for_configuration", return_value=[s_hsg, s_nkg]), \
             patch.object(sess, "get", return_value=vps_bulk_resp) as mock_bulk_get:
            cnt = stock_services.StockService.download_and_imported_data_to_datbase_chart_m1()
            self.assertEqual(cnt, 2)
            self.assertEqual(mock_bulk_get.call_count, 1)
            self.assertIn("bgapidatafeed.vps.com.vn/getliststockdata", mock_bulk_get.call_args.args[0])
            self.assertEqual(len(created_batches), 1)
            self.assertAlmostEqual(created_batches[0][0].close, 10.05)
            # NKG chưa có lastPrice -> fallback sang giá tham chiếu r=10.2
            self.assertAlmostEqual(created_batches[0][1].close, 10.2)

    def test_reset_all_user_trading_states_clears_hand_tp_and_scan_lock_isolated(self):
        # User 1 có đủ 3 loại phiên đang chạy: mua tay, bán tay, chốt lãi, scan_lock
        tok_b = self.state.start_hand_trade_session(1, "CEO", "B")
        tok_s = self.state.start_hand_trade_session(1, "PDR", "S")
        tok_tp = self.state.start_take_profit_session(1, "VNM")
        tok_scan = self.state.acquire_trading_scan_lock(1)

        # User 2 cũng có phiên đang chạy -> không được bị ảnh hưởng khi reset user 1
        tok_u2 = self.state.start_hand_trade_session(2, "CEO", "B")
        tok_u2_tp = self.state.start_take_profit_session(2, "VNM")
        tok_u2_scan = self.state.acquire_trading_scan_lock(2)

        self.assertTrue(self.state.is_hand_trade_session_active(1, "CEO", "B", tok_b))
        self.assertTrue(self.state.is_take_profit_session_active(1, "VNM", tok_tp))
        self.assertTrue(self.state.is_trading_scan_locked(1))

        summary = self.state.reset_all_user_trading_states(1, symbols=["CEO", "PDR", "VNM"])
        self.assertGreaterEqual(summary["stopped_hand_sessions"], 2)
        self.assertTrue(summary["cleared_scan_lock"])

        # User 1: mọi luồng đang chạy nhận tín hiệu dừng ngay và sạch danh sách hoạt động
        self.assertFalse(self.state.is_hand_trade_session_active(1, "CEO", "B", tok_b))
        self.assertFalse(self.state.is_hand_trade_session_active(1, "PDR", "S", tok_s))
        self.assertFalse(self.state.is_take_profit_session_active(1, "VNM", tok_tp))
        self.assertFalse(self.state.has_active_hand_trade_session(1, "CEO"))
        self.assertFalse(self.state.has_active_take_profit_session(1, "VNM"))
        self.assertFalse(self.state.is_trading_scan_locked(1))
        self.assertEqual(self.state.get_active_session_symbols(1, ["CEO", "PDR", "VNM"]), set())

        # User 2: vẫn giữ nguyên toàn bộ phiên
        self.assertTrue(self.state.is_hand_trade_session_active(2, "CEO", "B", tok_u2))
        self.assertTrue(self.state.is_take_profit_session_active(2, "VNM", tok_u2_tp))
        self.assertTrue(self.state.is_trading_scan_locked(2))
        self.state.release_trading_scan_lock(2, tok_u2_scan)

    def test_read_key_trusts_healthy_redis_none_over_stale_local_cache(self):
        # Giả lập worker lưu token vào _local_sessions, sau đó container khác xóa key trong Redis
        tok_tp = self.state.start_take_profit_session(5, "FPT")
        fake_redis = MagicMock()
        fake_redis.get.return_value = None
        fake_redis.mget.return_value = [None, None, None]

        with patch.object(self.state, "_get_redis", return_value=fake_redis):
            self.assertFalse(self.state.is_take_profit_session_active(5, "FPT", tok_tp))
            self.assertEqual(self.state.get_active_session_symbols(5, ["FPT"]), set())
