import io

import pytest

from scity import grades
from scity.game import GameError
from tests.test_game import ToyCourse, room  # noqa: F401  同一间教室


def test_even_split_keeps_the_team_score_and_gaps_stay_small():
    for n in range(1, 9):
        shares = grades.even_shares(n)
        assert round(sum(shares), 1) == 100
        assert {grades.personal_score(80.0, s, n) for s in shares} == {80.0}
    assert [grades.personal_score(80.0, s, 4) for s in (40, 30, 20, 10)] == [88.0, 83.2, 76.8, 72.0]
    assert grades.personal_score(74.5, 10, 4) == 67.1  # 67.05 进上去
    assert grades.personal_score(80.0, 100, 4) == 88.0 and grades.personal_score(80.0, 0, 4) == 72.0  # 再悬殊也只差两成
    assert grades.personal_score(96.0, 70, 4) == 100.0  # 不超过满分
    assert grades.personal_score(None, 25, 4) is None


@pytest.mark.parametrize("shares", [{1: 50, 2: 40}, {1: 120, 2: -20}, {1: 100}, {1: float("nan"), 2: 100}, {1: 50, 2: 50, 3: 0}])
def test_bad_shares_are_refused(shares):
    with pytest.raises(ValueError):
        grades.check_shares(shares, [1, 2])


def graded(room):
    """给玩具课装上两个评价板块，第 1 组评了两块，第 2 组只评了一块。"""
    ToyCourse.scorebook = lambda self, state: {
        "blocks": [{"id": "B1", "name": "方案", "lesson": 1, "weight": 0.6}, {"id": "B2", "name": "汇报", "lesson": 2, "weight": 0.4}],
        "scores": {"B1": {"第1组": 8, "第2组": 9}, "B2": {"第1组": 7}}}
    return lambda: {t["name"]: t for t in room.games.gradebook(room.game, room.ctx(room.teacher))["teams"]}


@pytest.fixture(autouse=True)
def clean():
    yield
    if hasattr(ToyCourse, "scorebook"):
        del ToyCourse.scorebook


def test_teacher_adjusts_shares_and_scores_follow(room):  # noqa: F811
    book, teacher = graded(room), room.ctx(room.teacher)
    first = book()["第1组"]
    assert first["score"] == 76.0 and first["graded"] == 1 and {m["score"] for m in first["members"]} == {76.0}
    assert book()["第2组"]["score"] == 90.0 and book()["第2组"]["graded"] == 0.6  # 没评完的按已评部分折算，并注明评了多少
    ids = [m["id"] for m in first["members"]]
    assert len(ids) == 2
    room.games.set_shares(room.game, teacher, "第1组", {ids[0]: 60, ids[1]: 40})
    assert [m["score"] for m in book()["第1组"]["members"]] == [79.0, 73.0]
    with pytest.raises(GameError, match="100%"):
        room.games.set_shares(room.game, teacher, "第1组", {ids[0]: 60, ids[1]: 50})
    for call in (lambda: room.games.gradebook(room.game, room.ctx(room.a)), lambda: room.games.set_shares(room.game, room.ctx(room.a), "第1组", {})):
        with pytest.raises(GameError, match="老师"):
            call()
    room.games.set_team(room.game, teacher, ids[1], None)  # 有人离开：回到平均分配，并提醒老师
    assert book()["第1组"]["stale"] and book()["第1组"]["members"][0]["share"] == 100


def test_excel_keeps_names_as_text(room):  # noqa: F811
    from openpyxl import load_workbook
    graded(room)
    book = room.games.gradebook(room.game, room.ctx(room.teacher))
    book["teams"][0]["members"][0]["name"] = "=1+1"
    sheet = load_workbook(io.BytesIO(grades.to_xlsx(book)))["个人成绩"]
    assert sheet["B2"].value == "=1+1" and sheet["B2"].data_type == "s"
    assert sheet["C2"].value == 76 and sheet["F2"].value == 76
