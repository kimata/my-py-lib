#!/usr/bin/env python3
# ruff: noqa: S101
"""weather.py のテスト"""

from __future__ import annotations

import copy
import dataclasses
import datetime
import json
import logging
import pathlib
import unittest.mock

import lxml.html
import pytest
import time_machine

import my_lib.page_layout
import my_lib.time
import my_lib.weather

# NOTE: Yahoo天気のページの見本 (解析に使う部分だけを残したもの)。
# ファイル名はレイアウトの名前で、どちらも 2027 年 1 月 2 日 9 時台の同じ地点のページ。
FIXTURE_DIR = pathlib.Path(__file__).parent.parent / "fixtures" / "weather" / "yahoo"
FIXTURE_NAMES = sorted(path.stem for path in FIXTURE_DIR.glob("*.html"))
FIXTURE_TIME = datetime.datetime(2027, 1, 2, 9, 30, tzinfo=my_lib.time.get_zoneinfo())

ICON_URL = "https://s.yimg.jp/images/weather/general/next/pinpoint/size80"

# NOTE: 予報の履歴で地点を区別する名前
KEY = "http://example.com/weather"


def load_fixture(name: str) -> lxml.html.HtmlElement:
    return lxml.html.fromstring((FIXTURE_DIR / f"{name}.html").read_text(encoding="utf-8"))


def hourly_row(content: lxml.html.HtmlElement, name: str) -> list[lxml.html.HtmlElement]:
    """1 時間ごとの表のレイアウトの見本から、指定した行のセルを返す"""
    xpath = {"precip": '@class="precipitation" and td[contains(., "mm")]'}.get(name, f'@class="{name}"')

    return content.xpath(f'//table[contains(@class, "pptWeather_hourList")]//tr[{xpath}]/td')


@pytest.fixture
def fixture_time():
    """見本のページを取得した時刻に固定する"""
    with time_machine.travel(FIXTURE_TIME, tick=False):
        yield


class TestFetchPage:
    """fetch_page 関数のテスト"""

    def test_fetches_page_with_encoding(self):
        """エンコーディング指定でページを取得する"""
        html_content = b"<html><body>Test</body></html>"

        with unittest.mock.patch("urllib.request.urlopen") as mock_urlopen:
            mock_response = unittest.mock.MagicMock()
            mock_response.read.return_value = html_content
            mock_urlopen.return_value = mock_response

            result = my_lib.weather.fetch_page("http://example.com", "UTF-8")

            assert result is not None
            assert isinstance(result, lxml.html.HtmlElement)

    def test_fetches_page_without_encoding(self):
        """エンコーディングなしでページを取得する"""
        html_content = b"<html><body>Test</body></html>"

        with unittest.mock.patch("urllib.request.urlopen") as mock_urlopen:
            mock_response = unittest.mock.MagicMock()
            mock_response.read.return_value = html_content
            mock_urlopen.return_value = mock_response

            result = my_lib.weather.fetch_page("http://example.com", None)

            assert result is not None
            assert isinstance(result, lxml.html.HtmlElement)


class TestParseWeatherYahoo:
    """parse_weather_yahoo 関数のテスト"""

    def test_parses_weather_info(self):
        """天気情報をパースする"""
        html = lxml.html.fromstring('<td>晴れ<img src="http://example.com/sunny_g.png"/></td>')

        result = my_lib.weather.parse_weather_yahoo(html)

        assert result.text == "晴れ"
        assert result.icon_url == "http://example.com/sunny.png"


class TestParseWindYahoo:
    """parse_wind_yahoo 関数のテスト"""

    def test_parses_wind_info(self):
        """風情報をパースする"""
        html = lxml.html.fromstring("<td>北 5</td>")

        result = my_lib.weather.parse_wind_yahoo(html)

        assert result.dir == "北"
        assert result.speed == 5


class TestParseDateYahoo:
    """parse_date_yahoo 関数のテスト"""

    def test_parses_date(self):
        """日付をパースする"""
        html_str = """
        <html>
            <h3><span class="yjSt">1月15日の天気</span></h3>
            <h3><span class="yjSt">1月16日の天気</span></h3>
        </html>
        """
        html = lxml.html.fromstring(html_str)

        result = my_lib.weather.parse_date_yahoo(html, 1)

        assert result.month == 1
        assert result.day == 15

    def test_raises_for_invalid_format(self):
        """無効なフォーマットでエラーを発生させる"""
        html = lxml.html.fromstring('<html><h3><span class="yjSt">Invalid date</span></h3></html>')

        with pytest.raises(ValueError, match="Failed to parse date"):
            my_lib.weather.parse_date_yahoo(html, 1)


class TestParseClothingYahoo:
    """parse_clothing_yahoo 関数のテスト"""

    def test_parses_clothing_index(self):
        """服装指数をパースする"""
        html_str = """
        <html>
            <dl class="indexList_item indexList_item-clothing">
                <dd><p class="index-50">dummy</p></dd>
            </dl>
        </html>
        """
        html = lxml.html.fromstring(html_str)

        result = my_lib.weather.parse_clothing_yahoo(html, 1)

        assert result == 50


class TestParseWbgtCurrent:
    """parse_wbgt_current 関数のテスト"""

    def test_parses_wbgt_value(self):
        """WBGT値をパースする"""
        html = lxml.html.fromstring('<html><span class="present_num">28.5</span></html>')

        result = my_lib.weather.parse_wbgt_current(html)

        assert result == 28.5

    def test_returns_none_when_not_found(self):
        """見つからない場合は None を返す"""
        html = lxml.html.fromstring("<html><body>No WBGT</body></html>")

        result = my_lib.weather.parse_wbgt_current(html)

        assert result is None


class TestParseWbgtDaily:
    """parse_wbgt_daily 関数のテスト"""

    @staticmethod
    def _build_forecast3day_html(day_list):
        """forecast3day テーブル (td 35 個、予測値は全て空) を生成する"""
        cells = ['<td class="day"></td>'] * 8
        for day in day_list:
            cells.append(f'<td class="day">{day}日</td>')
            cells.extend(['<td class="day"></td>'] * 8)
        return lxml.html.fromstring(f"<table class='forecast3day'><tr>{''.join(cells)}</tr></table>")

    def test_short_measured_list_does_not_raise(self):
        """実測値リストが短い (day_list.php が空テーブル) 場合でも IndexError にならないこと"""
        import my_lib.time

        now = my_lib.time.now()
        tomorrow = now + datetime.timedelta(days=1)
        day3 = now + datetime.timedelta(days=2)

        html = self._build_forecast3day_html([now.day, tomorrow.day, day3.day])

        # NOTE: day_list.php が空テーブルを返した場合、実測値リストは [None] (長さ 1) になる
        result = my_lib.weather.parse_wbgt_daily(html, [None])

        assert result.today is not None
        assert all(v is None for v in result.today)

    def test_measured_values_fill_today(self):
        """当日の欠測が実測値で差し替えられること"""
        import my_lib.time

        now = my_lib.time.now()
        tomorrow = now + datetime.timedelta(days=1)
        day3 = now + datetime.timedelta(days=2)

        html = self._build_forecast3day_html([now.day, tomorrow.day, day3.day])

        measured = [None, 25.0, 26.0, 27.0, 28.0, 29.0, 30.0, 31.0, 32.0]
        result = my_lib.weather.parse_wbgt_daily(html, measured)

        assert result.today is not None
        assert result.today[1:] == [25, 26, 27, 28, 29, 30, 31, 32]


class TestGetSunsetUrlNao:
    """get_sunset_url_nao 関数のテスト"""

    def test_generates_url(self):
        """URLを生成する"""
        date = datetime.datetime(2024, 7, 15)

        result = my_lib.weather.get_sunset_url_nao(13, date)

        assert "2024" in result
        assert "s13" in result
        assert "07" in result


class TestGetSunsetNao:
    """get_sunset_nao 関数のテスト"""

    def test_returns_question_marks_on_error(self):
        """エラー時は ? を返す"""
        with unittest.mock.patch("my_lib.weather.get_sunset_date_nao") as mock_get:
            mock_get.side_effect = Exception("Network error")

            result = my_lib.weather.get_sunset_nao(13)

            assert result.today == "?"
            assert result.tomorrow == "?"


class TestSunsetResult:
    """SunsetResult データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        result = my_lib.weather.SunsetResult(today="17:00", tomorrow="17:01")

        assert result.today == "17:00"
        assert result.tomorrow == "17:01"


class TestTenkiHourlyData:
    """TenkiHourlyData データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        data = my_lib.weather.TenkiHourlyData(temp=25.5, precip=10, humi=60)

        assert data.temp == 25.5
        assert data.precip == 10
        assert data.humi == 60


class TestTenkiDayData:
    """TenkiDayData データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        date = datetime.datetime(2024, 1, 1)
        data = my_lib.weather.TenkiDayData(date=date)

        assert data.date == date
        assert data.data == []


class TestTenkiResult:
    """TenkiResult データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        today = my_lib.weather.TenkiDayData(date=datetime.datetime(2024, 1, 1))
        tomorrow = my_lib.weather.TenkiDayData(date=datetime.datetime(2024, 1, 2))

        result = my_lib.weather.TenkiResult(today=today, tomorrow=tomorrow)

        assert result.today.date.day == 1
        assert result.tomorrow.date.day == 2


class TestParseDateTenki:
    """parse_date_tenki 関数のテスト"""

    def test_parses_date(self):
        """日付をパースする"""
        html_str = """
        <html>
            <table class="forecast-point-1h">
                <tr><td>2024年1月15日</td></tr>
            </table>
        </html>
        """
        html = lxml.html.fromstring(html_str)

        result = my_lib.weather.parse_date_tenki(html, 1)

        assert result.year == 2024
        assert result.month == 1
        assert result.day == 15

    def test_raises_for_invalid_format(self):
        """無効なフォーマットでエラーを発生させる"""
        html_str = """
        <html>
            <table class="forecast-point-1h">
                <tr><td>Invalid date</td></tr>
            </table>
        </html>
        """
        html = lxml.html.fromstring(html_str)

        with pytest.raises(ValueError, match="Failed to parse date"):
            my_lib.weather.parse_date_tenki(html, 1)


class TestWeatherInfo:
    """WeatherInfo データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        info = my_lib.weather.WeatherInfo(text="晴れ", icon_url="http://example.com/sunny.png")

        assert info.text == "晴れ"
        assert info.icon_url == "http://example.com/sunny.png"

    def test_is_frozen(self):
        """不変である"""
        info = my_lib.weather.WeatherInfo(text="晴れ", icon_url="http://example.com/sunny.png")

        with pytest.raises(AttributeError):
            info.text = "曇り"  # type: ignore


class TestWindInfo:
    """WindInfo データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        wind = my_lib.weather.WindInfo(dir="北", speed=5)

        assert wind.dir == "北"
        assert wind.speed == 5


class TestHourlyData:
    """HourlyData データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        weather = my_lib.weather.WeatherInfo(text="晴れ", icon_url="http://example.com/sunny.png")
        wind = my_lib.weather.WindInfo(dir="北", speed=5)

        hourly = my_lib.weather.HourlyData(
            hour=12,
            weather=weather,
            temp=25.0,
            humi=60.0,
            precip=0.0,
            wind=wind,
        )

        assert hourly.hour == 12
        assert hourly.temp == 25.0
        assert hourly.humi == 60.0
        assert hourly.precip == 0.0


class TestDayData:
    """DayData データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        date = datetime.datetime(2024, 1, 1, 0, 0, 0)

        day = my_lib.weather.DayData(date=date)

        assert day.date == date
        assert day.data == []

    def test_creates_with_data(self):
        """データ付きでインスタンスを作成する"""
        date = datetime.datetime(2024, 1, 1, 0, 0, 0)
        weather = my_lib.weather.WeatherInfo(text="晴れ", icon_url="http://example.com/sunny.png")
        wind = my_lib.weather.WindInfo(dir="北", speed=5)
        hourly = my_lib.weather.HourlyData(
            hour=12, weather=weather, temp=25.0, humi=60.0, precip=0.0, wind=wind
        )

        day = my_lib.weather.DayData(date=date, data=[hourly])

        assert len(day.data) == 1


class TestWeatherResult:
    """WeatherResult データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        today = my_lib.weather.DayData(date=datetime.datetime(2024, 1, 1))
        tomorrow = my_lib.weather.DayData(date=datetime.datetime(2024, 1, 2))

        result = my_lib.weather.WeatherResult(today=today, tomorrow=tomorrow)

        assert result.today.date.day == 1
        assert result.tomorrow.date.day == 2


class TestClothingData:
    """ClothingData データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        date = datetime.datetime(2024, 1, 1)

        clothing = my_lib.weather.ClothingData(date=date, data=50)

        assert clothing.date == date
        assert clothing.data == 50


class TestClothingResult:
    """ClothingResult データクラスのテスト"""

    def test_creates_instance(self):
        """インスタンスを作成する"""
        today = my_lib.weather.ClothingData(date=datetime.datetime(2024, 1, 1), data=50)
        tomorrow = my_lib.weather.ClothingData(date=datetime.datetime(2024, 1, 2), data=60)

        result = my_lib.weather.ClothingResult(today=today, tomorrow=tomorrow)

        assert result.today.data == 50
        assert result.tomorrow.data == 60


class TestWbgtDailyData:
    """WbgtDailyData データクラスのテスト"""

    def test_creates_instance_with_defaults(self):
        """デフォルト値でインスタンスを作成する"""
        wbgt = my_lib.weather.WbgtDailyData()

        assert wbgt.today is None
        assert wbgt.tomorrow is None

    def test_creates_instance_with_data(self):
        """データ付きでインスタンスを作成する"""
        wbgt = my_lib.weather.WbgtDailyData(
            today=[25, 26, 27, None, 28],
            tomorrow=[30, 31, 32, 33, 34],
        )

        assert wbgt.today == [25, 26, 27, None, 28]
        assert wbgt.tomorrow == [30, 31, 32, 33, 34]


class TestWbgtResult:
    """WbgtResult データクラスのテスト"""

    def test_creates_instance_with_defaults(self):
        """デフォルト値でインスタンスを作成する"""
        result = my_lib.weather.WbgtResult()

        assert result.current is None
        assert result.daily.today is None
        assert result.daily.tomorrow is None

    def test_creates_instance_with_data(self):
        """データ付きでインスタンスを作成する"""
        daily = my_lib.weather.WbgtDailyData(today=[25, 26], tomorrow=[30, 31])

        result = my_lib.weather.WbgtResult(current=28.5, daily=daily)

        assert result.current == 28.5
        assert result.daily.today == [25, 26]


@pytest.mark.usefixtures("fixture_time")
class TestYahooForecast:
    """YAHOO_FORECAST (Yahoo天気の天気予報) のテスト"""

    def test_every_layout_has_fixture(self):
        """登録されている全てのレイアウトに、ページの見本がある"""
        assert {layout.name for layout in my_lib.weather.YAHOO_FORECAST.layouts} == set(FIXTURE_NAMES)

    @pytest.mark.parametrize("name", FIXTURE_NAMES)
    def test_fixture(self, name):
        """見本のページが、その名前のレイアウトで解析できる"""
        parsed = my_lib.weather.YAHOO_FORECAST.parse(load_fixture(name))
        result = parsed.value

        assert parsed.layout == name
        assert result.today.date == datetime.datetime(2027, 1, 2)
        assert result.tomorrow.date == datetime.datetime(2027, 1, 3)
        for day in (result.today, result.tomorrow):
            assert len(day.data) == 8
            assert [data.hour for data in day.data if data is not None] == [
                hour
                for hour, data in zip(my_lib.weather.SLOT_HOURS, day.data, strict=True)
                if data is not None
            ]
        # NOTE: 明日の分は、どのレイアウトでも全ての枠が埋まっている
        assert None not in result.tomorrow.data
        assert result.tomorrow.data[7] == my_lib.weather.HourlyData(
            hour=21,
            weather=my_lib.weather.WeatherInfo(text="晴れ", icon_url=f"{ICON_URL}/10_night.png"),
            temp=4.0,
            humi=46.0,
            precip=0.0,
            wind=my_lib.weather.WindInfo(dir="北北西", speed=2),
        )

    def test_table_layout(self):
        """3 時間ごとの表のレイアウトでは、過ぎた時刻も含めて全ての枠が埋まる"""
        result = my_lib.weather.YAHOO_FORECAST.parse(load_fixture("table-3h")).value

        assert None not in result.today.data
        # NOTE: 過ぎた時刻のアイコン (_g 付き) は、通常のアイコンの URL に直す
        assert result.today.data[0] == my_lib.weather.HourlyData(
            hour=0,
            weather=my_lib.weather.WeatherInfo(text="晴れ", icon_url=f"{ICON_URL}/10_night.png"),
            temp=2.0,
            humi=41.0,
            precip=0.0,
            wind=my_lib.weather.WindInfo(dir="北西", speed=4),
        )

    def test_hourly_layout(self):
        """1 時間ごとの表のレイアウトでは、過ぎた時刻の枠が None になる"""
        result = my_lib.weather.YAHOO_FORECAST.parse(load_fixture("hourly")).value

        assert result.today.data[:3] == [None, None, None]
        assert None not in result.today.data[3:]
        assert result.today.data[4] == my_lib.weather.HourlyData(
            hour=12,
            weather=my_lib.weather.WeatherInfo(text="晴れ", icon_url=f"{ICON_URL}/10_day.png"),
            temp=10.0,
            humi=33.0,
            precip=0.0,
            wind=my_lib.weather.WindInfo(dir="西南西", speed=4),
        )

    def test_layouts_agree(self):
        """同じ時刻のページなら、どのレイアウトでも同じ結果になる (載っていない枠を除く)"""
        table = my_lib.weather.YAHOO_FORECAST.parse(load_fixture("table-3h")).value
        hourly = my_lib.weather.YAHOO_FORECAST.parse(load_fixture("hourly")).value

        assert hourly.today.date == table.today.date
        assert hourly.today.data[3:] == table.today.data[3:]
        assert hourly.tomorrow == table.tomorrow

    def test_hourly_precip_is_total_of_3_hours(self):
        """1 時間ごとの降水量は、その時刻から 3 時間の合計にする"""
        content = load_fixture("hourly")
        # NOTE: 表は今日の 9 時から始まっている (今日が 15 列、続いて明日が 24 列)
        precip = hourly_row(content, "precip")
        for index, value in (
            (13, "1.5"),
            (15 + 18, "0.1"),
            (15 + 19, "0.1"),
            (15 + 20, "0.1"),
            (15 + 23, "0.2"),
        ):
            precip[index].text = value

        result = my_lib.weather.YAHOO_FORECAST.parse(content).value

        assert [data.precip for data in result.today.data if data is not None] == [0.0, 0.0, 0.0, 0.0, 1.5]
        assert [data.precip for data in result.tomorrow.data if data is not None] == [
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.3,
            0.2,
        ]

    def test_hourly_ignores_day_after_tomorrow(self):
        """明日より先の分が載っていても使わない"""
        content = load_fixture("hourly")
        expected = my_lib.weather.YAHOO_FORECAST.parse(content).value

        time_row = hourly_row(content, "time")
        separator = copy.deepcopy(time_row[15])
        separator.text = "明後日"
        hour = copy.deepcopy(time_row[-1])
        hour.text = "0"
        time_row[-1].getparent().extend([separator, hour])
        for name in ("icon", "temperature", "humidity", "wind"):
            row = hourly_row(content, name)
            row[-1].getparent().append(copy.deepcopy(row[-1]))
        for row in content.xpath(
            '//table[contains(@class, "pptWeather_hourList")]//tr[@class="precipitation"]'
        ):
            row.append(copy.deepcopy(row[-1]))

        assert len(hourly_row(content, "time")) == len(time_row) + 2
        assert my_lib.weather.YAHOO_FORECAST.parse(content).value == expected

    def test_hourly_later_in_the_day(self):
        """時刻が進んで表の先頭の列が減ると、その分の枠が None になる"""
        content = load_fixture("hourly")
        for row in content.xpath('//table[contains(@class, "pptWeather_hourList")]//tr'):
            for cell in row.xpath("./td")[:3]:
                row.remove(cell)

        result = my_lib.weather.YAHOO_FORECAST.parse(content).value

        assert [data.hour for data in result.today.data if data is not None] == [12, 15, 18, 21]
        assert None not in result.tomorrow.data

    def test_hourly_negative_temperature(self):
        """氷点下の気温"""
        content = load_fixture("hourly")
        hourly_row(content, "temperature")[0].text = "-3"

        result = my_lib.weather.YAHOO_FORECAST.parse(content).value

        assert result.today.data[3] is not None
        assert result.today.data[3].temp == -3.0

    def test_missing_row(self):
        """行が無くなっていたら、何が見つからなかったかを載せた例外を送出する"""
        content = load_fixture("hourly")
        row = content.xpath('//table[contains(@class, "pptWeather_hourList")]//tr[@class="wind"]')[0]
        row.getparent().remove(row)

        with pytest.raises(my_lib.page_layout.UnknownLayoutError) as exc_info:
            my_lib.weather.YAHOO_FORECAST.parse(content)

        assert exc_info.value.page == "yahoo-forecast"
        assert [(attempt.layout, attempt.detected) for attempt in exc_info.value.attempts] == [
            ("hourly", True),
            ("table-3h", False),
        ]
        assert exc_info.value.attempts[0].error.startswith("wind row not found")
        assert exc_info.value.attempts[1].error.startswith("date heading of forecast not found")

    def test_column_count_mismatch(self):
        """行によって列の数が違っていたら、解析できなかったものとして扱う"""
        content = load_fixture("hourly")
        cell = hourly_row(content, "temperature")[0]
        cell.getparent().remove(cell)

        with pytest.raises(my_lib.page_layout.UnknownLayoutError):
            my_lib.weather.YAHOO_FORECAST.parse(content)

    @pytest.mark.parametrize(
        ("row", "value", "message"),
        [
            ("temperature", "99", "Invalid forecast at 9h"),
            ("humidity", "120", "Invalid forecast at 9h"),
            ("temperature", "--", "temperature: no number"),
        ],
    )
    def test_invalid_value(self, row, value, message):
        """ありえない値が入っていたら、解析できなかったものとして扱う"""
        content = load_fixture("hourly")
        hourly_row(content, row)[0].text = value

        with pytest.raises(my_lib.page_layout.UnknownLayoutError, match=message):
            my_lib.weather.YAHOO_FORECAST.parse(content)

    def test_dates_must_be_consecutive(self):
        """今日と明日の日付が続いていなければ、解析できなかったものとして扱う"""
        content = load_fixture("table-3h")
        heading = content.xpath('(//h3/span[@class="yjSt"])[2]')[0]
        heading.text = " - 1月5日("

        with pytest.raises(my_lib.page_layout.UnknownLayoutError, match="Dates are not consecutive"):
            my_lib.weather.YAHOO_FORECAST.parse(content)

    def test_unknown_page(self):
        """天気予報が無いページ"""
        content = lxml.html.fromstring(
            "<html><head><title>お知らせ</title></head><body><h1>工事中</h1></body></html>"
        )

        with pytest.raises(my_lib.page_layout.UnknownLayoutError) as exc_info:
            my_lib.weather.YAHOO_FORECAST.parse(content)

        assert {attempt.layout for attempt in exc_info.value.attempts} == {"table-3h", "hourly"}
        assert "title='お知らせ'" in str(exc_info.value)


class TestValidateWeather:
    """_validate_weather 関数のテスト"""

    @staticmethod
    def make_day(date: datetime.datetime, hours: tuple[int, ...]) -> my_lib.weather.DayData:
        return my_lib.weather.DayData(
            date=date,
            data=[
                my_lib.weather.HourlyData(
                    hour=hour,
                    weather=my_lib.weather.WeatherInfo(text="晴れ", icon_url="http://example.com/10_day.png"),
                    temp=10.0,
                    humi=50.0,
                    precip=0.0,
                    wind=my_lib.weather.WindInfo(dir="北", speed=1),
                )
                if hour in hours
                else None
                for hour in my_lib.weather.SLOT_HOURS
            ],
        )

    def test_valid(self):
        """枠の一部が None でも問題ない"""
        my_lib.weather._validate_weather(
            my_lib.weather.WeatherResult(
                today=self.make_day(datetime.datetime(2027, 1, 2), (18, 21)),
                tomorrow=self.make_day(datetime.datetime(2027, 1, 3), my_lib.weather.SLOT_HOURS),
            )
        )

    def test_no_forecast(self):
        """予報が 1 つも無い"""
        with pytest.raises(my_lib.page_layout.LayoutParseError, match="No forecast found"):
            my_lib.weather._validate_weather(
                my_lib.weather.WeatherResult(
                    today=self.make_day(datetime.datetime(2027, 1, 2), ()),
                    tomorrow=self.make_day(datetime.datetime(2027, 1, 3), ()),
                )
            )

    def test_invalid_slot_count(self):
        """枠の数が 8 ではない"""
        tomorrow = self.make_day(datetime.datetime(2027, 1, 3), my_lib.weather.SLOT_HOURS)

        with pytest.raises(my_lib.page_layout.LayoutParseError, match="Invalid number of slots: 7"):
            my_lib.weather._validate_weather(
                my_lib.weather.WeatherResult(
                    today=my_lib.weather.DayData(date=datetime.datetime(2027, 1, 2), data=tomorrow.data[:7]),
                    tomorrow=tomorrow,
                )
            )

    def test_hour_mismatch(self):
        """枠の位置と時刻が合っていない"""
        today = self.make_day(datetime.datetime(2027, 1, 2), my_lib.weather.SLOT_HOURS)

        with pytest.raises(my_lib.page_layout.LayoutParseError, match="Invalid forecast at 0h"):
            my_lib.weather._validate_weather(
                my_lib.weather.WeatherResult(
                    today=my_lib.weather.DayData(date=today.date, data=today.data[::-1]),
                    tomorrow=self.make_day(datetime.datetime(2027, 1, 3), my_lib.weather.SLOT_HOURS),
                )
            )


class TestParseDate:
    """_parse_date 関数のテスト"""

    @pytest.mark.parametrize(
        ("now", "date_text", "expected"),
        [
            ((2027, 1, 2, 9, 30), "今日 1月2日 (土)", (2027, 1, 2)),
            # NOTE: 年末の「明日」は翌年
            ((2026, 12, 31, 18, 0), "1月1日", (2027, 1, 1)),
            # NOTE: 年が明けた直後に、まだ前日のページが返ってきた場合
            ((2027, 1, 1, 0, 5), "12月31日", (2026, 12, 31)),
            # NOTE: うるう日
            ((2028, 2, 29, 9, 0), "2月29日", (2028, 2, 29)),
            ((2028, 2, 28, 9, 0), "2月29日", (2028, 2, 29)),
        ],
    )
    def test_nearest_year(self, now, date_text, expected):
        """年は、現在に最も近くなるように決める"""
        with time_machine.travel(datetime.datetime(*now, tzinfo=my_lib.time.get_zoneinfo()), tick=False):
            assert my_lib.weather._parse_date(date_text) == datetime.datetime(*expected)

    @pytest.mark.parametrize("date_text", ["日付なし", "13月40日"])
    def test_invalid(self, date_text):
        """日付として読めない"""
        with pytest.raises(my_lib.page_layout.LayoutParseError, match="Failed to parse date"):
            my_lib.weather._parse_date(date_text)


@pytest.mark.usefixtures("fixture_time")
class TestYahooClothing:
    """YAHOO_CLOTHING (Yahoo天気の服装指数) のテスト"""

    @pytest.mark.parametrize("name", FIXTURE_NAMES)
    def test_fixture(self, name):
        """天気予報のレイアウトに関係なく解析できる"""
        parsed = my_lib.weather.YAHOO_CLOTHING.parse(load_fixture(name))

        assert parsed.layout == "index-tab"
        assert parsed.value == my_lib.weather.ClothingResult(
            today=my_lib.weather.ClothingData(date=datetime.datetime(2027, 1, 2), data=100),
            tomorrow=my_lib.weather.ClothingData(date=datetime.datetime(2027, 1, 3), data=100),
        )

    def test_today_and_tomorrow(self):
        """今日と明日の指数を、それぞれのタブから読む"""
        content = load_fixture("hourly")
        content.xpath('(//dl[contains(@class, "indexList_item-clothing")])[2]//dd/p[1]')[0].set(
            "class", "index_value index_value-40"
        )

        result = my_lib.weather.YAHOO_CLOTHING.parse(content).value

        assert (result.today.data, result.tomorrow.data) == (100, 40)

    def test_invalid_value(self):
        """ありえない指数は、解析できなかったものとして扱う"""
        content = load_fixture("hourly")
        content.xpath('(//dl[contains(@class, "indexList_item-clothing")])[1]//dd/p[1]')[0].set(
            "class", "index_value index_value-140"
        )

        with pytest.raises(my_lib.page_layout.UnknownLayoutError, match="Invalid clothing index: 140"):
            my_lib.weather.YAHOO_CLOTHING.parse(content)

    def test_missing_index(self):
        """指数が無いページ"""
        content = load_fixture("hourly")
        for element in content.xpath('//dl[contains(@class, "indexList_item-clothing")]'):
            element.getparent().remove(element)

        with pytest.raises(my_lib.page_layout.UnknownLayoutError, match="clothing index not found"):
            my_lib.weather.YAHOO_CLOTHING.parse(content)


@pytest.mark.usefixtures("fixture_time")
class TestCompleteWeatherWithHistory:
    """complete_weather_with_history 関数のテスト"""

    def test_keeps_other_locations(self, tmp_path, table, hourly):
        """地点ごとに分けて覚えるので、他の地点の予報では補わない"""
        history_path = tmp_path / "history.json"
        my_lib.weather.complete_weather_with_history(table, history_path, "http://example.com/other")

        assert my_lib.weather.complete_weather_with_history(hourly, history_path, KEY) == hourly
        assert sorted(json.loads(history_path.read_text(encoding="utf-8"))) == [
            "http://example.com/other",
            KEY,
        ]
        # NOTE: 元の地点の分は、そのまま残っている
        assert (
            my_lib.weather.complete_weather_with_history(hourly, history_path, "http://example.com/other")
            == table
        )

    @pytest.fixture
    def table(self) -> my_lib.weather.WeatherResult:
        return my_lib.weather.YAHOO_FORECAST.parse(load_fixture("table-3h")).value

    @pytest.fixture
    def hourly(self) -> my_lib.weather.WeatherResult:
        return my_lib.weather.YAHOO_FORECAST.parse(load_fixture("hourly")).value

    def test_completes_missing_slots(self, tmp_path, table, hourly):
        """載っていなかった枠を、以前に取得した予報で補う"""
        history_path = tmp_path / "state" / "history.json"

        assert my_lib.weather.complete_weather_with_history(table, history_path, KEY) == table
        assert sorted(json.loads(history_path.read_text(encoding="utf-8"))[KEY]) == [
            "2027-01-02",
            "2027-01-03",
        ]

        # NOTE: 過ぎた時刻が載っていないレイアウトでも、覚えていた予報で全ての枠が埋まる
        assert None in hourly.today.data
        assert my_lib.weather.complete_weather_with_history(hourly, history_path, KEY) == table
        assert list(tmp_path.glob("state/*")) == [history_path]

    def test_keeps_none_without_history(self, tmp_path, hourly):
        """覚えていない枠は None のまま"""
        history_path = tmp_path / "history.json"

        assert my_lib.weather.complete_weather_with_history(hourly, history_path, KEY) == hourly
        assert list(json.loads(history_path.read_text(encoding="utf-8"))[KEY]["2027-01-02"]) == [
            "9",
            "12",
            "15",
            "18",
            "21",
        ]

    def test_prefers_latest_forecast(self, tmp_path, table, hourly):
        """今回取得できた枠は、覚えていた予報よりも優先する"""
        history_path = tmp_path / "history.json"
        my_lib.weather.complete_weather_with_history(table, history_path, KEY)

        data = hourly.today.data[4]
        assert data is not None
        updated = my_lib.weather.WeatherResult(
            today=my_lib.weather.DayData(
                date=hourly.today.date,
                data=[*hourly.today.data[:4], dataclasses.replace(data, temp=25.0), *hourly.today.data[5:]],
            ),
            tomorrow=hourly.tomorrow,
        )

        result = my_lib.weather.complete_weather_with_history(updated, history_path, KEY)

        assert result.today.data[:4] == table.today.data[:4]
        assert result.today.data[4] is not None
        assert result.today.data[4].temp == 25.0
        # NOTE: 次に読んだときも、新しい方の予報が使われる
        assert my_lib.weather.complete_weather_with_history(hourly, history_path, KEY).today.data[4] == data

    def test_drops_old_dates(self, tmp_path, table):
        """昨日以前の分は残さない"""
        history_path = tmp_path / "history.json"
        my_lib.weather.complete_weather_with_history(table, history_path, KEY)

        with time_machine.travel(FIXTURE_TIME + datetime.timedelta(days=1), tick=False):
            next_day = my_lib.weather.WeatherResult(
                today=table.tomorrow,
                tomorrow=my_lib.weather.DayData(
                    date=table.tomorrow.date + datetime.timedelta(days=1), data=[None] * 8
                ),
            )
            result = my_lib.weather.complete_weather_with_history(next_day, history_path, KEY)

        assert result == next_day
        assert sorted(json.loads(history_path.read_text(encoding="utf-8"))[KEY]) == [
            "2027-01-03",
            "2027-01-04",
        ]

    def test_does_not_rewrite_unchanged_history(self, tmp_path, table, hourly):
        """覚えている内容が変わらなければ、ファイルを書き直さない"""
        history_path = tmp_path / "history.json"
        my_lib.weather.complete_weather_with_history(table, history_path, KEY)

        with unittest.mock.patch("my_lib.weather._store_history") as store_history:
            my_lib.weather.complete_weather_with_history(hourly, history_path, KEY)

        store_history.assert_not_called()

    @pytest.mark.parametrize(
        "content",
        ["壊れたファイル", "[1, 2]", '{"http://example.com/weather": {"2027-01-02": {"9": {"hour": 9}}}}'],
    )
    def test_ignores_broken_history(self, tmp_path, caplog, hourly, content):
        """読めない履歴は無視して、作り直す"""
        history_path = tmp_path / "history.json"
        history_path.write_text(content, encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            assert my_lib.weather.complete_weather_with_history(hourly, history_path, KEY) == hourly

        assert "Failed to load forecast history" in caplog.text
        assert sorted(json.loads(history_path.read_text(encoding="utf-8"))[KEY]) == [
            "2027-01-02",
            "2027-01-03",
        ]

    def test_continues_when_history_is_not_writable(self, tmp_path, caplog, hourly):
        """履歴を書けなくても、取得した結果はそのまま返す"""
        (tmp_path / "file").write_text("ディレクトリではない", encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            result = my_lib.weather.complete_weather_with_history(
                hourly, tmp_path / "file" / "history.json", KEY
            )

        assert result == hourly
        assert "Failed to store forecast history" in caplog.text


@pytest.mark.usefixtures("fixture_time")
class TestGetWeatherYahoo:
    """get_weather_yahoo 関数のテスト"""

    @pytest.mark.parametrize("name", FIXTURE_NAMES)
    def test_returns_forecast(self, name):
        """どのレイアウトのページでも天気情報を返す"""
        with unittest.mock.patch("my_lib.weather.fetch_page", return_value=load_fixture(name)) as fetch_page:
            result = my_lib.weather.get_weather_yahoo("http://example.com/weather")

        fetch_page.assert_called_once_with("http://example.com/weather")
        assert result == my_lib.weather.YAHOO_FORECAST.parse(load_fixture(name)).value

    def test_completes_with_history(self, tmp_path):
        """history_path を指定すると、載っていなかった枠を以前の予報で補う"""
        history_path = tmp_path / "history.json"

        with unittest.mock.patch("my_lib.weather.fetch_page", return_value=load_fixture("table-3h")):
            table = my_lib.weather.get_weather_yahoo("http://example.com/weather", history_path)
        with unittest.mock.patch("my_lib.weather.fetch_page", return_value=load_fixture("hourly")):
            hourly = my_lib.weather.get_weather_yahoo("http://example.com/weather", history_path)

        assert None not in hourly.today.data
        assert hourly == table

    def test_unknown_layout(self, tmp_path):
        """解析できないページは、保存した上で例外を送出する"""
        content = lxml.html.fromstring("<html><body><h1>新しいレイアウト</h1></body></html>")

        with (
            unittest.mock.patch("my_lib.weather.fetch_page", return_value=content),
            pytest.raises(my_lib.page_layout.UnknownLayoutError) as exc_info,
        ):
            my_lib.weather.get_weather_yahoo("http://example.com/weather", dump_dir=tmp_path)

        assert exc_info.value.dump_path is not None
        assert exc_info.value.dump_path.name.startswith("yahoo-forecast_")
        assert "新しいレイアウト" in exc_info.value.dump_path.read_text(encoding="utf-8")


@pytest.mark.usefixtures("fixture_time")
class TestGetClothingYahoo:
    """get_clothing_yahoo 関数のテスト"""

    @pytest.mark.parametrize("name", FIXTURE_NAMES)
    def test_returns_clothing(self, name):
        """どのレイアウトのページでも服装指数を返す"""
        with unittest.mock.patch("my_lib.weather.fetch_page", return_value=load_fixture(name)):
            result = my_lib.weather.get_clothing_yahoo("http://example.com/weather")

        assert (result.today.data, result.tomorrow.data) == (100, 100)
        # NOTE: 明日の分には、明日の日付が入る
        assert result.tomorrow.date == datetime.datetime(2027, 1, 3)

    def test_unknown_layout(self, tmp_path):
        """解析できないページは、保存した上で例外を送出する"""
        content = lxml.html.fromstring("<html><body><h1>新しいレイアウト</h1></body></html>")

        with (
            unittest.mock.patch("my_lib.weather.fetch_page", return_value=content),
            pytest.raises(my_lib.page_layout.UnknownLayoutError) as exc_info,
        ):
            my_lib.weather.get_clothing_yahoo("http://example.com/weather", tmp_path)

        assert exc_info.value.dump_path is not None
        assert exc_info.value.dump_path.name.startswith("yahoo-clothing_")


class TestHourlyDataParse:
    """HourlyData.parse 関数のテスト"""

    def test_parse(self):
        """辞書から生成する"""
        data = my_lib.weather.HourlyData.parse(
            {
                "hour": 9,
                "weather": {"text": "晴れ", "icon_url": "http://example.com/10_day.png"},
                "temp": 5,
                "humi": 43.0,
                "precip": 0,
                "wind": {"dir": "南西", "speed": 2},
            }
        )

        assert data == my_lib.weather.HourlyData(
            hour=9,
            weather=my_lib.weather.WeatherInfo(text="晴れ", icon_url="http://example.com/10_day.png"),
            temp=5.0,
            humi=43.0,
            precip=0.0,
            wind=my_lib.weather.WindInfo(dir="南西", speed=2),
        )
        assert isinstance(data.temp, float)

    def test_missing_key(self):
        """項目が足りない"""
        with pytest.raises(KeyError):
            my_lib.weather.HourlyData.parse({"hour": 9})


# NOTE: 気象庁の警報・注意報のデータの見本。東京都の 2027 年 1 月 2 日 13 時台の内容から、
# 4 つの市区町村だけを残したもの (値は変えていない)。
JMA_FIXTURE_DIR = FIXTURE_DIR.parent / "jma"
JMA_OFFICE_CODE = "130000"
JMA_AREA_CODE = "1340100"  # 八丈町


def load_jma_fixture(name: str):
    return json.loads((JMA_FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))


def jma_report(area_code: str, *kinds: tuple[str, str]) -> dict:
    """1 つの市区町村に、(コード, 状態) の警報・注意報が出ている電文を作る"""
    return {
        "warning": {
            "class20Items": [
                {
                    "areaCode": area_code,
                    "kinds": [{"code": code, "status": status} for code, status in kinds]
                    or [{"status": "発表警報・注意報はなし"}],
                }
            ]
        }
    }


def warning_names(warnings: list[my_lib.weather.WarningData]) -> list[str]:
    return [data.name for data in warnings]


class TestParseOfficeCodeJma:
    """parse_office_code_jma 関数のテスト"""

    @pytest.mark.parametrize("area_code", ["1310100", "1320100", "1340100", "1342100"])
    def test_resolves_office_code(self, area_code):
        """市区町村のコードから、府県予報区のコードを求める"""
        assert my_lib.weather.parse_office_code_jma(load_jma_fixture("area"), area_code) == JMA_OFFICE_CODE

    def test_raises_for_unknown_area(self):
        """区域の一覧に無いコードは、コードを添えたエラーにする"""
        with pytest.raises(ValueError, match="9999999"):
            my_lib.weather.parse_office_code_jma(load_jma_fixture("area"), "9999999")


class TestParseWarningJma:
    """parse_warning_jma 関数のテスト"""

    @pytest.mark.parametrize(
        ("area_code", "expected"),
        [
            # NOTE: 見本での状態を (コード: 状態) で示す
            ("1310100", ["強風注意報", "乾燥注意報"]),  # 千代田区 (15: 発表, 21: 発表)
            ("1320100", ["乾燥注意報"]),  # 八王子市 (12: 解除, 21: 発表)
            (
                "1340100",
                ["強風注意報", "波浪注意報"],
            ),  # 八丈町 (10: 解除, 15: 継続, 16: 警報から注意報, 29: 解除)
            ("1342100", ["波浪注意報"]),  # 小笠原村 (16: 警報から注意報)
        ],
    )
    def test_real_sample(self, area_code, expected):
        """実際のデータから、その市区町村に発表中のものだけを取り出す"""
        warnings = my_lib.weather.parse_warning_jma(load_jma_fixture("warning"), area_code)

        assert warning_names(warnings) == expected
        assert all(data.level == my_lib.weather.WarningLevel.ADVISORY for data in warnings)

    def test_no_warning(self):
        """何も発表されていなければ空"""
        assert my_lib.weather.parse_warning_jma([jma_report(JMA_AREA_CODE)], JMA_AREA_CODE) == []

    def test_no_report(self):
        """電文が 1 つも無ければ空"""
        assert my_lib.weather.parse_warning_jma([], JMA_AREA_CODE) == []

    def test_cleared_is_excluded(self):
        """解除されたものは含めない"""
        report = jma_report(JMA_AREA_CODE, ("03", "解除"), ("14", "継続"))

        assert warning_names(my_lib.weather.parse_warning_jma([report], JMA_AREA_CODE)) == ["雷注意報"]

    def test_sorted_by_level(self):
        """複数の電文にまたがっていても、段階の高い順 (同じ段階では種類の定義順) に並べる"""
        report_list = [
            jma_report(JMA_AREA_CODE, ("14", "発表")),
            jma_report(JMA_AREA_CODE, ("05", "発表")),
            jma_report(JMA_AREA_CODE, ("03", "継続")),
            jma_report(JMA_AREA_CODE, ("49", "発表")),
            jma_report(JMA_AREA_CODE, ("33", "発表")),
        ]

        warnings = my_lib.weather.parse_warning_jma(report_list, JMA_AREA_CODE)

        assert warning_names(warnings) == [
            "大雨特別警報",
            "土砂災害危険警報",
            "大雨警報",
            "暴風警報",
            "雷注意報",
        ]
        assert [data.level.value for data in warnings] == [5, 4, 3, 3, 2]
        assert warnings[1] == my_lib.weather.WarningData(
            kind=my_lib.weather.WarningKind.LANDSLIDE,
            level=my_lib.weather.WarningLevel.DANGER,
            name="土砂災害危険警報",
        )

    def test_other_area_is_ignored(self):
        """ほかの市区町村に出ているものは含めない"""
        report_list = [jma_report("1310100", ("03", "発表")), jma_report(JMA_AREA_CODE, ("14", "発表"))]

        assert warning_names(my_lib.weather.parse_warning_jma(report_list, JMA_AREA_CODE)) == ["雷注意報"]

    def test_unknown_code_raises(self):
        """対応を知らないコードが出ていたら、黙って捨てずにエラーにする"""
        with pytest.raises(ValueError, match="99"):
            my_lib.weather.parse_warning_jma([jma_report(JMA_AREA_CODE, ("99", "発表"))], JMA_AREA_CODE)

    def test_unknown_code_in_other_area_is_ignored(self):
        """対応を知らないコードでも、ほかの市区町村のものなら影響しない"""
        report_list = [jma_report("1310100", ("99", "発表")), jma_report(JMA_AREA_CODE, ("14", "発表"))]

        assert warning_names(my_lib.weather.parse_warning_jma(report_list, JMA_AREA_CODE)) == ["雷注意報"]

    def test_code_table(self):
        """コードの対応表は、名前が重複せず、名前の末尾が段階と合っていること"""
        suffix = {
            my_lib.weather.WarningLevel.ADVISORY: "注意報",
            my_lib.weather.WarningLevel.WARNING: "警報",
            my_lib.weather.WarningLevel.DANGER: "危険警報",
            my_lib.weather.WarningLevel.EMERGENCY: "特別警報",
        }
        table = my_lib.weather._JMA_WARNING_CODE

        assert len({data.name for data in table.values()}) == len(table)
        for data in table.values():
            assert data.name.endswith(suffix[data.level])
            # NOTE: 「警報」で終わる名前は、危険警報・特別警報とも末尾が一致するので、
            # 長い方でないことも確かめる
            assert not any(
                data.name.endswith(longer)
                for longer in suffix.values()
                if len(longer) > len(suffix[data.level])
            )
        assert {data.kind for data in table.values()} == set(my_lib.weather.WarningKind)


class TestGetWarningJma:
    """get_warning_jma 関数のテスト"""

    @pytest.fixture
    def fetch_log(self, monkeypatch):
        """気象庁への取得を見本に差し替え、取得した URL を記録する"""
        log: list[str] = []

        def fetch_json(url: str):
            log.append(url)
            return load_jma_fixture("area" if url == my_lib.weather.JMA_AREA_URL else "warning")

        monkeypatch.setattr(my_lib.weather, "_fetch_json", fetch_json)

        return log

    def test_fetches_office_file(self, fetch_log):
        """区域の一覧で府県予報区を調べてから、その府県予報区のデータを取得する"""
        result = my_lib.weather.get_warning_jma(JMA_AREA_CODE)

        assert fetch_log == [
            my_lib.weather.JMA_AREA_URL,
            "https://www.jma.go.jp/bosai/warning/data/r8/130000.json",
        ]
        assert result.area_code == JMA_AREA_CODE
        assert warning_names(result.warnings) == ["強風注意報", "波浪注意報"]

    def test_office_code_is_cached(self, fetch_log, tmp_path):
        """府県予報区のコードを覚えておき、2 回目からは区域の一覧を取得しない"""
        cache_path = tmp_path / "cache" / "office_code.json"

        first = my_lib.weather.get_warning_jma(JMA_AREA_CODE, cache_path)
        second = my_lib.weather.get_warning_jma(JMA_AREA_CODE, cache_path)

        assert fetch_log.count(my_lib.weather.JMA_AREA_URL) == 1
        assert len(fetch_log) == 3
        assert first == second
        assert json.loads(cache_path.read_text(encoding="utf-8")) == {JMA_AREA_CODE: JMA_OFFICE_CODE}

    def test_cache_keeps_other_area(self, fetch_log, tmp_path):
        """ほかの市区町村の分を消さずに覚える"""
        cache_path = tmp_path / "office_code.json"

        my_lib.weather.get_warning_jma("1310100", cache_path)
        my_lib.weather.get_warning_jma(JMA_AREA_CODE, cache_path)

        assert json.loads(cache_path.read_text(encoding="utf-8")) == {
            "1310100": JMA_OFFICE_CODE,
            JMA_AREA_CODE: JMA_OFFICE_CODE,
        }

    @pytest.mark.parametrize("content", ["{broken", "[]", '{"1340100": 130000}'])
    def test_broken_cache_is_ignored(self, fetch_log, tmp_path, content):
        """覚えたファイルが壊れていたら、区域の一覧を取得し直して書き直す"""
        cache_path = tmp_path / "office_code.json"
        cache_path.write_text(content, encoding="utf-8")

        result = my_lib.weather.get_warning_jma(JMA_AREA_CODE, cache_path)

        assert fetch_log[0] == my_lib.weather.JMA_AREA_URL
        assert warning_names(result.warnings) == ["強風注意報", "波浪注意報"]
        assert json.loads(cache_path.read_text(encoding="utf-8")) == {JMA_AREA_CODE: JMA_OFFICE_CODE}

    def test_unwritable_cache_does_not_fail(self, fetch_log, tmp_path):
        """覚えるファイルを書けなくても、取得は成功する"""
        blocker = tmp_path / "file"
        blocker.write_text("", encoding="utf-8")

        result = my_lib.weather.get_warning_jma(JMA_AREA_CODE, blocker / "office_code.json")

        assert warning_names(result.warnings) == ["強風注意報", "波浪注意報"]

    def test_unknown_area_raises(self, fetch_log, tmp_path):
        """区域の一覧に無いコードはエラーにし、覚えない"""
        cache_path = tmp_path / "office_code.json"

        with pytest.raises(ValueError, match="9999999"):
            my_lib.weather.get_warning_jma("9999999", cache_path)

        assert not cache_path.exists()
        assert fetch_log == [my_lib.weather.JMA_AREA_URL]


class TestFetchJson:
    """_fetch_json 関数のテスト"""

    def test_fetches_json(self):
        """取得した内容を JSON として読む"""
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = '{"name": "八丈町"}'.encode()

        with unittest.mock.patch("urllib.request.urlopen", return_value=response) as mock_urlopen:
            result = my_lib.weather._fetch_json("https://example.com/data.json")

        assert result == {"name": "八丈町"}
        assert mock_urlopen.call_args.args == ("https://example.com/data.json",)
        assert mock_urlopen.call_args.kwargs == {"timeout": my_lib.weather.TIMEOUT_SEC}
