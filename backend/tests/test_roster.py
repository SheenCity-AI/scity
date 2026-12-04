import pytest
from sqlalchemy import select

from scity.game import GameService
from scity.models import LedgerEntry
from scity.roster import Roster, RosterError
from scity.wallet import WalletService
from tests.test_game import ToyCourse


@pytest.fixture
def klass(sessions, spaces):
    class K:
        pass
    k = K()
    k.wallets = WalletService(sessions, {}, {})
    k.roster, k.games = Roster(sessions, spaces, k.wallets), GameService(sessions, {"toy@1": ToyCourse()})
    k.school = spaces.create_space("school", "甲学校")
    k.space = spaces.create_space("class", "一班", k.school)
    k.ws = spaces.create_workspace(k.space, "topic", "玩具课", "toy@1")
    k.game = k.games.create(k.ws, "toy@1", seed="s", teams=[{"name": "第1组"}, {"name": "第2组"}])
    k.rows = [{"name": "林晓", "student_no": "2026001", "team": "第1组"}, {"name": "周 宁", "student_no": "2026002", "team": "第2组"},
              {"name": "尚老师", "role": "teacher"}]
    return k


def test_student_claims_with_name_and_number(klass, spaces, sessions):
    done = klass.roster.add(klass.ws, klass.rows, points=500)
    assert done["added"] == 3 and len(done["codes"]["尚老师"]) == 10
    me = spaces.ensure_user("ou_lin")
    assert klass.roster.claim(me, " 林晓 ", "2026001") == ["玩具课"]
    assert klass.games.view(klass.game, spaces.context(me, klass.ws))["team"] == "第1组"
    klass.roster.claim(me, "林晓", "2026001")  # 再来一次：不重复发点数
    with sessions() as db:
        assert db.scalars(select(LedgerEntry.delta).where(LedgerEntry.user_id == me)).all() == [500]
    with pytest.raises(RosterError, match="已经有人用了"):
        klass.roster.claim(spaces.ensure_user("ou_other"), "林晓", "2026001")
    for name, no in (("林晓", "2026002"), ("林晓", ""), ("", "2026001")):
        with pytest.raises(RosterError, match="没有找到"):
            klass.roster.claim(spaces.ensure_user("ou_other"), name, no)


def test_teacher_needs_the_generated_code(klass, spaces):
    code = klass.roster.add(klass.ws, klass.rows)["codes"]["尚老师"]
    boss = spaces.ensure_user("ou_shang")
    with pytest.raises(RosterError):
        klass.roster.claim(boss, "尚老师", "")
    klass.roster.claim(boss, "尚老师", code.lower())
    assert spaces.context(boss, klass.ws).role == "teacher"


def test_importing_again_never_duplicates_and_bad_rows_stop_everything(klass):
    klass.roster.add(klass.ws, klass.rows)
    again = klass.roster.add(klass.ws, klass.rows)
    assert (again["added"], again["updated"], again["codes"]) == (0, 3, {})
    bad = [{"name": "甲", "student_no": "9"}, {"name": "", "student_no": "9"}, {"name": "丙"}]
    with pytest.raises(RosterError) as why:
        klass.roster.add(klass.ws, bad)
    assert str(why.value) == "第 3 行没有姓名；第 3 行的学号和第 2 行重复；第 4 行没有学号"
