import io
import os
import ssl
import time
import tempfile
import unittest
from urllib.parse import unquote
from unittest.mock import MagicMock, patch

os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "mock_token")
os.environ.setdefault("LINE_CHANNEL_SECRET", "mock_secret")
os.environ.setdefault("DATABASE_URL", "postgresql://mock_user:mock_pass@localhost:5432/mock_db")
os.environ.setdefault("GEMINI_API_KEY", "AIzaSyMockKeyForTesting")

import database
database.get_connection = MagicMock(return_value=None)
database.init_db = MagicMock()

import app


class TestOptimizations(unittest.TestCase):
    def setUp(self):
        self.client = app.app.test_client()
        app.app.testing = True
        app.line_bot_api = MagicMock()

    # --- Item 1 & 3: Security & SSL ---
    def test_ssl_not_globally_unverified_and_no_hardcoded_secret_fallback(self):
        self.assertIsNot(ssl._create_default_https_context, ssl._create_unverified_context)
        self.assertNotEqual(app.app.secret_key, "senhuang_secret_key_129847192847")

    @patch("app.database")
    def test_admin_routes_require_session_auth(self, mock_db):
        for route in ("/admin/lookup/ORDER1", "/admin/upgrade/U1/BUSINESS", "/admin/debug_user/U1"):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 403, f"{route} should reject unauthenticated access")
        mock_db.update_subscription.assert_not_called()

        rev_resp = self.client.post("/admin/api/review_diagnosis", json={"record_id": 1, "expert_verdict": "GENUINE"})
        self.assertEqual(rev_resp.status_code, 403)

    def test_admin_login_requires_env_password(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADMIN_PASSWORD", None)
            resp = self.client.post("/admin/login", data={"password": "1931sf1164"})
            self.assertEqual(resp.status_code, 200)
            self.assertIn("尚未設定 ADMIN_PASSWORD", resp.get_data(as_text=True))

        with patch.dict(os.environ, {"ADMIN_PASSWORD": "strong_test_pw"}):
            bad = self.client.post("/admin/login", data={"password": "1931sf1164"})
            self.assertIn("密碼錯誤", bad.get_data(as_text=True))

            ok = self.client.post("/admin/login", data={"password": "strong_test_pw"})
            self.assertEqual(ok.status_code, 302)

    # --- Item 2: Payment Idempotency & Copy Consistency ---
    @patch("app.database")
    @patch("app.newebpay_integration")
    def test_newebpay_return_ignores_already_succeeded_order(self, mock_nw, mock_db):
        mock_nw.decrypt_newebpay_response.return_value = {
            "Status": "SUCCESS",
            "Result": {"MerchantOrderNo": "ORD_DONE", "Amt": 500, "TradeNo": "TN1", "PayTime": "2026-11-30 12:00:00"},
        }
        mock_db.get_payment_order.return_value = {"user_id": "U1", "plan_id": "point10", "status": "SUCCESS"}

        resp = self.client.post("/newebpay/return", data={"TradeInfo": "HEX"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data.decode(), "OK")
        mock_db.add_purchased_quota.assert_not_called()
        mock_db.claim_payment_transaction.assert_not_called()

    @patch("app.database")
    @patch("app.newebpay_integration")
    def test_newebpay_return_skips_if_claim_returns_false(self, mock_nw, mock_db):
        mock_nw.decrypt_newebpay_response.return_value = {
            "Status": "SUCCESS",
            "Result": {"MerchantOrderNo": "ORD_RACE", "Amt": 200, "TradeNo": "TN2", "PayTime": "2026-11-30 12:00:00"},
        }
        mock_db.get_payment_order.return_value = {"user_id": "U1", "plan_id": "point10", "status": "PENDING"}
        mock_db.claim_payment_transaction.return_value = False

        resp = self.client.post("/newebpay/return", data={"TradeInfo": "HEX"})
        self.assertEqual(resp.status_code, 200)
        mock_db.add_purchased_quota.assert_not_called()

    @patch("app.database")
    @patch("app.newebpay_integration")
    def test_newebpay_period_return_blocks_same_tradeno_allows_month2_renewal(self, mock_nw, mock_db):
        mock_db.get_payment_order.return_value = {"user_id": "U9", "plan_id": "advanced_single", "status": "SUCCESS"}
        mock_db.get_user_status_data.return_value = {"free_limit": 50, "usage": 0, "purchased": 0, "tier": "ADVANCED"}

        # Retry of Month 1 charge -> claim returns False
        mock_nw.decrypt_newebpay_period_response.return_value = {
            "Status": "SUCCESS",
            "Result": {"MerchantOrderNo": "ORD_SUB", "AuthAmt": 399, "TradeNo": "TRADE_M1", "AuthTime": "2026-11-30 12:00:00", "Extday": "2026-12-30"},
        }
        mock_db.claim_payment_transaction.return_value = False
        r1 = self.client.post("/newebpay/period_return", data={"Period": "HEX"})
        self.assertEqual(r1.status_code, 200)
        mock_db.update_subscription.assert_not_called()

        # Month 2 renewal with new TradeNo -> claim returns True even though order status was SUCCESS
        mock_nw.decrypt_newebpay_period_response.return_value = {
            "Status": "SUCCESS",
            "Result": {"MerchantOrderNo": "ORD_SUB", "AuthAmt": 399, "TradeNo": "TRADE_M2", "AuthTime": "2026-12-30 12:00:00", "Extday": "2027-01-30"},
        }
        mock_db.claim_payment_transaction.return_value = True
        r2 = self.client.post("/newebpay/period_return", data={"Period": "HEX"})
        self.assertEqual(r2.status_code, 200)
        mock_db.update_subscription.assert_called_once_with("U9", "ADVANCED", "2027-01-30 23:59:59")

    @patch("app.database")
    def test_quota_inquiry_shows_consistent_discounts(self, mock_db):
        mock_db.get_user_display_name.return_value = "VIP"
        mock_db.get_user_status_data.return_value = {
            "free_limit": 150,
            "usage": 10,
            "purchased": 3,
            "tier": "BUSINESS",
            "expiry": "2026-12-30 23:59:59",
        }
        evt = MagicMock()
        evt.source.user_id = "U_BIZ"
        evt.message.text = "查詢額度"
        evt.reply_token = "tok_q"

        app.handle_message(evt)
        msg_text = app.line_bot_api.reply_message.call_args[0][1][0].text
        self.assertIn("折抵 500 元/件", msg_text)
        self.assertIn("140 / 150 次", msg_text)

    # --- Item 4: Persistent CARDS_DIR serving ---
    def test_serve_card_uses_persistent_cards_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            card_path = os.path.join(tmpdir, "card_persist_1.png")
            with open(card_path, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")

            with patch.object(app, "CARDS_DIR", tmpdir):
                ok = self.client.get("/cards/card_persist_1.png")
                self.assertEqual(ok.status_code, 200)
                ok.close()

                missing = self.client.get("/cards/does_not_exist.png")
                self.assertEqual(missing.status_code, 404)

    # --- Item 5: Staging TTL Cleanup & Image Resize/EXIF ---
    def test_staging_ttl_cleanup_and_image_optimization(self):
        from PIL import Image

        app.user_images = {"U_OLD": [{"data": b"old"}], "U_NEW": [{"data": b"new"}]}
        now_ts = time.time()
        app.user_image_timestamps = {
            "U_OLD": now_ts - app.STAGING_TTL_SECONDS - 60,
            "U_NEW": now_ts - 10,
        }
        app.cleanup_expired_staging(now_ts=now_ts)
        self.assertNotIn("U_OLD", app.user_images)
        self.assertNotIn("U_OLD", app.user_image_timestamps)
        self.assertIn("U_NEW", app.user_images)

        # Create oversized landscape image (3200x2000) with EXIF orientation 6 (rotate 90 deg CW -> 2000x3200 -> scaled <= 1600)
        img = Image.new("RGB", (3200, 2000), color=(120, 80, 40))
        exif = img.getexif()
        exif[274] = 6  # Orientation = Rotate 90 CW
        buf = io.BytesIO()
        img.save(buf, format="JPEG", exif=exif.tobytes())
        optimized = app.optimize_image_for_ai(buf.getvalue(), max_dim=1600)
        with Image.open(io.BytesIO(optimized)) as out_img:
            self.assertLessEqual(max(out_img.size), 1600)
            self.assertGreater(out_img.height, out_img.width)

        # Invalid bytes should safely pass through unchanged (for mock tests)
        self.assertEqual(app.optimize_image_for_ai(b"not_an_image"), b"not_an_image")

    # --- Item 6, 7, 10: DB Pooling Wrapper, Structured Details, Expert Review ---
    def test_pooled_connection_close_returns_and_drops_broken(self):
        mock_pool = MagicMock()
        healthy_raw = MagicMock()
        healthy_raw.closed = 0
        wrapped = database._PooledConnection(mock_pool, healthy_raw)
        wrapped.close()
        healthy_raw.rollback.assert_called_once()
        mock_pool.putconn.assert_called_once_with(healthy_raw, close=False)

        mock_pool.reset_mock()
        broken_raw = MagicMock()
        broken_raw.closed = 1
        wrapped_broken = database._PooledConnection(mock_pool, broken_raw)
        wrapped_broken.close()
        mock_pool.putconn.assert_called_once_with(broken_raw, close=True)

    def test_claim_payment_transaction_and_update_diagnosis_review(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        with patch("database.get_connection", return_value=mock_conn):
            mock_cur.fetchone.return_value = {"tx_key": "k1"}
            self.assertTrue(database.claim_payment_transaction("k1", "ORD1_1", "U1", "NEWEBPAY_PERIOD", "basic_single", "T1", "88"))

            mock_cur.fetchone.return_value = None
            self.assertFalse(database.claim_payment_transaction("k1", "ORD1_1", "U1", "NEWEBPAY_PERIOD", "basic_single", "T1", "88"))

            with self.assertRaises(ValueError):
                database.update_diagnosis_review(10, "INVALID_VERDICT")

            mock_cur.fetchone.return_value = {"id": 10}
            self.assertTrue(database.update_diagnosis_review(10, "genuine", "老師實物確認開門"))

    @patch("app.database")
    def test_admin_review_api_and_csv_export(self, mock_db):
        mock_db.update_diagnosis_review.return_value = True
        mock_db.get_recent_diagnoses.return_value = [
            {
                "id": 77,
                "user_id": "U77",
                "display_name": "Ellen",
                "category": "陶瓷",
                "title": "宋代青瓷盤",
                "probability": 82,
                "valuation_text": "TWD 150萬~300萬",
                "val_min": 1500000,
                "val_max": 3000000,
                "details_json": {"sub_scores": {"craftsmanship": 84, "aging_patina": 80, "style_authenticity": 82, "material_consistency": 82}},
                "expert_verdict": "GENUINE",
                "expert_note": "胎釉開片自然",
                "formatted_date": "2026-11-30 15:00:00",
            }
        ]
        with self.client.session_transaction() as sess:
            sess["admin_logged_in"] = True

        resp = self.client.post("/admin/api/review_diagnosis", json={"record_id": 77, "expert_verdict": "GENUINE", "expert_note": "開門"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["success"])
        mock_db.update_diagnosis_review.assert_called_once_with(77, "GENUINE", "開門")

        csv_resp = self.client.get("/admin/api/export_csv?range=all")
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.data.decode("utf-8-sig")
        self.assertIn("專家覆核結果", csv_text)
        self.assertIn("工藝痕跡分", csv_text)
        self.assertIn("確認真品", csv_text)
        self.assertIn("84", csv_text)

    # --- Item 8 & 9: Prefilled Booking URL & History Carousel ---
    @patch("app.database")
    def test_history_command_returns_flex_carousel_with_prefill(self, mock_db):
        from linebot.models import FlexSendMessage

        mock_db.get_user_display_name.return_value = "Roger"
        mock_db.get_user_diagnoses.return_value = [
            {
                "id": 1,
                "category": "玉器",
                "title": "漢代玉豬",
                "probability": 76,
                "valuation_text": "TWD 12萬~25萬",
                "card_filename": "card_h1.png",
                "formatted_date": "2026/11/30 14:00:00",
                "details_json": {"sub_scores": {"craftsmanship": 78, "aging_patina": 75, "style_authenticity": 76, "material_consistency": 75}},
            },
            {
                "id": 2,
                "category": "陶瓷",
                "title": "現代仿青花碗",
                "probability": 32,
                "valuation_text": "TWD 2,000~5,000",
                "card_filename": None,
                "formatted_date": "2026/11/29 10:00:00",
                "details_json": None,
            },
        ]

        evt = MagicMock()
        evt.source.user_id = "U_HIST"
        evt.message.text = "歷史紀錄"
        evt.reply_token = "tok_hist"

        app.handle_message(evt)
        sent = app.line_bot_api.reply_message.call_args[0][1]
        self.assertEqual(len(sent), 1)
        self.assertIsInstance(sent[0], FlexSendMessage)
        bubbles = sent[0].contents.contents
        self.assertEqual(len(bubbles), 2)

        # Bubble 1 (>= 50%) should have prefilled oaMessage URI + card URI
        b1_actions = bubbles[0].footer.contents
        self.assertEqual(b1_actions[0].action.label, "預約此件實體鑑定")
        self.assertIn("漢代玉豬", unquote(b1_actions[0].action.uri))
        self.assertEqual(b1_actions[1].action.label, "查看完整診斷圖卡")

        # Bubble 2 (< 50%) should offer re-test instead of booking
        b2_actions = bubbles[1].footer.contents
        self.assertEqual(b2_actions[0].action.label, "再測其他文物")

        # Empty history case
        mock_db.get_user_diagnoses.return_value = []
        app.handle_message(evt)
        empty_sent = app.line_bot_api.reply_message.call_args[0][1]
        self.assertIn("尚未有已完成的 AI 文物健檢紀錄", empty_sent[0].text)


if __name__ == "__main__":
    unittest.main()
