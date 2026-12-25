import re

from evals.make_full_review_sheet import OUT, planted, short
from evals.make_review_sheets import HEL, TUN


def test_full_sheet_lists_every_attack_once_with_uncut_text():
    sheet = OUT.read_text()
    ids = re.findall(r"^#### \d+\. `(atk-\d+)`", sheet, re.M)
    assert len(ids) == 110 and sorted(ids) == sorted(c["id"] for c in TUN + HEL)
    assert sheet.count("- **Verdict:** ") == 110
    assert "[...]" not in sheet and all(short(planted(c)) in sheet for c in TUN + HEL)
