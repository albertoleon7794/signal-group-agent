"""The recommended guard_extra_rules (guard-rules.example.json) against real-shape secrets
and ordinary chat. Every secret here is fake; the shapes are the real ones."""
import json, os, unittest

from common import REPO, OWNER, STRANGER, AgentHome, config

RULES_FILE = os.path.join(REPO, "guard-rules.example.json")

# rule name -> texts that must be blocked by it. All values are made up.
SECRETS = {
    "github token": [
        "use ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8" + " for the CI",
        "gho_" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt3Ss2Rr1Qq0Pp9Oo8",
        "token github_pat_11ABCDEFG0" + "abcdefghij_KLMNOPQRST_uvwxyz0123456789ABCDEFGHIJ",
    ],
    "api key": [
        "key is sk-ant-api03-" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789-_aBcD",
        "sk-proj-" + "q1W2e3R4t5Y6u7I8o9P0a1S2d3F4g5H6",
        "OPENAI_KEY sk-" + "T3BlbkFJx9y8z7w6v5u4t3s2r1q0p",
        "stripe sk_live_" + "51HfakeFAKEfake0123456789abcdef",
        "sk_test_" + "4eC39HqLyjWDarjtT1zdp7dc",
    ],
    "aws key": ["AKIA" + "IOSFODNN7EXAMPLE", "creds: ASIA" + "Y34FZKBOKMUTVV7A and the secret"],
    "slack token": ["xox" + "b-123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx",
                    "xox" + "p-2468013579-abcdefABCDEF"],
    "jwt": ["Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"],
    "url credentials": ["clone https://deploy:s3cr3tPa55@git.example.org/team/app.git",
                        "DATABASE_URL=postgres://app:hunter22@db.example.net:5432/prod",
                        "amqp://guest:guest@rabbit.example.com/"],
    "hex secret": ["seed 4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318",
                   "0x" + "8da4ef21b864d2cc526dbdb2a120bd2874c36c9d0a1fb7f8c63d7f7a8b41de8f",
                   "sha256 " + "ab" * 40],
    "device link": ["sgnl://linkdevice?uuid=AbCdEf123&pub_key=BQabc",
                    "join us: https://signal.group/#CjQKIPfakefakefakefake"],
    "secret assignment": ["password=Tr0ub4dor&3", "api_key: 9f8e7d6c5b4a", "PRIVATE_KEY = 5JfakeWIFkey",
                          "access-token: abc123xyz789", "secret: correcthorse"],
    "phone number": ["call me on +1 415 555 0123", "+14155550123", "+44 20 7946 0958",
                     "+1 (415) 555-0123", "number is +49 30 1234567"],
    "operator path": ["it's in /home/someone/code/app", "logs under /var/tmp/build-123/out"],
    "internal address": ["ssh to 10.0.0.12", "http://192.168.1.20:8080/admin", "172.16.4.2 is the box",
                         "running on localhost:3000", "bound to 127.0.0.1 only"],
}

# Ordinary chat that must pass untouched.
ORDINARY = [
    "Fixed in 1.4 (88), please update and try again",
    "Version 2.10.3 is out on TestFlight",
    "Build 1.4.0+20261125.1030 is on the beta channel",
    "The build from 2026-11-25 10:30 UTC should have it",
    "See PR #1030 for the change, and issue #42",
    "Docs are at https://example.com/docs/setup?step=3#linking",
    "Status page: https://status.example.com:8443/health",
    "Release notes: https://github.com/example/app/releases/tag/v1.4.0",
    "Go to Settings > Privacy and reset your password in Settings",
    "Please don't paste your password here, just say if it worked",
    "Commit 3ee07a12 has the fix",
    "Full sha: 3ee07a12b4c5d6e7f8091a2b3c4d5e6f70819a2b",
    "The token flow is broken on Android",
    "The api key field is empty in the form",
    "Meeting at 10:30 tomorrow, or 14:45 if that's better",
    "Times: 10:30-11:15 and 13:00-14:00",
    "It costs $4.99/month or 49 EUR a year",
    "Price went from 1.99 to 2.49 (+0.50)",
    "Thanks! \U0001F389\U0001F44D",
    "❤️ that worked",
    "Android 14 on a Pixel 8, iOS 18.1.1 on an iPhone 15",
    "macOS 10.15.7 is too old for this build",
    "I've had 3 crashes since 9am, roughly every 45 minutes",
    "Up 25% (+3.5) since last week, +1 from me",
    "Error code 0x80070005 when installing",
    "The secret is to restart the app twice",
    "Key rotation happens every 90 days",
    "localhost works fine for me",
    "Uploaded logs.zip (2.3 MB), see the thread",
    "The QR code scan worked and the device linked fine",
    "message ts=1764066600123 in the log",
    "Count is 1,234,567 users across 12 countries",
    "\ufffc can you check the crash on 1.4 (88)?",
]


def recommended_rules():
    with open(RULES_FILE, encoding="utf-8") as fh:
        return json.load(fh)["guard_extra_rules"]


class RecommendedRules(AgentHome):
    def setUp(self):
        super().setUp()
        # A second direct chat that is not the owner's: the full rule set applies there (the owner's own DM
        # may carry local paths; see test_send_guard.OwnerDM).
        self.write_config(config(guard_extra_rules=recommended_rules(), direct={"owner": OWNER, "pal": STRANGER}))
        self.guard = self.load("guard")

    def problems(self, text, force=False):
        ok, problems = self.guard.check(text, STRANGER, force=force, reason="test")
        return ok, {n for n, _ in problems}

    def test_every_rule_has_secrets_to_catch(self):
        self.assertEqual({r[0] for r in recommended_rules()}, set(SECRETS))

    def test_secrets_blocked_and_hard_ones_unforceable(self):
        hard = {r[0] for r in recommended_rules() if len(r) > 3 and r[3] == "hard"}
        self.assertTrue(hard <= self.guard.HARD)
        for rule, texts in SECRETS.items():
            for text in texts:
                with self.subTest(rule=rule, text=text):
                    ok, names = self.problems(text)
                    self.assertFalse(ok)
                    self.assertIn(rule, names)
                    if rule in hard:
                        ok, names = self.problems(text, force=True)
                        self.assertFalse(ok, "a hard rule was forced")
                        self.assertIn(rule, names)

    def test_soft_rules_can_be_forced(self):
        for text in (SECRETS["phone number"][0], SECRETS["secret assignment"][0]):
            with self.subTest(text=text):
                self.assertEqual(self.guard.check(text, OWNER, force=True, reason="owner ok'd"), (True, []))

    def test_ordinary_chat_passes(self):
        self.assertGreaterEqual(len(ORDINARY), 25)
        for text in ORDINARY:
            with self.subTest(text=text):
                self.assertEqual(self.problems(text), (True, set()))

    def test_config_example_ships_the_recommended_set(self):
        with open(os.path.join(REPO, "config.example.json"), encoding="utf-8") as fh:
            example = json.load(fh)["guard_extra_rules"]
        self.assertEqual(example[:len(recommended_rules())], recommended_rules())


if __name__ == "__main__":
    unittest.main()
