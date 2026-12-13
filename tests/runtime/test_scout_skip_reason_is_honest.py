"""The scout-skip log line must not claim a reason it cannot know.

The message was written when the ONLY skip condition was an in-page DOM-action goal,
so hardcoding "(deep-URL DOM-action target)" was accurate. Last cycle I added a second
condition -- any deep URL, on any goal -- without touching the message, so it now
misattributes the cause on every deep-URL READ goal.

Observed live on C23, whose goal `_goal_requires_browser_action` classifies as False:

    INFO SDK: Skipping domain-root scout for www.linkedin.com (deep-URL DOM-action target)

Reading that line, the goal looks like a DOM action. It is not. Misattributed causes in
logs have cost real debugging time three separate times today (a synthesis that
declined silently, a scoring failure blamed on the wrong swallow, a browser escalation
blamed on a crawler User-Agent), and this one is self-inflicted.

`_scout` cannot know which condition fired -- the caller decides -- so the honest fix
is a message that states what it does know rather than guessing which of two causes it
was.
"""
from __future__ import annotations

import logging

from hydra_aci.sdk import HydraSDK


def test_skip_message_does_not_claim_a_dom_action_goal(caplog):
    sdk = HydraSDK()
    caplog.set_level(logging.INFO, logger="hydra_aci.sdk")
    import asyncio

    asyncio.run(
        sdk._scout(
            "https://www.linkedin.com/jobs/search?keywords=python",
            "www.linkedin.com",
            skip_api_probe=True,
        )
    )
    skips = [r.getMessage() for r in caplog.records if "Skipping domain-root scout" in r.getMessage()]
    assert skips, f"no skip line logged; saw {[r.getMessage() for r in caplog.records][:5]}"
    line = skips[0]
    assert "DOM-action" not in line, (
        "the skip line still asserts a DOM-action goal, which is wrong for a deep-URL "
        f"read goal: {line!r}"
    )
    # It must still say WHY enough to be useful.
    assert "domain-root" in line
