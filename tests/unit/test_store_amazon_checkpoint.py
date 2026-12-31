#!/usr/bin/env python3
# ruff: noqa: S101
"""
my_lib.store.amazon.checkpoint モジュールのユニットテスト
"""

from __future__ import annotations

import unittest.mock

import pytest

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
    @pytest.fixture(autouse=True)
    def _no_real_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sleep = unittest.mock.MagicMock(name="sleep")
        monkeypatch.setattr(checkpoint.time, "sleep", self.sleep)

    def test_not_checkpoint_page(self):
        """チェックボックスが無ければ何もせず False"""
        page = _build_page(has_checkbox=False)

        assert checkpoint.pass_checkpoint(page) is False
        page.wait_clickable.assert_not_called()
        self.sleep.assert_not_called()

    def test_checks_and_submits(self):
        """チェックボックスをクリック → 送信ボタンをクリック → フォーム消失を待つ"""
        page = _build_page(has_checkbox=True)

        assert checkpoint.pass_checkpoint(page) is True

        page.find.return_value.click.assert_called_once()
        assert page.wait_clickable.call_args.args[0].value == checkpoint._SUBMIT_XPATH
        page.wait_clickable.return_value.click.assert_called_once()
        assert page.wait_absent.call_args.args[0].value == checkpoint._FORM_XPATH

    def test_waits_like_human_before_check_and_submit(self):
        """チェック前・送信前に人間らしい間隔(範囲内のランダム秒)を置く"""
        page = _build_page(has_checkbox=True)
        manager = unittest.mock.MagicMock()
        manager.attach_mock(self.sleep, "sleep")
        manager.attach_mock(page.find.return_value.click, "check")
        manager.attach_mock(page.wait_clickable.return_value.click, "submit")

        assert checkpoint.pass_checkpoint(page) is True

        names = [c[0] for c in manager.mock_calls]
        assert names == ["sleep", "check", "sleep", "submit"]
        before_check, before_submit = (c.args[0] for c in self.sleep.call_args_list)
        lo, hi = checkpoint._HUMAN_DELAY_BEFORE_CHECK_SEC
        assert lo <= before_check <= hi
        lo, hi = checkpoint._HUMAN_DELAY_BEFORE_SUBMIT_SEC
        assert lo <= before_submit <= hi

    def test_returns_false_when_form_remains(self):
        """送信してもフォームが残る(通過失敗)場合は False"""
        page = _build_page(has_checkbox=True)
        page.wait_absent.side_effect = my_lib.browser.WaitTimeoutError()

        assert checkpoint.pass_checkpoint(page) is False

    def test_returns_false_when_submit_not_clickable(self):
        page = _build_page(has_checkbox=True)
        page.wait_clickable.side_effect = my_lib.browser.WaitTimeoutError()

        assert checkpoint.pass_checkpoint(page) is False
