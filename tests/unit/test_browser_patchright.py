#!/usr/bin/env python3
# ruff: noqa: S101
"""my_lib.browser.backends.patchright.browser のユニットテスト"""

import pathlib
import time
import unittest.mock

import pytest

import my_lib.browser.backends.patchright.browser
from my_lib.browser.exceptions import BrowserError
from my_lib.browser.types import BrowserProfile


@pytest.fixture
def temp_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path


@pytest.fixture(autouse=True)
def reset_playwright_holder():
    """スレッド共有の Playwright インスタンスをテストごとに初期化する"""
    holder = my_lib.browser.backends.patchright.browser._holder
    holder.playwright = None
    holder.refcount = 0
    yield
    holder.playwright = None
    holder.refcount = 0


@pytest.fixture
def pw_page():
    """実際のブラウザで開いた空のページ"""
    from patchright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chrome", args=["--no-sandbox"])
        try:
            yield browser.new_page()
        finally:
            browser.close()


def _patch_sync_playwright(mock_playwright: unittest.mock.MagicMock):
    return unittest.mock.patch(
        "patchright.sync_api.sync_playwright",
        return_value=unittest.mock.MagicMock(start=lambda: mock_playwright),
    )


class TestSharedPlaywrightInstance:
    """同一スレッドでの Playwright インスタンス共有のテスト

    Playwright Sync API は 1 スレッドに 1 インスタンスしか起動できない
    （2 つ目の start() は "inside the asyncio loop" エラー）。
    メーカー別プロファイルのように複数ブラウザを同時に保持しても
    インスタンスを共有し、最後のブラウザが閉じるまで stop しないことを検証する。
    """

    def _make_profile(self, temp_dir: pathlib.Path, name: str) -> BrowserProfile:
        return BrowserProfile(name=name, data_dir=temp_dir)

    def test_multiple_launches_share_one_instance(self, temp_dir: pathlib.Path):
        mock_playwright = unittest.mock.MagicMock()

        with _patch_sync_playwright(mock_playwright) as sync_playwright_mock:
            first = my_lib.browser.backends.patchright.browser.launch(self._make_profile(temp_dir, "A"))
            second = my_lib.browser.backends.patchright.browser.launch(self._make_profile(temp_dir, "B"))

            assert sync_playwright_mock.call_count == 1
            assert mock_playwright.chromium.launch_persistent_context.call_count == 2

            first.close()
            mock_playwright.stop.assert_not_called()

            second.close()
            mock_playwright.stop.assert_called_once()

            # 全て閉じた後の再起動で新しいインスタンスが作られる
            my_lib.browser.backends.patchright.browser.launch(self._make_profile(temp_dir, "C"))
            assert sync_playwright_mock.call_count == 2

    def test_double_close_releases_once(self, temp_dir: pathlib.Path):
        mock_playwright = unittest.mock.MagicMock()

        with _patch_sync_playwright(mock_playwright):
            first = my_lib.browser.backends.patchright.browser.launch(self._make_profile(temp_dir, "A"))
            second = my_lib.browser.backends.patchright.browser.launch(self._make_profile(temp_dir, "B"))

            first.close()
            first.close()
            # 二重 close で second の分まで解放されないこと
            mock_playwright.stop.assert_not_called()

            second.close()
            mock_playwright.stop.assert_called_once()

    def test_launch_failure_releases_instance(self, temp_dir: pathlib.Path):
        mock_playwright = unittest.mock.MagicMock()
        mock_playwright.chromium.launch_persistent_context.side_effect = RuntimeError("boom")

        with _patch_sync_playwright(mock_playwright), pytest.raises(BrowserError):
            my_lib.browser.backends.patchright.browser.launch(self._make_profile(temp_dir, "A"))

        # 誰も使っていないので停止される
        mock_playwright.stop.assert_called_once()
        assert my_lib.browser.backends.patchright.browser._holder.playwright is None

    def test_launch_failure_keeps_instance_for_other_browser(self, temp_dir: pathlib.Path):
        mock_playwright = unittest.mock.MagicMock()
        mock_playwright.chromium.launch_persistent_context.side_effect = [
            unittest.mock.MagicMock(),
            RuntimeError("boom"),
        ]

        with _patch_sync_playwright(mock_playwright):
            first = my_lib.browser.backends.patchright.browser.launch(self._make_profile(temp_dir, "A"))
            with pytest.raises(BrowserError):
                my_lib.browser.backends.patchright.browser.launch(self._make_profile(temp_dir, "B"))

            # 起動中のブラウザが残っている間は停止しない
            mock_playwright.stop.assert_not_called()
            first.close()
            mock_playwright.stop.assert_called_once()


class TestLaunchProfileLockCleanup:
    """launch() の SingletonLock 掃除のテスト

    SIGKILL 等で残った SingletonLock があると Chrome が PROFILE_IN_USE
    （exit code 21）で停止し launch がタイムアウトするため、起動前に
    掃除されることを検証する。
    """

    def _make_profile(self, temp_dir: pathlib.Path) -> BrowserProfile:
        return BrowserProfile(name="TestProfile", data_dir=temp_dir)

    def test_launch_removes_stale_singleton_files(self, temp_dir: pathlib.Path):
        profile = self._make_profile(temp_dir)
        user_data_dir = temp_dir / "chrome" / "TestProfile"
        user_data_dir.mkdir(parents=True)
        # SIGKILL で残った状態を再現（SingletonLock は別ホストを指す symlink）
        (user_data_dir / "SingletonLock").symlink_to("old-host-12345")
        (user_data_dir / "SingletonSocket").symlink_to("nonexistent-socket")
        (user_data_dir / "SingletonCookie").symlink_to("1234567890")

        lock_states: dict[str, bool] = {}

        def fake_launch_persistent_context(**_kwargs):
            # launch_persistent_context 呼び出し時点で掃除済みであることを記録
            for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                path = user_data_dir / name
                lock_states[name] = path.exists() or path.is_symlink()
            return unittest.mock.MagicMock()

        mock_playwright = unittest.mock.MagicMock()
        mock_playwright.chromium.launch_persistent_context.side_effect = fake_launch_persistent_context

        with unittest.mock.patch(
            "patchright.sync_api.sync_playwright",
            return_value=unittest.mock.MagicMock(start=lambda: mock_playwright),
        ):
            my_lib.browser.backends.patchright.browser.launch(profile)

        assert lock_states == {
            "SingletonLock": False,
            "SingletonSocket": False,
            "SingletonCookie": False,
        }

    def test_launch_without_profile_dir(self, temp_dir: pathlib.Path):
        """プロファイル未作成（初回起動）でも掃除処理がエラーにならない"""
        profile = self._make_profile(temp_dir)

        mock_playwright = unittest.mock.MagicMock()

        with unittest.mock.patch(
            "patchright.sync_api.sync_playwright",
            return_value=unittest.mock.MagicMock(start=lambda: mock_playwright),
        ):
            my_lib.browser.backends.patchright.browser.launch(profile)

        mock_playwright.chromium.launch_persistent_context.assert_called_once()


class TestWaitVisible:
    """PatchrightPage.wait_visible のテスト（実ブラウザ・headless）"""

    def test_skips_hidden_first_match(self):
        """DOM 先頭のマッチが不可視でも、後方の可視要素を検出できる

        Amazon のページは hidden な rhf-footer が可視の navFooter より前に
        あるため、.first 固定だと可視のフッターがあってもタイムアウトする
        （本番でログインが全滅した実障害の再現）。
        """
        from patchright.sync_api import sync_playwright

        from my_lib.browser import Xpath
        from my_lib.browser.backends.patchright.page import PatchrightPage

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, channel="chrome", args=["--no-sandbox"])
            try:
                pw_page = browser.new_page()
                pw_page.set_content(
                    '<div class="rhf-footer" style="display:none">hidden</div>'
                    '<div id="navFooter" class="navLeftFooter">visible footer</div>'
                )
                page = PatchrightPage(pw_page)

                element = page.wait_visible(
                    Xpath('//div[contains(@class, "footer") or contains(@class, "Footer")]'),
                    timeout=5.0,
                )

                assert element.attr("id") == "navFooter"
            finally:
                browser.close()


class TestElementHandleFind:
    """find / find_all が ElementHandle ベースで動作するテスト（実ブラウザ・headless）

    Locator ベースだと操作ごとにセレクタ再評価とオートウェイトが入り、検索結果一覧の
    走査（ラクマ 20 件）に 535 秒かかっていた。ElementHandle なら数秒で済む。
    """

    def test_find_all_parses_many_items_quickly(self, pw_page):
        from my_lib.browser import Xpath
        from my_lib.browser.backends.patchright.page import PatchrightPage

        items = "".join(
            f'<div class="item"><a href="/item/{i}">title{i}</a>'
            f'<span data-price="{i * 100}">¥{i * 100:,}</span></div>'
            for i in range(200)
        )
        pw_page.set_content(f"<html><body>{items}</body></html>")
        page = PatchrightPage(pw_page)

        start = time.monotonic()
        elements = page.find_all(Xpath('//div[@class="item"]'))
        parsed = []
        for element in elements:
            link = element.find(Xpath(".//a"))
            assert link is not None
            spans = element.find_all(Xpath(".//span[@data-price]"))
            parsed.append((link.attr("href"), spans[0].attr("data-price"), link.text))
        elapsed = time.monotonic() - start

        assert len(parsed) == 200
        assert parsed[1][0] is not None and parsed[1][0].endswith("/item/1")
        assert parsed[1][1:] == ("100", "title1")
        # Locator ベースでは 1 要素あたり数秒かかる（200 要素で数百秒）
        assert elapsed < 30

    def test_find_returns_none_when_absent(self, pw_page):
        from my_lib.browser import Xpath
        from my_lib.browser.backends.patchright.page import PatchrightPage

        pw_page.set_content('<div id="root"><p>hello</p></div>')
        page = PatchrightPage(pw_page)

        assert page.find(Xpath('//div[@id="none"]')) is None
        root = page.find(Xpath('//div[@id="root"]'))
        assert root is not None
        assert root.find(Xpath(".//span")) is None
        assert root.find_all(Xpath(".//span")) == []

    def test_scroll_into_view_on_hidden_element_does_not_wait(self, pw_page):
        from my_lib.browser import Xpath
        from my_lib.browser.backends.patchright.page import PatchrightPage

        pw_page.set_content('<div id="hidden" style="display:none">x</div>')
        page = PatchrightPage(pw_page)
        element = page.find(Xpath('//div[@id="hidden"]'))
        assert element is not None

        start = time.monotonic()
        element.scroll_into_view()
        # scroll_into_view_if_needed だと非可視要素で 30 秒待ってタイムアウトする
        assert time.monotonic() - start < 5

    def test_locator_based_element_supports_find_all(self, pw_page):
        """wait_* が返す Locator ベースの要素でも find / find_all が使える"""
        from my_lib.browser import Xpath
        from my_lib.browser.backends.patchright.page import PatchrightPage

        pw_page.set_content('<ul id="list"><li>a</li><li>b</li></ul>')
        page = PatchrightPage(pw_page)
        container = page.wait_visible(Xpath('//ul[@id="list"]'))

        assert [e.text for e in container.find_all(Xpath(".//li"))] == ["a", "b"]
        first = container.find(Xpath(".//li"))
        assert first is not None and first.text == "a"


class _Wrapper:
    """weakref 可能なダミーラッパー（object() は弱参照を作れない）"""


class TestHandleRegistry:
    """HandleRegistry 単体のテスト（ブラウザ不要）"""

    def test_collected_wrapper_moves_handle_to_pending_and_flush_disposes(self):
        import gc

        from my_lib.browser.backends.patchright.handle_registry import HandleRegistry

        registry = HandleRegistry()
        handle = unittest.mock.MagicMock()
        wrapper = _Wrapper()
        registry.register(wrapper, handle)
        assert registry.live_count == 1

        del wrapper
        gc.collect()
        # GC コールバックでは dispose せず、破棄待ちへ移すだけ
        assert registry.live_count == 0
        assert registry.pending_count == 1
        handle.dispose.assert_not_called()

        registry.flush()
        handle.dispose.assert_called_once()
        assert registry.pending_count == 0

    def test_dispose_all_releases_live_handles(self):
        from my_lib.browser.backends.patchright.handle_registry import HandleRegistry

        registry = HandleRegistry()
        handles = [unittest.mock.MagicMock() for _ in range(3)]
        wrappers = [_Wrapper() for _ in handles]
        for wrapper, handle in zip(wrappers, handles, strict=True):
            registry.register(wrapper, handle)

        registry.dispose_all()

        for handle in handles:
            handle.dispose.assert_called_once()
        assert registry.live_count == 0
        assert registry.pending_count == 0

    def test_flush_ignores_dispose_failure(self):
        from my_lib.browser.backends.patchright.handle_registry import HandleRegistry

        registry = HandleRegistry()
        broken = unittest.mock.MagicMock()
        broken.dispose.side_effect = RuntimeError("already disposed")
        healthy = unittest.mock.MagicMock()
        wrappers = [_Wrapper(), _Wrapper()]
        registry.register(wrappers[0], broken)
        registry.register(wrappers[1], healthy)

        registry.dispose_all()

        healthy.dispose.assert_called_once()


class TestElementHandleLifecycle:
    """find / find_all が生成した ElementHandle が解放されるテスト（実ブラウザ・headless）

    ElementHandle はナビゲーションでは解放されないため、同じページを使い回すと
    node ドライバと Python 双方にハンドルが溜まり続ける（price-watch で 1 巡回が
    40 分 → 120 分に劣化した実障害）。Python 側の接続オブジェクト数で解放を検証する。
    """

    @staticmethod
    def _object_count(pw_page) -> int:
        # NOTE: Playwright Python はサーバー側オブジェクトを接続単位の辞書で保持する。
        #       ElementHandle が dispose されると __dispose__ で辞書から消える。
        return len(pw_page._impl_obj._connection._objects)

    @staticmethod
    def _set_items(pw_page, count: int) -> None:
        items = "".join(
            f'<div class="item"><a href="/item/{i}">title{i}</a><span>{i}</span></div>' for i in range(count)
        )
        pw_page.set_content(f"<html><body>{items}</body></html>")

    def test_handles_are_released_after_wrappers_are_collected(self, pw_page):
        import gc

        from my_lib.browser import Xpath
        from my_lib.browser.backends.patchright.page import PatchrightPage

        self._set_items(pw_page, 100)
        page = PatchrightPage(pw_page)
        baseline = self._object_count(pw_page)

        def parse() -> int:
            parsed = 0
            for element in page.find_all(Xpath('//div[@class="item"]')):
                link = element.find(Xpath(".//a"))
                spans = element.find_all(Xpath(".//span"))
                assert link is not None
                parsed += len(spans)
            return parsed

        assert parse() == 100
        # 300 個のハンドルが生成され、ラッパーはループ終了時に解放されている
        assert self._object_count(pw_page) >= baseline + 300

        gc.collect()
        # 次の find 呼び出しで破棄待ちが flush される
        page.find(Xpath("//body"))
        assert self._object_count(pw_page) <= baseline + 2

    def test_navigation_disposes_all_live_handles(self, pw_page):
        from my_lib.browser import Xpath
        from my_lib.browser.backends.patchright.page import PatchrightPage

        self._set_items(pw_page, 50)
        page = PatchrightPage(pw_page)
        baseline = self._object_count(pw_page)

        kept = page.find_all(Xpath('//div[@class="item"]'))
        assert len(kept) == 50
        assert self._object_count(pw_page) >= baseline + 50

        # 参照を保持したままでもナビゲーション前に全て解放される
        page.refresh()
        assert self._object_count(pw_page) <= baseline + 2
        assert len(kept) == 50

    def test_registry_is_shared_across_wrappers_of_same_page(self, pw_page):
        from my_lib.browser import Xpath
        from my_lib.browser.backends.patchright.page import PatchrightPage

        self._set_items(pw_page, 20)
        baseline = self._object_count(pw_page)

        # 同じ Page に対してラッパーが複数生成されても台帳は共有される
        kept = PatchrightPage(pw_page).find_all(Xpath('//div[@class="item"]'))
        assert len(kept) == 20
        PatchrightPage(pw_page).refresh()
        assert self._object_count(pw_page) <= baseline + 2


class TestEvaluateWorld:
    """evaluate を実行する世界（隔離された世界／ページ自身の世界）のテスト

    Patchright は既定で、ページ自身のスクリプトから隔離された世界でスクリプトを実行する。
    ページが定義した変数や関数を使うには、main_world=True を指定する必要がある。
    """

    _CONTENT = '<html><body><p id="text">hello</p><script>window.pageValue = 42;</script></body></html>'

    def test_default_cannot_see_page_variable(self, pw_page):
        from my_lib.browser.backends.patchright.page import PatchrightPage

        pw_page.set_content(self._CONTENT)
        page = PatchrightPage(pw_page)

        assert page.evaluate("() => typeof window.pageValue") == "undefined"
        # NOTE: DOM には、隔離された世界からも届く
        assert page.evaluate("() => document.getElementById('text').textContent") == "hello"

    def test_main_world_can_see_page_variable(self, pw_page):
        from my_lib.browser.backends.patchright.page import PatchrightPage

        pw_page.set_content(self._CONTENT)
        page = PatchrightPage(pw_page)

        assert page.evaluate("() => window.pageValue", main_world=True) == 42

    def test_main_world_passes_arguments(self, pw_page):
        from my_lib.browser.backends.patchright.page import PatchrightPage

        pw_page.set_content(self._CONTENT)
        page = PatchrightPage(pw_page)

        assert page.evaluate("([a, b]) => window.pageValue + a + b", 1, 2, main_world=True) == 45
