from __future__ import annotations

import os
import sys
import types as pytypes
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _install_optional_stubs() -> None:
    """Stub third-party SDKs only if not installed in the current test environment."""
    stubs = {
        "dotenv": {"load_dotenv": lambda *a, **kw: False},
        "cloudinary": {},
        "cloudinary.uploader": {"upload": lambda *a, **kw: {}},
        "requests": {
            "Timeout": type("Timeout", (Exception,), {}),
            "ConnectionError": type("ConnectionError", (Exception,), {}),
            "request": lambda *a, **kw: None,
            "post": lambda *a, **kw: None,
        },
        "google": {},
        "google.genai": {"Client": object},
        "google.genai.types": {
            "Part": type("Part", (), {"from_bytes": staticmethod(lambda **kw: kw)}),
            "GenerateContentConfig": lambda **kw: kw,
        },
        "google.oauth2": {},
        "google.oauth2.service_account": {},
        "google.oauth2.credentials": {"Credentials": object},
        "googleapiclient": {},
        "googleapiclient.discovery": {"build": lambda *a, **kw: None},
        "googleapiclient.errors": {"HttpError": type("HttpError", (Exception,), {})},
        "googleapiclient.http": {"MediaIoBaseDownload": object, "MediaFileUpload": object},
    }
    for name, attrs in stubs.items():
        if name not in sys.modules:
            try:
                __import__(name)
            except ImportError:
                mod = pytypes.ModuleType(name)
                for key, val in attrs.items():
                    setattr(mod, key, val)
                sys.modules[name] = mod


_install_optional_stubs()

import captions  # noqa: E402
import drive  # noqa: E402
import instagram  # noqa: E402
import prices_store  # noqa: E402
import queue_store  # noqa: E402
import retry_utils  # noqa: E402
import whatsapp  # noqa: E402
import youtube  # noqa: E402


class TestRetryUtils(unittest.TestCase):
    def test_sanitize_no_dashes(self):
        self.assertEqual(
            retry_utils.sanitize_no_dashes("Fresh fish \u2014 today \u2013 only"),
            "Fresh fish, today, only",
        )

    def test_retry_call_succeeds_on_third_attempt(self):
        calls = {"n": 0}
        sleeps = []

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("transient")
            return "ok"

        out = retry_utils.retry_call(
            flaky, attempts=3, base_delay=1.0, backoff=2.0, sleep_fn=sleeps.append
        )
        self.assertEqual(out, "ok")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_retry_call_stops_on_non_retryable(self):
        calls = {"n": 0}

        def fatal():
            calls["n"] += 1
            raise ValueError("bad token")

        with self.assertRaises(ValueError):
            retry_utils.retry_call(
                fatal,
                attempts=3,
                is_retryable=lambda exc: not isinstance(exc, ValueError),
                sleep_fn=lambda _: None,
            )
        self.assertEqual(calls["n"], 1)

    def test_today_ist_date_override(self):
        self.assertEqual(retry_utils.today_ist_date("2026-12-31"), "2026-12-31")
        with self.assertRaises(ValueError):
            retry_utils.today_ist_date("31-12-2026")


class TestDriveSelection(unittest.TestCase):
    def test_selects_matching_media_and_note(self):
        files = [
            {"id": "1", "name": "2026-12-30.mp4", "mimeType": "video/mp4"},
            {"id": "2", "name": "2026-12-31.MP4", "mimeType": "video/mp4", "size": "1234"},
            {"id": "3", "name": "2026-12-31.txt", "mimeType": "text/plain"},
            {"id": "4", "name": "posted", "mimeType": drive.FOLDER_MIME},
        ]
        assets = drive.select_today_assets(files, "2026-12-31")
        self.assertIsNotNone(assets)
        self.assertEqual(assets.media_file.file_id, "2")
        self.assertEqual(assets.media_file.media_type, "video")
        self.assertEqual(assets.note_file.file_id, "3")

    def test_returns_none_when_no_media_file(self):
        files = [{"id": "3", "name": "2026-12-31.txt", "mimeType": "text/plain"}]
        self.assertIsNone(drive.select_today_assets(files, "2026-12-31"))


class TestCaptionValidation(unittest.TestCase):
    def test_normalizes_dashes_hashtags_and_shorts(self):
        raw = {
            "youtube": {
                "title": "A" * 80 + " | Fresh Fish Nagercoil",
                "description": "Fresh catch today \u2014 order now!",
                "tags": ["fresh fish Nagercoil", "Fresh Fish Nagercoil", "seer fish"],
            },
            "instagram": (
                "Order now on 75581 04104\n"
                "Fresh fish Nagercoil & seafood home delivery\n"
                "#One #Two #Three #Four #Five #Six #Seven"
            ),
            "facebook": "Nagercoil fresh fish home delivery \u2013 75581 04104 | 86808 78987 | 97873 05588 #Nagercoil #FreshFish",
            "whatsapp": "Fresh fish ready! Clean cut \u2022 Packed \u2022 Free Delivery. 75581 04104 #RemoveMe",
        }
        normalized, warnings = captions.validate_and_normalize_captions(raw)

        self.assertLessEqual(len(normalized["youtube"]["title"]), 70)
        self.assertIn("#Shorts", normalized["youtube"]["description"])
        self.assertEqual(len(normalized["youtube"]["tags"]), 2)
        self.assertNotIn("\u2014", normalized["youtube"]["description"])
        self.assertNotIn("\u2013", normalized["facebook"])
        self.assertEqual(len(captions.HASHTAG_RE.findall(normalized["instagram"])), 5)
        self.assertEqual(len(captions.HASHTAG_RE.findall(normalized["whatsapp"])), 0)
        self.assertTrue(any("YouTube title" in w for w in warnings))
        self.assertTrue(any("Instagram had 7 hashtags" in w for w in warnings))
        self.assertTrue(any("WhatsApp caption contained 1 hashtag" in w for w in warnings))

    def test_generate_captions_uploads_full_video_and_cleans_up(self):
        import json as _json
        import tempfile

        sample_json = _json.dumps(
            {
                "youtube": {
                    "title": "Vanjaram & Prawns | Fresh Fish Nagercoil #Shorts",
                    "description": "Fresh catch heard from Tamil voiceover. #Shorts",
                    "tags": [
                        "fresh fish Nagercoil",
                        "seafood home delivery Nagercoil",
                        "Nagercoil fish shop",
                        "Kanyakumari fish market",
                        "vanjaram",
                        "prawns",
                    ],
                },
                "instagram": (
                    "Order now on 75581 04104\n"
                    "Fresh fish Nagercoil and seafood home delivery\n"
                    "#Nagercoil #FreshFishNagercoil #SeafoodDelivery #Vanjaram #Prawns"
                ),
                "facebook": (
                    "Nagercoil fresh fish home delivery\n"
                    "75581 04104 | 86808 78987 | 97873 05588 #Nagercoil #FreshFish"
                ),
                "whatsapp": "Vanjaram & prawns fresh! Clean cut \u2022 Packed \u2022 Free Delivery. 75581 04104",
            }
        )
        events = []

        class FakeState:
            def __init__(self, name):
                self.name = name

        class FakeFile:
            def __init__(self, name, state):
                self.name = name
                self.state = FakeState(state)

        class FakeFiles:
            def upload(self, *, file):
                events.append(("upload", Path(file).name))
                return FakeFile("files/vid123", "PROCESSING")

            def get(self, *, name):
                events.append(("get", name))
                return FakeFile(name, "ACTIVE")

            def delete(self, *, name):
                events.append(("delete", name))

        class FakeModels:
            def generate_content(self, *, model, contents, config):
                events.append(("generate", isinstance(contents[1], FakeFile)))
                return pytypes.SimpleNamespace(text=sample_json)

        class FakeClient:
            def __init__(self, *, api_key):
                self.files = FakeFiles()
                self.models = FakeModels()

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "2027-01-01.mp4"
            video.write_bytes(b"fake-video-bytes")
            with mock.patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "test-key", "GEMINI_SEND_FULL_VIDEO": "true"},
                clear=True,
            ), mock.patch.object(captions.genai, "Client", FakeClient), mock.patch.object(
                captions.time, "sleep", lambda _: None
            ):
                normalized, _ = captions.generate_captions(
                    video,
                    target_date="2027-01-01",
                    media_type="video",
                    note_text="",
                )

        self.assertIn("Vanjaram", normalized["whatsapp"])
        self.assertEqual(
            events,
            [
                ("upload", "2027-01-01.mp4"),
                ("get", "files/vid123"),
                ("generate", True),
                ("delete", "files/vid123"),
            ],
        )


class TestInstagramMeta(unittest.TestCase):
    def test_retryable_meta_error_classification(self):
        auth_err = instagram.MetaAPIError("expired", status_code=400, error_code=190)
        rate_err = instagram.MetaAPIError("rate limit", status_code=429, error_code=4)
        srv_err = instagram.MetaAPIError("boom", status_code=503)
        self.assertFalse(instagram.is_retryable_meta_error(auth_err))
        self.assertTrue(instagram.is_retryable_meta_error(rate_err))
        self.assertTrue(instagram.is_retryable_meta_error(srv_err))

    def test_manual_token_expiry_warning(self):
        with mock.patch.dict(
            os.environ,
            {"META_TOKEN_EXPIRES_AT": "2027-01-02"},
            clear=True,
        ):
            status = instagram.check_meta_token_expiry(warn_days=7)
        self.assertIsNotNone(status)
        self.assertEqual(status.source, "env")
        self.assertTrue(status.should_warn)


class TestYouTube(unittest.TestCase):
    def test_ensure_shorts_appends_when_missing(self):
        t, d = youtube.ensure_shorts_in_metadata(
            "Vanjaram Fresh | Fresh Fish Nagercoil",
            "Clean cut and free delivery.",
        )
        self.assertIn("#Shorts", d)
        self.assertEqual(t, "Vanjaram Fresh | Fresh Fish Nagercoil")


class TestQueueStore(unittest.TestCase):
    def test_build_whatsapp_message_instagram_or_facebook_or_both(self):
        results = {
            "instagram": {"status": "success", "post_url": "https://ig.test/reel/1"},
            "facebook": {"status": "success", "post_url": "https://fb.test/v/1"},
            "youtube": {"status": "success", "post_url": "https://yt.test/s/1"},
        }
        msg_ig = queue_store.build_whatsapp_message("Fresh fish today!", results, "instagram")
        self.assertIn("YouTube: https://yt.test/s/1", msg_ig)
        self.assertIn("Instagram: https://ig.test/reel/1", msg_ig)
        self.assertNotIn("Facebook:", msg_ig)

        msg_fb = queue_store.build_whatsapp_message("Fresh fish today!", results, "facebook")
        self.assertIn("YouTube: https://yt.test/s/1", msg_fb)
        self.assertIn("Facebook: https://fb.test/v/1", msg_fb)
        self.assertNotIn("Instagram:", msg_fb)

        msg_both = queue_store.build_whatsapp_message("Fresh fish today!", results, "both")
        self.assertIn("Instagram: https://ig.test/reel/1", msg_both)
        self.assertIn("Facebook: https://fb.test/v/1", msg_both)

    def test_build_whatsapp_message_falls_back_if_chosen_missing(self):
        results = {
            "facebook": {"status": "success", "post_url": "https://fb.test/v/1"},
        }
        msg = queue_store.build_whatsapp_message("Fresh fish!", results, "instagram")
        self.assertIn("Facebook: https://fb.test/v/1", msg)

    def test_queue_job_roundtrip_serialization(self):
        job = queue_store.QueueJob(
            job_id="abc123",
            created_at_ist="2027-01-01 16:00",
            scheduled_for_ist="2027-01-02 10:00",
            status="pending",
            drive_file_id="drv1",
            file_name="fish.mp4",
            media_type="video",
            platforms=["instagram", "facebook", "youtube"],
            youtube_privacy="private",
            wa_link_choice="facebook",
            captions={"whatsapp": "Fresh catch!"},
        )
        restored = queue_store.QueueJob.from_row(job.to_row_values(), row_index=2)
        self.assertEqual(restored.job_id, "abc123")
        self.assertEqual(restored.platforms, ["instagram", "facebook", "youtube"])
        self.assertEqual(restored.youtube_privacy, "private")
        self.assertEqual(restored.wa_link_choice, "facebook")
        self.assertEqual(restored.captions["whatsapp"], "Fresh catch!")

    def test_execute_job_dry_run_preserves_order_and_builds_wa(self):
        job = queue_store.QueueJob(
            job_id="dry1",
            created_at_ist="2027-01-01 16:00",
            scheduled_for_ist="2027-01-01 16:00",
            status="processing",
            drive_file_id="",
            file_name="cut.mp4",
            media_type="video",
            platforms=["youtube", "facebook", "instagram"],
            youtube_privacy="private",
            wa_link_choice="instagram",
            captions={"whatsapp": "Fresh cut ready!"},
        )
        with mock.patch.object(queue_store, "append_log_rows", lambda rows: None):
            out = queue_store.execute_job(job, Path("cut.mp4"), dry_run=True)

        self.assertEqual(out.status, "dry_run")
        self.assertEqual(list(out.results.keys()), ["instagram", "facebook", "youtube"])
        self.assertIn("YouTube:", out.whatsapp_message)
        self.assertIn("Instagram:", out.whatsapp_message)
        self.assertNotIn("Facebook:", out.whatsapp_message)


class TestPricesStore(unittest.TestCase):
    def test_price_item_roundtrip(self):
        item = prices_store.PriceItem(
            fish_en="Vanjaram",
            fish_ta="வஞ்சிரம்",
            price="850",
            unit="/kg",
            status="Available",
            special=True,
            updated_at_ist="2027-01-01 08:00",
        )
        restored = prices_store.PriceItem.from_row(item.to_row_values())
        self.assertEqual(restored.fish_en, "Vanjaram")
        self.assertEqual(restored.price, "850")
        self.assertTrue(restored.special)
        self.assertTrue(restored.is_available_with_price)

    def test_caption_and_led_formatting_skips_sold_out_and_blank(self):
        items = [
            prices_store.PriceItem(fish_en="Vanjaram", fish_ta="வஞ்சிரம்", price="850", unit="/kg", status="Available", special=True),
            prices_store.PriceItem(fish_en="Crab", fish_ta="நண்டு", price="600", unit="/kg", status="Sold Out"),
            prices_store.PriceItem(fish_en="Squid", fish_ta="கணவாய்", price="", unit="/kg", status="Available"),
        ]
        cap_text = prices_store.format_price_list_for_caption(items)
        self.assertIn("Vanjaram", cap_text)
        self.assertIn("₹850/kg", cap_text)
        self.assertIn("[SPECIAL]", cap_text)
        self.assertNotIn("Crab", cap_text)
        self.assertNotIn("Squid", cap_text)

        led_text = prices_store.format_price_list_for_led_text(items, "2027-01-01 08:00")
        self.assertIn("850₹", led_text)
        self.assertIn("SOLD OUT", led_text)
        self.assertIn("Upto 3Kms Surroundings Free Door Delivery", led_text)
        self.assertIn("81245 20614", led_text)
        self.assertIn("beerich.in", led_text)
        self.assertNotIn("Squid", led_text)

    def test_parse_real_whatsapp_price_list(self):
        sample = """
*1️⃣தூண்டில் நெய்மீன் துண்டு-1KG-1880₹*
(size 17kg)

*6️⃣கனவா-1KG-680₹*
(per kg 15 to 16)

*2️⃣1️⃣RED SNAPPER-1KG-380₹*
(size 300grm)

*2️⃣2️⃣THIRUKAI FULL-1KG-290₹*
(size 500grm to 1.4kg)
"""
        parsed = prices_store.parse_whatsapp_price_list(sample)
        self.assertEqual(len(parsed), 4)
        self.assertEqual(parsed[0].fish_en, "தூண்டில் நெய்மீன் துண்டு")
        self.assertEqual(parsed[0].price, "1880")
        self.assertEqual(parsed[0].size_note, "size 17kg")
        self.assertEqual(parsed[1].price, "680")
        self.assertEqual(parsed[1].size_note, "per kg 15 to 16")
        self.assertEqual(parsed[2].fish_en, "RED SNAPPER")
        self.assertEqual(parsed[2].price, "380")
        self.assertEqual(parsed[3].fish_en, "THIRUKAI FULL")
        self.assertEqual(parsed[3].size_note, "size 500grm to 1.4kg")

    def test_build_whatsapp_message_all_and_youtube_only(self):
        results = {
            "instagram": {"status": "success", "post_url": "https://ig.test/reel/1"},
            "facebook": {"status": "success", "post_url": "https://fb.test/v/1"},
            "youtube": {"status": "success", "post_url": "https://yt.test/s/1"},
        }
        msg_all = queue_store.build_whatsapp_message("Fresh fish!", results, "all")
        self.assertIn("YouTube:", msg_all)
        self.assertIn("Instagram:", msg_all)
        self.assertIn("Facebook:", msg_all)

        msg_yt = queue_store.build_whatsapp_message("Fresh fish!", results, "youtube_only")
        self.assertIn("YouTube:", msg_yt)
        self.assertNotIn("Instagram:", msg_yt)
        self.assertNotIn("Facebook:", msg_yt)


class TestWhatsApp(unittest.TestCase):
    def test_normalize_phone_indian_and_intl(self):
        self.assertEqual(whatsapp.normalize_phone("75581 04104"), "917558104104")
        self.assertEqual(whatsapp.normalize_phone("+91-86808-78987"), "918680878987")
        self.assertEqual(whatsapp.normalize_phone("09787305588"), "919787305588")
        self.assertIsNone(whatsapp.normalize_phone("123"))

    def test_sanitize_whatsapp_param_removes_newlines(self):
        cleaned = whatsapp.sanitize_whatsapp_param("Line 1\nLine 2\t\t  Line 3")
        self.assertNotIn("\n", cleaned)
        self.assertNotIn("\t", cleaned)
        self.assertNotIn("  ", cleaned)
        self.assertEqual(cleaned, "Line 1 | Line 2 | Line 3")

    def test_parse_opted_in_customers_filters_and_dedupes(self):
        rows = [
            ["phone", "name", "opted_in"],
            ["75581 04104", "Arun", "yes"],
            ["+91 75581 04104", "Arun Dup", "TRUE"],
            ["86808 78987", "Bala", "no"],
            ["97873 05588", "Kumar", "1"],
            ["invalid", "Bad", "yes"],
        ]
        customers = whatsapp.parse_opted_in_customers(rows)
        self.assertEqual(
            [c.phone for c in customers],
            ["917558104104", "919787305588"],
        )

    def test_build_template_payload_video_header(self):
        payload = whatsapp.build_template_payload(
            to_phone="917558104104",
            template_name="daily_fish_update",
            language_code="ta",
            caption="Fresh prawns!\nOrder: 75581 04104",
            media_url="https://res.cloudinary.com/demo/video/upload/sample.mp4",
            media_type="video",
        )
        self.assertEqual(payload["type"], "template")
        self.assertEqual(payload["template"]["components"][0]["type"], "header")
        self.assertEqual(
            payload["template"]["components"][0]["parameters"][0]["type"], "video"
        )
        body_text = payload["template"]["components"][1]["parameters"][0]["text"]
        self.assertNotIn("\n", body_text)

    def test_broadcast_partial_failure_does_not_stop_others(self):
        customers = [
            whatsapp.Customer(phone="917558104104", name="A"),
            whatsapp.Customer(phone="918680878987", name="B"),
        ]

        def fake_send(payload):
            if payload["to"] == "917558104104":
                raise instagram.MetaAPIError("undeliverable", status_code=400, error_code=131026)
            return "wamid.123"

        with mock.patch.dict(
            os.environ,
            {
                "WHATSAPP_PHONE_NUMBER_ID": "123456",
                "META_ACCESS_TOKEN": "tok",
                "WHATSAPP_TEMPLATE_NAME": "daily_fish_update",
            },
            clear=True,
        ):
            res = whatsapp.broadcast_whatsapp(
                "https://example.com/a.jpg",
                "image",
                "Fresh fish!",
                customers=customers,
                send_fn=fake_send,
            )
        self.assertEqual(res.total, 2)
        self.assertEqual(res.sent, 1)
        self.assertEqual(res.failed, 1)
        self.assertEqual(res.status, "partial")
        self.assertEqual(res.message_ids, ["wamid.123"])


if __name__ == "__main__":
    unittest.main()
