#!/usr/bin/env python3
"""
Amazon の checkpoint（bot 確認）ページを通過します。

Amazon は bot と疑ったセッションに対し、/checkpoint/continue で
「チェックボックスにチェックして次に進んでください」「☐ 私は人間です」
「ショッピングを続ける」だけのページを返すことがある（画像 CAPTCHA なし）。
このページは通常のヘッダー・フッターを含むため、フッター待機だけでは
検出できない。チェックボックスを入れると送信ボタンが有効になり、
/checkpoint/validate へ POST すると元のページへ戻る。
"""

from __future__ import annotations

import logging
import random
import time
from typing import TYPE_CHECKING

import my_lib.browser
from my_lib.browser import Xpath

if TYPE_CHECKING:
    from my_lib.browser import Page

_FORM_XPATH = '//form[@id="checkpointForm"]'
_CHECKBOX_XPATH = '//form[@id="checkpointForm"]//input[@id="continueCheck"]'
_SUBMIT_XPATH = '//form[@id="checkpointForm"]//button[@type="submit"]'

# 送信後にページ遷移してフォームが消えるまでの待ち時間(秒)
_SUBMIT_TIMEOUT_SEC = 30

# 人間らしい操作間隔(秒)。検出直後に 1 秒前後でチェックから送信まで終えると
# 通過はできても信用されず、5 分ごとに再チャレンジされ続ける(2026-12-31 に確認)。
# ページを読んでからチェックし、少し間を置いて送信する時間を模す。
_HUMAN_DELAY_BEFORE_CHECK_SEC = (1.0, 2.0)
_HUMAN_DELAY_BEFORE_SUBMIT_SEC = (0.3, 0.7)


def _sleep_like_human(range_sec: tuple[float, float]) -> None:
    """人間の操作間隔を模して範囲内のランダムな時間だけ待つ。"""
    time.sleep(random.uniform(*range_sec))  # noqa: S311


def is_checkpoint_page(page: Page) -> bool:
    """現在のページが checkpoint ページかどうか。"""
    return page.exists(Xpath(_FORM_XPATH), visible=False)


def pass_checkpoint(page: Page) -> bool:
    """checkpoint ページなら「私は人間です」にチェックして送信する。

    Returns:
        送信してフォームが消えた(通過した)場合は True。
        checkpoint ページでない、または送信してもフォームが残った場合は False。

    """
    checkbox = page.find(Xpath(_CHECKBOX_XPATH))
    if checkbox is None:
        return False

    logging.warning("checkpoint ページを検出、「私は人間です」にチェックして送信します: %s", page.url)

    try:
        _sleep_like_human(_HUMAN_DELAY_BEFORE_CHECK_SEC)
        checkbox.click()
        submit = page.wait_clickable(Xpath(_SUBMIT_XPATH))
        _sleep_like_human(_HUMAN_DELAY_BEFORE_SUBMIT_SEC)
        submit.click()
        page.wait_absent(Xpath(_FORM_XPATH), timeout=_SUBMIT_TIMEOUT_SEC)
    except my_lib.browser.BrowserError:
        logging.warning("checkpoint ページを通過できませんでした: %s", page.url, exc_info=True)
        return False

    logging.info("checkpoint ページを通過しました: %s", page.url)
    return True
