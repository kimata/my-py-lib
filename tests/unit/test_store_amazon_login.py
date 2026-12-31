#!/usr/bin/env python3
# ruff: noqa: S101
"""
my_lib.store.amazon.login モジュールのユニットテスト(新規セッション向けサインイン画面)
"""

from __future__ import annotations

import unittest.mock

import pytest

import my_lib.store.amazon.login as login

_PASSWORD_HREF = "/ax/claim/auth?arb=xxx&selectedChallengeType=password"  # noqa: S105


def _page(*, has_password_input: bool, password_link: str | None) -> unittest.mock.MagicMock:
    page = unittest.mock.MagicMock(name="page")
    page.url = "https://www.amazon.co.jp/ax/claim/auth?arb=xxx"
    page.exists = unittest.mock.MagicMock(return_value=has_password_input)
    link = None
    if password_link is not None:
        link = unittest.mock.MagicMock(name="link")
        link.attr = unittest.mock.MagicMock(return_value=password_link)
    page.find = unittest.mock.MagicMock(return_value=link)
    return page


class TestSelectPasswordChallenge:
    @pytest.fixture(autouse=True)
    def _no_footer_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(login, "_wait_for_footer", unittest.mock.MagicMock())

    def test_navigates_to_password_challenge(self):
        """パスキー選択画面ではパスワード導線の href へ遷移する"""
        page = _page(has_password_input=False, password_link=_PASSWORD_HREF)

        login._select_password_challenge(page)

        page.goto.assert_called_once_with("https://www.amazon.co.jp" + _PASSWORD_HREF)

    def test_noop_when_password_input_exists(self):
        """既にパスワード欄があれば何もしない"""
        page = _page(has_password_input=True, password_link=_PASSWORD_HREF)

        login._select_password_challenge(page)

        page.goto.assert_not_called()

    def test_noop_when_link_missing(self):
        page = _page(has_password_input=False, password_link=None)

        login._select_password_challenge(page)

        page.goto.assert_not_called()


class TestXpath:
    def test_email_input_matches_without_type(self):
        """新規セッション向け画面のメール欄は type="text" なので id だけで一致させる"""
        assert "@type" not in login._EMAIL_INPUT_XPATH
        assert "ap_email_login" in login._EMAIL_INPUT_XPATH

    def test_submit_matches_aria_labelledby(self):
        assert "signInSubmit-announce" in login._SIGNIN_SUBMIT_XPATH
