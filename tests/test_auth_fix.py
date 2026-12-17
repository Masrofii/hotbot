"""Regression tests for the cookie-login / per-target token fix.

No network: a fake HTTP client feeds canned redirect responses, exactly the
shapes ``login.live.com`` returns (token in the Location fragment).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from syntex.core import FatalError
from syntex.core.http import build_client
from syntex.services import extract, ms_auth
from syntex.core.sources import build_combo, classify


class FakeResp:
    def __init__(self, status=302, location="", text="", url=""):
        self.status = status
        self._location = location
        self.text = text
        self.url = url

    def header(self, name, default=""):
        if name.lower() == "location":
            return self._location
        return default


class FakeClient:
    """Returns canned responses in order and records the URLs requested."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []
        self.jar = {}

    def set_cookies(self, jar, domains=None):
        self.jar = dict(jar)

    def get(self, url, **kwargs):
        self.urls.append(url)
        if not self.responses:
            raise AssertionError("FakeClient ran out of responses")
        return self.responses.pop(0)


PAYLOAD_TOKEN = "EwAoBFZ%2bBAAU5O2BFJyIMvHbdFlv7B" + "A" * 40


class MintTokenTests(unittest.TestCase):
    def test_token_from_location_fragment(self):
        client = FakeClient([
            FakeResp(302, "https://account.microsoft.com/auth/complete-silent-delegate-auth"
                          "#access_token=" + PAYLOAD_TOKEN + "&expires_in=3600"),
        ])
        token, err = ms_auth.mint_token(client, "payment")
        self.assertTrue(token)
        self.assertIn("+", token)       # percent-decoded
        self.assertEqual(err, "")
        self.assertIn("client_id=000000000004773A", client.urls[0])
        self.assertIn("complete-silent-delegate-auth", client.urls[0])

    def test_target_urls_use_right_scopes(self):
        self.assertIn("0000000048170EF2", ms_auth.token_url("graph"))
        self.assertIn("Mail.Read", ms_auth.token_url("graph"))
        self.assertIn("00000000402B5328", ms_auth.token_url("xbox"))
        self.assertIn("0000000048093EE3", ms_auth.token_url("store"))
        # the old scope that Microsoft answers with invalid_scope must be gone
        self.assertNotIn("account.microsoft.com%3A%3AMBI_SSL", ms_auth.token_url("xbox"))

    def test_invalid_scope_error_is_reported_not_masked(self):
        client = FakeClient([
            FakeResp(302, "https://login.live.com/oauth20_desktop.srf#error=invalid_scope"),
        ])
        token, err = ms_auth.mint_token(client, "xbox")
        self.assertEqual(token, "")
        self.assertEqual(err, "invalid_scope")

    def test_dead_session_is_flagged(self):
        client = FakeClient([
            FakeResp(302, "https://login.live.com/oauth20_authorize.srf?whr=1&wa=wsignin1.0"),
        ])
        token, err = ms_auth.mint_token(client, "xbox")
        self.assertEqual(token, "")
        self.assertEqual(err, "dead")

    def test_signin_form_page_is_dead(self):
        client = FakeClient([FakeResp(200, text='<input name="PPFT" value="x">')])
        token, err = ms_auth.mint_token(client, "payment")
        self.assertEqual(token, "")
        self.assertEqual(err, "dead")


class LoginCookiesTests(unittest.TestCase):
    def test_valid_jar_mints_payment_token(self):
        client = FakeClient([
            FakeResp(302, "https://account.microsoft.com/auth/complete-silent-delegate-auth"
                          "#access_token=" + PAYLOAD_TOKEN),
        ])
        session = ms_auth.login_cookies({"MSCC": "en-us", "NAP": "V=1"}, client, "a@b.com")
        self.assertEqual(session.access_token[:8], "EwAoBFZ+")
        self.assertIn("payment", session.tokens)
        self.assertEqual(session.email, "a@b.com")

    def test_dead_jar_raises_cookies_expired(self):
        client = FakeClient([FakeResp(302, "https://login.live.com/oauth20_authorize.srf?wa=wsignin1.0")])
        with self.assertRaises(FatalError) as ctx:
            ms_auth.login_cookies({"MSCC": "en-us"}, client, "a@b.com")
        self.assertIn("cookies expired", str(ctx.exception))


class PaymentParseTests(unittest.TestCase):
    TX = {
        "pageSize": 100,
        "orders": [
            {
                "orderId": "O-1",
                "description": "Fortnite Crew",
                "orderedDate": "2026-11-24T02:44:51+00:00",
                "orderState": "Purchased",
                "amount": 683.0,
                "currency": "ARS",
                "country": "AR",
                "piid": "pi-1",
                "orderLineItems": [{"description": "Fortnite Crew: 1 mes", "skuId": "0005"}],
            }
        ],
        "subscriptions": [
            {"title": "Fortnite Crew", "recurrenceState": "Active"},
            {"title": "Old Sub", "recurrenceState": "Cancelled"},
        ],
    }
    INSTR = [
        {"id": "pi-bal", "status": "Active",
         "paymentMethod": {"paymentMethodType": "stored_value"},
         "details": {"balance": 12.5, "currency": "USD"}},
        {"id": "pi-1", "status": "Active",
         "paymentMethod": {"paymentMethodType": "mc", "paymentMethodFamily": "credit_card",
                           "display": {"name": "MasterCard"}},
         "details": {"lastFourDigits": "1234", "expiryMonth": 11, "expiryYear": 2028}},
        {"id": "pi-trustly", "status": "Active",
         "paymentMethod": {"paymentMethodType": "trustly", "paymentMethodFamily": "bank_transfer",
                           "display": {"name": "Trustly"}},
         "details": {}},
    ]

    def test_transactions(self):
        parsed = extract.payment_transactions(self.TX)
        self.assertEqual(len(parsed["orders"]), 1)
        self.assertEqual(parsed["orders"][0]["product"], "Fortnite Crew")
        self.assertEqual(parsed["orders"][0]["country"], "AR")
        self.assertEqual(parsed["orders"][0]["piid"], "pi-1")
        self.assertEqual(parsed["subscriptions"], ["Fortnite Crew"])

    def test_instruments_balance_and_cards(self):
        parsed = extract.payment_instruments(self.INSTR)
        self.assertEqual(parsed["balance"], "12.50")
        self.assertEqual(parsed["currency"], "USD")
        self.assertEqual(parsed["card_count"], 1)
        self.assertIn("MasterCard", parsed["cards"][0])
        self.assertIn("1234", parsed["cards"][0])


class SourceJunkTests(unittest.TestCase):
    def test_cookie_file_header_lines_are_ignored(self):
        self.assertEqual(classify("t.me/watronsgeteway"), "unknown")
        self.assertEqual(classify("PRIVATE HOTMAIL COOKIES - @watronsgeteway"), "unknown")
        self.assertIsNone(build_combo("t.me/watronsgeteway"))
        self.assertIsNone(build_combo("PRIVATE HOTMAIL COOKIES - @watronsgeteway"))

    def test_discord_gift_url_still_a_code(self):
        self.assertEqual(classify("https://discord.gift/abcdefghijklmnop"), "code")


class BuildClientTests(unittest.TestCase):
    def test_cookies_and_headers_are_passed_through(self):
        client = build_client({}, None, cookies={"A": "1"}, headers={"X-Test": "yes"})
        self.assertEqual(client.cookie_dict().get("A"), "1")
        self.assertEqual(client._extra_headers.get("X-Test"), "yes")


if __name__ == "__main__":
    unittest.main()
