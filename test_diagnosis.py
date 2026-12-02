import os
import unittest
from unittest.mock import MagicMock, patch

# Mock all environment variables before importing app
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "mock_token")
os.environ.setdefault("LINE_CHANNEL_SECRET", "mock_secret")
os.environ.setdefault("DATABASE_URL", "postgresql://mock_user:mock_pass@localhost:5432/mock_db")
os.environ.setdefault("GEMINI_API_KEY", "AIzaSyMockKeyForTesting")

import database
database.get_connection = MagicMock(return_value=None)
database.init_db = MagicMock()

from google.genai import types
import app


def make_schema(**overrides):
    data = {
        "is_valid_antique": True,
        "category": "玉器",
        "title": "漢代風格玉豬",
        "sub_scores": {
            "craftsmanship": 80,
            "aging_patina": 80,
            "style_authenticity": 80,
            "material_consistency": 80,
        },
        "positive_features": ["八刀法線條俐落", "表面具自然土沁"],
        "red_flags": [],
        "major_modern_fake_detected": False,
        "photo_sufficiency": "sufficient",
        "analysis_text": "整體器形呈現典型漢代八刀玉豬特徵，線條轉折剛勁，表面呈自然微弱玻璃與油脂複合光澤，孔道痕跡亦具年代特徵，惟部分陰刻線內部需搭配實體顯微觀察。",
        "valuation_min_twd": 30000,
        "valuation_max_twd": 65000,
    }
    data.update(overrides)
    if isinstance(data["sub_scores"], dict):
        data["sub_scores"] = app.SubScores(**data["sub_scores"])
    return app.AntiqueDiagnosisSchema(**data)


class TestDiagnosisCalibration(unittest.TestCase):
    def test_gemini4_model_and_config(self):
        self.assertEqual(app.gemini_model_name, "gemini-4-hydrogen")
        self.assertEqual(
            app.gemini_config.media_resolution,
            types.MediaResolution.MEDIA_RESOLUTION_HIGH,
        )
        self.assertIs(app.gemini_config.response_schema, app.AntiqueDiagnosisSchema)
        self.assertEqual(app.gemini_config.response_mime_type, "application/json")
        self.assertIsNone(app.gemini_config.temperature)
        self.assertGreaterEqual(app.gemini_config.max_output_tokens, 8192)
        self.assertNotIn("TWD 10萬~15萬", app.SYSTEM_PROMPT)
        self.assertNotIn('"85%"', app.SYSTEM_PROMPT)

    def test_calibrated_probability_modern_fake_capped(self):
        fake = make_schema(
            sub_scores={"craftsmanship": 60, "aging_patina": 55, "style_authenticity": 65, "material_consistency": 60},
            red_flags=["機械高速打磨圓弧痕", "酸蝕表面浮色"],
            major_modern_fake_detected=True,
        )
        prob = app.calculate_calibrated_probability(fake)
        # Weighted is 60, capped at 45 without double-penalizing red_flags
        self.assertEqual(prob, 45)
        self.assertLessEqual(prob, 45)

    def test_calibrated_probability_ceramic_borderline_no_double_penalty(self):
        ceramic = make_schema(
            category="陶瓷",
            title="宋官窯風格青釉貫耳瓶",
            sub_scores={"craftsmanship": 64, "aging_patina": 58, "style_authenticity": 65, "material_consistency": 62},
            red_flags=["底足未見全貌", "釉面反光需實物檢視", "名窯存世稀少需儀器複檢"],
            major_modern_fake_detected=False,
            photo_sufficiency="partial",
        )
        # 0.30*64 + 0.20*58 + 0.25*65 + 0.25*62 = 62.55 -> 63 (no double penalty!)
        self.assertEqual(app.calculate_calibrated_probability(ceramic), 63)

    def test_calibrated_probability_photo_sufficiency_caps(self):
        poor = make_schema(
            sub_scores={"craftsmanship": 90, "aging_patina": 90, "style_authenticity": 90, "material_consistency": 90},
            photo_sufficiency="poor",
        )
        self.assertEqual(app.calculate_calibrated_probability(poor), 68)

        partial = make_schema(
            sub_scores={"craftsmanship": 90, "aging_patina": 90, "style_authenticity": 90, "material_consistency": 90},
            photo_sufficiency="partial",
        )
        self.assertEqual(app.calculate_calibrated_probability(partial), 85)

        sufficient = make_schema(
            sub_scores={"craftsmanship": 92, "aging_patina": 90, "style_authenticity": 88, "material_consistency": 90},
            photo_sufficiency="sufficient",
        )
        self.assertEqual(app.calculate_calibrated_probability(sufficient), 90)

    def test_calibrated_probability_bounds(self):
        low = make_schema(
            sub_scores={"craftsmanship": 5, "aging_patina": 5, "style_authenticity": 5, "material_consistency": 5},
            red_flags=["flag1", "flag2", "flag3", "flag4"],
            major_modern_fake_detected=True,
        )
        self.assertEqual(app.calculate_calibrated_probability(low), 10)

        high = make_schema(
            sub_scores={"craftsmanship": 100, "aging_patina": 100, "style_authenticity": 100, "material_consistency": 100},
            photo_sufficiency="sufficient",
        )
        self.assertEqual(app.calculate_calibrated_probability(high), 95)

    def test_format_twd_valuation(self):
        self.assertEqual(app.format_twd_valuation(8000, 25000), "TWD 8,000~25,000")
        self.assertEqual(app.format_twd_valuation(150000, 300000), "TWD 15萬~30萬")
        self.assertEqual(app.format_twd_valuation(125000, 250000), "TWD 12.5萬~25萬")
        self.assertEqual(app.format_twd_valuation(300000, 150000), "TWD 15萬~30萬")
        self.assertEqual(app.format_twd_valuation(50000, 50000), "TWD 5萬")
        self.assertEqual(app.format_twd_valuation(0, 0), "視實體鑑定而定")

    def test_format_diagnosis_report_tiers_and_rejection(self):
        rejected = make_schema(is_valid_antique=False, valuation_min_twd=0, valuation_max_twd=0)
        self.assertEqual(
            app.format_diagnosis_report(rejected, 10, "視實體鑑定而定"),
            "您所上傳的照片不在檢測項目內，請重新上傳其他照片，或洽真人客服。",
        )

        schema = make_schema(title="「宋代青瓷盤」，")
        high_report = app.format_diagnosis_report(schema, 72, "TWD 150萬~300萬")
        self.assertIn("【四維度檢核摘要】", high_report)
        self.assertIn("工藝痕跡：80 分", high_report)
        self.assertIn("為一件宋代青瓷盤，其當前市場參考價值約落在 TWD 150萬~300萬。", high_report)
        self.assertIn("立即前往官方預約", high_report)
        self.assertIn("A.A.D.", high_report)

        partial_schema = make_schema(
            title="「宋代青瓷盤」，",
            photo_sufficiency="partial",
            missing_photo_angles=["底足胎骨", "圈足旋削痕"],
        )
        mid_report = app.format_diagnosis_report(partial_schema, 58, "TWD 20萬~40萬")
        self.assertIn("建議補拍部位：底足胎骨、圈足旋削痕", mid_report)
        self.assertIn("預約實體儀器初判與專家檢核", mid_report)
        self.assertIn("TWD 20萬~40萬", mid_report)

        low_report = app.format_diagnosis_report(schema, 35, "TWD 3,000~6,000")
        self.assertIn("現代工藝或仿製特徵較為明顯", low_report)

    @patch("app.database")
    @patch("app.client")
    @patch("app.ig_card_generator")
    def test_run_diagnosis_task_structured_output(self, mock_card, mock_gemini_client, mock_db):
        mock_db.get_user_mode.return_value = "AI"
        mock_db.get_user_status_data.return_value = {
            "free_limit": 8,
            "usage": 1,
            "purchased": 0,
            "tier": "BASIC",
        }
        mock_db.get_user_display_name.return_value = "Roger Lu"
        mock_db.create_pending_diagnosis.return_value = 999
        mock_db.consume_quota.return_value = (True, 6, 0, False)
        mock_card.generate_ig_card.return_value = "card_123.png"

        parsed_schema = make_schema(
            category="陶瓷",
            title="清乾隆青花纏枝蓮紋盤，",
            sub_scores={"craftsmanship": 40, "aging_patina": 35, "style_authenticity": 45, "material_consistency": 40},
            red_flags=["胎土過白緊緻如現代瓷", "青花料發色漂浮無沉入感"],
            major_modern_fake_detected=True,
            photo_sufficiency="sufficient",
            valuation_min_twd=12000,
            valuation_max_twd=28000,
        )
        mock_response = MagicMock()
        mock_response.parsed = parsed_schema
        mock_response.text = parsed_schema.model_dump_json()
        mock_gemini_client.models.generate_content.return_value = mock_response

        app.line_bot_api = MagicMock()
        app.line_bot_api.get_profile.return_value.display_name = "Roger Lu"
        app.user_images = {"U_STRUCT": [{"data": b"img_bytes", "mime_type": "image/jpeg"}]}

        mock_event = MagicMock()
        mock_event.source.user_id = "U_STRUCT"
        mock_event.message.text = "開始健檢"
        mock_event.reply_token = "tok_struct"

        class SyncThread:
            def __init__(self, target, args=(), kwargs=None, daemon=True):
                self.target = target
                self.args = args
                self.kwargs = kwargs or {}

            def start(self):
                self.target(*self.args, **self.kwargs)

        with patch("threading.Thread", SyncThread):
            app.handle_message(mock_event)

        # Ceramic weights: 0.30*40 + 0.20*35 + 0.25*45 + 0.25*40 = 40.25 -> 40 (<= 45, no double penalty)
        mock_card.generate_ig_card.assert_called_once_with(
            "U_STRUCT", "清乾隆青花纏枝蓮紋盤", "40%", "TWD 12,000~28,000", b"img_bytes", user_name="Roger Lu"
        )
        mock_db.consume_quota.assert_called_once()
        mock_db.complete_diagnosis_record.assert_called_once()
        call_args = mock_db.complete_diagnosis_record.call_args[0]
        self.assertEqual(call_args[0], 999)
        self.assertEqual(call_args[1], "陶瓷")
        self.assertEqual(call_args[2], "清乾隆青花纏枝蓮紋盤")
        self.assertEqual(call_args[3], 40)
        self.assertEqual(call_args[4], "TWD 12,000~28,000")
        self.assertEqual(call_args[5], 12000)
        self.assertEqual(call_args[6], 28000)
        self.assertEqual(call_args[7], "card_123.png")
        self.assertIn("真品機率評估為：40%", call_args[8])
        details_kw = mock_db.complete_diagnosis_record.call_args[1].get("details_json")
        self.assertIsInstance(details_kw, dict)
        self.assertEqual(details_kw["sub_scores"]["craftsmanship"], 40)
        self.assertEqual(details_kw["model_name"], "gemini-4-hydrogen")

    @patch("app.database")
    @patch("app.client")
    @patch("app.ig_card_generator")
    def test_run_diagnosis_task_rejected_no_quota_consumed(self, mock_card, mock_gemini_client, mock_db):
        mock_db.get_user_mode.return_value = "AI"
        mock_db.get_user_status_data.return_value = {
            "free_limit": 3,
            "usage": 0,
            "purchased": 0,
            "tier": "FREE",
        }
        mock_db.get_user_display_name.return_value = "Test"
        mock_db.create_pending_diagnosis.return_value = 1001

        rejected_schema = make_schema(
            is_valid_antique=False,
            category="其他",
            title="現代風景照片",
            valuation_min_twd=0,
            valuation_max_twd=0,
        )
        mock_response = MagicMock()
        mock_response.parsed = rejected_schema
        mock_response.text = rejected_schema.model_dump_json()
        mock_gemini_client.models.generate_content.return_value = mock_response

        app.line_bot_api = MagicMock()
        app.user_images = {"U_REJ": [{"data": b"img", "mime_type": "image/jpeg"}]}

        mock_event = MagicMock()
        mock_event.source.user_id = "U_REJ"
        mock_event.message.text = "開始健檢"
        mock_event.reply_token = "tok_rej"

        class SyncThread:
            def __init__(self, target, args=(), kwargs=None, daemon=True):
                self.target = target
                self.args = args
                self.kwargs = kwargs or {}

            def start(self):
                self.target(*self.args, **self.kwargs)

        with patch("threading.Thread", SyncThread):
            app.handle_message(mock_event)

        mock_card.generate_ig_card.assert_not_called()
        mock_db.consume_quota.assert_not_called()
        mock_db.complete_diagnosis_record.assert_called_once()
        self.assertEqual(
            mock_db.complete_diagnosis_record.call_args[0][8],
            "您所上傳的照片不在檢測項目內，請重新上傳其他照片，或洽真人客服。",
        )

    def test_build_staging_quick_reply_under_and_at_limit(self):
        from linebot.models import MessageAction, CameraAction

        qr_under = app.build_staging_quick_reply(1)
        self.assertEqual(len(qr_under.items), 2)
        self.assertIsInstance(qr_under.items[0].action, MessageAction)
        self.assertEqual(qr_under.items[0].action.label, "開始健檢")
        self.assertEqual(qr_under.items[0].action.text, "開始健檢")
        self.assertIsInstance(qr_under.items[1].action, CameraAction)
        self.assertEqual(qr_under.items[1].action.label, "拍照")

        qr_limit = app.build_staging_quick_reply(8)
        self.assertEqual(len(qr_limit.items), 1)
        self.assertIsInstance(qr_limit.items[0].action, MessageAction)
        self.assertEqual(qr_limit.items[0].action.label, "開始健檢")

    @patch("app.database")
    def test_handle_image_and_text_staging_quick_replies(self, mock_db):
        mock_db.get_user_mode.return_value = "AI"
        mock_db.get_user_display_name.return_value = "Tester"
        mock_db.get_user_status_data.return_value = {
            "free_limit": 3,
            "usage": 0,
            "purchased": 0,
            "tier": "FREE",
        }

        app.line_bot_api = MagicMock()
        mock_content = MagicMock()
        mock_content.iter_content.return_value = [b"fake_jpg"]
        app.line_bot_api.get_message_content.return_value = mock_content
        app.user_images = {}

        img_event = MagicMock()
        img_event.source.user_id = "U_QR"
        img_event.message.id = "msg_1"
        img_event.reply_token = "tok_img"

        app.handle_image(img_event)
        sent_msg = app.line_bot_api.reply_message.call_args[0][1]
        self.assertEqual([item.action.label for item in sent_msg.quick_reply.items], ["開始健檢", "拍照"])

        txt_event = MagicMock()
        txt_event.source.user_id = "U_QR"
        txt_event.message.text = "底足特寫說明"
        txt_event.reply_token = "tok_txt"

        app.handle_message(txt_event)
        sent_txt_msg = app.line_bot_api.reply_message.call_args[0][1]
        self.assertEqual([item.action.label for item in sent_txt_msg.quick_reply.items], ["開始健檢", "拍照"])

        # Simulate reaching 8 photos already
        app.user_images["U_QR"] = [{"data": b"x", "mime_type": "image/jpeg"} for _ in range(8)]
        app.handle_image(img_event)
        limit_msg = app.line_bot_api.reply_message.call_args[0][1]
        self.assertEqual([item.action.label for item in limit_msg.quick_reply.items], ["開始健檢"])

    def test_build_quota_and_discount_suffix(self):
        adv_suffix = app.build_quota_and_discount_suffix({"free_limit": 50, "usage": 10, "purchased": 5, "tier": "ADVANCED"})
        self.assertIn("本月免費/訂閱額度：40 次", adv_suffix)
        self.assertIn("單筆儲值備用點數：5 點", adv_suffix)
        self.assertIn("進階藏家", adv_suffix)
        self.assertIn("NT$ 300/件", adv_suffix)

        free_suffix = app.build_quota_and_discount_suffix({"free_limit": 3, "usage": 3, "purchased": 0, "tier": "FREE"})
        self.assertIn("本月免費/訂閱額度：0 次", free_suffix)
        self.assertIn("最高享送檢折抵 NT$ 500/件", free_suffix)

    @patch("app.database")
    def test_get_result_attaches_discount_and_booking_quick_reply(self, mock_db):
        from linebot.models import ImageSendMessage, TextSendMessage, URIAction, MessageAction

        mock_db.get_user_display_name.return_value = "Collector"
        mock_db.get_latest_diagnosis_record.return_value = {
            "id": 55,
            "status": "COMPLETED",
            "report_text": "完整健檢報告內容",
            "card_filename": "card_55.png",
            "category": "陶瓷",
            "title": "宋代青瓷盤",
            "probability": 58,
            "valuation_text": "TWD 15萬~30萬",
        }
        mock_db.get_user_status_data.return_value = {
            "free_limit": 150,
            "usage": 5,
            "purchased": 2,
            "tier": "BUSINESS",
        }

        app.line_bot_api = MagicMock()
        evt = MagicMock()
        evt.source.user_id = "U_RES"
        evt.message.text = "取得結果"
        evt.reply_token = "tok_res"

        app.handle_message(evt)
        sent_messages = app.line_bot_api.reply_message.call_args[0][1]
        self.assertEqual(len(sent_messages), 2)
        self.assertIsInstance(sent_messages[0], TextSendMessage)
        self.assertIn("商務旗艦", sent_messages[0].text)
        self.assertIn("NT$ 500/件", sent_messages[0].text)
        self.assertIsInstance(sent_messages[1], ImageSendMessage)
        qr_items = sent_messages[1].quick_reply.items
        self.assertEqual([i.action.label for i in qr_items], ["立即前往官方預約", "查看預約流程與地址", "補拍／再測一件"])
        self.assertIsInstance(qr_items[0].action, URIAction)
        from urllib.parse import unquote
        self.assertTrue(qr_items[0].action.uri.startswith("https://line.me/R/oaMessage/%40640aodur/?"))
        decoded_uri_body = unquote(qr_items[0].action.uri.split("/?", 1)[1])
        self.assertIn("宋代青瓷盤", decoded_uri_body)
        self.assertIn("58%", decoded_uri_body)
        self.assertIn("TWD 15萬~30萬", decoded_uri_body)
        self.assertIsInstance(qr_items[1].action, MessageAction)
        self.assertEqual(qr_items[1].action.text, "人工預約")

        # Low probability item (<50) should NOT push aggressive booking button, only re-test / inquiry
        mock_db.get_latest_diagnosis_record.return_value["probability"] = 32
        app.handle_message(evt)
        low_messages = app.line_bot_api.reply_message.call_args[0][1]
        self.assertEqual([i.action.label for i in low_messages[-1].quick_reply.items], ["再測其他文物", "仍有疑問洽專人"])

        # Rejected item should have no quick reply
        mock_db.get_latest_diagnosis_record.return_value = {
            "id": 56,
            "status": "COMPLETED",
            "report_text": "您所上傳的照片不在檢測項目內，請重新上傳其他照片，或洽真人客服。",
            "card_filename": None,
            "category": "其他",
            "title": "風景照",
            "probability": 10,
            "valuation_text": "視實體鑑定而定",
        }
        app.handle_message(evt)
        rej_messages = app.line_bot_api.reply_message.call_args[0][1]
        self.assertIsNone(rej_messages[-1].quick_reply)

    def test_ig_card_bundled_font_and_corrupt_recovery(self):
        import tempfile
        from PIL import ImageFont
        import ig_card_generator

        self.assertTrue(os.path.exists(ig_card_generator.FONT_PATH))
        font = ig_card_generator.get_font(40)
        self.assertIsInstance(font, ImageFont.FreeTypeFont)

        with tempfile.TemporaryDirectory() as tmpdir:
            corrupt_path = os.path.join(tmpdir, "corrupt.otf")
            with open(corrupt_path, "wb") as f:
                f.write(b"not-a-valid-font")

            with patch.object(ig_card_generator, "FONT_PATH", corrupt_path), \
                 patch.object(ig_card_generator, "_download_valid_font", return_value=False) as mock_dl:
                ig_card_generator.get_font(24)
                mock_dl.assert_called_once_with(corrupt_path)
                self.assertFalse(os.path.exists(corrupt_path))


if __name__ == "__main__":
    unittest.main()
