"""Task 4A: keyless, open-source, in-process challenge solvers.

No paid CAPTCHA service. These drive the LIVE page (through Head 5 where the
DOM is written) to pass a challenge the way a human would, then hand back a
token / success signal. Single attempt, honest-on-failure (return ``False`` so
Head 7 escalates rather than fabricating a token).
"""

from .local_solver import LocalChallengeSolver

__all__ = ["LocalChallengeSolver"]
