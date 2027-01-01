import pytest

from keiba_ai.http import FetchBlocked, FetchFailed, FetchStop, PoliteClient


class Resp:
    def __init__(self, status=200, text="", content=b"ok"):
        self.status_code, self.text, self.content = status, text, content


class Session:
    def __init__(self, robots="User-agent: *\nDisallow: /private/\n", statuses=()):
        self.headers, self.robots, self.statuses, self.calls = {}, robots, list(statuses), []

    def get(self, url, **kw):
        self.calls.append(url)
        if url.endswith("/robots.txt"):
            return Resp(200, self.robots)
        return Resp(self.statuses.pop(0) if self.statuses else 200)

    post = get


CONF = dict(enabled=True, automated_fetch=True, min_interval_sec=0, permission={"status": "none"})
nosleep = lambda s: None


def client(conf=CONF, **kw):
    s = Session(**kw)
    return PoliteClient("x", conf, session=s, sleep=nosleep), s


def test_robots禁止パスには要求を送らない():
    c, s = client()
    with pytest.raises(FetchBlocked):
        c.fetch("https://e.test/private/a")
    assert s.calls == ["https://e.test/robots.txt"]


def test_自動取得オフなら一切アクセスしない():
    c, s = client({**CONF, "automated_fetch": False})
    with pytest.raises(FetchBlocked):
        c.fetch("https://e.test/a")
    assert s.calls == []


def test_無効な取得元は拒否():
    c, s = client({**CONF, "enabled": False})
    with pytest.raises(FetchBlocked):
        c.fetch("https://e.test/a")


def test_書面許諾があればrobotsより優先():
    c, s = client({**CONF, "automated_fetch": False, "permission": {"status": "granted", "evidence": "2026-12-01 文書"}})
    assert c.fetch("https://e.test/private/a") == b"ok"


def test_403は再試行せず停止():
    c, s = client(statuses=[403])
    with pytest.raises(FetchStop):
        c.fetch("https://e.test/a")
    assert len(s.calls) == 2


def test_500は再試行して回復():
    c, s = client(statuses=[500, 503, 200])
    assert c.fetch("https://e.test/a") == b"ok"


def test_再試行の上限():
    c, s = client(statuses=[500, 500, 500])
    with pytest.raises(FetchFailed):
        c.fetch("https://e.test/a")


def test_要求数の上限で停止():
    c, s = client()
    c.max_requests = 1
    c.fetch("https://e.test/a")
    with pytest.raises(FetchStop):
        c.fetch("https://e.test/b")


class Site:
    """URL ごとに決めた応答を返す。allow_redirects は必ず False で、転送をたどるかは PoliteClient が決める。"""
    def __init__(self, pages):
        self.headers, self.pages, self.calls = {}, pages, []

    def get(self, url, **kw):
        assert kw["allow_redirects"] is False
        self.calls.append(url)
        status, headers, text = self.pages.get(url, (200, {}, "ok"))
        r = Resp(status, text)
        r.headers = headers
        return r


E = "https://e.test"
MOVED = (307, {"Location": "/error/notfound"}, "")


def site(**pages):
    s = Site({E + "/robots.txt": MOVED, **{E + k: v for k, v in pages.pop("pages", {}).items()}})
    return PoliteClient("x", CONF, session=s, sleep=nosleep), s


@pytest.mark.parametrize("status", [404, 410])
def test_robotsが見つからないページへ転送されたらrobotsなしとして進む(status):
    c, s = site(pages={"/error/notfound": (status, {"Content-Type": "text/html"}, "<html>")})
    assert c.fetch(E + "/a") == b"ok" and c.fetch(E + "/b") == b"ok"
    assert s.calls == [E + "/robots.txt", E + "/error/notfound", E + "/a", E + "/b"]  # 確認は1回の実行で1度だけ


def test_転送先のrobotsの禁止に従う():
    rules = "User-agent: *\nDisallow: /private/\n"
    c, s = site(pages={"/error/notfound": (200, {"Content-Type": "text/plain; charset=utf-8"}, rules)})
    with pytest.raises(FetchBlocked):
        c.fetch(E + "/private/a")
    assert E + "/private/a" not in s.calls


@pytest.mark.parametrize("page", [(200, {"Content-Type": "text/html"}, "<html>"), (200, {}, ""), (500, {}, ""), (503, {}, "")])
def test_転送先でルールを確認できなければ取得しない(page):
    c, s = site(pages={"/error/notfound": page})
    with pytest.raises(FetchFailed):
        c.fetch(E + "/a")
    assert s.calls == [E + "/robots.txt", E + "/error/notfound"]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_転送先で拒否されたら止まる(status):
    c, s = site(pages={"/error/notfound": (status, {}, "")})
    for _ in range(2):  # 2回目は待機中なので要求を送らない
        with pytest.raises(FetchStop):
            c.fetch(E + "/a")
    assert len(s.calls) == 2


@pytest.mark.parametrize("location", ["https://login.test/x", "http://e.test/robots.txt", "//other.test/robots.txt",
                                      "https://u:p@e.test/robots.txt", "/robots.txt", None])
def test_別のサイトや行き先のない転送はたどらない(location):
    s = Site({E + "/robots.txt": (302, {"Location": location} if location else {}, "")})
    c = PoliteClient("x", CONF, session=s, sleep=nosleep)
    with pytest.raises(FetchFailed):
        c.fetch(E + "/a")
    assert s.calls == [E + "/robots.txt"]


def test_robotsの転送は5回まで():
    hops = {E + "/robots.txt": (302, {"Location": "/r1"}, "")}
    hops.update({f"{E}/r{i}": (302, {"Location": f"/r{i + 1}"}, "") for i in range(1, 9)})
    s = Site(hops)
    with pytest.raises(FetchFailed):
        PoliteClient("x", CONF, session=s, sleep=nosleep).fetch(E + "/a")
    assert len(s.calls) == 6


def test_robotsの転送でも要求の間隔を空ける():
    waits = []
    s = Site({E + "/robots.txt": MOVED, E + "/error/notfound": (404, {}, "")})
    PoliteClient("x", {**CONF, "min_interval_sec": 10}, session=s, sleep=waits.append).fetch(E + "/a")
    assert len(waits) >= 2 and all(w > 9 for w in waits[-2:])


def test_ページの転送はこれまでどおりたどらない():
    c, s = site(pages={"/error/notfound": (404, {}, ""), "/a": (302, {"Location": "/b"}, "")})
    with pytest.raises(FetchFailed):
        c.fetch(E + "/a")
    assert E + "/b" not in s.calls
