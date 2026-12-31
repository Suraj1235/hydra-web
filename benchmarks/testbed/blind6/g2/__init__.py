"""Group g2 of the sixth blind split: a lake ferry, a physiotherapy practice, a utility, a tool
library, a music school and a classifieds marketplace.
"""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.testbed import people

# people.py does not load the sixth split's accounts, so this group registers its own.
people.ACCOUNTS.update({
    site: (user, password)
    for site, (user, password) in
    json.loads((Path(__file__).with_name("accounts.json")).read_text(encoding="utf-8")).items()
})
