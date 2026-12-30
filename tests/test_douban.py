import httpx

from cue_lite.douban import DoubanSource, extract_douban_user_id

PAGE = """
<html><body>
<h1>测试用户 想看的电影 (2)</h1>
<div class="grid-view">
  <div class="item">
    <div class="pic"><img src="https://img1.doubanio.com/view/photo/s_ratio_poster/public/p1.jpg" alt="沙丘2" /></div>
    <div class="info">
      <div class="title"><a href="https://movie.douban.com/subject/12345/">沙丘2</a></div>
      <div class="intro">2024 / 美国 / 科幻</div>
      <div class="date">2024-03-01</div>
    </div>
  </div>
  <div class="item">
    <div class="pic"><img src="https://img2.doubanio.com/view/photo/s_ratio_poster/public/p2.jpg" alt="奥本海默" /></div>
    <div class="info">
      <div class="title"><a href="https://movie.douban.com/subject/67890/">奥本海默</a></div>
      <div class="intro">2023 / 美国 / 传记</div>
    </div>
  </div>
</div>
</body></html>
"""


def test_extract_douban_user_id_accepts_various_inputs():
    assert extract_douban_user_id("https://www.douban.com/people/1234567/") == "1234567"
    assert extract_douban_user_id("https://movie.douban.com/people/my.name/wish") == "my.name"
    assert extract_douban_user_id("douban.com/doubanapp/dispatch?uri=/user/998877") == "998877"
    assert extract_douban_user_id("1234567") == "1234567"
    try:
        extract_douban_user_id("https://example.com/people/123")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_fetch_wish_parses_items():
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://movie.douban.com/people/1234567/wish"
        return httpx.Response(200, text=PAGE)

    source = DoubanSource(http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: None)
    items = source.fetch_wish("1234567")
    assert source.nickname == "测试用户"
    assert [i["subject_id"] for i in items] == ["12345", "67890"]
    assert items[0]["title"] == "沙丘2"
    assert items[0]["year"] == 2024
    assert items[0]["marked_date"] == "2024-03-01"
    assert "doubanio.com" in items[0]["cover"]
    assert items[1]["year"] == 2023


def test_fetch_wish_detects_captcha():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>有异常请求，请进行安全验证 captcha</body></html>")

    source = DoubanSource(http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: None)
    try:
        source.fetch_wish("1234567")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "验证" in str(exc)


def test_fetch_wish_404_raises_value_error_not_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    source = DoubanSource(http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: None)
    try:
        source.fetch_wish("1234567")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert not isinstance(exc, httpx.HTTPStatusError)
        assert "不存在" in str(exc) or "未公开" in str(exc)


def test_fetch_wish_500_raises_value_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service unavailable")

    source = DoubanSource(http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: None)
    try:
        source.fetch_wish("1234567")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "503" in str(exc) or "豆瓣服务" in str(exc)
