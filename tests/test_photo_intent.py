import unittest

from photo_intent import PhotoIntent, is_confident_code_verification, parse_photo_intent


class PhotoIntentTests(unittest.TestCase):
    def test_account_chooser_is_distinct_from_code_challenge(self):
        result = parse_photo_intent('{"intent":"login_entry","confidence":0.99}')
        self.assertEqual(result.intent, "login_entry")
        self.assertFalse(is_confident_code_verification(result))

    def test_legacy_ambiguous_code_screen_parses_without_authorizing_totp(self):
        result = parse_photo_intent(
            '```json\n{"intent":"code_verification","confidence":0.94,'
            '"description":"شاشة ChatGPT تطلب رمز تحقق"}\n```'
        )

        self.assertEqual(result.intent, "code_verification")
        self.assertEqual(result.confidence, 0.94)
        self.assertIn("ChatGPT", result.description)
        self.assertFalse(is_confident_code_verification(result))

    def test_rejects_unknown_intent_as_safe_other(self):
        self.assertEqual(
            parse_photo_intent('{"intent":"send_code","confidence":1,"description":""}'),
            PhotoIntent(),
        )

    def test_low_confidence_code_does_not_authorize_code_path(self):
        result = parse_photo_intent(
            '{"intent":"code_verification","confidence":0.6,"description":"رقم ظاهر"}'
        )

        self.assertFalse(is_confident_code_verification(result))

    def test_payment_receipt_never_authorizes_code_path(self):
        result = parse_photo_intent(
            '{"intent":"payment_receipt","confidence":0.99,"description":"تحويل ناجح"}'
        )

        self.assertFalse(is_confident_code_verification(result))


if __name__ == "__main__":
    unittest.main()
