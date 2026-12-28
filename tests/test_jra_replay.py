import pytest
from keiba_ai.providers.jra import card_links
from keiba_ai.replay import ENTRY, RACE, inputs


def test_card_aliases():
    suffix = "06202605070120261226/AB"
    assert card_links(("pw01dde10"+suffix).encode()) == {"J202612260601":"pw01dde10"+suffix}
    assert len(card_links(("pw01dde10"+suffix+" pw01dde01"+suffix).encode())) == 1


def sample():
    card = dict.fromkeys(RACE)
    card.update(race_date="2026-12-26",race_no=1,course_code="06",void=[2],entries=[])
    for i in (1,3):
        e = dict.fromkeys(ENTRY)
        e.update(umaban=i,horse_id="J"+str(i))
        card["entries"].append(e)
    return {"J202612260601":card}


def test_scratch():
    assert [e["umaban"] for e in inputs(sample())] == [1,3]
    cards = sample()
    cards["J202612260601"]["void"] = []
    with pytest.raises(ValueError):
        inputs(cards)


@pytest.mark.parametrize("field",["finish_pos","odds","body_weight","status","popularity_final","time_sec"])
def test_disallow_outcomes(field):
    cards = sample()
    cards["J202612260601"]["entries"][0][field] = 1
    with pytest.raises(ValueError):
        inputs(cards)


def test_live_inbox_future_only(con):
    from datetime import datetime, timedelta
    from keiba_ai.live_cards import apply
    cards = sample()
    rid = next(iter(cards))
    c = cards[rid]
    c.update(post_time="10:00",distance=1200)
    names = {"race":"テスト"}
    for i,e in enumerate(c["entries"]):
        e["horse_id"] = f"J{i:010d}"
        names[e["horse_id"]] = ["架空"+str(i),None,None]
    now = datetime.fromisoformat("2026-12-26T09:00:00+09:00")
    payload = dict(type="JRA-live-v1",created=now.isoformat(),cards=cards,labels={rid:names})
    assert apply(con,payload,now+timedelta(hours=1)) == 0
    assert apply(con,payload,now-timedelta(minutes=1)) == 0
    assert apply(con,payload,now) == 1
    assert apply(con,payload,now) == 0
    assert con.execute("SELECT count(*) FROM entry").fetchone()[0] == 2
    assert con.execute("SELECT count(*) FROM result").fetchone()[0] == 0
