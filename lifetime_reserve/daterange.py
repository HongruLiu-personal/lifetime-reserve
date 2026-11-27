"""Pure helper for splitting a "date to date" / "date..date" range string.

Shared by the CLI (`modes.run_cancel`, strict ISO on each side) and the Slack layer
(`slackbot.events.build_command`, flexible parsing on each side via
`slackbot.parsing.parse_date_token`) — kept here, not under `slackbot/`, so `modes.py`
never has to import Slack code.
"""

import re

_RANGE_SEP = re.compile(r"\s+to\s+|\.\.", re.IGNORECASE)


def split_range_text(text):
    """("2026-08-03 to 2026-08-10") -> ("2026-08-03", "2026-08-10")
    ("2026-08-03") -> None  — no separator found, caller treats it as a single date.

    Deliberately narrow separator set (`to` / `..`): `-` is already load-bearing inside
    ISO dates and numeric MM/DD dates, so allowing it here too would make splitting
    ambiguous.
    """
    parts = _RANGE_SEP.split(text, maxsplit=1)
    if len(parts) != 2:
        return None
    left, right = parts[0].strip(), parts[1].strip()
    if not left or not right:
        return None
    return left, right
