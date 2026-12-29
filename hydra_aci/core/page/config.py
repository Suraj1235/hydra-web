"""Named timings and bounds of the page runtime (§14: "fixed, named constants").

Why here and not in the schema's constants: these belong to one module and the
schema is frozen after wave 0. Design numbers come from
:mod:`hydra_aci.core.schema.constants`; everything below is ours.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from ..schema import FormFactor, constants

# Every read and protocol call has a named deadline: a hostile or hung page
# must not hang the harness.
READ_TIMEOUT_S: Final = 5.0
SNAPSHOT_TIMEOUT_S: Final = 10.0
BODY_TIMEOUT_S: Final = 5.0
CLOSE_TIMEOUT_S: Final = 10.0
LAUNCH_ATTEMPTS: Final = 3

# Acting. Fixed for reliability, not tuned to imitate people (EXE-22).
CLICK_HOLD_MS: Final = 30
KEY_DELAY_MS: Final = 5
TYPE_PER_KEY_MAX: Final = 200  # longer text is inserted in one input event
ACT_GRACE_S: Final = 0.05  # let the act's requests and navigation start
NAVIGATION_START_S: Final = 0.3
POPUP_WAIT_S: Final = 3.0  # a link that says it opens a new tab
SUBMIT_WAIT_S: Final = 2.0  # a submit button's form to be held or answered
UPLOAD_MAX_BYTES: Final = 100 * constants.MIB

# Settle (§14.2). The composite only times weak steps; check() stays unsure for them.
SETTLE_QUIET_MS: Final = 150
SETTLE_POLL_S: Final = 0.04
LONG_REQUEST_S: Final = 5.0  # longer requests are long polls, not the step's effect
IDLE_BODY_S: Final = 0.5  # headers in, body unread: Chromium may never finish it

# Capture.
MAX_BODY_BYTES: Final = constants.PAGINATION_MAX_BYTES  # a list's JSON is read whole
MAX_TOTAL_BODY_BYTES: Final = 64 * constants.MIB
MAX_CAPTURED: Final = 1_000

SNAPSHOT_MAX_CHARS: Final = 12_000  # about 3,000 tokens (§14.1 measured 3,200)
READ_MAX_CHARS: Final = 32_000
MAX_FRAMES: Final = 30

VIEWPORTS: Final[Mapping[FormFactor, tuple[int, int]]] = MappingProxyType({
    FormFactor.NARROW: (390, 844),
    FormFactor.MEDIUM: (820, 1180),
    FormFactor.WIDE: (1280, 800),
})

# §14.2: a consent banner gets the most private choice the site offers. Matched
# against the whole button name; "accept" never matches.
PRIVATE_CONSENT: Final = (
    r"(reject|decline|refuse|deny)( all| optional| non[- ]essential)?( cookies)?",
    r"(only )?(strictly )?(necessary|essential|required)( cookies)?( only)?",
    r"(use |allow |accept )?only (the )?(strictly )?(necessary|essential|required)( cookies)?",
    r"(use |allow |accept )(the )?(strictly )?(necessary|essential|required)( cookies)? only",
    r"continue without (accepting|agreeing)",
    r"do not (accept|sell or share|consent)( my personal information)?",
    r"tout refuser|refuser( tout)?|continuer sans accepter",
    r"alle ablehnen|ablehnen|nur (notwendige|erforderliche)( cookies)?( akzeptieren)?",
    r"rechazar( todo| todas)?|solo (las )?necesarias|rifiuta( tutto)?|rejeitar( tudo| todos)?|alles (afwijzen|weigeren)",
)
# Close controls for other overlays; never an accept or subscribe button.
CLOSE_NAMES: Final = r"(close|dismiss|not now|no,? thanks|maybe later|skip|\u00d7|x|schlie\u00dfen|fermer|cerrar|chiudi)"
