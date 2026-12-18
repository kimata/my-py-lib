#!/usr/bin/env python3
# ruff: noqa: S101
"""
my_lib.store.amazon.checkpoint モジュールのユニットテスト
"""

from __future__ import annotations

import unittest.mock

import my_lib.browser
import my_lib.store.amazon.checkpoint as checkpoint


def _build_page(*, has_checkbox: bool) -> unittest.mock.MagicMock:
    page = unittest.mock.MagicMock(name="page")
    page.url = "https://www.amazon.co.jp/checkpoint/continue?token=xxx"
    checkbox = unittest.mock.MagicMock(name="checkbox") if has_checkbox else None
    page.find = unittest.mock.MagicMock(return_value=checkbox)
    page.wait_clickable = unittest.mock.MagicMock(return_value=unittest.mock.MagicMock(name="submit"))
    page.wait_absent = unittest.mock.MagicMock(return_value=None)
    return page


class TestIsCheckpointPage:
    def test_true_when_form_exists(self):
        page = unittest.mock.MagicMock()
        page.exists = unittest.mock.MagicMock(return_value=True)

        assert checkpoint.is_checkpoint_page(page) is True
        assert page.exists.call_args.args[0].value == checkpoint._FORM_XPATH

    def test_false_when_form_missing(self):
        page = unittest.mock.MagicMock()
        page.exists = unittest.mock.MagicMock(return_value=False)

        assert checkpoint.is_checkpoint_page(page) is False


class TestPassCheckpoint:
    def test_not_checkpoint_page(self):
        """チェックボックスが無ければ何もせず False"""
        page = _build_page(has_checkbox=False)

        assert checkpoint.pass_checkpoint(page) is False
        page.wait_clickable.assert_not_called()

    def test_checks_and_submits(self):
        """チェックボックスをクリック → 送信ボタンをクリック → フォーム消失を待つ"""
        page = _build_page(has_checkbox=True)

        assert checkpoint.pass_checkpoint(page) is True

        page.find.return_value.click.assert_called_once()
        assert page.wait_clickable.call_args.args[0].value == checkpoint._SUBMIT_XPATH
        page.wait_clickable.return_value.click.assert_called_once()
        assert page.wait_absent.call_args.args[0].value == checkpoint._FORM_XPATH

    def test_returns_false_when_form_remains(self):
        """送信してもフォームが残る(通過失敗)場合は False"""
        page = _build_page(has_checkbox=True)
        page.wait_absent.side_effect = my_lib.browser.WaitTimeoutError()

        assert checkpoint.pass_checkpoint(page) is False

    def test_returns_false_when_submit_not_clickable(self):
        page = _build_page(has_checkbox=True)
        page.wait_clickable.side_effect = my_lib.browser.WaitTimeoutError()

        assert checkpoint.pass_checkpoint(page) is False
