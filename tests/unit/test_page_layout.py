#!/usr/bin/env python3
# ruff: noqa: S101
"""page_layout.py のテスト"""

from __future__ import annotations

import logging
import pathlib

import lxml.html
import pytest

import my_lib.page_layout


class ClassLayout(my_lib.page_layout.Layout[int]):
    """<p class="(名前)"> に書かれた数値を読むレイアウト"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.parse_count = 0

    def detect(self, content: lxml.html.HtmlElement) -> bool:
        return len(content.xpath(f'//p[@class="{self.name}"]')) != 0

    def parse(self, content: lxml.html.HtmlElement) -> int:
        self.parse_count += 1
        element = my_lib.page_layout.select_one(content, f'//p[@class="{self.name}"]', f"{self.name} value")

        return int(my_lib.page_layout.text(element))


def page(body: str) -> lxml.html.HtmlElement:
    return lxml.html.fromstring(f"<html><head><title> テスト </title></head><body>{body}</body></html>")


def validate_positive(value: int) -> None:
    if value <= 0:
        raise my_lib.page_layout.LayoutParseError(f"Invalid value: {value}")


class TestLayoutParser:
    """LayoutParser のテスト"""

    def test_selects_detected_layout(self):
        """目印が見つかったレイアウトで解析する"""
        old, new = ClassLayout("old"), ClassLayout("new")
        parser = my_lib.page_layout.LayoutParser("test", [old, new])

        assert parser.parse(page('<p class="old">1</p>')) == my_lib.page_layout.Parsed(value=1, layout="old")
        assert parser.parse(page('<p class="new">2</p>')) == my_lib.page_layout.Parsed(value=2, layout="new")
        # NOTE: 目印が見つからなかったレイアウトは、試さずに済んでいる
        assert (old.parse_count, new.parse_count) == (1, 1)

    def test_prefers_first_registered_layout(self):
        """目印が複数のレイアウトで見つかった場合は、先に登録したものを使う"""
        parser = my_lib.page_layout.LayoutParser("test", [ClassLayout("old"), ClassLayout("new")])

        assert parser.parse(page('<p class="new">2</p><p class="old">1</p>')).layout == "old"

    def test_falls_back_when_detected_layout_fails(self, caplog):
        """目印が見つかったレイアウトで解析できなければ、他のレイアウトを試す"""
        parser = my_lib.page_layout.LayoutParser("test", [ClassLayout("old"), ClassLayout("new")])

        with caplog.at_level(logging.WARNING):
            parsed = parser.parse(page('<p class="old">壊れた値</p><p class="new">2</p>'))

        assert parsed == my_lib.page_layout.Parsed(value=2, layout="new")
        assert "Layout 'old' was detected on 'test' page but failed" in caplog.text
        assert "parsed with 'new' instead" in caplog.text

    def test_no_warning_when_undetected_layout_fails(self, caplog):
        """目印が見つからなかったレイアウトの失敗は、警告にしない"""

        class AlwaysLayout(ClassLayout):
            def detect(self, content: lxml.html.HtmlElement) -> bool:
                return False

            def parse(self, content: lxml.html.HtmlElement) -> int:
                return 3

        parser = my_lib.page_layout.LayoutParser("test", [ClassLayout("old"), AlwaysLayout("always")])

        with caplog.at_level(logging.WARNING):
            # NOTE: 目印が無いレイアウト同士では登録順に試すので、old が失敗してから always で解析される
            assert parser.parse(page("<p>何もない</p>")).layout == "always"

        assert caplog.text == ""

    def test_validate(self):
        """検査に通らない結果は失敗として扱い、他のレイアウトを試す"""
        parser = my_lib.page_layout.LayoutParser(
            "test", [ClassLayout("old"), ClassLayout("new")], validate_positive
        )

        assert parser.parse(page('<p class="old">0</p><p class="new">2</p>')).layout == "new"

        with pytest.raises(my_lib.page_layout.UnknownLayoutError) as exc_info:
            parser.parse(page('<p class="old">0</p>'))

        assert exc_info.value.attempts[0] == my_lib.page_layout.Attempt(
            layout="old", detected=True, error="Invalid value: 0"
        )

    def test_unknown_layout(self):
        """どのレイアウトでも解析できなければ、試した結果とページの概要を載せた例外を送出する"""
        parser = my_lib.page_layout.LayoutParser("test", [ClassLayout("old"), ClassLayout("new")])

        with pytest.raises(my_lib.page_layout.UnknownLayoutError) as exc_info:
            parser.parse(page('<h2>見出し</h2><table class="forecast"></table><p class="new">x</p>'))

        error = exc_info.value
        assert isinstance(error, my_lib.page_layout.LayoutError)
        assert error.page == "test"
        # NOTE: 目印が見つかったレイアウトを先に試している
        assert [(attempt.layout, attempt.detected) for attempt in error.attempts] == [
            ("new", True),
            ("old", False),
        ]
        assert error.attempts[0].error.startswith("ValueError: invalid literal for int()")
        assert error.attempts[1].error == 'old value not found (xpath: //p[@class="old"])'
        assert error.dump_path is None

        message = str(error)
        assert message.splitlines()[0] == "Failed to parse 'test' page with any known layout"
        assert "  - new (detected): ValueError: invalid literal" in message
        assert '  - old (not detected): old value not found (xpath: //p[@class="old"])' in message
        assert "  page: title='テスト', tables=['forecast'], headings=['見出し']" in message
        assert "dumped to" not in message

    def test_dump(self, tmp_path):
        """dump_dir を指定すると、解析できなかったページを保存する"""
        parser = my_lib.page_layout.LayoutParser("test", [ClassLayout("old")])
        dump_dir = tmp_path / "dump"

        with pytest.raises(my_lib.page_layout.UnknownLayoutError) as exc_info:
            parser.parse(page("<p>新しいレイアウト</p>"), dump_dir)

        dump_path = exc_info.value.dump_path
        assert dump_path is not None
        assert list(dump_dir.iterdir()) == [dump_path]
        assert dump_path.name.startswith("test_")
        assert "新しいレイアウト" in dump_path.read_text(encoding="utf-8")
        assert f"  dumped to: {dump_path}" in str(exc_info.value)

    def test_no_dump_on_success(self, tmp_path):
        """解析できた場合は保存しない"""
        parser = my_lib.page_layout.LayoutParser("test", [ClassLayout("old")])

        parser.parse(page('<p class="old">1</p>'), tmp_path / "dump")

        assert not (tmp_path / "dump").exists()

    def test_unexpected_error_is_not_swallowed(self):
        """ページの内容と関係のない例外は、そのまま伝える"""

        class BrokenLayout(ClassLayout):
            def parse(self, content: lxml.html.HtmlElement) -> int:
                raise RuntimeError("bug")

        parser = my_lib.page_layout.LayoutParser("test", [BrokenLayout("old"), ClassLayout("new")])

        with pytest.raises(RuntimeError, match="bug"):
            parser.parse(page('<p class="old">1</p><p class="new">2</p>'))

    def test_duplicate_name(self):
        """同じ名前のレイアウトは登録できない"""
        with pytest.raises(ValueError, match="Duplicate layout name"):
            my_lib.page_layout.LayoutParser("test", [ClassLayout("old"), ClassLayout("old")])


class TestSelect:
    """select / select_one 関数のテスト"""

    def test_select(self):
        """xpath に合うものを全て返す"""
        content = page("<ul><li>a</li><li>b</li></ul>")

        assert [li.text for li in my_lib.page_layout.select(content, "//li", "item")] == ["a", "b"]
        assert [li.text for li in my_lib.page_layout.select(content, "//li", "item", 2)] == ["a", "b"]
        assert my_lib.page_layout.select(content, "//li/text()", "item text") == ["a", "b"]

    def test_select_not_found(self):
        """見つからなければ、探していたものを載せた例外を送出する"""
        with pytest.raises(my_lib.page_layout.LayoutParseError, match=r"^item not found \(xpath: //li\)$"):
            my_lib.page_layout.select(page("<p>a</p>"), "//li", "item")

    def test_select_count_mismatch(self):
        """個数が想定と違えば例外を送出する"""
        with pytest.raises(
            my_lib.page_layout.LayoutParseError, match=r"^item: expected 3, found 2 \(xpath: //li\)$"
        ):
            my_lib.page_layout.select(page("<ul><li>a</li><li>b</li></ul>"), "//li", "item", 3)

    def test_select_one(self):
        """最初のものを返す"""
        content = page("<ul><li>a</li><li>b</li></ul>")

        assert my_lib.page_layout.select_one(content, "//li", "item").text == "a"

        with pytest.raises(my_lib.page_layout.LayoutParseError, match="heading not found"):
            my_lib.page_layout.select_one(content, "//h1", "heading")

    def test_error_is_value_error(self):
        """LayoutParseError は ValueError としても捕まえられる"""
        with pytest.raises(ValueError, match="item not found"):
            my_lib.page_layout.select(page("<p>a</p>"), "//li", "item")


class TestText:
    """text 関数のテスト"""

    def test_normalizes_space(self):
        """前後の空白を除き、連続する空白を 1 つにまとめる"""
        element = lxml.html.fromstring("<div>\n  今日 <span>1月2日</span>\n  (<span>土</span>)\n</div>")

        assert my_lib.page_layout.text(element) == "今日 1月2日 (土)"


class TestNumber:
    """number 関数のテスト"""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("3℃", 3.0), ("-1℃", -1.0), ("0.5mm", 0.5), ("西 6m/s", 6.0), ("59%", 59.0), ("12", 12.0)],
    )
    def test_extracts_number(self, value, expected):
        """単位などが付いた文字列から数値を取り出す"""
        assert my_lib.page_layout.number(value, "value") == expected

    def test_no_number(self):
        """数値がなければ例外を送出する"""
        with pytest.raises(my_lib.page_layout.LayoutParseError, match=r"^temperature: no number in '---'$"):
            my_lib.page_layout.number("---", "temperature")


class TestSummarize:
    """summarize 関数のテスト"""

    def test_summarize(self):
        """題名、表の class、見出しを載せる"""
        content = page(
            '<h1>天気</h1><h2>今日</h2><table class="a"></table><table></table><table class="a"></table>'
        )

        assert (
            my_lib.page_layout.summarize(content)
            == "title='テスト', tables=['a', '-'], headings=['天気', '今日']"
        )

    def test_summarize_without_title(self):
        """題名がないページ"""
        assert (
            my_lib.page_layout.summarize(lxml.html.fromstring("<div><p>a</p></div>"))
            == "title=None, tables=[], headings=[]"
        )


class TestDump:
    """dump 関数のテスト"""

    def test_keeps_latest_files(self, tmp_path, monkeypatch):
        """同じページのファイルは、新しい順に決まった数だけ残す"""
        monkeypatch.setattr(my_lib.page_layout, "DUMP_KEEP_COUNT", 3)
        other_path = tmp_path / "other_20270101_000000_000000.html"
        other_path.write_text("other")

        path_list: list[pathlib.Path | None] = [
            my_lib.page_layout.dump(page(f"<p>{i}</p>"), tmp_path, "test") for i in range(5)
        ]

        assert None not in path_list
        assert sorted(tmp_path.glob("test_*.html")) == path_list[2:]
        # NOTE: 他のページのファイルは消さない
        assert other_path.exists()

    def test_returns_none_on_failure(self, tmp_path, caplog):
        """保存できない場合は、警告を記録して None を返す"""
        (tmp_path / "file").write_text("ディレクトリではない")

        with caplog.at_level(logging.WARNING):
            assert my_lib.page_layout.dump(page("<p>a</p>"), tmp_path / "file", "test") is None

        assert "Failed to dump 'test' page" in caplog.text


class TestReduce:
    """reduce 関数のテスト"""

    def test_keeps_only_specified_elements(self):
        """指定した要素と、その祖先・子孫だけを残す"""
        content = page(
            "<script>ad()</script>"
            '<div id="main" data-track="1"><p>記事</p>'
            '<table class="forecast" onclick="f()"><!-- 表 --><tr>'
            '<td rowspan="2"><img src="a.png" alt="晴れ" width="10">1</td>'
            "</tr></table>"
            "</div>"
            '<div id="side"><a href="http://example.com/">広告</a></div>'
        )

        reduced = my_lib.page_layout.reduce(content, ["//title", '//table[@class="forecast"]'])

        assert lxml.html.tostring(reduced, encoding="unicode") == (
            "<html><head><title> テスト </title></head><body>"
            '<div id="main">'
            '<table class="forecast"><tr><td rowspan="2"><img src="a.png" alt="晴れ">1</td></tr></table>'
            "</div>"
            "</body></html>"
        )
        # NOTE: 元のページは変更しない
        assert len(content.xpath("//script")) == 1

    def test_raises_when_not_found(self):
        """残す要素が見つからなければ例外を送出する"""
        with pytest.raises(my_lib.page_layout.LayoutParseError, match="element to keep not found"):
            my_lib.page_layout.reduce(page("<p>a</p>"), ["//table"])
