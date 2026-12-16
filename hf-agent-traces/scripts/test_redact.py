"""Boundaries of the redaction rules. Run: python3 test_redact.py"""

import json
import pathlib
import tempfile
import unittest

from redact import redact, with_trigger

KEY = "sk-abcdef1234567890abcdef1234567890abcdef1234567890"
JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N0THsR8U"

# One sample per rule, plus the less common key formats.
SECRETS = [
    KEY,
    "hf_fnLWakDNZ9vabcdefghijkmnopqrstuvwxyz12",
    "ghu_kNm4G50VQsABCDEFGHijklmnopqrstuvwx",
    "AKIAABCDEFGHIJKLMNOP",
    "AIzaSyA1234567890abcdefghijklmnopqrstuv",
    "xoxb-123456789012-123456789012-123456789012-abcdef",
    "sk_live_abcdefghijklmnopqrst",
    "gsk_abcdefghijklmnopqrstuvwxyz0123456789abcd",
    "1234567890:AAabcdefghijklmnopqrstuvwxyz0123456",
    "0123456789abcdef0123456789abcdef.abcdefghijklmnop",
    "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n-----END PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----\\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7",
    JWT,
    "postgres://postgres:hunter2@localhost:5432/db",
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz1234",
    "https://x.test/api?address=Paris&key=abcdefghijklmnop1234",
    'password = "CorrectHorseBattery"',
    f"OPENAI_API_KEY={KEY}",
    "printed .env:\\ndb_password=hunter2seeker",
]


class RedactTest(unittest.TestCase):
    def check(self, text: str, expected: str) -> None:
        self.maxDiff = None
        self.assertEqual(redact(text)[0], expected)

    def test_key_formats_are_replaced_anywhere(self):
        self.check(f'{{"a":"{KEY}","b":"hf_fnLWakDNZ9vabcdefghijkmnopqrstuvwxyz12"}}', '{"a":"[REDACTED]","b":"[REDACTED]"}')

    def test_json_inside_a_json_string(self):
        self.check('{"x":"{\\"api_key\\":\\"%s\\"}"}' % KEY, '{"x":"{\\"api_key\\":\\"[REDACTED]\\"}"}')

    def test_private_key_block(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHd\n-----END RSA PRIVATE KEY-----"
        self.check(f'{{"p":"{pem}"}}', '{"p":"[REDACTED PRIVATE KEY]"}')

    def test_private_key_block_without_end_line(self):
        pem = "-----BEGIN PRIVATE KEY-----\\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
        self.check(f'{{"p":"{pem}"}}', '{"p":"[REDACTED PRIVATE KEY]"}')

    def test_jwt(self):
        self.check(f'{{"t":"{JWT}"}}', '{"t":"[REDACTED]"}')

    def test_url_password_keeps_user_and_host(self):
        self.check('{"u":"postgres://postgres:hunter2@localhost:5432/db"}', '{"u":"postgres://postgres:[REDACTED]@localhost:5432/db"}')

    def test_bearer(self):
        self.check('{"c":"Authorization: Bearer abcdefghijklmnopqrstuvwxyz1234"}', '{"c":"Authorization: Bearer [REDACTED]"}')

    def test_query_parameter(self):
        self.check('{"q":"https://x.test/api?address=Paris&key=abcdefghijklmnop1234"}', '{"q":"https://x.test/api?address=Paris&key=[REDACTED]"}')

    def test_env_values(self):
        text = f"OPENAI_API_KEY={KEY}\nAWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCY\nPATH=/usr/bin:/bin\nMAX_TOKENS=4096\nSSH_KEY_PATH=/home/u/.ssh/id_ed25519"
        expected = "OPENAI_API_KEY=[REDACTED]\nAWS_SECRET_ACCESS_KEY=[REDACTED]\nPATH=/usr/bin:/bin\nMAX_TOKENS=4096\nSSH_KEY_PATH=/home/u/.ssh/id_ed25519"
        self.check(text, expected)

    def test_env_lines_inside_tool_output(self):
        text = "printed .env:\\ndb_password=hunter2seeker\\nexport stripe_secret=abc123def456\\nAPP_URL=/var/www/app\\nMAX_TOKENS=4096\\nSSH_KEY_PATH=/home/u/.ssh/id_ed25519\\npassword=$(cat /run/secrets/db)"
        expected = "printed .env:\\ndb_password=[REDACTED]\\nexport stripe_secret=[REDACTED]\\nAPP_URL=/var/www/app\\nMAX_TOKENS=4096\\nSSH_KEY_PATH=/home/u/.ssh/id_ed25519\\npassword=$(cat /run/secrets/db)"
        self.check(text, expected)

    def test_quoted_assignments(self):
        text = 'password = "CorrectHorseBattery"\nexport PASSWORD=\'hunter2seeker\'\n\\"client_secret\\": \\"abc123def456ghi789\\"'
        expected = 'password = "[REDACTED]"\nexport PASSWORD=\'[REDACTED]\'\n\\"client_secret\\": \\"[REDACTED]\\"'
        self.check(text, expected)

    def test_ordinary_code_and_config_are_left_alone(self):
        text = "API_KEY = os.environ['KEY']\ntoken = tokenizer.encode(text)\npassword = validate(input)\n\"token_type\": \"Bearer\"\n\"password_reset\": \"sent\"\nhttp://localhost:3000/api?token=abc"
        self.check(text, text)

    def test_words_that_merely_contain_a_secret_name_are_left_alone(self):
        text = 'monkey = "banana"\nkeyboard = "qwerty"\nmy_password_value = "abcdefghijklmnop"\nkeyboard: "shelves"'
        self.check(text, text)

    def test_camel_case_name(self):
        self.check('{"apiKey": "abcdefghijklmnop1234"}', '{"apiKey": "[REDACTED]"}')

    def test_replacement_is_idempotent(self):
        once, _ = redact(f"PASSWORD=hunter2seeker {KEY}")
        twice, counts = redact(once)
        self.assertEqual((once, twice, sum(counts.values())), ("PASSWORD=[REDACTED] [REDACTED]", once, 0))

    def test_trigger_keeps_every_file_a_rule_can_match(self):
        """Files without a trigger are skipped unread, so every rule's match must contain one."""
        for secret in SECRETS:
            self.assertNotEqual(redact(f"before {secret} after")[0], f"before {secret} after", secret)
        with tempfile.TemporaryDirectory() as directory:
            files = []
            for number, secret in enumerate(SECRETS):
                path = pathlib.Path(directory, f"{number}.jsonl")
                path.write_text('{"text": ' + json.dumps(f"before {secret} after") + '}\n', encoding="utf-8")
                files.append(path)
            plain = pathlib.Path(directory, "plain.jsonl")
            plain.write_text('{"text": "an ordinary session without anything to replace"}\n', encoding="utf-8")
            self.assertEqual(set(with_trigger(files)), set(files))
            self.assertEqual(with_trigger([plain]), [])


if __name__ == "__main__":
    unittest.main()
