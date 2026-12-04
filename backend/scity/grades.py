"""成绩册：小组成绩由老师按评价板块打，个人成绩在小组成绩上按贡献比例小幅调整。

个人成绩 = 小组成绩 × 系数，系数 = 1 + STRENGTH ×（贡献比例 × 人数 − 1），并限制在 LOWEST～HIGHEST。
平均分配时系数正好是 1。有了上下限，同组两个人最多差小组成绩的两成。
"""
from __future__ import annotations

import io
import math

STRENGTH, LOWEST, HIGHEST = 0.2, 0.9, 1.1


def _round1(x: float) -> float:
    """四舍五入到一位小数，和页面上的预览算法一致（Python 自带的 round 遇到 0.05 会偏小）。"""
    return math.floor(x * 10 + 0.5 + 1e-6) / 10


def even_shares(count: int) -> list[float]:
    """平均分配的贡献比例（百分数，一位小数），除不尽时前几个人多 0.1，加起来正好 100。"""
    each, extra = divmod(1000, count)
    return [(each + (i < extra)) / 10 for i in range(count)]


def factor(share: float, count: int) -> float:
    if abs(share - 100 / count) < 0.1:
        return 1.0  # 除不尽的零头不影响成绩
    return min(HIGHEST, max(LOWEST, 1 + STRENGTH * (share / 100 * count - 1)))


def check_shares(shares: dict[int, float], members: list[int]) -> dict[int, float]:
    if set(shares) != set(members):
        raise ValueError("组员有变化，请重新打开成绩表")
    if any(not 0 <= v <= 100 for v in shares.values()):  # NaN 也过不了这一关
        raise ValueError("每个人的贡献比例要在 0 到 100 之间")
    out = {k: round(v, 1) for k, v in shares.items()}
    total = round(sum(out.values()), 1)
    if total != 100:
        raise ValueError(f"全组的贡献比例加起来要等于 100%，现在是 {total:g}%")
    return out


def team_score(blocks: list[dict], scores: dict[str, dict], team: str) -> tuple[float | None, float]:
    """小组成绩（百分制，按已经评过的板块折算）和已评板块占总分的比重。"""
    got = [(b["weight"], scores[b["id"]][team]) for b in blocks if scores.get(b["id"], {}).get(team) is not None]
    weight = round(sum(w for w, _ in got), 6)
    return (round(sum(w * v * 10 for w, v in got) / weight, 1) if weight else None), round(weight / sum(b["weight"] for b in blocks), 3)


def personal_score(score: float | None, share: float, count: int) -> float | None:
    return None if score is None else min(100.0, _round1(score * factor(share, count)))


def to_xlsx(book: dict) -> bytes:
    """成绩册存成 Excel：一张个人成绩，一张小组各板块得分。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    def fill(sheet, rows, widths):
        for row in rows:
            sheet.append(row)
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"  # 名字以等号开头时也只当文字，不当公式
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for i, width in enumerate(widths):
            sheet.column_dimensions[chr(65 + i)].width = width
        sheet.freeze_panes = "A2"

    wb = Workbook()
    people = wb.active
    people.title = "个人成绩"
    fill(people, [["组", "学号", "姓名", "小组成绩", "贡献比例（%）", "换算系数", "个人成绩", "已评部分占总分（%）"]] + [
        [t["title"], m["no"], m["name"], t["score"], m["share"], round(factor(m["share"], len(t["members"])), 3), m["score"], round(t["graded"] * 100)]
        for t in book["teams"] for m in t["members"]], [24, 16, 14, 10, 14, 10, 10, 20])
    fill(wb.create_sheet("小组各板块"), [["组"] + [f"{b['name']}（{b['weight'] * 100:g}%）" for b in book["blocks"]] + ["小组成绩"]] + [
        [t["title"]] + [t["blocks"].get(b["id"]) for b in book["blocks"]] + [t["score"]] for t in book["teams"]], [24] + [16] * min(24, len(book["blocks"]) + 1))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
